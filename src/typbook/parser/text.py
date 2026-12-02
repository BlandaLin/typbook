"""Glyph normalization and note offsets in Python Unicode code points."""

import re
from dataclasses import dataclass, replace
from unicodedata import combining

from typbook.domain.languages import is_cyrillic, is_latin

# Keep tabs and line endings. Other listed controls have no visible glyph.
FORMAT_CONTROLS = dict.fromkeys(
    (*range(0x09), 0x0B, 0x0C, *range(0x0E, 0x20), *range(0x7F, 0xA0),
     0x00AD, 0x061C, 0x180E, *range(0x200B, 0x2010), *range(0x202A, 0x202F),
     0x2060, *range(0x2066, 0x2070), 0xFEFF, 0xFFFD)
)
GLYPH_NORMALIZATION = FORMAT_CONTROLS | str.maketrans({
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "ft", "ﬆ": "st",
})
_WRAPPED_WORD = re.compile(r"([^\W\d_][\u0300-\u036f]*-)\r?\n(?=(.))")
MARKER = re.compile(r"(?:[0-9]{1,3}|[*†‡§])")
NOTE_LABEL_PATTERN = r"(?:\[(\d+)\]|(\d+)[.)]?|[*†‡§])"
NOTE_LABEL = re.compile(NOTE_LABEL_PATTERN)
NOTE = re.compile(rf"^{NOTE_LABEL_PATTERN}\s+(?=\S)")
DIVIDER = re.compile(r"\A\s*([*_\-–—•·])(?:\s*\1){2,}\s*\Z")


@dataclass(frozen=True)
class NoteRef:
    label: str
    offset: int  # code point index of the anchor in the corresponding text
    page: int
    bbox: tuple[float, ...]
    resolved: bool = True


@dataclass(frozen=True)
class LineText:
    raw: str
    visible: str
    right_edges: tuple[float, ...]
    refs: tuple[NoteRef, ...]
    starts_space: bool = False
    ends_space: bool = False
    ends_replacement: bool = False


def normalize_glyphs(text: str) -> str:
    """Apply the explicit ligature and control table without folding note digits."""
    return text.translate(GLYPH_NORMALIZATION)


def read_spans(spans, main, page: int) -> LineText:
    chars = []
    edges = []
    raised = []
    previous_right = None
    ends_replacement = False
    for span in spans:
        is_raised = (
            span["size"] < 0.8 * main["size"]
            or main["origin"][1] - span["origin"][1] > 0.25 * main["size"]
        )
        start = len(chars)
        for glyph in span["chars"]:
            original = glyph["c"]
            value = normalize_glyphs(original)
            if original == "\ufffd" or (value and not value.isspace()):
                ends_replacement = original == "\ufffd"
            if not value:
                previous_right = glyph["bbox"][2]
                continue
            left, _, right, _ = glyph["bbox"]
            if (previous_right is not None and left - previous_right > max(1, 0.12 * span["size"])
                    and chars and chars[-1] != " " and not value[0].isspace()):
                chars.append(" ")
                edges.append(previous_right)
            for char in value:
                if char.isspace():
                    if not chars or chars[-1] == " ":
                        continue
                    char = " "
                chars.append(char)
                edges.append(right)
            previous_right = right
        if is_raised:
            while start < len(chars) and chars[start] == " ":
                start += 1
            end = len(chars)
            while end > start and chars[end - 1] == " ":
                end -= 1
            if end > start:
                bbox = tuple(span["bbox"])
                if raised and start == raised[-1][1] and chars[start].isdigit() and chars[start-1].isdigit():
                    start, _, prior = raised.pop()
                    bbox = (min(prior[0], bbox[0]), min(prior[1], bbox[1]),
                            max(prior[2], bbox[2]), max(prior[3], bbox[3]))
                raised.append((start, end, bbox))

    raw = "".join(chars).rstrip()
    visible, visible_edges, refs = [], [], []
    cursor = 0
    for start, end, bbox in raised:
        label = raw[start:end]
        if not MARKER.fullmatch(label) or raw[start-1:start].isdigit() or raw[end:end+1].isdigit():
            continue
        visible.extend(raw[cursor:start])
        visible_edges.extend(edges[cursor:start])
        if visible and visible[-1] == " ":
            visible.pop()
            visible_edges.pop()
        refs.append(NoteRef(label, len(visible), page, bbox))
        cursor = end
    visible.extend(raw[cursor:])
    visible_edges.extend(edges[cursor:len(raw)])
    # A detached leading marker can leave a word separator at the start.
    joined = "".join(visible)
    trim = len(joined) - len(joined.lstrip())
    text = joined.strip()
    refs = [replace(ref, offset=min(len(text), max(0, ref.offset - trim))) for ref in refs]
    return LineText(raw, text, tuple(visible_edges[trim:trim+len(text)]), tuple(refs),
                    spans[0]["chars"][0]["c"].isspace(), bool(chars and chars[-1] == " "),
                    ends_replacement)


def cjk(char: str) -> bool:
    return ("\u3000" <= char <= "\u30ff" or "\u3400" <= char <= "\u9fff"
            or "\uac00" <= char <= "\ud7af" or "\uf900" <= char <= "\ufaff"
            or "\U00020000" <= char <= "\U000323af" or "\uff00" <= char <= "\uffef")


def wrapped_word(left: str, right: str) -> bool:
    """Remove a line-end hyphen only between letters of the same alphabet."""
    if not left.endswith("-") or not right or not right[0].islower():
        return False
    i = len(left) - 2
    while i >= 0 and combining(left[i]):
        i -= 1
    return i >= 0 and ((is_latin(left[i]) and is_latin(right[0]))
                       or (is_cyrillic(left[i]) and is_cyrillic(right[0])))


def unwrap_words(text: str) -> str:
    return _WRAPPED_WORD.sub(lambda m: m[1][:-1] if wrapped_word(m[1], m[2]) else m[0], text)


def join_text(left, left_refs, right, right_refs, *, separator=None):
    """Choose the actual prefix first, then translate both sets of insertion points."""
    if separator is not None:
        prefix = left + separator
    elif wrapped_word(left, right):
        prefix = left[:-1]
    elif left and right and not (cjk(left[-1]) and cjk(right[0])):
        prefix = left + " "
    else:
        prefix = left
    refs = [replace(ref, offset=min(ref.offset, len(prefix))) for ref in left_refs]
    refs.extend(replace(ref, offset=len(prefix) + ref.offset) for ref in right_refs)
    return prefix + right, refs


def insert_note_markers(value: str, refs: list[NoteRef]) -> tuple[str, list[NoteRef]]:
    parts, indexed = [], []
    cursor = shift = 0
    for ref in sorted(refs, key=lambda ref: ref.offset):
        parts.append(value[cursor:ref.offset])
        indexed.append(replace(ref, offset=ref.offset + shift))
        if ref.resolved:
            marker = f"[^{ref.label}]"
            parts.append(marker)
            shift += len(marker)
        cursor = ref.offset
    parts.append(value[cursor:])
    return "".join(parts), indexed
