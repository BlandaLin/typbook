"""Native, unrotated PDF coordinates, measured in points from the top left."""

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field, replace

import pymupdf

from typbook.domain.errors import TypbookError
from typbook.parser.base import PageDiagnostics
from typbook.parser.text import FORMAT_CONTROLS, MARKER, NOTE_LABEL, LineText, NoteRef, read_spans
from typbook.parser.visuals import NATIVE_TEXT_FLAGS, PageVisuals

ROMAN = re.compile(r"M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})",
                   re.IGNORECASE | re.ASCII)
SECTION_NUMBER = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3})*\.?")
NOTE_ZONE_START = 0.72
NOTE_SIZE_RATIO = 0.94
SUBSET_FONT = re.compile(r"^[A-Z]{6}\+")
FONT_STYLE = re.compile(
    r"[-_, ]?(?:bold[- ]?italic|bold[- ]?oblique|italic|bold|oblique|roman|regular)$",
    re.IGNORECASE,
)
MONO_FONT = re.compile(r"courier|consolas|monospace|mono|typewriter|menlo|monaco", re.IGNORECASE)


@dataclass
class Line:
    page: int
    block: int
    index: int | str
    box: pymupdf.Rect
    size: float
    family: str
    baseline: float
    emphasized: bool
    text: LineText
    zone: str
    inset: bool
    styles: Counter
    monospace: bool = False
    literal: str = ""

    @property
    def atom(self):
        return f"{self.page}.{self.block}.{self.index}"


def font_family(name: str) -> str:
    base = SUBSET_FONT.sub("", name).removesuffix("MT")
    return FONT_STYLE.sub("", base).casefold() or base.casefold()


def section_number(text):
    return len(text) <= 8 and (SECTION_NUMBER.fullmatch(text) is not None or (
        len(text) > 1 and text.endswith(".") and ROMAN.fullmatch(text[:-1]) is not None
    ))


def horizontal_heading_pair(label, title, body_size):
    size = max(label.size, title.size)
    styled = label.emphasized and title.emphasized or (
        label.family == title.family and abs(label.size - title.size) <= 0.6
        and min(label.size, title.size) >= 1.18 * body_size
    )
    return (label.page == title.page and not label.inset and not title.inset
            and styled
            and abs(label.box.y0 - title.box.y0) <= 0.5 * size
            and 0 < title.box.x0 - label.box.x1 <= 6 * size
            and section_number(label.text.visible)
            and any(c.isalpha() for c in title.text.visible))


@dataclass
class Page:
    number: int
    width: float
    height: float
    rotation: int
    images: int
    image_ratio: float
    drawings: int
    visuals: PageVisuals
    lines: list[Line] = field(default_factory=list)
    fonts: set[str] = field(default_factory=set)
    pua: Counter = field(default_factory=Counter)
    replacements: int = 0
    raw_characters: int = 0
    cleaned_empty: bool = False


def page_numbers(doc, pages):
    if not doc.is_pdf:
        raise TypbookError("Expected a PDF document.")
    if doc.needs_pass or doc.is_encrypted or doc.metadata.get("encryption"):
        raise TypbookError("Encrypted PDF: provide a decrypted source.")
    start, end = pages if pages is not None else (1, len(doc))
    if not 1 <= start <= end <= len(doc):
        raise TypbookError(f"Invalid page range {start}-{end}. Expected 1 <= start <= end <= {len(doc)}.")
    return range(start, end + 1)


def literal_text(spans):
    pieces = []
    right = None
    for span in spans:
        width = max(span["size"] * 0.60, 1)
        for glyph in span["chars"]:
            left, _, edge, _ = glyph["bbox"]
            if right is not None and left - right > 0.6 * width:
                pieces.append(" " * round((left - right) / width))
            pieces.append(glyph["c"])
            right = edge
    return "".join(pieces)


def extract_page(native, images, drawing_count, visuals) -> Page:
    bounds = native.rect
    page = Page(native.number + 1, bounds.width, bounds.height, images.rotation,
                images.count, images.largest_ratio, drawing_count, visuals)
    blocks = native.get_text("rawdict", flags=NATIVE_TEXT_FLAGS)["blocks"]
    retained = []
    for block in blocks:
        if block["type"] != 0 or visuals.is_bound_caption(block):
            continue
        line_spans = []
        for n, raw in enumerate(block["lines"]):
            spans = [s for s in raw["spans"] if s["chars"] and visuals.keep_span(s)]
            if spans:
                rect = pymupdf.Rect(spans[0]["bbox"])
                for span in spans[1:]:
                    rect |= pymupdf.Rect(span["bbox"])
                line_spans.append((n, spans, rect))
        if line_spans:
            retained.append((block["number"], line_spans))
    boxes = {}
    for index, line_spans in retained:
        box = pymupdf.Rect(line_spans[0][2])
        for _, _, rect in line_spans[1:]:
            box |= rect
        boxes[index] = box
    for index, line_spans in retained:
        box = boxes[index]
        area = box.get_area()
        inset = any(other.get_area() > area and (other & box).get_area() > 0.30 * area
                    for other in boxes.values())
        for n, spans, rect in line_spans:
            styles = Counter()
            host_styles = Counter()
            for span in spans:
                value = "".join(g["c"] for g in span["chars"])
                style = (round(span["size"], 1), span["font"])
                cleaned = value.translate(FORMAT_CONTROLS)
                weight = sum(not c.isspace() for c in cleaned)
                styles[style] += weight
                if weight and not MARKER.fullmatch(cleaned.strip()):
                    host_styles[style] += weight
                page.raw_characters += len(value)
                page.fonts.add(span["font"])
                page.pua.update(c for c in value if unicodedata.category(c) == "Co")
                page.replacements += value.count("\ufffd")
            main_style = (host_styles or styles).most_common(1)[0][0]
            main = max((s for s in spans if (round(s["size"], 1), s["font"]) == main_style),
                       key=lambda s: len(s["chars"]))
            text = read_spans(spans, main, page.number)
            if not text.raw:
                continue
            zone = "body"
            if rect.y1 < 0.10 * page.height:
                zone = "top"
            elif rect.y0 > 0.90 * page.height:
                zone = "bottom"
            size, font = main_style
            emphasis = pymupdf.TEXT_FONT_BOLD | pymupdf.TEXT_FONT_ITALIC
            mono = bool(main["flags"] & pymupdf.TEXT_FONT_MONOSPACED or MONO_FONT.search(font))
            page.lines.append(Line(page.number, index, n, rect, size, font_family(font),
                                   main["origin"][1], bool(main["flags"] & emphasis),
                                   text, zone, inset, styles, mono, literal_text(spans) if mono else ""))
    return page


def bottom_note_labels(page, lines, body_size):
    """Match detached labels to nearby text on the right in the same baseline band."""
    markers, text = [], []
    for line in lines:
        if (line.inset or line.box.y0 < NOTE_ZONE_START * page.height
                or line.size > NOTE_SIZE_RATIO * body_size):
            continue
        if NOTE_LABEL.fullmatch(line.text.raw):
            markers.append(line)
        elif any(char.isalpha() for char in line.text.raw):
            text.append(line)
    candidates = []
    for marker in markers:
        for host in text:
            gap = host.box.x0 - marker.box.x1
            center_diff = abs(host.box.y0 + host.box.y1 - marker.box.y0 - marker.box.y1) / 2
            if (-0.5 <= gap <= 2.5 * host.size and marker.size <= host.size + 0.6
                    and center_diff <= 0.5 * host.size):
                candidates.append((gap, center_diff, marker.atom, host.atom, marker))
    matches, attached = {}, set()
    for _, _, marker_atom, host_atom, marker in sorted(candidates):
        if marker_atom not in attached and host_atom not in matches:
            matches[host_atom] = marker
            attached.add(marker_atom)
    return matches


def page_start_marks(lines, body_size):
    head = min((line for line in lines if line.zone != "bottom" and not line.inset
                and line.size >= 0.8 * body_size and any(c.isalpha() for c in line.text.visible)),
               key=lambda line: (line.baseline, line.box.x0), default=None)
    if head is None:
        return None, []
    candidates = []
    for line in lines:
        if not MARKER.fullmatch(line.text.raw):
            continue
        gap = head.box.x0 - line.box.x1
        lift = head.baseline - line.baseline
        if (-0.5 <= gap <= 0.9 * head.size and -0.1 * head.size <= lift <= 0.7 * head.size
                and (line.size < 0.8 * head.size or lift > 0.25 * head.size)):
            candidates.append(line)
    return head, candidates


def split_page_start_marks(lines, body_size):
    head, candidates = page_start_marks(lines, body_size)
    if head is None:
        return lines, []
    detached = []
    for line in candidates:
        ref = NoteRef(line.text.raw, 0, line.page, tuple(line.box), resolved=False)
        detached.append(replace(line, text=LineText(ref.label, f"[^{ref.label}]", (), (ref,))))
    anchored = []
    raw = head.text.raw
    for ref in head.text.refs:
        if ref.offset:
            anchored.append(ref)
        else:
            detached.append(replace(head, index=f"{head.index}:note{len(detached)}",
                                    box=pymupdf.Rect(ref.bbox), text=LineText(
                                        ref.label, f"[^{ref.label}]", (), (replace(ref, resolved=False),),
                                    )))
            raw = raw.removeprefix(ref.label).lstrip()
    if len(anchored) < len(head.text.refs):
        head.text = replace(head.text, raw=raw, refs=tuple(anchored))
    detached_atoms = {line.atom for line in detached}
    return ([line for line in lines if line.atom not in detached_atoms],
            sorted(detached, key=lambda line: line.box.x0))


def describe_page(page, cover=False):
    effective = sum(c.isalnum() for line in page.lines for c in line.text.visible)
    if cover:
        kind = "cover"
    elif page.lines or (page.raw_characters and not page.cleaned_empty and not page.images and not page.drawings):
        kind = "body"
    elif page.image_ratio >= 0.90:
        # A full-page raster alone is not evidence of an exempt illustration.
        kind = "suspected_scan"
    elif page.visuals.regions:
        kind = "illustration"
    elif page.images or page.drawings:
        kind = "image"
    else:
        kind = "blank"
    return PageDiagnostics(page.number, page.width, page.height, page.rotation, kind, effective,
                           sum(page.pua.values()), page.replacements, page.images, page.image_ratio,
                           page.drawings, tuple(sorted(page.fonts)), page.raw_characters)
