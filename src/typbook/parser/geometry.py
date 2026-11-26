"""Native, unrotated PDF coordinates, measured in points from the top left."""

import json
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import pymupdf

from typbook.domain.errors import TypbookError
from typbook.domain.models import CleanAuditRecord
from typbook.parser.base import PageDiagnostics
from typbook.parser.text import FORMAT_CONTROLS, MARKER, NOTE_LABEL, LineText, read_spans

ROMAN = re.compile(r"M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})",
                   re.IGNORECASE | re.ASCII)
DOI = re.compile(r"\b(?:doi:\s*10\.|doi\.org/10\.)", re.IGNORECASE)
YEAR = re.compile(r"\b[0-9]{4}\b")
NOTE_ZONE_START = 0.72
NOTE_SIZE_RATIO = 0.94


@dataclass
class Line:
    page: int
    block: int
    index: int
    box: pymupdf.Rect
    size: float
    font: str
    text: LineText
    zone: str
    inset: bool
    styles: Counter

    @property
    def atom(self):
        return f"{self.page}.{self.block}.{self.index}"


@dataclass
class Page:
    number: int
    width: float
    height: float
    rotation: int
    images: int
    image_ratio: float
    drawings: int
    lines: list[Line] = field(default_factory=list)
    fonts: set[str] = field(default_factory=set)
    pua: Counter = field(default_factory=Counter)
    replacements: int = 0
    raw_characters: int = 0


@dataclass
class Profile:
    size: float
    left: int
    right: int
    leading: dict
    heading_sizes: list[float]


def page_numbers(doc, pages):
    if not doc.is_pdf:
        raise TypbookError("Expected a PDF document.")
    if doc.needs_pass or doc.is_encrypted or doc.metadata.get("encryption"):
        raise TypbookError("Encrypted PDF: provide a decrypted source.")
    start, end = pages if pages is not None else (1, len(doc))
    if not 1 <= start <= end <= len(doc):
        raise TypbookError(f"Invalid page range {start}-{end}. Expected 1 <= start <= end <= {len(doc)}.")
    return range(start, end + 1)


def extract_page(native) -> Page:
    rotation = native.rotation
    if rotation:
        native.set_rotation(0)  # in-memory document only; all raw text boxes use this space
    bounds = native.rect
    images = native.get_image_info()
    ratio = max(((pymupdf.Rect(i["bbox"]) & bounds).get_area() / bounds.get_area()
                 for i in images), default=0)
    page = Page(native.number + 1, bounds.width, bounds.height, rotation,
                len(images), ratio, len(native.get_drawings()))
    flags = (pymupdf.TEXTFLAGS_RAWDICT | pymupdf.TEXT_INHIBIT_SPACES) & ~pymupdf.TEXT_PRESERVE_IMAGES
    flags &= ~pymupdf.TEXT_CID_FOR_UNKNOWN_UNICODE
    blocks = native.get_text("rawdict", flags=flags)["blocks"]
    boxes = {b["number"]: pymupdf.Rect(b["bbox"]) for b in blocks if b["type"] == 0}
    for block in blocks:
        if block["type"] != 0:
            continue
        index = block["number"]
        box = boxes[index]
        area = box.get_area()
        inset = any(other.get_area() > area and (other & box).get_area() > 0.30 * area
                    for other in boxes.values())
        for n, raw in enumerate(block["lines"]):
            spans = [s for s in raw["spans"] if s["chars"]]
            if not spans:
                continue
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
            rect = pymupdf.Rect(raw["bbox"])
            zone = "body"
            if rect.y1 < 0.10 * page.height:
                zone = "top"
            elif rect.y0 > 0.90 * page.height:
                zone = "bottom"
            page.lines.append(Line(page.number, index, n, rect, *main_style, text, zone, inset, styles))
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


def dominant_size(lines):
    sizes = Counter()
    for line in lines:
        for (size, _), weight in line.styles.items():
            sizes[size] += weight
    return sizes.most_common(1)[0][0] if sizes else 11


def strip_marginals(pages, book_id):
    occurrences = defaultdict(set)

    def key(line):
        return line.zone, re.sub(r"\d+", "#", line.text.raw.casefold())

    for page in pages:
        for line in page.lines:
            if line.zone != "body":
                occurrences[key(line)].add(page.number)

    body_size = dominant_size(line for page in pages for line in page.lines
                              if line.zone == "body" and not line.inset
                              and line.box.y0 < NOTE_ZONE_START * page.height)
    logs = []
    for page in pages:
        block_sizes = Counter(line.block for line in page.lines)
        rules = {}
        for line in page.lines:
            label = line.text.raw
            if (line.box.y0 > 0.88 * page.height and block_sizes[line.block] == 1
                    and (DOI.search(label) or "©" in label and YEAR.search(label))):
                rules[line.atom] = "publisher_copyright"
            elif line.zone != "body":
                if re.fullmatch(r"[0-9]{1,8}", label) or ROMAN.fullmatch(label):
                    rules[line.atom] = "page_number"
                elif len(occurrences[key(line)]) >= 2:
                    rules[line.atom] = "running_header" if line.zone == "top" else "running_footer"
        # A detached note number near the edge can meet the page-number rule too.
        near_notes = [line for line in page.lines if rules.get(line.atom) in {None, "page_number"}]
        for marker in bottom_note_labels(page, near_notes, body_size).values():
            if rules.get(marker.atom) == "page_number":
                rules.pop(marker.atom)
        keep = []
        for line in page.lines:
            rule = rules.get(line.atom)
            if rule is None:
                keep.append(line)
                continue
            hits = {page.number} if rule == "publisher_copyright" else occurrences[key(line)]
            evidence = {"atom": line.atom, "bbox": list(line.box), "pages": sorted(hits), "zone": line.zone}
            logs.append(CleanAuditRecord(id=f"{book_id}:margin:{line.atom}", book_id=book_id,
                                         rule=rule, page=page.number, before_text=line.text.raw, after_text="",
                                         evidence_json=json.dumps(evidence)))
        page.lines = keep
    return logs


def describe_page(page, cover=False):
    effective = sum(c.isalnum() for line in page.lines for c in line.text.visible)
    if cover:
        kind = "cover"
    elif page.lines or (page.raw_characters and not page.images and not page.drawings):
        kind = "body"
    elif page.image_ratio >= 0.90:
        # A full-page raster alone is not evidence of an exempt illustration.
        kind = "suspected_scan"
    elif page.images or page.drawings:
        kind = "image"
    else:
        kind = "blank"
    return PageDiagnostics(page.number, page.width, page.height, page.rotation, kind, effective,
                           sum(page.pua.values()), page.replacements, page.images, page.image_ratio,
                           page.drawings, tuple(sorted(page.fonts)), page.raw_characters)


def build_profile(pages):
    lines = [line for page in pages for line in page.lines]
    samples = [line for line in lines if line.zone == "body" and not line.inset] or lines
    size = dominant_size(samples)
    left, right = Counter(), Counter()
    for line in samples:
        if abs(line.size - size) <= 0.6:
            weight = len(line.text.visible.strip())
            left[round(line.box.x0)] += weight
            right[round(line.box.x1)] += weight
    distances = defaultdict(Counter)
    observations = defaultdict(Counter)
    for page in pages:
        prev = None
        for line in sorted(page.lines, key=lambda x: (x.box.y0, x.box.x0)):
            if prev and prev.font == line.font and abs(prev.size - line.size) <= 0.6:
                step = line.box.y0 - prev.box.y0
                if (min(prev.box.x1, line.box.x1) > max(prev.box.x0, line.box.x0)
                        and 0.9 * line.size <= step <= 2.2 * line.size):
                    distances[line.font, line.size][round(step)] += len(line.text.visible)
                    observations[line.font, line.size][round(step)] += 1
            prev = line
    leading = {}
    for style, hist in distances.items():
        for step, _ in hist.most_common():
            if observations[style][step] >= 3:
                leading[style] = step
                break
    headings = sorted({line.size for line in lines if line.size >= 1.18 * size
                       and not line.inset and len(line.text.raw) <= 160
                       and any(char.isalnum() for char in line.text.raw)}, reverse=True)
    return Profile(size, left.most_common(1)[0][0] if left else 0,
                   right.most_common(1)[0][0] if right else 0, leading, headings)
