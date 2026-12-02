"""Resolve the cover design and its optional, portable raster artwork."""

from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from typbook.domain.errors import RenderError
from typbook.domain.images import raster_asset
from typbook.domain.models import AssetRecord
from typbook.renderer.base import CoverStyle
from typbook.renderer.book_elements import asset_filename

MAX_COVER_BYTES = 32 * 1024 * 1024


def _read_image(path: Path, book_id: str) -> AssetRecord:
    if PureWindowsPath(path).drive.startswith("\\\\"):
        raise RenderError("Cover image must be a local file.")
    try:
        if not path.is_file():
            raise RenderError("Cover image must be a regular file.")
        if path.stat().st_size > MAX_COVER_BYTES:
            raise RenderError("Cover image exceeds 32 MiB.")
        with path.open("rb") as stream:
            data = stream.read(MAX_COVER_BYTES + 1)
    except OSError as exc:
        raise RenderError(f"Cannot read cover image: {exc}") from exc
    if len(data) > MAX_COVER_BYTES:
        raise RenderError("Cover image exceeds 32 MiB.")
    image = raster_asset(data, book_id)
    if image is None:
        raise RenderError("Cover image must be a supported PNG, JPEG, GIF or WebP raster.")
    return image


@dataclass(frozen=True)
class Cover:
    style: CoverStyle = CoverStyle.CLASSIC
    subtitle: str = ""
    translator: str = ""
    series_name: str = ""
    image: AssetRecord | None = None

    @property
    def image_name(self) -> str:
        return "cover-" + asset_filename(self.image) if self.image else ""

    @classmethod
    def from_options(
        cls, style: CoverStyle | str, subtitle: str, translator: str, series_name: str,
        image_path: str | Path | None, book_id: str,
    ) -> "Cover":
        style = CoverStyle(style)
        image = _read_image(Path(image_path), book_id) if image_path is not None else None
        if style == CoverStyle.ILLUSTRATED and image is None:
            style = CoverStyle.SWISS
        return cls(style, subtitle, translator, series_name, image)


DEFAULT_COVER = Cover()
