import json
import sqlite3
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from typbook.domain.errors import StorageError
from typbook.domain.models import (
    AssetRecord,
    BookProfile,
    BookRecord,
    BookUsage,
    ChapterRecord,
    CleanAuditRecord,
    GlossaryTerm,
    ParagraphRecord,
    ParagraphStatus,
    PresetName,
    SourceType,
    TranslationRunRecord,
)
from typbook.storage.ocr import OCRRepositoryMixin
from typbook.storage.translation import STATUS_FOR_COUNTS, TranslationRepositoryMixin

if TYPE_CHECKING:
    from typbook.parser.base import ParseResult

INSERT_BOOK = """INSERT INTO books
    (id,title,author,source_path,source_sha256,source_type,approved_title,
     source_language,target_language,profile,brief_prepared)
    VALUES (:id,:title,:author,:source_path,:source_sha256,:source_type,:approved_title,
            :source_language,:target_language,:profile,:brief_prepared)"""
INSERT_CHAPTER = """INSERT INTO chapters (id,book_id,position,title,title_tgt,summary)
    VALUES (:id,:book_id,:position,:title,:title_tgt,:summary)"""
INSERT_PARAGRAPH = """INSERT INTO paragraphs
    (id,chapter_id,position,source_text,role,page_start,page_end,batch_id,translation,status,preset,
     bboxes_json,note_refs_json,continues_from_prev,text_draft,text_polished,text_final,error_message,
     asset_sha256,meta_json)
    VALUES (:id,:chapter_id,:position,:source_text,:role,:page_start,:page_end,:batch_id,:translation,
            :status,:preset,:bboxes_json,:note_refs_json,:continues_from_prev,:text_draft,:text_polished,
            :text_final,:error_message,:asset_sha256,:meta_json)"""
INSERT_LOG = """INSERT INTO clean_audit_logs (id,book_id,rule,before_text,after_text,page,evidence_json)
    VALUES (:id,:book_id,:rule,:before_text,:after_text,:page,:evidence_json)"""
INSERT_ASSET = """INSERT INTO assets
    (book_id,sha256,mime_type,width,height,data,source_page,bbox_json)
    VALUES (:book_id,:sha256,:mime_type,:width,:height,:data,:source_page,:bbox_json)
    ON CONFLICT(book_id,sha256) DO NOTHING"""


class BookRepository(OCRRepositoryMixin, TranslationRepositoryMixin):
    """Each write method commits atomically. The caller owns the connection."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db

    @property
    def database_path(self) -> Path | None:
        """Return the main database file, or None for an in-memory repository."""
        for row in self.db.execute("PRAGMA database_list"):
            if row["name"] == "main" and row["file"]:
                return Path(row["file"])
        return None

    @contextmanager
    def atomic(self):
        """Nested repository writes share the outer commit or rollback."""
        if self.db.in_transaction:
            yield
        else:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                yield

    def _insert_book(self, book: BookRecord) -> None:
        values = book.model_dump()
        values["profile"] = book.profile.model_dump_json()
        self.db.execute(INSERT_BOOK, values)

    def create_book(self, book: BookRecord) -> BookRecord:
        with self.atomic():
            self._insert_book(book)
        return book

    def _insert_parsed_content(self, parsed: "ParseResult") -> None:
        self._insert_assets(parsed.book.id, parsed.assets)
        self.db.executemany(INSERT_CHAPTER, (c.model_dump() for c in parsed.chapters))
        self.db.executemany(INSERT_PARAGRAPH, (p.model_dump() for p in parsed.paragraphs))
        self.db.executemany(INSERT_LOG, (log.model_dump() for log in parsed.clean_logs))

    def _insert_assets(self, book_id: str, assets: Iterable[AssetRecord]) -> None:
        for asset in assets:
            if asset.book_id != book_id:
                raise StorageError("Asset belongs to another book")
            self.db.execute(INSERT_ASSET, asset.model_dump())

    def upsert_asset(self, asset: AssetRecord) -> None:
        with self.atomic():
            self._insert_assets(asset.book_id, (asset,))

    def _has_assets(self) -> bool:
        return self.db.execute("PRAGMA table_info(assets)").fetchone() is not None

    def get_asset(self, book_id: str, sha256: str) -> AssetRecord | None:
        if not self._has_assets():
            return None
        row = self.db.execute(
            "SELECT * FROM assets WHERE book_id=? AND sha256=?", (book_id, sha256)
        ).fetchone()
        return AssetRecord(**row) if row else None

    def list_book_assets(self, book_id: str) -> list[AssetRecord]:
        if not self._has_assets():
            return []
        rows = self.db.execute("SELECT * FROM assets WHERE book_id=? ORDER BY sha256", (book_id,))
        return [AssetRecord(**row) for row in rows]

    def save_parsed_book(self, parsed: "ParseResult", *, replace: bool = False) -> None:
        digest = parsed.book.source_sha256
        if not digest:
            raise StorageError("Parsed book is missing its source SHA256")
        try:
            with self.atomic():
                if replace:
                    self.db.execute("DELETE FROM books WHERE source_sha256=?", (digest,))
                elif self.db.execute("SELECT 1 FROM books WHERE source_sha256=?", (digest,)).fetchone():
                    raise StorageError(f"Source SHA256 {digest} already exists. Use --replace to overwrite.")
                self._insert_book(parsed.book)
                self._insert_parsed_content(parsed)
        except sqlite3.Error as exc:
            raise StorageError(str(exc)) from exc

    @staticmethod
    def _book(row: sqlite3.Row) -> BookRecord:
        values = dict(row)
        if values.pop("ocr_ingest_sha256", ""):
            values.setdefault("source_type", SourceType.OCR)
        values["profile"] = BookProfile.model_validate_json(row["profile"])
        return BookRecord(**values)

    def list_books(self) -> list[BookRecord]:
        return [self._book(row) for row in self.db.execute("SELECT * FROM books ORDER BY title,id")]

    def get_book(self, book_id: str) -> BookRecord:
        row = self.db.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if row is None:
            raise StorageError(f"Unknown book: {book_id}")
        return self._book(row)

    def update_book_metadata(
        self, book_id: str, *, title: str | None = None, author: str | None = None,
    ) -> BookRecord:
        if title is not None:
            title = title.strip()
            if not title:
                raise ValueError("Book title cannot be empty")
        with self.atomic():
            self.db.execute(
                "UPDATE books SET title=coalesce(?,title), author=coalesce(?,author) WHERE id=?",
                (title, author, book_id),
            )
            return self.get_book(book_id)

    def delete_book(self, book_id: str) -> None:
        with self.atomic():
            if not self.db.execute("DELETE FROM books WHERE id=?", (book_id,)).rowcount:
                raise StorageError(f"Unknown book: {book_id}")

    def add_chapters(self, chapters: Iterable[ChapterRecord]) -> None:
        with self.atomic():
            self.db.executemany(
                INSERT_CHAPTER,
                (c.model_dump() for c in chapters),
            )

    def chapters(self, book_id: str) -> list[ChapterRecord]:
        rows = self.db.execute(
            "SELECT * FROM chapters WHERE book_id=? ORDER BY position", (book_id,)
        )
        return [ChapterRecord(**row) for row in rows]

    def add_paragraphs(self, paragraphs: Iterable[ParagraphRecord]) -> None:
        with self.atomic():
            self.db.executemany(
                INSERT_PARAGRAPH,
                (p.model_dump() for p in paragraphs),
            )

    def paragraphs(
        self,
        chapter_id: str,
        *,
        status: ParagraphStatus | None = None,
    ) -> list[ParagraphRecord]:
        sql = "SELECT * FROM paragraphs WHERE chapter_id=?"
        params = [chapter_id]
        if status is not None:
            sql += " AND status=?"
            params.append(status)
        rows = self.db.execute(sql + " ORDER BY position", params)
        return [ParagraphRecord(**row) for row in rows]

    def update_translation(
        self, paragraph_id: str, translation: str, status: ParagraphStatus
    ) -> None:
        with self.atomic():
            # Preserve completed versions through the legacy status-only skip/failure path.
            final = "CASE WHEN :status IN ('failed','skipped') AND :value='' THEN text_final ELSE :value END"
            updated = self.db.execute(
                f"""UPDATE paragraphs SET translation={final}, text_final={final}, status=:status,
                   text_draft=CASE WHEN :status='drafted' THEN :value WHEN :status='pending' THEN ''
                                   ELSE text_draft END,
                   text_polished=CASE WHEN :status='polished' THEN :value
                                      WHEN :status IN ('skipped','failed') THEN text_polished ELSE '' END,
                   meta_json=CASE WHEN :status='pending' AND role='table'
                                    THEN json_remove(meta_json,'$.translated','$.draft') ELSE meta_json END
                   WHERE id=:id AND (:status != 'polished' OR status IN ('drafted','polished'))""",
                {"value": translation, "status": status, "id": paragraph_id},
            )
            if not updated.rowcount:
                raise StorageError(
                    f"Missing paragraph or missing draft before polish: {paragraph_id}"
                )

    def reset_paragraphs(
        self,
        *,
        chapter_id: str | None = None,
        paragraph_ids: Sequence[str] | None = None,
        preset: PresetName | None = None,
    ) -> int:
        """Clear translations. An explicit target preset is applied to the same selection."""
        if (chapter_id is None) == (paragraph_ids is None):
            raise ValueError("Choose one chapter or one list of paragraph IDs")
        sql = """UPDATE paragraphs SET translation='', text_final='', text_draft='', text_polished='',
                 error_message='', status='pending', preset=coalesce(?,preset),
                 meta_json=CASE WHEN role='table' THEN json_remove(meta_json,'$.translated','$.draft')
                                ELSE meta_json END"""
        with self.atomic():
            if chapter_id is not None:
                return self.db.execute(sql + " WHERE chapter_id=?", (preset, chapter_id)).rowcount
            ids = list(dict.fromkeys(paragraph_ids))
            count = self.db.execute(
                sql + " WHERE id IN (SELECT value FROM json_each(?))", (preset, json.dumps(ids))
            ).rowcount
            if count != len(ids):
                raise StorageError("Reset includes an unknown paragraph ID")
            return count

    def save_term(self, term: GlossaryTerm) -> None:
        with self.atomic():
            self.db.execute(
                """INSERT INTO glossary_terms (id,book_id,term_src,term_tgt,sort_key,approved,local_context)
                   VALUES (:id,:book_id,:term_src,:term_tgt,:sort_key,:approved,:local_context)
                   ON CONFLICT(id) DO UPDATE SET term_src=excluded.term_src, term_tgt=excluded.term_tgt,
                   sort_key=excluded.sort_key, approved=excluded.approved, local_context=excluded.local_context
                   WHERE glossary_terms.book_id=excluded.book_id""",
                term.model_dump(),
            )
            if not self.db.execute("SELECT changes()").fetchone()[0]:
                raise StorageError("Term ID already belongs to another book")

    def approved_terms(self, book_id: str) -> list[GlossaryTerm]:
        return self.list_glossary_terms(book_id, approved_only=True)

    def status_counts(
        self, book_id: str, *, include_dividers: bool = True,
    ) -> dict[ParagraphStatus, int]:
        counts = dict.fromkeys(ParagraphStatus, 0)
        for status, count in self.db.execute(
            f"""SELECT {STATUS_FOR_COUNTS} AS counted_status,count(*)
                FROM paragraphs p JOIN chapters c ON c.id=p.chapter_id
                WHERE c.book_id=? AND (? OR p.role<>'divider') GROUP BY counted_status""",
            (book_id, include_dividers),
        ):
            counts[ParagraphStatus(status)] = count
        return counts

    def record_run(self, run: TranslationRunRecord) -> None:
        values = run.model_dump(exclude={"cost_usd"})
        values["cost_nanousd"] = int(run.cost_usd.scaleb(9))
        with self.atomic():
            self.db.execute(
                """INSERT INTO translation_runs
                   (id,book_id,stage,model,preset,input_cache_hit_tokens,input_cache_miss_tokens,
                    input_cache_write_tokens,output_tokens,reasoning_tokens,cost_nanousd,book_prefix_sha256,
                    chapter_prefix_sha256,unpriced_model)
                   VALUES (:id,:book_id,:stage,:model,:preset,:input_cache_hit_tokens,:input_cache_miss_tokens,
                           :input_cache_write_tokens,:output_tokens,:reasoning_tokens,:cost_nanousd,:book_prefix_sha256,
                           :chapter_prefix_sha256,:unpriced_model)""",
                values,
            )

    def unpriced_models(self, book_id: str) -> list[str]:
        return [
            model for (model,) in self.db.execute(
                """SELECT DISTINCT unpriced_model FROM translation_runs
                   WHERE book_id=? AND unpriced_model IS NOT NULL ORDER BY unpriced_model""",
                (book_id,),
            )
        ]

    def usage(self, book_id: str) -> BookUsage:
        has_cache_writes = self.db.execute(
            "SELECT 1 FROM pragma_table_info('translation_runs') WHERE name='input_cache_write_tokens'"
        ).fetchone()
        cache_writes = "sum(input_cache_write_tokens)" if has_cache_writes else "0"
        hit, miss, written, output, cost = self.db.execute(
            f"""SELECT sum(input_cache_hit_tokens),sum(input_cache_miss_tokens),{cache_writes},
                      sum(output_tokens),sum(cost_nanousd) FROM translation_runs WHERE book_id=?""",
            (book_id,),
        ).fetchone()
        return BookUsage(
            input_cache_hit_tokens=hit or 0,
            input_cache_miss_tokens=miss or 0,
            input_cache_write_tokens=written or 0,
            output_tokens=output or 0,
            cost_usd=Decimal(cost or 0).scaleb(-9),
        )

    def log_cleaning(self, record: CleanAuditRecord) -> None:
        with self.atomic():
            self.db.execute(
                INSERT_LOG,
                record.model_dump(),
            )

    def cleaning_logs(self, book_id: str) -> list[CleanAuditRecord]:
        rows = self.db.execute(
            "SELECT * FROM clean_audit_logs WHERE book_id=? ORDER BY rowid", (book_id,)
        )
        return [CleanAuditRecord(**row) for row in rows]
