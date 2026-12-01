"""Shared publication elements for the export formats."""

import re

from typbook.domain.errors import RenderError
from typbook.domain.models import AssetRecord, ParagraphRole

PARALLEL_TEXT_ROLES = frozenset({ParagraphRole.BODY, ParagraphRole.INSET, ParagraphRole.BLOCKQUOTE})

_IMAGE_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/svg+xml": "svg",
    "image/webp": "webp",
}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CODE_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})[^\r\n]*")


def asset_filename(asset: AssetRecord) -> str:
    extension = _IMAGE_EXTENSIONS.get(asset.mime_type)
    if not extension or not _SHA256.fullmatch(asset.sha256):
        raise RenderError(f"Invalid image asset metadata: {asset.sha256!r}, {asset.mime_type!r}")
    return f"{asset.sha256}.{extension}"


def _fenced_code(text: str) -> str | None:
    lines = text.split("\n")
    if len(lines) < 2 or not (fence := _CODE_FENCE.fullmatch(lines[0])):
        return None
    marker = fence[1]
    closing = lines[-1].strip()
    if len(closing) >= len(marker) and set(closing) == {marker[0]}:
        return "\n".join(lines[1:-1])
    return None


def verbatim_content(text: str) -> str:
    code = _fenced_code(text)
    return text if code is None else code


def markdown_verbatim(text: str) -> str:
    trimmed = text.strip()
    if _fenced_code(text) is not None or (
        len(trimmed) >= 4 and trimmed.startswith("$$") and trimmed.endswith("$$")
    ):
        return text
    runs = re.findall(r"`+", text)
    fence = "`" * max(3, 1 + max(map(len, runs), default=0))
    return f"{fence}\n{text}\n{fence}"
