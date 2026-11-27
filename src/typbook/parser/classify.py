"""Classify groups of native PDF lines before chapter assembly."""
import json
import re
from collections import Counter, defaultdict, deque
from dataclasses import replace

from typbook.domain.models import ParagraphRole
from typbook.parser.geometry import (
    NOTE_SIZE_RATIO,
    NOTE_ZONE_START,
    Line,
    bottom_note_labels,
    horizontal_heading_pair,
    split_page_start_marks,
)
from typbook.parser.native_headings import (
    FRONT_MATTER,
    INDEX_HEADINGS,
    has_page_locator,
    heading_continuation,
    isolated_label,
    key,
    numbered_heading,
    outline_groups,
    outline_key,
    section_after,
    section_heading,
    uppercase_heading,
)
from typbook.parser.native_notes import (
    anchor_detached,
    endnote_chunks,
    endnote_continuation,
    endnote_margin,
    endnote_start,
    note_number,
    recover_page_note_refs,
    split_notes,
)
from typbook.parser.passage import STOP, TEXT_ROLES, Passage, breaks, inline_gap, passage
from typbook.parser.protected_text import enclosing_callout, line_locked, line_sensitive
from typbook.parser.text import DIVIDER, NOTE, LineText

CAPTION = re.compile(r"^(?:fig(?:ure)?\.?|table|图|表)\s*\d", re.IGNORECASE)


def groups(lines, profile, note_labels):
    blocks = defaultdict(list)
    for line in lines:
        blocks[line.block].append(line)
    result = []
    for block in blocks.values():
        group = []
        for line in block:
            label = note_labels.get(line.atom)
            if group and (label or isolated_label(line) or isolated_label(group[-1])
                          or breaks(group[-1], line, min(x.box.x0 for x in group), profile)):
                result.append(group)
                group = []
            if label:
                group.append(label)
            group.append(line)
        if group:
            result.append(group)
    return sorted(result, key=lambda group: (group[0].baseline, group[0].box.x0))


def role_of(lines, page, profile, toc, section, previous, transparent, note_left):
    first = lines[0]
    text = " ".join(line.text.raw for line in lines)
    if first.inset:
        return ParagraphRole.INSET
    if DIVIDER.fullmatch(text):
        return ParagraphRole.DIVIDER
    has_words = any(char.isalnum() for char in text)
    name = key(" ".join(line.text.visible for line in lines))
    level = toc.get(outline_key(name))
    if has_words and level and len(lines) <= 6 and len(text) <= 160:
        return ParagraphRole(f"heading_{min(level, 4)}")
    if section != ParagraphRole.REFERENCE and len(text) <= 120 and len(lines) <= 2 and CAPTION.match(text):
        return ParagraphRole.CAPTION
    if (has_words and len(text) <= 160 and len(lines) <= 3 and first.size >= 1.18 * profile.size
            and not (STOP.search(text) and (len(text) >= 50 or len(text.split()) >= 8))):
        rank = 1 + sum(size > first.size for size in profile.heading_sizes)
        return ParagraphRole(f"heading_{min(4, rank)}")
    if section_heading(name):
        return ParagraphRole.HEADING_2
    if section == ParagraphRole.ENDNOTE and (endnote_start(first) or (
        previous and previous.role == ParagraphRole.ENDNOTE
        and endnote_continuation(previous, first, transparent, margin=note_left)
    )):
        return ParagraphRole.ENDNOTE
    continues_note = (previous and previous.role == ParagraphRole.FOOTNOTE and not STOP.search(previous.text)
                      and not breaks(previous.lines[-1], first, first.box.x0, profile))
    number = note_number(first.text.raw)
    if (first.box.y0 >= NOTE_ZONE_START * page.height
            and first.size <= NOTE_SIZE_RATIO * profile.size
            and (section != ParagraphRole.REFERENCE or number is None or number < 1000)
            and len(text) >= 8 and any(c.isalpha() for c in text) and (NOTE.match(text) or continues_note)):
        return ParagraphRole.FOOTNOTE
    if section == ParagraphRole.REFERENCE:
        return ParagraphRole.REFERENCE
    inset_left = min(line.box.x0 for line in lines) - profile.left
    if (inset_left >= first.size and max(line.box.x1 for line in lines) <= profile.right - 2
            and any(char.isalpha() for char in text)
            and (len(lines) >= 2 or len(text) >= 40 and STOP.search(text))):
        return ParagraphRole.BLOCKQUOTE
    return ParagraphRole.BODY


def same_paragraph(previous, current, profile):
    if previous.role != current.role:
        return False
    if current.role == ParagraphRole.ENDNOTE:
        head = current.lines[0]
        return not endnote_start(head) and endnote_continuation(previous, head)
    if current.role == ParagraphRole.FOOTNOTE:
        # A continuation can have a hanging indent and originate in a new PDF block.
        return (not NOTE.match(current.lines[0].text.raw) and not STOP.search(previous.text)
                and not breaks(previous.lines[-1], current.lines[0], current.lines[0].box.x0, profile))
    if current.role == ParagraphRole.REFERENCE:
        return reference_continuation(previous, current)
    if current.role not in TEXT_ROLES:
        return False
    if any(not ref.resolved for ref in previous.refs + current.refs):
        return False
    left = min(line.box.x0 for line in previous.lines)
    return not breaks(previous.lines[-1], current.lines[0], left, profile)


def reference_continuation(previous, current):
    first, tail, head = previous.lines[0], previous.lines[-1], current.lines[0]
    pages = head.page - tail.page
    if pages == 0 and inline_gap(tail, head) is not None:
        return True
    if not 0 <= pages <= 1 or not first.box.x0 + 4 < head.box.x0 < tail.box.x1:
        return False
    if pages == 1:
        return True
    step = head.baseline - tail.baseline
    return 0.45 * head.size <= step <= 2.2 * head.size


def visual_passages(page):
    protected = {}
    for index, region in enumerate(page.visuals.regions):
        line = Line(page.number, -1, index, region.rect, 0, "", region.rect.y0, False,
                    LineText("", "", (), ()), "visual", False, Counter())
        source = region.grid.to_markdown() if region.grid else region.caption
        meta = region.grid.to_dict() if region.grid else {"kind": region.kind}
        protected[line.atom] = Passage(
            region.role, [line], source, [],
            asset_sha256=region.asset.sha256 if region.asset else None,
            meta_json=json.dumps(meta, ensure_ascii=False),
        )
    return protected


def standalone_uppercase(lines, previous, pending, profile):
    if len(lines) != 1 or not uppercase_heading(lines[0].text.visible):
        return False
    line = lines[0]
    if previous and previous.role in TEXT_ROLES:
        tail = previous.lines[-1]
        if tail.block == line.block and not breaks(tail, line, tail.box.x0, profile):
            return False
    if pending:
        head = pending[0][0]
        if head.block == line.block and not breaks(line, head, line.box.x0, profile):
            return False
    return True


def page_passages(page, profile, entries, section, starts=(), *, preceding_note=None, in_index=False,
                  transparent=()):
    toc = {outline_key(title): level for level, title in entries}
    result = []
    note_labels = bottom_note_labels(page, page.lines, profile.size)
    note_left = endnote_margin(page.lines) if preceding_note else None
    label_atoms = {label.atom for label in note_labels.values()}
    unpaired = [line for line in page.lines if line.atom not in label_atoms]
    unpaired, detached = (unpaired, []) if section == ParagraphRole.ENDNOTE else (
        split_page_start_marks(unpaired, profile.size)
    )
    grouped = groups(anchor_detached(unpaired, profile.size), profile, note_labels)
    grouped = list(outline_groups(grouped, toc))
    protected = visual_passages(page)
    pending = deque(sorted([*grouped, *(item.lines for item in protected.values())],
                           key=lambda group: (group[0].baseline, group[0].box.x0)))
    outline_chapter = next(iter(starts), "")
    if outline_chapter and not any(
        outline_key(" ".join(line.text.visible for line in lines)) == outline_key(outline_chapter)
        for lines in pending
    ):
        section = section_after(section, outline_chapter, ParagraphRole.HEADING_1)
        in_index = key(outline_chapter).rstrip(":：") in INDEX_HEADINGS
    contents = any(line.text.visible.casefold().strip() in {"contents", "table of contents", "目录"}
                   for line in page.lines)
    front_matter = key(outline_chapter).rstrip(":：") in FRONT_MATTER
    while pending:
        lines = pending.popleft()
        if visual := protected.get(lines[0].atom):
            result.append(visual)
            continue
        previous = result[-1] if result else preceding_note
        role = role_of(lines, page, profile, toc, section, previous, transparent, note_left)
        name = " ".join(line.text.visible for line in lines)
        if (section is None and not in_index and not contents and outline_key(name) not in toc
                and not section_heading(name) and role not in {
                    ParagraphRole.FOOTNOTE, ParagraphRole.REFERENCE, ParagraphRole.ENDNOTE,
                }):
            if rect := enclosing_callout(lines, page):
                current = passage(ParagraphRole.CALLOUT, lines)
                if (previous and previous.role == ParagraphRole.CALLOUT
                        and rect == enclosing_callout(previous.lines, page)):
                    previous.append(current)
                else:
                    result.append(current)
                continue
            if role in TEXT_ROLES:
                locked, lines = line_sensitive(lines, pending, page, profile)
                if locked:
                    result.append(line_locked(locked, lines))
                    continue
        if section == ParagraphRole.ENDNOTE and role in TEXT_ROLES | {ParagraphRole.ENDNOTE}:
            lines, *remaining = endnote_chunks(lines, previous)
            pending.extendleft(reversed(remaining))
            role = role_of(lines, page, profile, toc, section, previous, transparent, note_left)
        if section is None and pending and pending[0][0].atom not in protected:
            labels, title = lines, pending[0]
            # Small baseline differences can put the right-hand title first.
            if len(title) == 1 and horizontal_heading_pair(title[0], labels[0], profile.size):
                labels, title = title, labels
            if len(labels) == 1:
                following = pending[1][0] if len(pending) > 1 else None
                label = labels[0]
                title_count = numbered_heading(label, title, following, previous, profile, toc)
                if title_count:
                    pending.popleft()
                    lines = [replace(label, text=replace(label.text, refs=())), *title[:title_count]]
                    if title_count < len(title):
                        pending.appendleft(title[title_count:])
                    role = ParagraphRole.HEADING_3
        if role == ParagraphRole.REFERENCE and len(lines) > 1:
            pending.appendleft(lines[1:])
            lines = lines[:1]
        name = " ".join(line.text.visible for line in lines)
        if (role == ParagraphRole.BODY and section is None and not in_index and not contents and not front_matter
                and standalone_uppercase(lines, previous, pending, profile)):
            role = ParagraphRole.HEADING_3
        if role.value.startswith("heading_") and not has_page_locator(lines[-1], pending):
            section = section_after(section, name, role, bookmarked=outline_key(name) in toc)
            in_index = key(name).rstrip(":：") in INDEX_HEADINGS or (
                in_index and role != ParagraphRole.HEADING_1
            )
        chunks = split_notes(lines) if role == ParagraphRole.FOOTNOTE else [lines]
        for chunk in chunks:
            current = passage(role, chunk)
            if role == ParagraphRole.FOOTNOTE and (
                len(current.text) < 8 or not any(c.isalpha() for c in current.text)
            ):
                current.role = ParagraphRole.BODY
            if result and (same_paragraph(previous, current, profile) or
                             heading_continuation(previous, current, toc)):
                previous.append(current)
            else:
                result.append(current)
            previous = result[-1]
    recover_page_note_refs(result)
    return [passage(ParagraphRole.BODY, [line]) for line in detached] + result, section, len(detached)
