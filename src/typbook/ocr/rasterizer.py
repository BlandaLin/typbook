"""Render PDF pages to bounded in-memory JPEGs using PyMuPDF."""

from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path

import pymupdf

from typbook.domain.errors import TypbookError

RasterizedPage = tuple[bytes, str, int, int]


class PDFRasterizer:
    def __init__(
        self,
        source: Path,
        *,
        dpi: int = 150,
        grayscale: bool = True,
        max_edge_px: int = 2048,
        jpeg_quality: int = 85,
    ):
        if dpi < 1 or max_edge_px < 1:
            raise ValueError("DPI and maximum edge must be positive")
        if not 1 <= jpeg_quality <= 100:
            raise ValueError("JPEG quality must be between 1 and 100")
        self.source = Path(source)
        self.scale = dpi / 72
        self.colorspace = pymupdf.csGRAY if grayscale else pymupdf.csRGB
        self.max_edge_px = max_edge_px
        self.jpeg_quality = jpeg_quality

    def __enter__(self):
        try:
            self.document = pymupdf.open(self.source)
        except (OSError, RuntimeError) as exc:
            raise TypbookError(f"Cannot open PDF {self.source.name}") from exc
        try:
            if self.document.needs_pass or self.document.is_encrypted:
                raise TypbookError("Encrypted PDFs are unsupported")
            if not self.document.is_pdf or len(self.document) < 1:
                raise TypbookError("The source must be a PDF with at least one page")
            if self.metadata.get("encryption"):
                raise TypbookError("Encrypted PDFs are unsupported")
        except BaseException:
            self.document.close()
            raise
        return self

    def __exit__(self, *exc):
        self.document.close()

    @property
    def metadata(self) -> dict:
        return self.document.metadata or {}

    @property
    def total_pages(self) -> int:
        return len(self.document)

    def page_numbers(self, pages: tuple[int, int] | None) -> range:
        start, end = pages if pages is not None else (1, self.total_pages)
        if not 1 <= start <= end <= self.total_pages:
            raise ValueError(f"Invalid page range {start}-{end}. PDF has {self.total_pages} pages.")
        return range(start, end + 1)

    def rasterize_page(self, page_num: int) -> RasterizedPage:
        self.page_numbers((page_num, page_num))
        page = self.document[page_num - 1]
        longest = max(page.rect.width, page.rect.height)
        scale = min(self.scale, self.max_edge_px / longest)
        # Nudge the scale down if MuPDF's integer bounds round past the limit.
        matrix = pymupdf.Matrix(scale, scale)
        bounds = (page.rect * matrix).irect
        if max(bounds.width, bounds.height) > self.max_edge_px:
            scale = (self.max_edge_px - 0.01) / longest
            matrix = pymupdf.Matrix(scale, scale)
        image = page.get_pixmap(matrix=matrix, colorspace=self.colorspace, alpha=False)
        data = image.tobytes("jpeg", jpg_quality=self.jpeg_quality)
        return data, sha256(data).hexdigest(), image.width, image.height


def rasterize_pages(
    source: Path,
    pages: tuple[int, int] | None = None,
    *,
    dpi: int = 150,
    grayscale: bool = True,
    max_edge_px: int = 2048,
    jpeg_quality: int = 85,
) -> Iterator[RasterizedPage]:
    with PDFRasterizer(
        source, dpi=dpi, grayscale=grayscale, max_edge_px=max_edge_px, jpeg_quality=jpeg_quality
    ) as rasterizer:
        for page_num in rasterizer.page_numbers(pages):
            yield rasterizer.rasterize_page(page_num)
