"""Book work, glossary review, and resumable job telemetry endpoints."""

from contextlib import nullcontext
from dataclasses import asdict
from decimal import Decimal
from functools import partial
from pathlib import PurePath
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response, StreamingResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    StringConstraints,
    TypeAdapter,
    model_validator,
)
from starlette.datastructures import UploadFile

from typbook.domain.errors import StorageError, TypbookError
from typbook.domain.models import GlossaryTerm, ParagraphStatus, PresetName, SourceType
from typbook.storage.db import connect
from typbook.storage.glossary import parse_glossary, read_glossary, write_glossary
from typbook.storage.repository import BookRepository
from typbook.translator.term_cluster import add_pending_terms, scan_book_terms
from typbook.web.book_catalog import find_book
from typbook.web.job_workers import run_ocr_job, run_translation, validate_ocr_source

router = APIRouter()
_Amount = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=9, allow_inf_nan=False)]
_TermText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class _Options(BaseModel):
    model_config = ConfigDict(extra="forbid")

    concurrency: int | None = Field(default=None, ge=1, le=32)
    max_cost_usd: _Amount | None = None


class PrepOptions(_Options):
    chapters: list[PositiveInt] | None = None
    paragraph_ids: list[str] | None = None
    translate_references: bool = False
    auto_approve_glossary: bool = False


class TranslateOptions(PrepOptions):
    series: _TermText | None = None
    tm_reuse_exact: bool = False
    preset: PresetName = PresetName.BALANCED
    retry_failed: bool = False
    retranslate: bool = False
    require_approved_glossary: bool = False
    polish_endnotes: bool = False


class OCROptions(_Options):
    pages: tuple[PositiveInt, PositiveInt] | None = None
    dpi: int = Field(default=150, ge=36, le=600)
    purpose: str | None = Field(default=None, min_length=1, max_length=120)
    retry_failed: bool = False
    usd_per_page: _Amount | None = None

    @model_validator(mode="after")
    def ascending_pages(self):
        if self.pages and self.pages[0] > self.pages[1]:
            raise ValueError("The starting page must precede the ending page")
        return self


class TermCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    term_src: _TermText
    term_tgt: _TermText
    local_context: str = Field(default="", max_length=1500)
    sort_key: str = Field(default="", max_length=500)
    approved: bool = False


class TermPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    term_src: _TermText | None = None
    term_tgt: _TermText | None = None
    local_context: str | None = Field(default=None, max_length=1500)
    sort_key: str | None = Field(default=None, max_length=500)
    approved: bool | None = None


class TermScan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_freq: PositiveInt = 3
    limit: PositiveInt = 150
    add_pending: bool = False


def _start(request, book_id, kind, options):
    state = request.app.state.workbench
    db_path, record = find_book(state, book_id)
    preferences = state.config.preferences()
    concurrency = options.concurrency or preferences["concurrency"]
    if kind == "ocr":
        try:
            source = validate_ocr_source(state, db_path, record)
        except (OSError, RuntimeError, TypbookError):
            raise HTTPException(422, "This book has no available scanned PDF source") from None
        work = partial(
            run_ocr_job, source=source, db_path=db_path, record=record,
            config=state.config, preferences=preferences, options=options,
        )
    else:
        work = partial(
            run_translation, db_path=db_path, record_id=record.id,
            config=state.config, preferences=preferences, options=options,
            memory_db=request.app.state.memory_db,
        )

    def run(job):
        try:
            work(job)
        finally:
            # Failed or cancelled jobs can still have committed checkpoints.
            state.catalog.invalidate(db_path)

    return state.jobs.start(db_path, book_id, kind, concurrency, run).snapshot()


@router.post("/api/books/{book_id}/ocr", status_code=202)
def start_ocr(book_id: str, request: Request, options: OCROptions | None = None):
    return _start(request, book_id, "ocr", options or OCROptions())


@router.post("/api/books/{book_id}/prep", status_code=202)
def start_prep(book_id: str, request: Request, options: PrepOptions | None = None):
    return _start(request, book_id, "prep", options or PrepOptions())


@router.post("/api/books/{book_id}/translate", status_code=202)
def start_translation(book_id: str, request: Request, options: TranslateOptions | None = None):
    return _start(request, book_id, "translate", options or TranslateOptions())


@router.get("/api/jobs/{job_id}")
def job_status(job_id: str, request: Request):
    return request.app.state.workbench.jobs.get(job_id).snapshot()


@router.get("/api/jobs/{job_id}/events")
def job_events(job_id: str, request: Request):
    job = request.app.state.workbench.jobs.get(job_id)
    return StreamingResponse(
        job.events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str, request: Request):
    return request.app.state.workbench.jobs.get(job_id).request_cancel()


@router.get("/api/books/{book_id}/status")
def book_status(book_id: str, request: Request):
    state = request.app.state.workbench
    path, record = find_book(state, book_id)
    job = state.jobs.latest(book_id)
    with connect(path, read_only=True) as db:
        repo = BookRepository(db)
        record = repo.get_book(record.id)
        counts = repo.status_counts(record.id, include_dividers=False)
        terms = repo.list_glossary_terms(record.id)
        ocr = repo.ocr_progress(record.id) if record.source_type == SourceType.OCR else None
        usage = repo.usage(record.id)
    return {
        "book_id": book_id, "paragraph_count": sum(counts.values()), "counts": counts,
        "translated_count": counts[ParagraphStatus.DRAFTED] + counts[ParagraphStatus.POLISHED],
        "glossary_count": len(terms), "approved_count": sum(term.approved for term in terms),
        "prepared": record.brief_prepared, "profile": record.profile.model_dump(mode="json"),
        "job": job,
        "ocr": ocr.model_dump(mode="json") if ocr is not None else None,
        "cost_usd": float(usage.cost_usd), "cache_hit_rate": usage.cache_hit_rate,
    }


def _glossary_output(term, book_id):
    return term.model_dump(mode="json") | {"book_id": book_id}


@router.get("/api/books/{book_id}/glossary")
def list_glossary(book_id: str, request: Request):
    path, record = find_book(request.app.state.workbench, book_id)
    with connect(path, read_only=True) as db:
        terms = BookRepository(db).list_glossary_terms(record.id)
    return {
        "terms": [_glossary_output(term, book_id) for term in terms],
        "approved_count": sum(term.approved for term in terms),
    }


def _save_term(repo, term):
    if term.approved and not term.term_tgt.strip():
        raise HTTPException(422, "Provide a translation before approving a term")
    if any(
        other.id != term.id and (other.term_src, other.local_context) == (term.term_src, term.local_context)
        for other in repo.list_glossary_terms(term.book_id)
    ):
        raise HTTPException(409, "A glossary term already exists for this source and context")
    try:
        repo.save_term(term)
    except StorageError:
        raise HTTPException(409, "The glossary changed before the term could be saved") from None


@router.post("/api/books/{book_id}/glossary", status_code=201)
def create_term(book_id: str, request: Request, entry: TermCreate):
    state = request.app.state.workbench
    path, record = find_book(state, book_id)
    term = GlossaryTerm(book_id=record.id, **entry.model_dump())
    with state.jobs.writer(path), connect(path) as db:
        repo = BookRepository(db)
        with repo.atomic():
            _save_term(repo, term)
    return _glossary_output(term, book_id)


@router.patch("/api/books/{book_id}/glossary/{term_id}")
def patch_term(book_id: str, term_id: str, request: Request, patch: TermPatch):
    state = request.app.state.workbench
    path, record = find_book(state, book_id)
    with state.jobs.writer(path), connect(path) as db:
        repo = BookRepository(db)
        with repo.atomic():
            current = next((t for t in repo.list_glossary_terms(record.id) if t.id == term_id), None)
            if current is None:
                raise HTTPException(404, "Unknown glossary term")
            term = current.model_copy(update=patch.model_dump(exclude_none=True))
            _save_term(repo, term)
    return _glossary_output(term, book_id)


@router.post("/api/books/{book_id}/glossary/approve-all")
def approve_glossary(book_id: str, request: Request):
    state = request.app.state.workbench
    path, record = find_book(state, book_id)
    with state.jobs.writer(path), connect(path) as db:
        count = BookRepository(db).approve_glossary_terms(record.id, approve_all=True)
    return {"approved_count": count}


@router.post("/api/books/{book_id}/glossary/scan")
def scan_glossary(book_id: str, request: Request, options: TermScan | None = None):
    options = options or TermScan()
    state = request.app.state.workbench
    path, record = find_book(state, book_id)
    writer = state.jobs.writer(path) if options.add_pending else nullcontext()
    with writer, connect(path, read_only=not options.add_pending) as db:
        repo = BookRepository(db)
        candidates = scan_book_terms(repo, record.id, min_freq=options.min_freq, limit=options.limit)
        added = add_pending_terms(repo, record.id, candidates) if options.add_pending else 0
    return {"candidates": [asdict(candidate) for candidate in candidates], "added_count": added}


def _store_import(state, book_id, data, format, approve):
    path, record = find_book(state, book_id)
    entries = parse_glossary(data) if format is None else read_glossary(data, format)
    with state.jobs.writer(path), connect(path) as db:
        count = BookRepository(db).import_glossary_terms(record.id, entries, approve=approve)
    return {"imported_count": count}


@router.post("/api/books/{book_id}/glossary/import")
async def import_glossary(book_id: str, request: Request, approve: bool | None = None):
    state = request.app.state.workbench
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    format = None
    try:
        if content_type == "multipart/form-data":
            async with request.form() as form:
                upload = form.get("file")
                if not isinstance(upload, UploadFile):
                    raise HTTPException(422, "Upload a CSV or JSON glossary file")
                format = PurePath(upload.filename or "").suffix.lower().lstrip(".")
                data = await upload.read()
                requested = form.get("approve", False)
        else:
            data = await request.json()
            requested = False
            if isinstance(data, dict):
                requested = data.get("approve", False)
                data = data.get("terms")
        approved = approve if approve is not None else TypeAdapter(bool).validate_python(requested)
        return await run_in_threadpool(_store_import, state, book_id, data, format, approved)
    except ValueError:
        raise HTTPException(422, "Invalid CSV or JSON glossary data") from None


@router.get("/api/books/{book_id}/glossary/export")
def export_glossary(book_id: str, request: Request, format: Literal["csv", "json"] = "csv"):
    path, record = find_book(request.app.state.workbench, book_id)
    with connect(path, read_only=True) as db:
        data = write_glossary(BookRepository(db).list_glossary_terms(record.id), format)
    return Response(
        data, media_type="text/csv" if format == "csv" else "application/json",
        headers={"Content-Disposition": f'attachment; filename="glossary.{format}"'},
    )
