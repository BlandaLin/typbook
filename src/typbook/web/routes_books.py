"""Local book discovery, ingest, chapter selection, estimates and asset previews."""

import re
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StringConstraints, ValidationError
from starlette.datastructures import UploadFile

from typbook.domain.models import ModelPricing, ModelSlotConfig, PresetName
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.translator.polish import SAME_REASONING_MODEL_WARNING, same_reasoning_model
from typbook.translator.pricing import estimate_book
from typbook.web.book_catalog import (
    book_summary,
    chapter_details,
    chapters_payload,
    find_book,
)
from typbook.web.book_ingest import IngestOptions, ingest
from typbook.web.state import PROVIDERS, Provider
from typbook.web.translation_settings import translation_routes

router = APIRouter()
RASTER_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


class ChapterSkip(BaseModel):
    chapters: list[PositiveInt] = Field(default_factory=list)
    suggested: bool = False
    skipped: bool = True
    action: Literal["skip_matter", "select_all", "core_only"] | None = None


class EstimateOptions(BaseModel):
    series: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None
    tm_reuse_exact: bool = False
    preset: PresetName | None = None
    chapters: list[PositiveInt] | None = None
    translate_references: bool = False
    polish_endnotes: bool = False
    retry_failed: bool = False
    retranslate: bool = True
    fast_model: str | None = Field(default=None, min_length=1)
    smart_model: str | None = Field(default=None, min_length=1)
    provider: Provider | None = None
    base_url: str | None = None
    pricing: list[ModelPricing] = Field(default_factory=list)


class MetadataPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] | None = None
    author: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


@router.get("/api/books")
def books(request: Request, refresh: bool = False):
    return request.app.state.workbench.catalog.list(refresh=refresh)


def _ingest_options(data):
    try:
        return IngestOptions.model_validate(data)
    except ValidationError as exc:
        raise HTTPException(422, "Invalid import options") from exc


@router.post("/api/books/ingest")
async def import_book(request: Request):
    """Import a PDF, EPUB, DOCX or Markdown upload or a local workspace source."""
    state = request.app.state.workbench
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    try:
        if content_type in {"multipart/form-data", "application/x-www-form-urlencoded"}:
            async with request.form() as form:
                upload = form.get("file")
                if upload is not None and not isinstance(upload, UploadFile):
                    raise HTTPException(400, "Select a source file for upload")
                return await run_in_threadpool(ingest, state, _ingest_options(dict(form)), upload)
        return await run_in_threadpool(ingest, state, _ingest_options(await request.json()))
    except UnicodeError as exc:
        raise HTTPException(422, "Source text must be UTF-8") from exc
    except ValueError as exc:
        raise HTTPException(422, "Invalid import data") from exc
    except OSError as exc:
        raise HTTPException(422, "Could not read the source or write the book database") from exc


@router.get("/api/books/{book_id}/chapters")
def chapters(request: Request, book_id: str):
    path, book = find_book(request.app.state.workbench, book_id)
    with connect(path, read_only=True) as connection:
        return chapters_payload(BookRepository(connection), path, book, book_id)


@router.patch("/api/books/{book_id}")
def edit_book(request: Request, book_id: str, patch: MetadataPatch):
    state = request.app.state.workbench
    path, book = find_book(state, book_id)
    with state.jobs.writer(path):
        with connect(path) as connection:
            repo = BookRepository(connection)
            updated = repo.update_book_metadata(book.id, title=patch.title, author=patch.author)
            summary = book_summary(repo, path, updated, book_id)
        state.catalog.invalidate(path, updated)
    return {"book": summary}


@router.post("/api/books/{book_id}/chapters/skip")
def skip_chapters(request: Request, book_id: str, options: ChapterSkip):
    state = request.app.state.workbench
    path, book = find_book(state, book_id)
    with state.jobs.writer(path), connect(path) as connection:
        repo = BookRepository(connection)
        if options.action:
            details = chapter_details(repo, book.id)
            excluded = {
                chapter["seq_index"] for chapter in details
                if (options.action != "select_all" and chapter["suggested_skip"])
                or (options.action == "core_only" and chapter["reference_chapter"])
            }
            with repo.atomic():
                repo.set_chapter_skipped(book.id, excluded)
                repo.set_chapter_skipped(
                    book.id, {chapter["seq_index"] for chapter in details} - excluded, skipped=False,
                )
        else:
            indices = set(options.chapters)
            if options.suggested:
                indices.update(
                    chapter["seq_index"] for chapter in chapter_details(repo, book.id)
                    if chapter["suggested_skip"]
                )
            repo.set_chapter_skipped(book.id, indices, skipped=options.skipped)
        state.catalog.invalidate(path)
        return chapters_payload(repo, path, book, book_id)


@router.post("/api/books/{book_id}/estimate")
def estimate(request: Request, book_id: str, options: EstimateOptions | None = None):
    options = options or EstimateOptions()
    state = request.app.state.workbench
    path, book = find_book(state, book_id)
    prefs = state.config.preferences()
    provider = options.provider or prefs["provider"]
    defaults = prefs if provider == prefs["provider"] else PROVIDERS[provider]
    fast_model = options.fast_model or defaults["fast_model"]
    smart_model = options.smart_model or defaults["smart_model"] or fast_model
    if not fast_model and not (options.series and options.tm_reuse_exact):
        raise HTTPException(422, "Configure a fast model for the selected provider")
    slots = ModelSlotConfig(
        fast_model=fast_model, smart_model=smart_model, polish_model=prefs["polish_model"] or None,
    ) if fast_model else ModelSlotConfig()
    routes = translation_routes(
        prefs, provider=provider, base_url=options.base_url or defaults["base_url"],
        polish_model=slots.effective_polish_model,
    )
    independent = routes.independent_endpoint or bool(
        fast_model and options.preset in (None, PresetName.LITERARY) and state.config.polish_credential(routes)
    )
    rates = {rate.model: rate for rate in options.pricing}
    if len(rates) != len(options.pricing):
        raise HTTPException(422, "Each model needs a single pricing entry")
    try:
        with connect(path, read_only=True) as connection:
            estimates = estimate_book(
                BookRepository(connection), book.id, pricing=rates,
                slots=slots,
                chapter_seq_indices=options.chapters, preset=options.preset,
                translate_references=options.translate_references, retranslate=options.retranslate,
                retry_failed=options.retry_failed, polish_endnotes=options.polish_endnotes,
                memory_db=request.app.state.memory_db, series=options.series,
                tm_reuse_exact=options.tm_reuse_exact,
                **routes.estimate_options(independent_polish=independent),
            )
    except ValueError:
        raise HTTPException(422, "Check the series and translation estimate options") from None
    if not fast_model and any(item.requests or not item.tm_reused_paragraphs for item in estimates):
        raise HTTPException(422, "Configure a fast model for the selected provider")
    literary = bool(fast_model) and any(item.preset == PresetName.LITERARY for item in estimates)
    return {
        "estimates": [
            {**item.model_dump(), "requests": item.requests, "total_tokens": item.total_tokens}
            for item in estimates
        ],
        "unpriced_models": sorted({model for item in estimates for model in item.unpriced_models}),
        "translation_route": {"provider": routes.provider, "endpoint": str(routes.endpoint)},
        "polish_route": {
            "provider": routes.polish_provider, "endpoint": str(routes.polish_endpoint),
            "model": slots.effective_polish_model, "independent": independent,
        } if literary else None,
        "polish_warning": SAME_REASONING_MODEL_WARNING if literary and same_reasoning_model(slots) else "",
        "offline": True,
    }


@router.get("/api/books/{book_id}/assets/{sha256}")
def image(request: Request, book_id: str, sha256: str):
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise HTTPException(404, "Image not found")
    path, book = find_book(request.app.state.workbench, book_id)
    with connect(path, read_only=True) as connection:
        asset = BookRepository(connection).get_asset(book.id, sha256)
    if asset is None or asset.mime_type not in RASTER_TYPES:
        raise HTTPException(404, "Image not found")
    return Response(asset.data, media_type=asset.mime_type, headers={
        "Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff",
    })
