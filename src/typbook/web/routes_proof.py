"""Audit, inspect and manually correct paragraphs stored in the book IR."""

import json
from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, PositiveInt

from typbook.domain.models import ParagraphRecord, ParagraphRole, ParagraphStatus
from typbook.domain.tables import TableGrid, load_table_meta
from typbook.parser.markdown_elements import pipe_grid, starts_table
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.translator.audit import (
    RULE_CODES,
    AuditSeverity,
    audit_book,
    requeue_audited_paragraphs,
    validate_requeue_codes,
)
from typbook.web.book_catalog import find_book
from typbook.web.book_export import router as export_router
from typbook.web.book_preview import router as preview_router
from typbook.web.routes_consistency import router as consistency_router

router = APIRouter()
router.include_router(export_router)
router.include_router(preview_router)
router.include_router(consistency_router)
ChapterIndex = Annotated[int, Query(gt=0)]


class TableTranslation(BaseModel):
    headers: list[str]
    rows: list[list[str]]
    caption: str = ""


class ParagraphEdit(BaseModel):
    translation: str | None = None
    table: TableTranslation | None = None


class RequeueOptions(BaseModel):
    paragraph_ids: list[str] | None = None
    codes: list[str] | None = None
    min_severity: AuditSeverity = AuditSeverity.HIGH
    chapters: list[PositiveInt] | None = None


def _paragraph(repo, book_id, para_id):
    row = repo.db.execute(
        """SELECT p.* FROM paragraphs p JOIN chapters c ON c.id=p.chapter_id
           WHERE c.book_id=? AND p.id=?""",
        (book_id, para_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Paragraph not found")
    return ParagraphRecord(**row)


def _details(paragraph):
    return {
        **paragraph.model_dump(exclude={"error_message"}),
        "metadata": load_table_meta(paragraph.meta_json),
        "editable": paragraph.role not in {ParagraphRole.DIVIDER, ParagraphRole.VERBATIM},
    }


def _browse_excerpt(text: str, needle: str) -> str:
    text = " ".join(text.split())
    if len(text) <= 120 or not needle:
        return text[:120]
    folded = text.casefold()
    start = folded.find(needle)
    if start < 0:
        return text[:120]
    end = start + len(needle)
    if len(folded) != len(text):
        offsets = [index for index, char in enumerate(text) for _ in char.casefold()]
        start, end = offsets[start], offsets[end - 1] + 1
    if end <= 120:
        return text[:120]
    origin = max(0, start - min(24, max(0, 119 - (end - start))))
    return "…" + text[origin:origin + 119] if origin else text[:120]


@router.get("/api/books/{book_id}/paragraphs")
def paragraphs(
    request: Request, book_id: str, chapter: ChapterIndex | None = None,
    role: ParagraphRole | None = None, q: str | None = None, status: ParagraphStatus | None = None,
):
    path, book = find_book(request.app.state.workbench, book_id)
    needle = (q or "").strip().casefold()
    excerpt_needle = " ".join(needle.split())
    items = []
    with connect(path, read_only=True) as connection:
        repo = BookRepository(connection)
        chapter_id = None if chapter is None else repo.selected_chapters(book.id, [chapter])[0].id
        for row in repo.paragraph_browse_rows(book.id, chapter_id=chapter_id, role=role, status=status):
            source, target = row["source_text"], row["text_final"]
            if needle and needle not in source.casefold() and needle not in target.casefold():
                continue
            item = dict(row)
            item["source_excerpt"] = _browse_excerpt(item.pop("source_text"), excerpt_needle)
            item["target_excerpt"] = _browse_excerpt(item.pop("text_final"), excerpt_needle)
            items.append(item)
    return {"paragraphs": items}


@router.get("/api/books/{book_id}/paragraphs/{para_id}")
def paragraph_detail(request: Request, book_id: str, para_id: str):
    path, book = find_book(request.app.state.workbench, book_id)
    with connect(path, read_only=True) as connection:
        return _details(_paragraph(BookRepository(connection), book.id, para_id))


def _markdown_table(translation):
    lines = (translation or "").strip().splitlines()
    for index in range(len(lines)):
        if starts_table(lines, index):
            return pipe_grid(lines, index, len(lines), "\n".join(lines[:index]).strip())
    return None


def _edit_values(paragraph, options):
    if paragraph.role in {ParagraphRole.DIVIDER, ParagraphRole.VERBATIM}:
        raise HTTPException(422, "This source element is preserved verbatim")
    if paragraph.role == ParagraphRole.TABLE:
        meta = load_table_meta(paragraph.meta_json)
        original = TableGrid.from_mapping(meta)
        grid = (TableGrid.from_mapping(options.table.model_dump()) if options.table is not None
                else _markdown_table(options.translation))
        if original is None or grid is None or not original.same_shape(grid):
            raise HTTPException(422, "The edited table must match the source rows and columns")
        meta["translated"] = grid.to_dict()
        return grid.to_markdown(), json.dumps(meta, ensure_ascii=False)
    if options.translation is None or options.table is not None:
        raise HTTPException(422, "Provide a translation for this paragraph")
    translation = options.translation if options.translation.strip() else ""
    if not translation and paragraph.role != ParagraphRole.FIGURE:
        raise HTTPException(422, "The translation is empty. Requeue this paragraph to clear it.")
    return translation, paragraph.meta_json


@router.patch("/api/books/{book_id}/paragraphs/{para_id}")
def edit_paragraph(request: Request, book_id: str, para_id: str, options: ParagraphEdit):
    state = request.app.state.workbench
    path, book = find_book(state, book_id)
    with state.jobs.writer(path), connect(path) as connection:
        repo = BookRepository(connection)
        with repo.atomic():
            paragraph = _paragraph(repo, book.id, para_id)
            translation, metadata = _edit_values(paragraph, options)
            status = ParagraphStatus.POLISHED if translation else ParagraphStatus.PENDING
            if paragraph.status == ParagraphStatus.SKIPPED:
                status = paragraph.status
            repo.db.execute(
                """UPDATE paragraphs SET translation=?,text_final=?,text_polished=?,
                   text_draft=CASE WHEN ?='' THEN '' ELSE text_draft END,
                   status=?,error_message='',meta_json=? WHERE id=?""",
                (translation, translation, translation, translation, status, metadata, paragraph.id),
            )
            updated = _details(_paragraph(repo, book.id, para_id))
        state.catalog.invalidate(path)
        return updated


@router.get("/api/books/{book_id}/audit")
def audit(
    request: Request, book_id: str, chapters: Annotated[list[PositiveInt] | None, Query()] = None,
):
    path, book = find_book(request.app.state.workbench, book_id)
    with connect(path, read_only=True) as connection:
        repo = BookRepository(connection)
        repo.selected_chapters(book.id, chapters)
        report = audit_book(repo, book.id, chapter_seqs=chapters)
        rows = {}
        for issue in report.issues:
            para_id = issue.paragraph_id
            if para_id is not None and para_id not in rows:
                rows[para_id] = _paragraph(repo, book.id, para_id)
        issues = []
        by_code = {code: [] for code in RULE_CODES}
        by_severity = {severity: [] for severity in AuditSeverity}
        for issue in report.issues:
            paragraph = rows.get(issue.paragraph_id)
            item = {
                **asdict(issue), "role": paragraph.role if paragraph else None,
                "asset_sha256": paragraph.asset_sha256 if paragraph else None,
                "meta_json": paragraph.meta_json if paragraph else None,
            }
            issues.append(item)
            by_code[issue.code].append(item)
            by_severity[issue.severity].append(item)
    return {
        "book_id": book_id, "chapters_checked": report.chapters_checked,
        "paragraphs_checked": report.paragraphs_checked, "titles_checked": report.titles_checked,
        "issues": issues, "by_code": by_code, "by_severity": by_severity,
    }


@router.post("/api/books/{book_id}/requeue")
def requeue(request: Request, book_id: str, options: RequeueOptions):
    state = request.app.state.workbench
    path, book = find_book(state, book_id)
    if options.paragraph_ids is not None and options.codes is not None:
        raise HTTPException(422, "Select paragraph IDs or audit rule codes")
    codes = None
    if options.codes is not None:
        codes = {code.strip() for value in options.codes for code in value.split(",")}
        try:
            validate_requeue_codes(codes)
        except ValueError as exc:
            raise HTTPException(422, {"message": "Unknown audit rule", "codes": RULE_CODES}) from exc
    with state.jobs.writer(path), connect(path) as connection:
        repo = BookRepository(connection)
        with repo.atomic():
            chapters = repo.selected_chapters(book.id, options.chapters)
            if options.paragraph_ids is None:
                report = audit_book(repo, book.id, chapter_seqs=options.chapters)
                ids = requeue_audited_paragraphs(repo, report, options.min_severity, codes=codes)
            else:
                ids = list(dict.fromkeys(options.paragraph_ids))
                chapter_ids = {chapter.id for chapter in chapters}
                if any(_paragraph(repo, book.id, pid).chapter_id not in chapter_ids for pid in ids):
                    raise HTTPException(422, "A paragraph is outside the selected chapters")
                if ids:
                    repo.reset_paragraphs(paragraph_ids=ids)
        state.catalog.invalidate(path)
    return {"paragraph_ids": ids, "requeued": len(ids)}
