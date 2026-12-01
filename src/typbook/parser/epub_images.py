"""Identify supported raster assets from bounded reads of archive members."""

from hashlib import sha256

from typbook.domain.models import AssetRecord
from typbook.parser.epub_package import Archive

JPEG_FRAME = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
MAX_PIXELS = 100_000_000
DECORATIVE_MIN = 32
LOGO_MAX = 128
LOGO_CHAPTERS = 3


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    cursor = 2
    while cursor + 4 < len(data) and data[cursor] == 0xFF:
        while cursor < len(data) and data[cursor] == 0xFF:
            cursor += 1
        if cursor + 3 > len(data):
            break
        marker = data[cursor]
        cursor += 1
        length = int.from_bytes(data[cursor:cursor + 2], "big")
        if marker in {0xDA, 0xD9} or length < 2 or cursor + length > len(data):
            break
        if marker in JPEG_FRAME and length >= 8:
            height = int.from_bytes(data[cursor + 3:cursor + 5], "big")
            width = int.from_bytes(data[cursor + 5:cursor + 7], "big")
            return width, height
        cursor += length
    return None


def _webp_size(data: bytes) -> tuple[int, int] | None:
    chunk = data[12:16]
    size = int.from_bytes(data[16:20], "little")
    if 20 + size > len(data):
        return None
    if chunk == b"VP8X" and size >= 10:
        return (
            1 + int.from_bytes(data[24:27], "little"),
            1 + int.from_bytes(data[27:30], "little"),
        )
    if chunk == b"VP8L" and size >= 5 and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        return 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
    if chunk == b"VP8 " and size >= 10 and data[23:26] == b"\x9d\x01\x2a":
        return (
            int.from_bytes(data[26:28], "little") & 0x3FFF,
            int.from_bytes(data[28:30], "little") & 0x3FFF,
        )
    return None


def _image_info(data: bytes) -> tuple[str, tuple[int, int] | None] | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 33 and data[8:16] == b"\0\0\0\rIHDR":
        return "image/png", (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", _jpeg_size(data)
    if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 13:
        return "image/gif", (int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little"))
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp", _webp_size(data)
    return None


def read_asset(archive: Archive, path: str, book_id: str) -> AssetRecord | None:
    if path not in archive.entries:
        return None
    data = archive.read(path)
    info = _image_info(data)
    if info is None or info[1] is None:
        return None
    mime, (width, height) = info
    if not width or not height or width * height > MAX_PIXELS:
        return None
    return AssetRecord(
        sha256=sha256(data).hexdigest(), book_id=book_id, mime_type=mime,
        width=width, height=height, data=data,
    )
