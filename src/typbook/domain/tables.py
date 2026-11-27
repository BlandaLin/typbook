"""Rectangular table IR shared by parsing, translation and publication."""

import json
from dataclasses import dataclass

CAPTION_CELL = (-1, -1)


def load_table_meta(meta_json: str | None) -> dict:
    try:
        value = json.loads(meta_json or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _string_row(value) -> bool:
    return isinstance(value, (tuple, list)) and all(isinstance(cell, str) for cell in value)


def _markdown_cell(value: str) -> str:
    value = value.replace("\\", "\\\\").replace("|", r"\|")
    return value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


@dataclass(frozen=True)
class TableGrid:
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    caption: str = ""

    @classmethod
    def from_mapping(cls, value) -> "TableGrid | None":
        if not isinstance(value, dict):
            return None
        headers, rows, caption = value.get("headers"), value.get("rows"), value.get("caption", "")
        if (
            not _string_row(headers)
            or not isinstance(rows, (list, tuple))
            or not all(_string_row(row) for row in rows)
            or not isinstance(caption, str)
            or not (headers or rows)
        ):
            return None
        width = len(headers or rows[0])
        if width == 0 or any(len(row) != width for row in rows):
            return None
        return cls(tuple(headers), tuple(tuple(row) for row in rows), caption)

    @property
    def columns(self) -> int:
        return len(self.headers or self.rows[0])

    def same_shape(self, other: "TableGrid") -> bool:
        return (len(self.headers), len(self.rows), self.columns) == (
            len(other.headers), len(other.rows), other.columns
        )

    def cells(self):
        yield CAPTION_CELL, self.caption
        for r, row in enumerate((self.headers, *self.rows)):
            for c, cell in enumerate(row):
                yield (r, c), cell

    def replace_cells(self, values: dict[tuple[int, int], str]) -> "TableGrid":
        def replace(row, r):
            return tuple(values.get((r, c), cell) for c, cell in enumerate(row))

        return TableGrid(
            replace(self.headers, 0),
            tuple(replace(row, r) for r, row in enumerate(self.rows, 1)),
            values.get(CAPTION_CELL, self.caption),
        )

    def to_dict(self) -> dict:
        return {"headers": list(self.headers), "rows": [list(row) for row in self.rows],
                "caption": self.caption}

    def to_markdown(self, *, include_caption=True) -> str:
        def line(row):
            return "| " + " | ".join(_markdown_cell(value) for value in row) + " |"

        headers = self.headers or ("",) * self.columns
        grid = "\n".join(line(row) for row in (headers, ("---",) * self.columns, *self.rows))
        return f"{self.caption}\n\n{grid}" if include_caption and self.caption else grid
