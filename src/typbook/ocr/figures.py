"""Turn OCR grounding rectangles into assets on the PDF document's owning thread."""

import json
import re
from hashlib import sha256
from math import isfinite

import pymupdf

from typbook.domain.models import AssetRecord

IMAGE_BOX = re.compile(
    r"<[|｜]ref[|｜]>\s*image\s*<[|｜]/ref[|｜]>\s*"
    r"<[|｜](?P<tag>box|det)[|｜]>(?P<coordinates>[^<]+)<[|｜]/(?P=tag)[|｜]>",
    re.IGNORECASE,
)
CODE_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")


def _rect(coordinates: str, bounds: pymupdf.Rect) -> pymupdf.Rect | None:
    try:
        values = json.loads(coordinates)
        if len(values) == 1 and isinstance(values[0], list):
            values = values[0]
        if len(values) != 4 or not all(type(x) in (int, float) and isfinite(x) for x in values):
            return None
        x0, y0, x1, y1 = (min(1000, max(0, x)) / 1000 for x in values)
    except (ValueError, TypeError, KeyError, OverflowError):
        return None
    rect = pymupdf.Rect(
        bounds.x0 + x0 * bounds.width, bounds.y0 + y0 * bounds.height,
        bounds.x0 + x1 * bounds.width, bounds.y0 + y1 * bounds.height,
    )
    if min(rect.width, rect.height) >= 8 and 0.01 <= rect.get_area() / bounds.get_area() < 0.90:
        return rect
    return None


def _literal_ranges(markdown: str):
    fence = ""
    start = offset = 0
    for line in markdown.splitlines(keepends=True):
        text = line.strip()
        end = offset + len(line)
        if fence in {"$$", r"\]"}:
            if fence in text:
                yield start, end
                fence = ""
        elif fence:
            if text.startswith(fence) and set(text) == {fence[0]}:
                yield start, end
                fence = ""
        elif text.startswith("$$"):
            if "$$" in text[2:]:
                yield offset, end
            else:
                start, fence = offset, "$$"
        elif text == r"\[":
            start, fence = offset, r"\]"
        elif match := CODE_FENCE.fullmatch(text):
            start, fence = offset, match[1]
        offset = end
    if fence:
        yield start, len(markdown)


def extract_figure_assets(
    markdown: str, document: pymupdf.Document, page_num: int, book_id: str,
) -> tuple[str, tuple[AssetRecord, ...]]:
    if not IMAGE_BOX.search(markdown):
        return markdown, ()
    page = document[page_num - 1]
    literals = tuple(_literal_ranges(markdown))
    assets: dict[str, AssetRecord] = {}

    def replace(match: re.Match[str]) -> str:
        if any(start <= match.start() < end for start, end in literals):
            return match[0]
        rect = _rect(match["coordinates"], page.rect)
        if rect is None:
            return match[0]
        try:
            pixmap = page.get_pixmap(clip=rect, dpi=220, alpha=False)
            data = pixmap.tobytes("png")
        except RuntimeError:
            return match[0]
        digest = sha256(data).hexdigest()
        if digest not in assets:
            assets[digest] = AssetRecord(
                sha256=digest, book_id=book_id, mime_type="image/png", data=data,
                width=pixmap.width, height=pixmap.height, source_page=page_num,
                bbox_json=json.dumps(list(rect)),
            )
        return f"\n![figure](typbook-asset://{digest})\n"

    replaced = IMAGE_BOX.sub(replace, markdown)
    return replaced, tuple(assets.values())
