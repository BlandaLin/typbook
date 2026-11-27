"""Readers for Markdown images, tables and explicit line breaks."""

import json
import re
from hashlib import sha256
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pymupdf

from typbook.domain.models import AssetRecord
from typbook.domain.tables import TableGrid

IMAGE = re.compile(
    r'^\s*!\[(?P<alt>(?:\\.|[^\]\\])*)\]'
    r'(?:\(\s*(?P<path><[^>]+>|(?:\\.|[^\s()\\]|\([^()]*\))+?)'
    r'''(?:[ \t]+(?:"[^"]*"|'[^']*'|\([^)]*\)))?\s*\)|\[[^\]]*\])\s*$'''
)
ASSET_URI = re.compile(r"typbook-asset://([0-9a-f]{64})", re.IGNORECASE)
CAPTION = re.compile(
    r"^(?:(?P<table>table|表)|fig(?:ure)?\.?|map|plate|chart|diagram|图)"
    r"\s*(?:\d|[IVXLCDM]+\b|[一二三四五六七八九十:：])", re.IGNORECASE,
)
CALLOUT = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*", re.IGNORECASE)
TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?(?:[ \t]*\|[ \t]*:?-+:?)*\s*\|?\s*$")
HTML_TABLE = re.compile(r"^\s*<table\b", re.IGNORECASE)
HTML_TABLE_END = re.compile(r"</table\s*>", re.IGNORECASE)
BREAK = re.compile(r"<br\s*/?>|(?: {2,}|\\)$", re.IGNORECASE)


def image_reference(match: re.Match[str]) -> tuple[str, str]:
    alt = unescape(re.sub(r"\\([\[\]\\])", r"\1", match["alt"]).strip())
    path = (match["path"] or "").removeprefix("<").removesuffix(">")
    path = re.sub(r"\\([() ])", r"\1", path)
    if ASSET_URI.fullmatch(path) and alt.casefold() == "figure":
        alt = ""
    return alt, path


def local_asset(
    reference: str, source: Path, book_id: str, page: int | None, *, root: Path | None = None,
) -> AssetRecord | None:
    if not reference or source == Path():
        return None
    try:
        uri = urlsplit(reference)
        if uri.scheme.lower() == "file" and uri.netloc.lower() in {"", "localhost"}:
            location = unquote(uri.path)
            if re.match(r"^/[a-z]:/", location, re.IGNORECASE):
                location = location[1:]
        elif not uri.scheme or re.match(r"^[a-z]:[/\\]", reference, re.IGNORECASE):
            location = unquote(reference)
        else:
            return None
        if len(location) >= 2 and all(ch in "/\\" for ch in location[:2]):
            return None
        path = source.parent / location
        if root is not None:
            path = path.resolve()
            if not path.is_relative_to(root):
                return None
        if not path.is_file():
            return None
        data = path.read_bytes()
        if path.suffix.lower() == ".svg":
            with pymupdf.open(stream=data, filetype="svg") as document:
                pixmap = document[0].get_pixmap(alpha=True)
        else:
            pixmap = pymupdf.Pixmap(data)
    except (OSError, RuntimeError, ValueError):
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        mime, data = "image/png", pixmap.tobytes("png")
    return AssetRecord(
        sha256=sha256(data).hexdigest(), book_id=book_id, mime_type=mime,
        width=pixmap.width, height=pixmap.height, data=data, source_page=page,
    )


def starts_table(lines: list[str], i: int) -> bool:
    return (
        "|" in lines[i] and i + 1 < len(lines)
        and TABLE_RULE.fullmatch(lines[i + 1]) is not None
        and len(_pipe_row(lines[i])) == len(_pipe_row(lines[i + 1]))
    )


def _pipe_row(line: str) -> list[str]:
    parts = re.split(r"(\\\\|\\\||\|)", line.strip())
    result = [parts[0]]
    for separator, text in zip(parts[1::2], parts[2::2], strict=True):
        if separator == "|":
            result.append(text)
        else:
            result[-1] += separator[1] + text
    if line.lstrip().startswith("|"):
        result.pop(0)
    if len(result) > 1 and not result[-1] and parts[-2] == "|":
        result.pop()
    return [unescape(re.sub(r"<br\s*/?>", "\n", value.strip(), flags=re.IGNORECASE)) for value in result]


def pipe_grid(lines: list[str], start: int, end: int, caption: str) -> TableGrid | None:
    headers = _pipe_row(lines[start])
    return TableGrid.from_mapping({
        "headers": headers, "rows": [_pipe_row(line) for line in lines[start + 2:end]],
        "caption": caption,
    })


class _HTMLGrid(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.valid = True
        self.tables = 0
        self.rows: list[list[str]] = []
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.caption: str = ""
        self.in_caption = False
        self.header = False

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.tables += 1
            self.valid &= self.tables == 1
        elif tag == "tr":
            self.valid &= self.row is None
            self.row = []
        elif tag in {"th", "td"}:
            self.valid &= self.row is not None and self.cell is None and all(
                name not in {"colspan", "rowspan"} or value == "1" for name, value in attrs
            )
            self.cell = []
            self.header |= tag == "th" and not self.rows
        elif tag == "caption":
            self.in_caption = True
        elif tag == "br" and self.cell is not None:
            self.cell.append("\n")

    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self.cell is not None and self.row is not None:
            self.row.append("".join(self.cell).strip())
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.valid &= self.cell is None
            self.rows.append(self.row)
            self.row = None
        elif tag == "caption":
            self.in_caption = False

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)
        elif self.in_caption:
            self.caption += data


def html_grid(text: str, caption: str) -> TableGrid | None:
    parser = _HTMLGrid()
    parser.feed(text)
    parser.close()
    if not parser.valid or not parser.rows or parser.row is not None:
        return None
    return TableGrid.from_mapping({
        "headers": parser.rows[0] if parser.header else [],
        "rows": parser.rows[1:] if parser.header else parser.rows,
        "caption": caption or parser.caption.strip(),
    })


def grid_metadata(grid: TableGrid) -> str:
    return json.dumps(grid.to_dict(), ensure_ascii=False)
