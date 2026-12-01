"""Flatten EPUB table spans into the shared rectangular table IR."""

from typbook.domain.tables import TableGrid
from typbook.parser.epub_html_text import inline_text
from typbook.parser.epub_html_tree import HtmlNode

_ROW_GROUPS = {"thead", "tbody", "tfoot"}
_MAX_SPAN = 64
_MAX_COLUMNS = 256
_MAX_CELLS = 100_000


def _span(node: HtmlNode, key: str, *, remainder: int = 1) -> int:
    value = node.attrs.get(key, "").strip()
    if value.isascii() and value.isdigit() and len(value) <= 4:
        return min(_MAX_SPAN, int(value) or remainder)
    return 1


def _rows(table: HtmlNode):
    for child in table.children:
        if not isinstance(child, HtmlNode):
            continue
        if child.tag == "tr":
            yield child, False
        elif child.tag in _ROW_GROUPS:
            yield from (
                (row, child.tag == "thead") for row in child.children
                if isinstance(row, HtmlNode) and row.tag == "tr"
            )


def table_grid(table: HtmlNode) -> TableGrid | None:
    caption = next((
        inline_text(child.children, group=True) for child in table.children
        if isinstance(child, HtmlNode) and child.tag == "caption"
    ), "")
    source_rows = list(_rows(table))
    occupied = {}
    rows = []
    header = False
    width = 0
    for number, (row, in_header) in enumerate(source_rows):
        occupied = {column: end for column, end in occupied.items() if end > number}
        placed = dict.fromkeys(occupied, "")
        column = 0
        cells = [cell for cell in row.children if isinstance(cell, HtmlNode) and cell.tag in {"th", "td"}]
        if not cells and not placed:
            continue
        for cell in cells:
            span = _span(cell, "colspan")
            while any(index in placed for index in range(column, column + span)):
                column += 1
            if column + span > _MAX_COLUMNS:
                return None
            end = number + _span(cell, "rowspan", remainder=len(source_rows) - number)
            for index in range(column, column + span):
                occupied[index] = end
                placed[index] = ""
            placed[column] = inline_text(cell.children, group=True)
            column += span
        if not rows:
            header = in_header or any(cell.tag == "th" for cell in cells)
        width = max(width, max(placed) + 1)
        if width * (len(rows) + 1) > _MAX_CELLS:
            return None
        rows.append(placed)
    if not any(value for row in rows for value in row.values()):
        return None
    grid = [tuple(row.get(column, "") for column in range(width)) for row in rows]
    return TableGrid(grid[0] if header else (), tuple(grid[1:] if header else grid), caption)
