"""Structured translation stages for rectangular tables."""

import json

from typbook.domain.models import ParagraphRole
from typbook.domain.tables import TableGrid, load_table_meta
from typbook.translator.postclean import postclean


def translatable_cell(value: str) -> bool:
    return any(character.isalpha() for character in value)


def source_grid(paragraph) -> TableGrid | None:
    return TableGrid.from_mapping(load_table_meta(paragraph.meta_json))


def draft_grid(paragraph, source) -> TableGrid | None:
    grid = TableGrid.from_mapping(load_table_meta(paragraph.meta_json).get("draft"))
    return grid if grid is not None and source.same_shape(grid) else None


def translation_cells(grid) -> dict[tuple[int, int], str]:
    return {coord: text for coord, text in grid.cells() if translatable_cell(text)}


def paragraph_evidence(paragraph) -> str:
    if paragraph.translation_exempt:
        return ""
    if paragraph.role != ParagraphRole.TABLE:
        return paragraph.source_text
    grid = source_grid(paragraph)
    return "\n".join(translation_cells(grid).values()) if grid is not None else ""


def save_grid_text(paragraph, grid, *, book_id, stage, polish, target_language="zh-Hans"):
    source = source_grid(paragraph)
    cleaned = {}
    events = []
    values = dict(grid.cells())
    for coord in translation_cells(source):
        cleaned[coord], cell_events = postclean(
            values[coord], book_id=book_id, paragraph_id=paragraph.id, page=paragraph.page_start,
            stage=stage, target_language=target_language,
        )
        events.extend(cell_events)
    final = source.replace_cells(cleaned)
    meta = load_table_meta(paragraph.meta_json)
    if not polish:
        meta["draft"] = grid.to_dict()
    meta["translated"] = final.to_dict()
    return grid.to_markdown(), final.to_markdown(), json.dumps(meta, ensure_ascii=False), events
