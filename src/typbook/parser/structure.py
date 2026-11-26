"""Classify native text groups before joining their text and assigning chapters."""

import json
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, replace

from typbook.domain.errors import ScanOnlyPdfError
from typbook.domain.models import ChapterRecord, ParagraphRecord, ParagraphRole
from typbook.parser.base import ParseDiagnostics
from typbook.parser.geometry import NOTE_SIZE_RATIO, NOTE_ZONE_START, Line, bottom_note_labels
from typbook.parser.text import NOTE, NOTE_LABEL, NoteRef, cjk, join_text

CAPTION = re.compile(r"^(?:fig(?:ure)?\.?|table|图|表)\s*\d", re.IGNORECASE)
STOP = re.compile(r"""[.!?。！？…]["'”’»）)\]]*$""")
NOTES = {"notes", "endnotes", "end notes"}
END_NOTES = {"bibliography", "references", "index", "acknowledgments", "appendix"}
NOTE_ROLES = {ParagraphRole.FOOTNOTE, ParagraphRole.ENDNOTE}


def check_text(pages, total, allow_low_text, pua):
    targets = [p for p in pages if p.kind in {"body", "suspected_scan"}]
    low = tuple(p.page for p in targets if p.effective_characters < 20)
    count = sum(p.effective_characters for p in targets)
    empty_scan = not targets and any(p.images and p.kind == "image" for p in pages)
    reason = ""
    if (targets and count == 0) or empty_scan:
        reason = "No usable text layer in the selected pages."
    elif len(targets) >= 5 and len(low) * 5 >= len(targets) * 4 and not allow_low_text:
        reason = f"Low text layer: {len(low)}/{len(targets)} pages have fewer than 20 characters."
    diagnostics = ParseDiagnostics(count, low, bool(reason), tuple(pages), total, pua_codepoints=pua)
    if reason:
        raise ScanOnlyPdfError(reason, diagnostics)
    return diagnostics


def anchor_detached(lines):
    """A marker must touch a unique host's horizontal text interval in its own column."""
    markers = [line for line in lines if line.zone == "body" and line.size < 8.5
               and re.fullmatch(r"[0-9]{1,3}", line.text.raw)]
    if not markers:
        return lines
    attached = set()
    hosts = [line for line in lines if line.zone == "body" and line.size >= 10]
    # Side-by-side text on one baseline supplies a physical column boundary.
    # It also constrains a wider line elsewhere on the page that overlaps both columns.
    boundaries = set()
    ordered = sorted(hosts, key=lambda line: line.box.y0)
    for i, first in enumerate(ordered):
        for j in range(i + 1, len(ordered)):
            second = ordered[j]
            if second.box.y0 - first.box.y0 > 0.3 * first.size:
                break
            left, right = sorted((first, second), key=lambda line: line.box.x0)
            if right.box.x0 - left.box.x1 > first.size:
                boundaries.add(right.box.x0)
    for marker in markers:
        x = marker.box.x0
        mid = (marker.box.y0 + marker.box.y1) / 2
        matches = []
        for host in hosts:
            if abs(mid - (host.box.y0 + host.box.y1) / 2) > 8:
                continue
            # No search across a gutter. Allow only a glyph-width tail at the right edge.
            if (host.box.x0 <= x <= host.box.x1 + max(1, 0.35 * host.size)
                    and not any(host.box.x0 < edge <= x for edge in boundaries)):
                matches.append(host)
        label = marker.text.raw
        ref = NoteRef(label, 0, marker.page, tuple(marker.box), resolved=False)
        if len(matches) == 1:
            host = matches[0]
            offset = sum(edge <= x + 0.1 for edge in host.text.right_edges)
            text = host.text.visible
            if not (text[max(0, offset-1):offset].isdigit() or text[offset:offset+1].isdigit()):
                ref = replace(ref, offset=offset, resolved=True)
                refs = sorted((*host.text.refs, ref), key=lambda r: r.offset)
                host.text = replace(host.text, refs=tuple(refs))
                attached.add(marker.atom)
                continue
        marker.text = replace(marker.text, refs=(ref,))
    return [line for line in lines if line.atom not in attached]


def breaks(prev, line, left, profile):
    step = line.box.y0 - prev.box.y0
    gap = line.box.y0 - prev.box.y1
    if (line.font != prev.font or abs(line.size - prev.size) > 0.6
            or min(line.box.x1, prev.box.x1) <= max(line.box.x0, prev.box.x0)
            or step < 0.3 * prev.size or prev.zone != line.zone):
        return True
    leading = profile.leading.get((prev.font, prev.size), 0)
    return (gap > 0.7 * prev.size and step > leading + 0.15 * prev.size
            or line.box.x0 - left > 0.8 * prev.size and abs(prev.box.x0 - left) <= 2)


def groups(lines, profile, note_labels):
    blocks = defaultdict(list)
    for line in lines:
        blocks[line.block].append(line)
    result = []
    for block in blocks.values():
        group = []
        for line in block:
            label = note_labels.get(line.atom)
            if group and (label or breaks(group[-1], line, min(x.box.x0 for x in group), profile)):
                result.append(group)
                group = []
            if label:
                group.append(label)
            group.append(line)
        if group:
            result.append(group)
    return sorted(result, key=lambda group: (group[0].box.y0, group[0].box.x0))


def key(text):
    return " ".join(text.casefold().split())


def outline_groups(groups, toc):
    """A printed TOC title can occupy part of a block or span adjacent blocks."""
    if not toc:
        yield from groups
        return
    rows = [(index, line) for index, group in enumerate(groups) for line in group]
    pending = []
    i = 0
    while i < len(rows):
        index, first = rows[i]
        name = ""
        end = i
        for j in range(i, min(i + 6, len(rows))):
            line = rows[j][1]
            if line.inset or (j > i and not (
                0 < line.box.y0 - rows[j-1][1].box.y0 <= 2.5 * line.size
                and line.box.x0 < rows[j-1][1].box.x1 and line.box.x1 > rows[j-1][1].box.x0
            )):
                break
            name = (name + " " + key(line.text.visible)).strip()
            if name in toc and len(name) <= 160:
                end = j + 1
            if not any(title.startswith(name + " ") for title in toc):
                break
        if pending and (end > i or index != rows[i-1][0]):
            yield pending
            pending = []
        if end > i:
            yield [line for _, line in rows[i:end]]
            i = end
        else:
            pending.append(first)
            i += 1
    if pending:
        yield pending


def note_number(text):
    match = NOTE.match(text) or NOTE_LABEL.fullmatch(text)
    if match and (match[1] or match[2]):
        return int(match[1] or match[2])
    return None


def split_notes(lines):
    start = 0
    last = note_number(lines[0].text.raw)
    for i, line in enumerate(lines[1:], 1):
        number = note_number(line.text.raw)
        if last is not None and number in (last + 1, last + 2):
            yield lines[start:i]
            start, last = i, number
    yield lines[start:]


def role_of(lines, page, profile, toc, notes, previous):
    first = lines[0]
    text = " ".join(line.text.raw for line in lines)
    if first.inset:
        return ParagraphRole.INSET
    has_words = any(char.isalnum() for char in text)
    level = toc.get(key(" ".join(line.text.visible for line in lines)))
    if has_words and level and len(lines) <= 6 and len(text) <= 160:
        return ParagraphRole(f"heading_{min(level, 4)}")
    if len(text) <= 120 and len(lines) <= 2 and CAPTION.match(text):
        return ParagraphRole.CAPTION
    if (has_words and len(text) <= 160 and len(lines) <= 3 and first.size >= 1.18 * profile.size
            and not (STOP.search(text) and (len(text) >= 50 or len(text.split()) >= 8))):
        rank = 1 + sum(size > first.size for size in profile.heading_sizes)
        return ParagraphRole(f"heading_{min(4, rank)}")
    note_role = ParagraphRole.ENDNOTE if notes else ParagraphRole.FOOTNOTE
    continues_note = (previous and previous.role == note_role and not STOP.search(previous.text)
                      and not breaks(previous.lines[-1], first, first.box.x0, profile))
    if ((notes or first.box.y0 >= NOTE_ZONE_START * page.height)
            and first.size <= NOTE_SIZE_RATIO * profile.size
            and len(text) >= 8 and any(c.isalpha() for c in text) and (NOTE.match(text) or continues_note)):
        return note_role
    inset_left = min(line.box.x0 for line in lines) - profile.left
    if (inset_left > profile.size and max(line.box.x1 for line in lines) <= profile.right - 2
            and any(char.isalpha() for char in text)
            and (len(lines) >= 2 or len(text) >= 40 and STOP.search(text))):
        return ParagraphRole.BLOCKQUOTE
    return ParagraphRole.BODY


@dataclass
class Passage:
    role: ParagraphRole
    lines: list[Line]
    text: str
    refs: list[NoteRef]
    chapter: str = ""

    def append(self, other):
        self.text, self.refs = join_text(self.text, self.refs, other.text, other.refs)
        self.lines.extend(other.lines)


def passage(role, lines):
    result = Passage(role, [], "", [])
    for line in lines:
        text, refs = line.text.visible, list(line.text.refs)
        if not result.lines and role in NOTE_ROLES and refs and refs[0].offset == 0:
            label = NOTE.match(line.text.raw)
            if label and refs[0].label == label[0].strip():
                text, refs = join_text(refs[0].label, (), text, refs[1:])
        result.append(Passage(role, [line], text, refs))
    return result


def same_paragraph(previous, current, profile):
    if previous.role != current.role:
        return False
    if current.role in NOTE_ROLES:
        # A continuation can have a hanging indent and originate in a new PDF block.
        return (not NOTE.match(current.lines[0].text.raw) and not STOP.search(previous.text)
                and not breaks(previous.lines[-1], current.lines[0], current.lines[0].box.x0, profile))
    if current.role not in {ParagraphRole.BODY, ParagraphRole.BLOCKQUOTE}:
        return False
    if any(not ref.resolved for ref in previous.refs + current.refs):
        return False
    left = min(line.box.x0 for line in previous.lines)
    return not breaks(previous.lines[-1], current.lines[0], left, profile)


def page_passages(page, profile, entries, notes):
    toc = {key(title): level for level, title in entries}
    result = []
    seen = 0
    note_labels = bottom_note_labels(page, page.lines, profile.size)
    label_atoms = {label.atom for label in note_labels.values()}
    unpaired = [line for line in page.lines if line.atom not in label_atoms]
    for lines in outline_groups(groups(anchor_detached(unpaired), profile, note_labels), toc):
        name = key(" ".join(line.text.raw for line in lines))
        if name in END_NOTES:
            notes = False
        elif seen < 3 and name in NOTES:
            notes = True
        seen += len(lines)
        previous = result[-1] if result else None
        role = role_of(lines, page, profile, toc, notes, previous)
        chunks = split_notes(lines) if role in NOTE_ROLES else [lines]
        for chunk in chunks:
            current = passage(role, chunk)
            if role in NOTE_ROLES and (
                len(current.text) < 8 or not any(c.isalpha() for c in current.text)
            ):
                current.role = ParagraphRole.BODY
            if previous and same_paragraph(previous, current, profile):
                previous.append(current)
            else:
                result.append(current)
            previous = result[-1]
    return result, notes


def continues(previous, current, left):
    tail = previous.lines[-1]
    head = current.lines[0]
    if (head.page != tail.page + 1 or current.chapter or previous.role != ParagraphRole.BODY
            or current.role != ParagraphRole.BODY or head.box.x0 > left + 2):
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


def assemble(pages, profile, outline, book_id, excluded):
    entries = defaultdict(list)
    for level, title, number in outline:
        entries[number].append((level, title))
    chapters, records, all_passages = [], [], []
    notes = False
    merges = 0
    pending = ""
    previous = None
    for number in sorted(n for n in entries if n < pages[0].number):
        for level, title in entries[number]:
            if level == 1:
                pending = title if key(title) not in {"cover", "front cover", "封面"} else ""
                notes = key(title) in NOTES
    for page in pages:
        if page.number in excluded and not page.lines:
            for level, title in entries.get(page.number, []):
                if level == 1 and key(title) not in {"cover", "front cover", "封面"}:
                    pending = title
            continue
        if page.number in excluded:
            continue
        batch, notes = page_passages(page, profile, entries.get(page.number, []), notes)
        chapter_titles = [title for level, title in entries.get(page.number, []) if level == 1]
        matched = {key(p.text) for p in batch if p.role == ParagraphRole.HEADING_1}
        for title in chapter_titles:
            if key(title) not in matched:
                pending = title
                break
        if not batch:
            continue
        batch[0].chapter = pending
        pending = ""
        for item in batch:
            if item.role == ParagraphRole.HEADING_1:
                item.chapter = item.text
        left = min((line.box.x0 for p in batch if p.role == ParagraphRole.BODY for line in p.lines),
                   default=0)
        if previous and continues(previous, batch[0], left):
            previous.append(batch.pop(0))
            merges += 1
        all_passages.extend(batch)
        previous = next((item for item in reversed(batch) if item.role not in NOTE_ROLES), previous)
    position = 0
    for item in all_passages:
        if not chapters or item.chapter:
            chapters.append(ChapterRecord(id=f"{book_id}:c{len(chapters)+1}", book_id=book_id,
                                          position=len(chapters)+1, title=item.chapter or "Body"))
            position = 0
        position += 1
        first, last = item.lines[0].page, item.lines[-1].page
        boxes = [{"page": line.page, "atom": line.atom, "bbox": list(line.box)} for line in item.lines]
        records.append(ParagraphRecord(
            id=f"{book_id}:p{len(records)+1}", chapter_id=chapters[-1].id, position=position,
            source_text=item.text, role=item.role, page_start=first, page_end=last,
            bboxes_json=json.dumps(boxes), note_refs_json=json.dumps([asdict(r) for r in item.refs]),
            continues_from_prev=first != last,
        ))
    if not chapters:
        chapters.append(ChapterRecord(id=f"{book_id}:c1", book_id=book_id, position=1, title="Body"))
    return tuple(chapters), tuple(records), merges
