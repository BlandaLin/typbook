"""Assign native passages to chapters and reconcile page boundaries."""
import json
import re
from collections import defaultdict
from dataclasses import asdict

from typbook.domain.errors import ScanOnlyPdfError
from typbook.domain.models import ChapterRecord, ParagraphRecord, ParagraphRole
from typbook.parser.base import ParseDiagnostics
from typbook.parser.classify import page_passages, reference_continuation
from typbook.parser.native_headings import INDEX_HEADINGS, OUTLINE_LABEL, key, outline_key
from typbook.parser.native_notes import endnote_start
from typbook.parser.passage import NOTE_ROLES, STOP, TEXT_ROLES
from typbook.parser.text import cjk, insert_note_markers

CONTINUATION_START = re.compile(r"[a-z,;.)\]，；。）；］】！？]")
BYLINE = re.compile(r"\(([^()]+)\)\s*$")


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


def continues(previous, current, left, reference_left):
    tail = previous.lines[-1]
    head = current.lines[0]
    if head.page != tail.page + 1 or current.chapter:
        return False
    if current.role == previous.role == ParagraphRole.REFERENCE:
        if reference_left is not None:
            return head.box.x0 - reference_left > 4
        return reference_continuation(previous, current)
    if previous.role not in TEXT_ROLES or current.role not in TEXT_ROLES:
        return False
    if previous.role == ParagraphRole.BLOCKQUOTE:
        if current.role == ParagraphRole.BODY and abs(head.box.x0 - tail.box.x0) > head.size:
            return False
    elif current.role == ParagraphRole.BLOCKQUOTE or head.box.x0 > left + 2:
        return False
    if any(not ref.resolved for ref in previous.refs + current.refs):
        return False
    # Test the outgoing physical page, even if it continues an earlier paragraph.
    tail_text = " ".join(line.text.visible for line in previous.lines if line.page == tail.page)
    if STOP.search(tail_text) or (tail_text.endswith("-") and not (
        re.search(r"[A-Za-z]-$", tail_text) and re.match(r"[a-z]", current.text)
    )):
        return False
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


def split_fragment(previous, current):
    tail, head = previous.lines[-1], current.lines[0]
    page_distance = head.page - tail.page
    if (page_distance == 0 and abs(head.box.x0 - tail.box.x0) > 3 * head.size
            and min(head.box.x1, tail.box.x1) <= max(head.box.x0, tail.box.x0)):
        return False
    return (0 <= page_distance <= 1 and not tail.text.ends_replacement
            and not STOP.search(previous.text) and CONTINUATION_START.match(current.text)
            and all(ref.resolved for ref in previous.refs + current.refs))


def repair_split_passages(passages):
    result = []
    merges = 0
    in_index = False
    for item in passages:
        in_index = index_section(in_index, item)
        previous = result[-1] if result else None
        if (previous and not in_index and not item.chapter and item.role in TEXT_ROLES
                and previous.role in TEXT_ROLES and split_fragment(previous, item)):
            merges += item.lines[0].page != previous.lines[-1].page
            previous.append(item)
        else:
            result.append(item)
    return result, merges


def assemble(pages, profile, outline, book_id, excluded, *, preceding=()):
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
                                                 in_index=in_index)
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
                if bookmark or item.role == ParagraphRole.HEADING_1:
                    item.chapter = bookmark or item.text
            page_ends_in_index = index_section(page_ends_in_index, item)
        if (preceding_note and not batch[0].chapter and batch[0].role == ParagraphRole.ENDNOTE
                and not endnote_start(batch[0].lines[0])):
            preceding_note.append(batch.pop(0))
            merges += 1
        left = min((line.box.x0 for p in batch[detached:] if p.role == ParagraphRole.BODY for line in p.lines),
                   default=0)
        references = [p.lines[0].box.x0 for p in batch if p.role == ParagraphRole.REFERENCE]
        reference_left = min(references) if len(references) > 1 else None
        if (previous and not in_index and detached < len(batch) and not batch[0].chapter
                and continues(previous, batch[detached], left, reference_left)):
            previous.append(batch.pop(detached))
            merges += 1
        all_passages.extend(batch)
        previous = next((item for item in reversed(batch[detached:]) if item.role not in NOTE_ROLES), previous)
        in_index = page_ends_in_index
    all_passages, additional_merges = repair_split_passages(all_passages)
    merges += additional_merges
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
    return tuple(chapters), tuple(records), merges
