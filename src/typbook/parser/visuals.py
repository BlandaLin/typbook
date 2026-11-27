"""Detect native PDF preservation zones before contributing spans to the manuscript."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from hashlib import sha256

import pymupdf

from typbook.domain.models import AssetRecord, CleanAuditRecord, ParagraphRole
from typbook.domain.tables import TableGrid
from typbook.parser.text import NOTE, normalize_glyphs
from typbook.parser.visual_geometry import covers, drawing_regions, prose_lines, table_regions

FIGURE_LABEL = re.compile(
    r"^(?:(?:fig(?:ure)?\.?|map|plate|chart|diagram)\s*(?:\d|[IVX]+\b|[:：])|"
    r"(?:插图|图)\s*[\d一二三四五六七八九十:：])", re.IGNORECASE,
)
TABLE_LABEL = re.compile(r"^(?:table\s*(?:\d|[IVX]+\b|[:：])|表\s*[\d一二三四五六七八九十:：])",
                         re.IGNORECASE)
NATIVE_TEXT_FLAGS = (pymupdf.TEXTFLAGS_RAWDICT | pymupdf.TEXT_INHIBIT_SPACES) & ~(
    pymupdf.TEXT_PRESERVE_IMAGES | pymupdf.TEXT_CID_FOR_UNKNOWN_UNICODE
)


@dataclass(frozen=True)
class Bitmap:
    rect: pymupdf.Rect
    ratio: float
    digest: str = ""


@dataclass
class ImagePage:
    rotation: int
    count: int
    largest_ratio: float
    candidates: list[Bitmap]


@dataclass(frozen=True)
class VisualRegion:
    rect: pymupdf.Rect
    kind: str
    grid: TableGrid | None = None
    caption: str = ""
    asset: AssetRecord | None = None

    @property
    def role(self):
        return ParagraphRole.TABLE if self.grid is not None else ParagraphRole.FIGURE


def image_digest(page, image, cache):
    xref = image.get("xref", 0)
    if xref:
        if xref not in cache:
            extracted = page.parent.extract_image(xref)
            cache[xref] = sha256(extracted["image"]).hexdigest() if extracted else ""
        return cache[xref]
    rect = pymupdf.Rect(image["bbox"])
    blocks = page.get_text("dict", clip=rect + (-1, -1, 1, 1),
                           flags=pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]
    source = next((block["image"] for block in blocks
                   if block["type"] == 1 and covers(rect, pymupdf.Rect(block["bbox"]))), None)
    return sha256(source).hexdigest() if source else ""


def collect_bitmaps(document):
    """Count small repeated objects across physical pages, including unselected pages."""
    pages, repeated, cache = [], defaultdict(set), {}
    for page in document:
        rotation = page.rotation
        if rotation:
            page.set_rotation(0)  # the file is opened read-only; geometry uses unrotated space
        bounds = page.rect
        images = page.get_image_info()
        ratios = [(pymupdf.Rect(image["bbox"]) & bounds).get_area() / bounds.get_area()
                  for image in images]
        if any(0.01 <= ratio < 0.05 for ratio in ratios):
            images = page.get_image_info(xrefs=True)
        candidates = []
        for image, ratio in zip(images, ratios, strict=True):
            if not 0.01 <= ratio < 0.90:
                continue
            digest = image_digest(page, image, cache) if ratio < 0.05 else ""
            if digest:
                repeated[digest].add(page.number + 1)
            candidates.append(Bitmap(pymupdf.Rect(image["bbox"]) & bounds, ratio, digest))
        pages.append(ImagePage(rotation, len(images), max(ratios, default=0), candidates))
    return pages, {digest: sorted(found) for digest, found in repeated.items() if len(found) >= 3}


def snapshot(page, region, book_id):
    dpi = 240 if region.kind == "complex_table" else 220
    fmt = "jpeg" if region.kind == "bitmap" else "png"
    pixmap = page.get_pixmap(clip=region.rect, dpi=dpi, alpha=False, annots=False)
    data = pixmap.tobytes(fmt)
    return AssetRecord(sha256=sha256(data).hexdigest(), book_id=book_id, mime_type=f"image/{fmt}",
                       width=pixmap.width, height=pixmap.height, data=data,
                       source_page=page.number + 1, bbox_json=json.dumps(list(region.rect)))


def audit(book_id, page, rule, index, region, before="", **evidence):
    return CleanAuditRecord(
        id=f"{book_id}:visual:{page}:{rule}:{index}", book_id=book_id, page=page,
        rule=rule, before_text=before, after_text="",
        evidence_json=json.dumps({"bbox": list(region), **evidence}, ensure_ascii=False),
    )


def overlaps(left, right):
    return covers(left, right, threshold=0.60) or covers(right, left, threshold=0.60)


def caption_score(region, box, text, lines):
    table = region.kind in {"table", "complex_table"}
    explicit = (TABLE_LABEL if table else FIGURE_LABEL).match(text)
    if not explicit and (table or TABLE_LABEL.match(text) or NOTE.match(text)):
        return None
    rect = region.rect
    below = box.y0 >= rect.y1 - 2
    gap = box.y0 - rect.y1 if below else rect.y0 - box.y1
    common_width = min(rect.x1, box.x1) - max(rect.x0, box.x0)
    if not (-2 <= gap <= 28 and common_width >= min(box.width * 0.65, rect.width * 0.5)):
        return None
    if explicit:
        return 0, max(gap, 0), int(below == table)
    center_diff = abs((rect.x0 + rect.x1 - box.x0 - box.x1) / 2)
    if (below and len(lines) <= 2 and 12 <= len(text) <= 110
            and center_diff <= min(9, rect.width * 0.06) and box.width <= 0.85 * rect.width):
        return 1, max(gap, 0), 0
    return None


def caption_bindings(regions, blocks, callouts):
    candidates, used, captions = [], {}, {}
    for block in blocks:
        box, lines = pymupdf.Rect(block["bbox"]), block["lines"]
        if not 1 <= len(lines) <= 3 or any(
            covers(rect, box, threshold=0.40) for rect in
            [*(region.rect for region in regions), *callouts]
        ):
            continue
        text = normalize_glyphs(" ".join(
            "".join(span["text"] for span in line["spans"]).strip() for line in lines
        )).strip()
        if not text or len(text) > 250:
            continue
        for i, region in enumerate(regions):
            if (score := caption_score(region, box, text, lines)) is not None:
                candidates.append((score, i, block["number"], text, box))
    for _, i, block, text, box in sorted(candidates, key=lambda item: item[:3]):
        if i not in captions and block not in used:
            captions[i] = text
            used[block] = box
    return captions, used


@dataclass
class PageVisuals:
    regions: list[VisualRegion] = field(default_factory=list)
    callout_rects: list[pymupdf.Rect] = field(default_factory=list)
    captions: dict[int, pymupdf.Rect] = field(default_factory=dict)
    logs: list[CleanAuditRecord] = field(default_factory=list)
    masked: dict[int, list[str]] = field(default_factory=lambda: defaultdict(list))

    @property
    def exclusion_rects(self):
        return [region.rect for region in self.regions]

    def is_bound_caption(self, block):
        if caption := self.captions.get(block["number"]):
            box = pymupdf.Rect(block["bbox"])
            return covers(caption, box, threshold=0.90) and covers(box, caption, threshold=0.90)
        return False

    def keep_span(self, span):
        box = pymupdf.Rect(span["bbox"])
        for i, region in enumerate(self.regions):
            if covers(region.rect, box):
                self.masked[i].append("".join(char["c"] for char in span["chars"]))
                return False
        return True

    def record_masks(self, book_id, page_number):
        for i, text in self.masked.items():
            region = self.regions[i]
            self.logs.append(audit(book_id, page_number, "visual_text_mask", i, region.rect,
                                   "\n".join(text), kind=region.kind, spans=len(text)))


def detect_visuals(page, bitmaps, repeated, drawings, book_id, *, render):
    result = PageVisuals()
    if not drawings and not bitmaps:
        return result
    flags = NATIVE_TEXT_FLAGS & ~pymupdf.TEXT_INHIBIT_SPACES
    blocks = [b for b in page.get_text("dict", flags=flags)["blocks"] if b["type"] == 0]
    text = [(pymupdf.Rect(line["bbox"]), "".join(span["text"] for span in line["spans"]))
            for block in blocks for line in block["lines"]]
    regions = [VisualRegion(rect, "table" if grid else "complex_table", grid)
               for rect, grid in table_regions(page, drawings)]
    for i, image in enumerate(bitmaps):
        if image.digest in repeated:
            result.logs.append(audit(book_id, page.number + 1, "repeated_decorative_bitmap", i,
                                     image.rect, sha256=image.digest, pages=repeated[image.digest]))
        elif not any(overlaps(region.rect, image.rect) for region in regions):
            # A broad letterboxed backing image can carry an independent native text layer.
            if image.ratio >= 0.45 and len(prose_lines(text, image.rect)) >= 3:
                continue
            regions.append(VisualRegion(image.rect, "bitmap"))
    vectors, result.callout_rects = drawing_regions(
        page, drawings, text, [region.rect for region in regions],
    )
    # The axis frame and an internal series can emerge as separate nested clusters.
    for rect in sorted(vectors, key=pymupdf.Rect.get_area, reverse=True):
        if not any(overlaps(region.rect, rect) for region in regions):
            regions.append(VisualRegion(rect, "vector"))
    regions.sort(key=lambda region: (region.rect.y0, region.rect.x0))
    captions, result.captions = caption_bindings(regions, blocks, result.callout_rects)
    for i, region in enumerate(regions):
        caption = captions.get(i, "")
        grid = replace(region.grid, caption=caption) if region.grid else None
        asset = snapshot(page, region, book_id) if render and grid is None else None
        result.regions.append(replace(region, caption=caption, grid=grid, asset=asset))
    return result
