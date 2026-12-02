"""Read and repair deterministic terminology findings in the local workbench."""

from dataclasses import asdict
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, PositiveInt

from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.translator.consistency import scan_term_consistency, unify_term
from typbook.web.book_catalog import find_book

router = APIRouter()


class UnifyOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    term_src: str
    term_tgt: str
    mode: Literal["replace", "requeue"] = "requeue"
    replace_variants: list[str] | None = None
    paragraph_ids: list[str] | None = None
    chapter_seqs: list[PositiveInt] | None = Field(
        default=None, validation_alias=AliasChoices("chapter_seqs", "chapters"),
    )


def _chapter_numbers(chapters: list[str] | None) -> list[int] | None:
    if chapters is None:
        return None
    try:
        numbers = [int(part) for value in chapters for part in value.split(",")]
        if any(number < 1 for number in numbers):
            raise ValueError
    except ValueError as exc:
        raise HTTPException(422, "Chapter sequence numbers must be positive integers") from exc
    return numbers


@router.get("/api/books/{book_id}/consistency")
def consistency(
    request: Request, book_id: str,
    chapters: Annotated[list[str] | None, Query()] = None,
    min_chapters: Annotated[int, Query(gt=0)] = 2,
):
    path, book = find_book(request.app.state.workbench, book_id)
    chapter_seqs = _chapter_numbers(chapters)
    with connect(path, read_only=True) as connection:
        report = scan_term_consistency(
            BookRepository(connection), book.id, chapter_seqs=chapter_seqs, min_chapters=min_chapters,
        )
    return asdict(report) | {"book_id": book_id}


@router.post("/api/books/{book_id}/consistency/unify")
def unify(request: Request, book_id: str, options: UnifyOptions):
    state = request.app.state.workbench
    path, book = find_book(state, book_id)
    with state.jobs.writer(path), connect(path) as connection:
        try:
            result = unify_term(BookRepository(connection), book.id, **options.model_dump())
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        state.catalog.invalidate(path)
    return result
