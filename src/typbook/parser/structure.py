"""Classify native text groups before joining their text and assigning chapters."""

import json
import re
from collections import Counter, defaultdict, deque
from dataclasses import asdict, dataclass, replace

from typbook.domain.errors import ScanOnlyPdfError
from typbook.domain.headings import is_reference_heading
from typbook.domain.models import ChapterRecord, ParagraphRecord, ParagraphRole
from typbook.parser.base import ParseDiagnostics
from typbook.parser.geometry import (
    NOTE_SIZE_RATIO,
    NOTE_ZONE_START,
    Line,
    bottom_note_labels,
    horizontal_heading_pair,
    section_number,
    split_page_start_marks,
)
from typbook.parser.text import (
    DIVIDER,
    MARKER,
    NOTE,
    NOTE_LABEL,
    NoteRef,
    cjk,
    insert_note_markers,
    join_text,
)

CAPTION = re.compile(r"^(?:fig(?:ure)?\.?|table|图|表)\s*\d", re.IGNORECASE)
STOP = re.compile(r"""[.!?。！？…]["'”’»）)」』】\]]*(?:\[\^[^\]]+\])*$""")
CONTINUATION_START = re.compile(r"[a-z,;.)\]，；。）；］】！？]")
JOIN_PUNCTUATION = ",;.)]，；。）；］】！？"
OUTLINE_LABEL = re.compile(
    r"^(part|chapter)\s+([0-9]+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten)\b"
    r"\s*[:：.\-–—]?", re.IGNORECASE,
)
BYLINE = re.compile(r"\(([^()]+)\)\s*$")
INLINE_NOTE = re.compile(
    r"""(?:(?:(?<=[^\W\d_])|(?<=["'’”)\]]))[.?!,;:]"""
    r"""|(?<![\w.])[0-9]{4}[.?!,;:]|(?<=[\w’”)])[’”)])"""
    r"""(?P<label>[0-9]{1,3})(?!\w|[.,:/–—-][0-9])"""
)
PAGE_LOCATOR = re.compile(r"\b(?:pp?|vol|ch|no|fig)\.$", re.IGNORECASE)
NOTES = {"notes", "endnotes", "end notes"}
INDEX_HEADINGS = {"index", "subject index", "name index", "general index", "索引"}
SECTION_ENDS = INDEX_HEADINGS | {"acknowledgments", "appendix"}
NOTE_ROLES = {ParagraphRole.FOOTNOTE, ParagraphRole.ENDNOTE}
TEXT_ROLES = {ParagraphRole.BODY, ParagraphRole.BLOCKQUOTE}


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


def anchor_detached(lines, body_size):
    """A marker must touch a unique host's horizontal text interval in its own column."""
    markers = [line for line in lines if line.zone == "body" and MARKER.fullmatch(line.text.raw)]
    if not markers:
        return lines
    attached = set()
    hosts = [line for line in lines if line.zone == "body" and line.size >= 0.8 * body_size
             and not MARKER.fullmatch(line.text.raw)]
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
        matches = []
        for host in hosts:
            lift = host.baseline - marker.baseline
            if not (-0.1 * host.size <= lift <= 0.7 * host.size
                    and (marker.size < 0.8 * host.size or lift > 0.25 * host.size)):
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
                offset = len(text[:offset].rstrip())
                ref = replace(ref, offset=offset, resolved=True)
                refs = sorted((*host.text.refs, ref), key=lambda r: r.offset)
                host.text = replace(host.text, refs=tuple(refs))
                attached.add(marker.atom)
                continue
        if marker.size < 0.8 * body_size:
            marker.text = replace(marker.text, refs=(ref,))
    return [line for line in lines if line.atom not in attached]


def inline_gap(prev, line):
    gap = line.box.x0 - prev.box.x1
    same_style = prev.family == line.family or (prev.block == line.block and prev.emphasized != line.emphasized)
    if (prev.page == line.page and same_style and abs(prev.size - line.size) <= 0.6
            and abs(prev.baseline - line.baseline) <= 0.15 * line.size
            and -0.2 * line.size <= gap <= 0.6 * line.size and prev.zone == line.zone
            and prev.inset == line.inset and prev.box.x0 < line.box.x0):
        return line.box.x0 - prev.text.right_edges[-1] if prev.text.right_edges else gap
    return None


def breaks(prev, line, left, profile):
    if inline_gap(prev, line) is not None:
        return False
    step = line.baseline - prev.baseline
    gap = line.box.y0 - prev.box.y1
    same_block = prev.page == line.page and prev.block == line.block
    if ((line.family != prev.family and not (same_block and line.emphasized != prev.emphasized))
            or abs(line.size - prev.size) > 0.6
            or min(line.box.x1, prev.box.x1) <= max(line.box.x0, prev.box.x0)
            or step < 0.3 * prev.size or (prev.zone != line.zone and not same_block)):
        return True
    leading = profile.leading.get((prev.family, prev.size), 0)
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


def key(text):
    return " ".join(text.casefold().split())


def outline_key(text):
    name = key(text.rstrip(" *†‡§").replace("’", "'").replace(":", " ").replace("：", " "))
    return OUTLINE_LABEL.sub(r"\1 \2 ", name).strip()


def section_heading(text):
    name = key(text).rstrip(":：")
    return name in NOTES or name in SECTION_ENDS or is_reference_heading(name)


def isolated_label(line):
    text = line.text.visible
    return section_number(text) or section_heading(text) or bool(DIVIDER.fullmatch(text))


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
            name = (name + " " + outline_key(line.text.visible)).strip()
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


def endnote_start(line):
    number = note_number(line.text.raw)
    return number is not None and 0 < number < 1000


def endnote_chunks(lines, previous):
    left = min(line.box.x0 for line in lines)
    if previous and previous.role == ParagraphRole.ENDNOTE:
        left = min(left, previous.lines[0].box.x0)
    start = 0
    for i, line in enumerate(lines[1:], 1):
        if line.box.x0 <= left + 2 and endnote_start(line):
            yield lines[start:i]
            start = i
    yield lines[start:]


def endnote_continuation(previous, line):
    first, tail = previous.lines[0], previous.lines[-1]
    step = line.baseline - tail.baseline
    size = line.size
    same_size = abs(size - tail.size) <= 0.6
    if line.page == tail.page + 1:
        indent = line.box.x0 - first.box.x0
        return (same_size and 2 < indent <= 3 * size
                and (abs(line.box.x0 - tail.box.x0) <= 2 or not STOP.search(previous.text)))
    if line.page != tail.page:
        return False
    if NOTE_LABEL.fullmatch(tail.text.raw):
        gap = line.box.x0 - tail.box.x1
        return -0.5 <= gap <= 3 * size and -0.35 * size <= step <= 1.8 * size
    return (same_size and 0.45 * size <= step <= 1.9 * size
            and line.box.x0 >= first.box.x0 - 2
            and (line.box.x0 > first.box.x0 + 2 or abs(line.box.x0 - tail.box.x0) <= 2)
            and (line.box.x0 < tail.box.x1 or abs(line.box.x0 - tail.box.x0) <= 2))


def role_of(lines, page, profile, toc, section, previous):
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
        previous and previous.role == ParagraphRole.ENDNOTE and endnote_continuation(previous, first)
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


@dataclass
class Passage:
    role: ParagraphRole
    lines: list[Line]
    text: str
    refs: list[NoteRef]
    chapter: str = ""

    def append(self, other):
        separator = None
        if self.lines:
            tail, head = self.lines[-1], other.lines[0]
            if self.role == ParagraphRole.HEADING_3 and section_number(tail.text.visible):
                separator = " "
            elif other.text and other.text[0] in JOIN_PUNCTUATION:
                separator = ""
            elif (gap := inline_gap(tail, head)) is not None:
                spaced = tail.text.ends_space or head.text.starts_space or gap > max(1, 0.12 * head.size)
                separator = " " if spaced else ""
        self.text, self.refs = join_text(self.text, self.refs, other.text, other.refs,
                                        separator=separator)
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


def add_inline_notes(line, matches):
    """Remove the printed digits and retain their page, span bounds and insertion points."""
    value = line.text
    parts, edges, refs, removed = [], [], [], []
    cursor = shift = 0
    for match in matches:
        start, end = match.span("label")
        parts.append(value.visible[cursor:start])
        edges.extend(value.right_edges[cursor:start])
        bbox = (value.right_edges[start - 1], line.box.y0, value.right_edges[end - 1], line.box.y1)
        refs.append(NoteRef(match["label"], start - shift, line.page, bbox))
        removed.append((start, end))
        cursor = end
        shift += end - start
    parts.append(value.visible[cursor:])
    edges.extend(value.right_edges[cursor:])
    refs.extend(
        replace(ref, offset=ref.offset - sum(max(0, min(end, ref.offset) - start)
                                            for start, end in removed))
        for ref in value.refs
    )
    return replace(line, text=replace(value, visible="".join(parts), right_edges=tuple(edges),
                                      refs=tuple(sorted(refs, key=lambda ref: ref.offset))))


def recover_page_note_refs(passages):
    """Infer a marker only from a unique candidate ordered among the page's notes."""
    page_note_nums = {note_number(item.lines[0].text.raw) for item in passages
                      if item.role == ParagraphRole.FOOTNOTE} - {None}
    if not page_note_nums:
        return
    events = []
    for item in passages:
        if item.role not in {ParagraphRole.BODY, ParagraphRole.BLOCKQUOTE}:
            continue
        for line in item.lines:
            ordered = [
                (ref.offset, int(ref.label), None) for ref in line.text.refs
                if ref.resolved and ref.label.isascii() and ref.label.isdigit()
                and int(ref.label) in page_note_nums
            ]
            for match in INLINE_NOTE.finditer(line.text.visible):
                number = int(match["label"])
                if number in page_note_nums and not PAGE_LOCATOR.search(
                    line.text.visible[:match.start("label")]
                ):
                    ordered.append((match.start("label"), number, match))
            events.extend((line.atom, number, match)
                          for _, number, match in sorted(ordered, key=lambda event: event[0]))

    anchors = deque(number for _, number, match in events if match is None)
    anchored = set(anchors)
    counts = Counter(number for _, number, match in events if match is not None)
    matched = defaultdict(list)
    last = 0
    for atom, number, match in events:
        if match is None:
            last = max(last, anchors.popleft())
        elif (counts[number] == 1 and number not in anchored and number > last
                and (not anchors or number < anchors[0])):
            matched[atom].append(match)
            last = number
    if matched:
        for i, item in enumerate(passages):
            if any(line.atom in matched for line in item.lines):
                passages[i] = passage(item.role, [
                    add_inline_notes(line, matched[line.atom]) if line.atom in matched else line
                    for line in item.lines
                ])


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


def heading_phrase(text, toc, limit, max_outline_level):
    name = key(text)
    return (0 < len(text) <= limit and any(c.isalpha() for c in text)
            and not text.endswith((",", ";", "，", "；")) and not STOP.search(text)
            and not section_heading(name) and toc.get(outline_key(text), 5) > max_outline_level)


def numbered_heading(label, titles, following, previous, profile, toc):
    title = titles[0]
    if (label.inset or title.inset or any(ref.resolved for ref in label.text.refs)
            or not section_number(label.text.visible)):
        return 0
    if horizontal_heading_pair(label, title, profile.size):
        count = 1
        for line in titles[1:]:
            if (line.emphasized != title.emphasized or line.family != title.family
                    or abs(line.size - title.size) > 0.6
                    or abs(line.box.x0 - title.box.x0) > 2):
                break
            count += 1
        text = " ".join(line.text.visible for line in titles[:count])
        return count if heading_phrase(text, toc, 160, 2) else 0
    if not heading_phrase(title.text.visible, toc, 100, 1):
        return 0
    step = title.baseline - label.baseline
    size = max(label.size, title.size)
    left = abs(title.box.x0 - label.box.x0)
    center = abs(title.box.x0 + title.box.x1 - label.box.x0 - label.box.x1) / 2
    if not 0.45 * size <= step <= 2.5 * size or min(left, center) > size:
        return 0
    if len(titles) > 1:
        following = titles[1]
    isolated = ((previous is None or label.baseline - previous.lines[-1].baseline > 1.4 * size)
                and (following is None or following.baseline - title.baseline > 1.4 * size))
    return int(title.emphasized or title.size >= 1.1 * profile.size or isolated)


def section_after(section, name, role, *, bookmarked=False):
    name = key(name).rstrip(":：")
    if is_reference_heading(name):
        return ParagraphRole.REFERENCE
    if name in NOTES:
        return ParagraphRole.ENDNOTE
    label = OUTLINE_LABEL.match(name)
    chapter = label and label[1] == "chapter"
    if (role == ParagraphRole.HEADING_1 or name in SECTION_ENDS
            or section == ParagraphRole.REFERENCE and role == ParagraphRole.HEADING_2
            and (chapter or not bookmarked)):
        return None
    return section


def heading_continuation(previous, current, toc):
    if (previous.role != current.role or not current.role.value.startswith("heading_")
            or len(previous.lines) + len(current.lines) > 6):
        return False
    for item in (previous, current):
        if (section_heading(item.text) or outline_key(item.text) in toc
                or section_number(item.lines[0].text.visible)):
            return False
    tail, head = previous.lines[-1], current.lines[0]
    if current.role == ParagraphRole.HEADING_1 and head.block != tail.block:
        return False
    return (head.family == tail.family and abs(head.size - tail.size) <= 0.6
            and 0.45 * head.size <= head.baseline - tail.baseline <= 2.5 * head.size
            and (abs(head.box.x0 - tail.box.x0) <= 2
                 or abs(head.box.x0 + head.box.x1 - tail.box.x0 - tail.box.x1) <= head.size))


def page_passages(page, profile, entries, section, starts=(), *, preceding_note=None):
    toc = {outline_key(title): level for level, title in entries}
    result = []
    note_labels = bottom_note_labels(page, page.lines, profile.size)
    label_atoms = {label.atom for label in note_labels.values()}
    unpaired = [line for line in page.lines if line.atom not in label_atoms]
    unpaired, detached = (unpaired, []) if section == ParagraphRole.ENDNOTE else (
        split_page_start_marks(unpaired, profile.size)
    )
    grouped = groups(anchor_detached(unpaired, profile.size), profile, note_labels)
    pending = deque(outline_groups(grouped, toc))
    outline_chapter = next(iter(starts), "")
    if outline_chapter and not any(
        outline_key(" ".join(line.text.visible for line in lines)) == outline_key(outline_chapter)
        for lines in pending
    ):
        section = section_after(section, outline_chapter, ParagraphRole.HEADING_1)
    while pending:
        lines = pending.popleft()
        previous = result[-1] if result else preceding_note
        role = role_of(lines, page, profile, toc, section, previous)
        if section == ParagraphRole.ENDNOTE and role in TEXT_ROLES | {ParagraphRole.ENDNOTE}:
            lines, *remaining = endnote_chunks(lines, previous)
            pending.extendleft(reversed(remaining))
            role = role_of(lines, page, profile, toc, section, previous)
        if section is None and pending:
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
        if role.value.startswith("heading_") and not has_page_locator(lines[-1], pending):
            section = section_after(section, name, role, bookmarked=outline_key(name) in toc)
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


def has_page_locator(heading, pending):
    if not pending:
        return False
    candidate = pending[0][0]
    return (candidate.text.raw.isdigit() and candidate.box.x0 - heading.box.x1 > 2 * heading.size
            and abs(candidate.baseline - heading.baseline) <= 0.3 * heading.size)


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
    return (0 <= page_distance <= 1 and not previous.text.endswith("\ufffd")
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
        _, section, _ = page_passages(page, profile, entries.get(page.number, []), section,
                                      starts.get(page.number, ()))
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
                                                 chapter_titles, preceding_note=preceding_note)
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
            continues_from_prev=first != last,
        ))
    if not chapters:
        chapters.append(ChapterRecord(id=f"{book_id}:c1", book_id=book_id, position=1, title="Body"))
    return tuple(chapters), tuple(records), merges
