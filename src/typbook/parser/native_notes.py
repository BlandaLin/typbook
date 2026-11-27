"""Associate native PDF footnotes and endnotes with text geometry."""
import re
from collections import Counter, defaultdict, deque
from dataclasses import replace

from typbook.domain.models import ParagraphRole
from typbook.parser.passage import STOP, page_follows, passage
from typbook.parser.text import MARKER, NOTE, NOTE_LABEL, NoteRef

INLINE_NOTE = re.compile(
    r"""(?:(?:(?<=[^\W\d_])|(?<=["'’”)\]]))[.?!,;:]"""
    r"""|(?<![\w.])[0-9]{4}[.?!,;:]|(?<=[\w’”)])[’”)])"""
    r"""(?P<label>[0-9]{1,3})(?!\w|[.,:/–—-][0-9])"""
)
PAGE_LOCATOR = re.compile(r"\b(?:pp?|vol|ch|no|fig)\.$", re.IGNORECASE)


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


def endnote_margin(lines):
    starts = Counter(round(line.box.x0) for line in lines if endnote_start(line))
    return max(starts, key=lambda x: (starts[x], -x), default=None)


def endnote_chunks(lines, previous):
    left = min(line.box.x0 for line in lines)
    if (previous and previous.role == ParagraphRole.ENDNOTE
            and previous.lines[-1].page == lines[0].page):
        left = min(left, previous.lines[0].box.x0)
    start = 0
    for i, line in enumerate(lines[1:], 1):
        if line.box.x0 <= left + 2 and endnote_start(line):
            yield lines[start:i]
            start = i
    yield lines[start:]


def endnote_continuation(previous, line, transparent=(), margin=None):
    first, tail = previous.lines[0], previous.lines[-1]
    step = line.baseline - tail.baseline
    size = line.size
    same_size = abs(size - tail.size) <= 0.6
    if page_follows(tail.page, line.page, transparent):
        indent = line.box.x0 - (first.box.x0 if margin is None else margin)
        tail_indent = tail.box.x0 - first.box.x0
        unfinished = not STOP.search(previous.text)
        if not same_size:
            return False
        if 2 < indent <= 3 * size:
            return abs(indent - tail_indent) <= 2 or unfinished
        return (abs(indent) <= 2 and abs(tail_indent) <= 2 and unfinished
                and re.match(r"[a-z,;.)\]]", line.text.visible) is not None)
    if line.page != tail.page:
        return False
    if NOTE_LABEL.fullmatch(tail.text.raw):
        gap = line.box.x0 - tail.box.x1
        return -0.5 <= gap <= 3 * size and -0.35 * size <= step <= 1.8 * size
    return (same_size and 0.45 * size <= step <= 1.9 * size
            and line.box.x0 >= first.box.x0 - 2
            and (line.box.x0 > first.box.x0 + 2 or abs(line.box.x0 - tail.box.x0) <= 2)
            and (line.box.x0 < tail.box.x1 or abs(line.box.x0 - tail.box.x0) <= 2))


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
