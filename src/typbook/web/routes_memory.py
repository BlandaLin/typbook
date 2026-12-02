"""Manage offline shared glossaries and search translation memory from the workbench."""

from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from typbook.storage.db import connect
from typbook.storage.memory import MemoryStore
from typbook.storage.repository import BookRepository
from typbook.web.book_catalog import find_book

router = APIRouter()
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class SeriesCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    description: str = Field(default="", max_length=2000)
    source_language: Name = "en"
    target_language: Name = "zh-Hans"


class PullOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    series: Name
    approve: bool = True
    overwrite: bool = False


class PushOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    series: Name
    include_tm: bool = False


class SearchOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    series: Name | None = None
    threshold: float = Field(default=0.78, ge=0, le=1)
    limit: int = Field(default=10, ge=1, le=100)


@contextmanager
def _memory(request):
    try:
        with MemoryStore(request.app.state.memory_db) as store:
            yield store
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/api/memory/series")
def list_series(request: Request):
    with _memory(request) as store:
        return {"series": store.list_series()}


@router.post("/api/memory/series")
def create_series(request: Request, options: SeriesCreate):
    with _memory(request) as store:
        return store.create_or_get_series(**options.model_dump())


@router.post("/api/books/{book_id}/memory/pull")
def pull(request: Request, book_id: str, options: PullOptions):
    state = request.app.state.workbench
    path, book = find_book(state, book_id)
    with state.jobs.writer(path), _memory(request) as store, connect(path) as db:
        count = store.pull_series_to_book(
            BookRepository(db), book.id, options.series,
            approve=options.approve, overwrite=options.overwrite,
        )
        state.catalog.invalidate(path)
    return {"term_count": count}


@router.post("/api/books/{book_id}/memory/push")
def push(request: Request, book_id: str, options: PushOptions):
    path, book = find_book(request.app.state.workbench, book_id)
    with _memory(request) as store, connect(path, read_only=True) as db:
        repo = BookRepository(db)
        terms, entries = store.publish_book(repo, book.id, options.series, include_tm=options.include_tm)
    return {"term_count": terms, "tm_count": entries}


@router.post("/api/books/{book_id}/memory/search")
def search(request: Request, book_id: str, options: SearchOptions):
    _, book = find_book(request.app.state.workbench, book_id)
    with _memory(request) as store:
        matches = store.query_tm_candidates(
            options.query, series_name=options.series, source_language=book.source_language,
            target_language=book.target_language, threshold=options.threshold, limit=options.limit,
        )
        return {"matches": matches}
