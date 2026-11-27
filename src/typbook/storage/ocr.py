"""OCR page checkpoints and transactional imports into the book IR."""

import json
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

from typbook.domain.errors import StorageError
from typbook.domain.models import (
    AssetRecord,
    BookRecord,
    OCRPageRecord,
    OCRPageStatus,
    OCRProgress,
    SourceType,
)

if TYPE_CHECKING:
    from typbook.parser.base import ParseResult


def _content_digest(parsed: "ParseResult") -> str:
    positions = {c.id: c.position for c in parsed.chapters}
    chapters = [(c.position, c.title) for c in parsed.chapters]
    paragraphs = [
        (
            positions[p.chapter_id], p.position, p.source_text, p.role, p.page_start, p.page_end,
            p.bboxes_json, p.note_refs_json, p.continues_from_prev,
            *((p.asset_sha256, p.meta_json) if p.asset_sha256 or p.meta_json else ()),
        )
        for p in parsed.paragraphs
    ]
    logs = [
        (log.rule, log.before_text, log.after_text, log.page, log.evidence_json)
        for log in parsed.clean_logs
    ]
    content = [chapters, paragraphs, logs]
    if parsed.assets:
        content.append(sorted({asset.sha256 for asset in parsed.assets}))
    return sha256(json.dumps(content).encode()).hexdigest()


def _ocr_records(parsed: "ParseResult") -> "ParseResult":
    # A translation already in flight may still hold identifiers from the older corpus.
    chapter_ids = {chapter.id: uuid4().hex for chapter in parsed.chapters}
    chapters = tuple(
        chapter.model_copy(update={"id": chapter_ids[chapter.id]}) for chapter in parsed.chapters
    )
    paragraphs = tuple(
        paragraph.model_copy(update={
            "id": uuid4().hex, "chapter_id": chapter_ids[paragraph.chapter_id],
        })
        for paragraph in parsed.paragraphs
    )
    logs = tuple(log.model_copy(update={"id": f"ocr:{log.id}"}) for log in parsed.clean_logs)
    return replace(parsed, chapters=chapters, paragraphs=paragraphs, clean_logs=logs)


class OCRRepositoryMixin:
    def _has_ocr_pages(self) -> bool:
        # Dry runs can inspect databases that have not yet been migrated.
        return self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ocr_pages'"
        ).fetchone() is not None

    def find_book_by_source_sha256(self, digest: str) -> BookRecord | None:
        if not digest:
            return None
        row = self.db.execute(
            "SELECT * FROM books WHERE source_sha256=?", (digest,)
        ).fetchone()
        return self._book(row) if row is not None else None

    def get_or_create_ocr_book(self, book: BookRecord) -> BookRecord:
        if not book.source_sha256:
            raise StorageError("OCR book is missing its source SHA256")
        with self.atomic():
            existing = self.find_book_by_source_sha256(book.source_sha256)
            if existing is not None:
                return existing
            book = book.model_copy(update={"source_type": SourceType.OCR})
            self._insert_book(book)
        return book

    def ocr_page_numbers(self, book_id: str, status: OCRPageStatus) -> set[int]:
        if not self._has_ocr_pages():
            return set()
        rows = self.db.execute(
            "SELECT page_num FROM ocr_pages WHERE book_id=? AND status=?", (book_id, status)
        )
        return {r[0] for r in rows}

    def ocr_page_status(self, book_id: str, page_num: int) -> OCRPageStatus | None:
        if not self._has_ocr_pages():
            return None
        row = self.db.execute(
            "SELECT status FROM ocr_pages WHERE book_id=? AND page_num=?", (book_id, page_num)
        ).fetchone()
        return OCRPageStatus(row[0]) if row is not None else None

    def upsert_ocr_page(
        self, page: OCRPageRecord, *, preserve_done: bool = False,
        assets: tuple[AssetRecord, ...] = (),
    ) -> bool:
        values = page.model_dump(mode="json", exclude={"cost_usd"})
        values["cost_nanousd"] = int(page.cost_usd.scaleb(9))
        values["preserve_done"] = preserve_done
        with self.atomic():
            changed = bool(self.db.execute(
                """INSERT INTO ocr_pages
                       (id,book_id,page_num,image_sha256,raw_markdown,cleaned_markdown,asset_markdown,status,
                        model,input_tokens,output_tokens,cost_nanousd,error_message,updated_at)
                   VALUES
                       (:id,:book_id,:page_num,:image_sha256,:raw_markdown,:cleaned_markdown,:asset_markdown,:status,
                        :model,:input_tokens,:output_tokens,:cost_nanousd,:error_message,:updated_at)
                   ON CONFLICT(book_id,page_num) DO UPDATE SET
                       image_sha256=excluded.image_sha256, raw_markdown=excluded.raw_markdown,
                       cleaned_markdown=excluded.cleaned_markdown, asset_markdown=excluded.asset_markdown,
                       status=excluded.status,
                       model=excluded.model, input_tokens=excluded.input_tokens,
                       output_tokens=excluded.output_tokens, cost_nanousd=excluded.cost_nanousd,
                       error_message=excluded.error_message, updated_at=excluded.updated_at
                   WHERE NOT :preserve_done OR ocr_pages.status<>'done'""",
                values,
            ).rowcount)
            if changed:
                self._insert_assets(page.book_id, assets)
            return changed

    def ocr_progress(self, book_id: str, *, total_pages: int | None = None) -> OCRProgress:
        """Include unattempted pages when the full PDF page count is known."""
        if not self._has_ocr_pages():
            return OCRProgress(pending=total_pages or 0)
        done, failed, pending, input_tokens, output_tokens, cost = self.db.execute(
            """SELECT count(CASE WHEN status='done' THEN 1 END),
                      count(CASE WHEN status='failed' THEN 1 END),
                      count(CASE WHEN status='pending' THEN 1 END),
                      coalesce(sum(input_tokens),0), coalesce(sum(output_tokens),0),
                      coalesce(sum(cost_nanousd),0)
               FROM ocr_pages WHERE book_id=?""",
            (book_id,),
        ).fetchone()
        if total_pages is not None:
            pending = max(pending, total_pages - done - failed)
        return OCRProgress(
            done=done, failed=failed, pending=pending, input_tokens=input_tokens,
            output_tokens=output_tokens, cost_usd=Decimal(cost).scaleb(-9),
        )

    def done_ocr_pages(self, book_id: str) -> list[OCRPageRecord]:
        if not self._has_ocr_pages():
            return []
        pages = []
        for row in self.db.execute(
            "SELECT * FROM ocr_pages WHERE book_id=? AND status='done' ORDER BY page_num",
            (book_id,),
        ):
            values = dict(row)
            values["cost_usd"] = Decimal(values.pop("cost_nanousd")).scaleb(-9)
            pages.append(OCRPageRecord(**values))
        return pages

    def save_ocr_parse(self, parsed: "ParseResult") -> bool:
        book_id = parsed.book.id
        digest = _content_digest(parsed)
        with self.atomic():
            row = self.db.execute(
                """SELECT ocr_ingest_sha256, brief_prepared,
                          EXISTS(SELECT 1 FROM chapters WHERE book_id=:book) AS has_chapters,
                          EXISTS(SELECT 1 FROM chapters WHERE book_id=:book AND summary<>'')
                              AS has_summaries,
                          EXISTS(SELECT 1 FROM translation_runs WHERE book_id=:book) AS has_runs,
                          EXISTS(
                              SELECT 1 FROM paragraphs p JOIN chapters c ON c.id=p.chapter_id
                              WHERE c.book_id=:book AND (p.status<>'pending' OR p.text_final<>'')
                          ) AS has_translations
                   FROM books WHERE id=:book""",
                {"book": book_id},
            ).fetchone()
            if row is None:
                raise StorageError(f"Unknown book: {book_id}")
            if row["ocr_ingest_sha256"] == digest:
                return False
            if row["has_chapters"] and not row["ocr_ingest_sha256"]:
                raise StorageError("Existing native IR was kept. Use --no-ingest to keep OCR separately.")
            if any(row[k] for k in ("brief_prepared", "has_summaries", "has_runs", "has_translations")):
                raise StorageError("Existing translation work was kept. Export the updated OCR Markdown separately.")
            self.db.execute("DELETE FROM chapters WHERE book_id=?", (book_id,))
            self.db.execute(
                "DELETE FROM clean_audit_logs WHERE book_id=? AND id GLOB 'ocr:*'", (book_id,)
            )
            self._insert_parsed_content(_ocr_records(parsed))
            self.db.execute(
                "UPDATE books SET ocr_ingest_sha256=?, source_type=? WHERE id=?",
                (digest, SourceType.OCR, book_id),
            )
        return True
