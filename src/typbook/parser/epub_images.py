"""Identify supported raster assets from bounded reads of archive members."""

from typbook.domain.images import raster_asset
from typbook.domain.models import AssetRecord
from typbook.parser.epub_package import Archive

DECORATIVE_MIN = 32
LOGO_MAX = 128
LOGO_CHAPTERS = 3


def read_asset(archive: Archive, path: str, book_id: str) -> AssetRecord | None:
    if path not in archive.entries:
        return None
    return raster_asset(archive.read(path), book_id)
