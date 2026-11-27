"""Assign native passages to chapters and reconcile page boundaries."""
import json
import re
from collections import defaultdict
from dataclasses import asdict

from typbook.domain.errors import ScanOnlyPdfError
from typbook.domain.models import ChapterRecord, ParagraphRecord, ParagraphRole
from typbook.parser.base import ParseDiagnostics
from typbook.parser.classify import page_passages, reference_continuation
from typbook.parser.native_cleanup import audit
from typbook.parser.native_headings import (
    CHAPTER_LABEL,
    INDEX_HEADINGS,
    OUTLINE_LABEL,
    chapter_label,
    key,
    outline_key,
    section_heading,
    spaced_section,
)
from typbook.parser.native_notes import endnote_start
from typbook.parser.passage import NOTE_ROLES, STOP, TEXT_ROLES, page_follows
from typbook.parser.text import NOTE, cjk, insert_note_markers

CONTINUATION_START = re.compile(r"[a-z,;.)\]，；。）；］】！？]")
BYLINE = re.compile(r"\(([^()]+)\)\s*$")
DANGLING_WORD = re.compile(
    r"\b(?:of|the|a|an|and|or|in|to|for|with|by|from|at|on|as|into|through|against|between|within)$",
    re.IGNORECASE,
)
FIRST_WORD = re.compile(r"""^["'“‘]?(?P<word>[^\W\d_]+)""")


def check_text(pages, total, allow_low_text, pua):
    targets = [p for p in pages if p.kind in {"body", "suspected_scan"}]
    low = tuple(p.page for p in targets if p.effective_characters < 20)
    count = sum(p.effective_characters for p in targets)
    empty_scan = (not targets and not any(p.kind == "illustration" for p in pages)
                  and any(p.images and p.kind == "image" for p in pages))
    reason = ""
    if (targets and count == 0) or empty_scan:
        reason = "No usable text layer in the selected pages."
    elif len(targets) >= 5 and len(low) * 5 >= len(targets) * 4 and not allow_low_text:
        reason = f"Low text layer: {len(low)}/{len(targets)} pages have fewer than 20 characters."
    diagnostics = ParseDiagnostics(count, low, bool(reason), tuple(pages), total, pua_codepoints=pua)
    if reason:
        raise ScanOnlyPdfError(reason, diagnostics)
    return diagnostics


def same_flow(previous, current):
    if previous.role == current.role:
        return True
    # A short page-opening fragment can lack enough lines to be classified as a quotation.
    tail, head = previous.lines[-1], current.lines[0]
    return (previous.role == ParagraphRole.BLOCKQUOTE and current.role == ParagraphRole.BODY
            and abs(head.box.x0 - tail.box.x0) <= 2 and abs(head.size - tail.size) <= 0.6)


def continues(previous, current, left, reference_left, transparent):
    tail = previous.lines[-1]
    head = current.lines[0]
    if not page_follows(tail.page, head.page, transparent) or current.chapter:
        return False
    if current.role == previous.role == ParagraphRole.REFERENCE:
        if head.page != tail.page + 1:
            return False
        if reference_left is not None:
            return head.box.x0 - reference_left > 4
        return reference_continuation(previous, current)
    if previous.role not in TEXT_ROLES or current.role not in TEXT_ROLES or not same_flow(previous, current):
        return False
    if previous.role == ParagraphRole.BODY and head.box.x0 > left + 2:
        return False
    if any(not ref.resolved for ref in previous.refs + current.refs):
        return False
    # Test the outgoing physical page, even if it continues an earlier paragraph.
    tail_text = " ".join(line.text.visible for line in previous.lines if line.page == tail.page)
    if STOP.search(tail_text) or (tail_text.endswith("-") and not (
        re.search(r"[A-Za-z]-$", tail_text) and re.match(r"[a-z]", current.text)
    )):
        return False
    if DANGLING_WORD.search(tail_text) and current.text and not CONTINUATION_START.match(current.text):
        match = FIRST_WORD.match(current.text)
        word = match["word"] if match else ""
        return (len(word) > 1 and word[0].isupper() and word[1:].islower() and not NOTE.match(current.text)
                and not chapter_label(current.text)
                and previous.role == current.role and abs(head.size - tail.size) <= 0.6
                and head.box.x0 <= tail.box.x0 + 2)
    return len(re.findall(r"\b[^\W_]+\b", tail_text)) >= 6 or sum(
        cjk(c) and c.isalpha() for c in tail_text
    ) >= 12


def chapter_starts(outline):
    """Promote chapters nested in a part, preserving the hierarchy of contributed collections."""
    roots = defaultdict(list)
    nested = []
    in_part = False
    for level, title, page in outline:
        label = OUTLINE_LABEL.match(title)
        if level == 1:
            roots[page].append(title)
            in_part = bool(label and label[1].casefold() == "part")
        elif level == 2 and in_part and label and label[1].casefold() == "chapter":
            nested.append((title, page))
    bylines = []
    for title, _ in nested:
        mark = BYLINE.search(title)
        words = mark[1].split() if mark else []
        if words and all(word[0].isupper() and word.replace("-", "").replace("’", "").isalpha()
                         for word in words):
            bylines.append(mark[1].casefold())
    if len(bylines) == len(nested) and len(set(bylines)) >= 2:
        return roots
    for title, page in nested:
        roots[page].append(title)
    return roots


def index_section(in_index, item):
    if item.chapter:
        return key(item.chapter).rstrip(":：") in INDEX_HEADINGS
    return in_index or (item.role.value.startswith("heading_") and key(item.text).rstrip(":：") in INDEX_HEADINGS)


def split_fragment(previous, current, transparent):
    tail, head = previous.lines[-1], current.lines[0]
    page_distance = head.page - tail.page
    if (page_distance == 0 and abs(head.box.x0 - tail.box.x0) > 3 * head.size
            and min(head.box.x1, tail.box.x1) <= max(head.box.x0, tail.box.x0)):
        return False
    adjacent = page_distance == 0 or page_follows(tail.page, head.page, transparent)
    return (adjacent and (page_distance == 0 or same_flow(previous, current)) and not tail.text.ends_replacement
            and not STOP.search(previous.text) and CONTINUATION_START.match(current.text)
            and all(ref.resolved for ref in previous.refs + current.refs))


def repair_split_passages(passages, transparent):
    result = []
    merges = 0
    in_index = False
    for item in passages:
        in_index = index_section(in_index, item)
        previous = result[-1] if result else None
        if (previous and not in_index and not item.chapter and item.role in TEXT_ROLES
                and previous.role in TEXT_ROLES and split_fragment(previous, item, transparent)):
            merges += item.lines[0].page != previous.lines[-1].page
            previous.append(item)
        else:
            result.append(item)
    return result, merges


def label_title(match):
    return "".join(match["name"].split()).title() + " " + match["number"]


def reconcile_shells(passages, book_id):
    boundaries = [i for i, p in enumerate(passages) if i == 0 or p.chapter] + [len(passages)]
    discard, logs = set(), []
    for start, end, next_end in zip(boundaries, boundaries[1:], boundaries[2:]):
        if end - start != 1 or next_end - end < 2:
            continue
        shell, main = passages[start], passages[end]
        if shell.refs or main.lines[0].page - shell.lines[-1].page > 1:
            continue
        spaced = spaced_section(shell.text, whole=True)
        title = shell.chapter or shell.text
        if title_spacing := spaced_section(title, whole=True):
            title = label_title(title_spacing)
        label = chapter_label(title)
        if not label or shell.role not in {ParagraphRole.BODY, ParagraphRole.HEADING_1, ParagraphRole.HEADING_2}:
            continue
        main_label = chapter_label(main.chapter)
        if main_label and label != main_label:
            continue
        printed = outline_key(shell.text)
        subtitle = outline_key(CHAPTER_LABEL.sub("", title).lstrip(" :.-–—"))
        main_text = outline_key(main.text if main.role.value.startswith("heading_") else main.chapter)
        same_title = printed == main_text or bool(subtitle and (
            subtitle == main_text or subtitle.startswith(main_text + " ")
        ))
        same_label = main_label == label and not subtitle
        if not (same_title or same_label or spaced and not section_heading(main.text)):
            continue
        if main_label is None:
            main.chapter = title if subtitle else f"{title}: {main.chapter}"
        discard.add(start)
        logs.extend(audit(book_id, line, "chapter_shell", {line.page}) for line in shell.lines)
    return [p for i, p in enumerate(passages) if i not in discard], logs


def assemble(pages, profile, outline, book_id, excluded, *, preceding=(), transparent=()):
    entries = defaultdict(list)
    for level, title, number in outline:
        entries[number].append((level, title))
    starts = chapter_starts(outline)
    chapters, records, all_passages = [], [], []
    section = None
    merges = 0
    pending = ""
    previous = None
    in_index = False
    for number in sorted(n for n in starts if n < pages[0].number):
        for title in starts[number]:
            pending = title if key(title) not in {"cover", "front cover", "封面"} else ""
    for page in preceding:
        batch, section, _ = page_passages(page, profile, entries.get(page.number, []), section,
                                          starts.get(page.number, ()), in_index=in_index)
        for item in batch:
            in_index = index_section(in_index, item)
    for page in pages:
        chapter_titles = starts.get(page.number, ())
        if page.number in excluded and not page.lines:
            for title in chapter_titles:
                if key(title) not in {"cover", "front cover", "封面"}:
                    pending = title
            continue
        if page.number in excluded:
            continue
        preceding_note = all_passages[-1] if (all_passages and section == ParagraphRole.ENDNOTE
                                             and all_passages[-1].role == ParagraphRole.ENDNOTE) else None
        batch, section, detached = page_passages(page, profile, entries.get(page.number, []), section,
                                                 chapter_titles, preceding_note=preceding_note,
                                                 in_index=in_index, transparent=transparent)
        expected = {outline_key(title): title for title in chapter_titles}
        matched = {outline_key(p.text) for p in batch if p.role.value.startswith("heading_")}
        for title in chapter_titles:
            if outline_key(title) not in matched:
                pending = title
                break
        if not batch:
            continue
        batch[0].chapter = pending
        pending = ""
        page_ends_in_index = in_index
        for item in batch:
            if item.role.value.startswith("heading_"):
                bookmark = expected.get(outline_key(item.text))
                if (not bookmark and item.chapter and spaced_section(item.text, whole=True)
                        and chapter_label(item.chapter) == chapter_label(item.text)):
                    bookmark = item.chapter
                if bookmark or item.role == ParagraphRole.HEADING_1:
                    item.chapter = bookmark or item.text
            page_ends_in_index = index_section(page_ends_in_index, item)
        opener = batch[0]
        if not opener.chapter and (spaced := spaced_section(opener.text, whole=True)):
            if len(batch) == 1 and len(opener.lines) == 1:
                opener.chapter = label_title(spaced)
                opener.role = ParagraphRole.HEADING_1
            elif len(batch) > 1 and batch[1].chapter and opener.lines[0].box.y0 < 0.20 * page.height:
                opener.chapter = label_title(spaced)
        if (preceding_note and not batch[0].chapter and batch[0].role == ParagraphRole.ENDNOTE
                and not endnote_start(batch[0].lines[0])
                and page_follows(preceding_note.lines[-1].page, page.number, transparent)):
            preceding_note.append(batch.pop(0))
            merges += 1
        left = min((line.box.x0 for p in batch[detached:] if p.role == ParagraphRole.BODY for line in p.lines),
                   default=0)
        references = [p.lines[0].box.x0 for p in batch if p.role == ParagraphRole.REFERENCE]
        reference_left = min(references) if len(references) > 1 else None
        if (previous and not in_index and detached < len(batch) and not batch[0].chapter
                and continues(previous, batch[detached], left, reference_left, transparent)):
            previous.append(batch.pop(detached))
            merges += 1
        all_passages.extend(batch)
        previous = next((item for item in reversed(batch[detached:]) if item.role not in NOTE_ROLES), previous)
        in_index = page_ends_in_index
    all_passages, additional_merges = repair_split_passages(all_passages, transparent)
    merges += additional_merges
    all_passages, logs = reconcile_shells(all_passages, book_id)
    position = 0
    for item in all_passages:
        if not chapters or item.chapter:
            chapters.append(ChapterRecord(id=f"{book_id}:c{len(chapters)+1}", book_id=book_id,
                                          position=len(chapters)+1, title=item.chapter or "Body"))
            position = 0
        position += 1
        first, last = item.lines[0].page, item.lines[-1].page
        boxes = [{"page": line.page, "atom": line.atom, "bbox": list(line.box)} for line in item.lines]
        source, refs = insert_note_markers(item.text, item.refs)
        records.append(ParagraphRecord(
            id=f"{book_id}:p{len(records)+1}", chapter_id=chapters[-1].id, position=position,
            source_text=source, role=item.role, page_start=first, page_end=last,
            bboxes_json=json.dumps(boxes), note_refs_json=json.dumps([asdict(r) for r in refs]),
            continues_from_prev=first != last, asset_sha256=item.asset_sha256,
            meta_json=item.meta_json,
        ))
    if not chapters:
        chapters.append(ChapterRecord(id=f"{book_id}:c1", book_id=book_id, position=1, title="Body"))
    return tuple(chapters), tuple(records), merges, logs
