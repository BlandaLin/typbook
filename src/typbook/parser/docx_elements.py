"""Map WordprocessingML paragraphs, runs and tables into publication blocks."""

import json
import re
from dataclasses import dataclass
from itertools import groupby
from xml.etree import ElementTree as ET

from typbook.domain.errors import TypbookError
from typbook.domain.models import ParagraphRole as Role
from typbook.domain.tables import TableGrid

NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
W = "{" + NS["w"] + "}"
HEADINGS = (Role.HEADING_1, Role.HEADING_2, Role.HEADING_3, Role.HEADING_4)
NOTE_TAGS = {W + "footnoteReference": Role.FOOTNOTE, W + "endnoteReference": Role.ENDNOTE}
NoteLabels = dict[tuple[Role, str], str]
_CODE_STYLES = {"code", "codeblock", "codetext", "sourcecode", "preformatted", "htmlpreformatted",
                "verbatim", "monospace", "代码", "代码块"}


@dataclass
class Block:
    role: Role
    text: str
    notes: tuple[str, ...] = ()
    meta_json: str | None = None
    asset_sha256: str | None = None
    title: str = ""
    note_refs_json: str = "[]"


def _val(element: ET.Element, path: str) -> str:
    child = element.find(path, NS)
    return child.get(W + "val", "") if child is not None else ""


def _named_role(name: str) -> Role | None:
    name = "".join(name.casefold().split())
    if match := re.fullmatch(r"(?:heading|标题|標題)([1-4])", name):
        return HEADINGS[int(match[1]) - 1]
    if name in {"quote", "intensequote", "blocktext", "引用", "明显引用"}:
        return Role.BLOCKQUOTE
    if name in {"caption", "题注", "題注"}:
        return Role.CAPTION
    if name in _CODE_STYLES:
        return Role.VERBATIM
    if name in {"bibliography", "references", "参考文献"}:
        return Role.REFERENCE
    return None


def _outline_role(element: ET.Element) -> Role | None:
    level = _val(element, "w:pPr/w:outlineLvl")
    return HEADINGS[int(level)] if level in {"0", "1", "2", "3"} else None


def _monospaced(element: ET.Element) -> bool:
    fonts = element.find("w:rPr/w:rFonts", NS)
    if fonts is None:
        return False
    return any(
        name.casefold() in {"consolas", "courier", "courier new", "menlo", "monaco", "cascadia code"}
        or "mono" in name.casefold() for name in fonts.attrib.values()
    )


class Styles:
    def __init__(self, root: ET.Element):
        self.definitions = {style.get(W + "styleId"): style for style in root.findall("w:style", NS)}
        self.roles: dict[str, Role | None] = {}

    def resolve(self, identifier: str) -> Role | None:
        # Resolve basedOn links once, including malformed style cycles.
        visited = set()
        role = None
        while identifier and identifier not in visited:
            if identifier in self.roles:
                role = self.roles[identifier]
                break
            visited.add(identifier)
            style = self.definitions.get(identifier)
            role = _named_role(identifier)
            if style is None:
                break
            role = _outline_role(style) or role or _named_role(_val(style, "w:name"))
            if role or _monospaced(style):
                role = role or Role.VERBATIM
                break
            identifier = _val(style, "w:basedOn")
        self.roles.update(dict.fromkeys(visited, role))
        return role

    def paragraph(self, element: ET.Element) -> Role:
        role = _outline_role(element) or self.resolve(_val(element, "w:pPr/w:pStyle"))
        if role:
            return role
        runs = [run for run in element.iter(W + "r") if run.find("w:t", NS) is not None]
        if runs and all(_monospaced(run) or self.resolve(_val(run, "w:rPr/w:rStyle")) == Role.VERBATIM
                        for run in runs):
            return Role.VERBATIM
        return Role.BODY


def note_labels(document: ET.Element) -> NoteLabels:
    """Word gives footnotes and endnotes separate ID spaces. The book IR shares one."""
    keys = dict.fromkeys(
        (NOTE_TAGS[node.tag], node.get(W + "id", ""))
        for node in document.iter() if node.tag in NOTE_TAGS
    )
    reserved = {raw for _, raw in keys if re.fullmatch(r"[1-9][0-9]{0,9}", raw)}
    used = set()
    labels = {}
    next_number = 1
    for key in keys:
        raw = key[1]
        if raw in reserved and raw not in used:
            label = raw
        else:
            while str(next_number) in reserved:
                next_number += 1
            label = str(next_number)
            next_number += 1
        labels[key] = label
        used.add(label)
    return labels


def references(element: ET.Element, labels: NoteLabels) -> tuple[str, ...]:
    return tuple(
        labels[NOTE_TAGS[node.tag], node.get(W + "id", "")]
        for node in element.iter() if node.tag in NOTE_TAGS
    )


def _enabled(run: ET.Element, key: str) -> bool:
    prop = run.find("w:rPr/w:" + key, NS)
    return prop is not None and prop.get(W + "val", "").lower() not in {"0", "false", "off"}


def _runs(element: ET.Element, labels: NoteLabels, formatting: bool):
    for run in element.iter(W + "r"):
        stars = "*" * (2 * _enabled(run, "b") + _enabled(run, "i")) if formatting else ""
        for child in run:
            if child.tag == W + "t" and child.text:
                yield stars, child.text
            elif child.tag == W + "tab":
                yield "", "\t"
            elif child.tag in {W + "br", W + "cr"}:
                yield "", "\n"
            elif child.tag in NOTE_TAGS:
                label = labels.get((NOTE_TAGS[child.tag], child.get(W + "id", "")))
                if label:
                    yield None, label


def inline_text(
    element: ET.Element, labels: NoteLabels, formatting: bool = True, *, anchors: list | None = None,
) -> str:
    parts = []
    offset = 0
    for stars, group in groupby(_runs(element, labels, formatting), key=lambda pair: pair[0]):
        if stars is None:
            for _, label in group:
                marker = f"[^{label}]"
                if anchors is not None:
                    anchors.append({"label": label, "offset": offset, "inline": True})
                parts.append(marker)
                offset += len(marker)
            continue
        text = "".join(piece for _, piece in group)
        if stars and (core := text.strip()):
            start = len(text) - len(text.lstrip())
            end = start + len(core)
            text = text[:start] + stars + core + stars + text[end:]
        parts.append(text)
        offset += len(text)
    return "".join(parts)


def _columns(element: ET.Element, path: str, default: int) -> int:
    value = _val(element, path)
    if not value:
        return default
    if not re.fullmatch(r"[0-9]{1,3}", value) or int(value) > 256:
        raise TypbookError("DOCX table exceeds the supported column limit")
    return max(default, int(value))


def table_block(table: ET.Element, labels: NoteLabels) -> Block | None:
    rows = []
    width = 0
    for row in table.findall("w:tr", NS):
        cells = [""] * _columns(row, "w:trPr/w:gridBefore", 0)
        for cell in row.findall("w:tc", NS):
            span = _columns(cell, "w:tcPr/w:gridSpan", 1)
            if len(cells) + span > 256:
                raise TypbookError("DOCX table exceeds the supported column limit")
            text = "\n".join(inline_text(p, labels).strip() for p in cell.iter(W + "p"))
            cells.append(text)
            cells.extend([""] * (span - 1))
        cells.extend([""] * _columns(row, "w:trPr/w:gridAfter", 0))
        width = max(width, len(cells))
        if width > 256 or width * (len(rows) + 1) > 100_000:
            raise TypbookError("DOCX table exceeds the supported grid size")
        rows.append(cells)
    if not rows or not width:
        return None
    grid_rows = [tuple(row + [""] * (width - len(row))) for row in rows]
    grid = TableGrid(grid_rows[0], tuple(grid_rows[1:]))
    return Block(Role.TABLE, grid.to_markdown(), references(table, labels),
                 json.dumps(grid.to_dict(), ensure_ascii=False))
