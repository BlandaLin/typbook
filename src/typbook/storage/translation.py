"""Translation-specific operations on the book repository's connection."""

import json

from typbook.domain.errors import StorageError
from typbook.domain.languages import (
    language_key,
    normalize_source_language,
    normalize_target_language,
)
from typbook.domain.models import ChapterStats, ParagraphRole, ParagraphStatus

# Match Python str.strip() for directly inserted captionless figure records.
_WHITESPACE = "char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)"
STATUS_FOR_COUNTS = (
    "CASE WHEN p.role='verbatim' OR "
    f"(p.role='figure' AND trim(p.source_text,{_WHITESPACE})='') "
    "THEN 'skipped' ELSE p.status END"
)


class TranslationRepositoryMixin:
    def set_translation_languages(self, book_id, *, source=None, target=None):
        with self.atomic():
            book = self.get_book(book_id)
            src = normalize_source_language(source) if source is not None else book.source_language
            tgt = normalize_target_language(target) if target is not None else book.target_language
            if (src, tgt) == (book.source_language, book.target_language):
                return
            if (language_key(src), language_key(tgt, target=True)) != (
                language_key(book.source_language), language_key(book.target_language, target=True),
            ):
                translated = self.db.execute(
                    """SELECT EXISTS(SELECT 1 FROM chapters WHERE book_id=? AND (title_tgt<>'' OR summary<>''))
                       OR EXISTS(SELECT 1 FROM glossary_terms WHERE book_id=? AND term_tgt<>'')
                       OR EXISTS(SELECT 1 FROM paragraphs p JOIN chapters c ON c.id=p.chapter_id
                           WHERE c.book_id=? AND (p.translation<>'' OR p.text_final<>''
                           OR p.text_draft<>'' OR p.text_polished<>''))""",
                    (book_id, book_id, book_id),
                ).fetchone()[0]
                if translated or book.brief_prepared or book.approved_title:
                    raise ValueError("This edition contains translated material. Parse into a new database "
                                     "for a different language pair.")
            self.db.execute(
                "UPDATE books SET source_language=?,target_language=? WHERE id=?", (src, tgt, book_id),
            )

    def list_chapter_stats(self, book_id, *, include_dividers=True):
        role_filter = "" if include_dividers else " AND p.role<>'divider'"
        counts = ", ".join(
            f"count(CASE WHEN {STATUS_FOR_COUNTS}='{s.value}'{role_filter} THEN 1 END) AS {s.value}"
            for s in ParagraphStatus
        )
        rows = self.db.execute(
            f"""
            SELECT row_number() OVER (ORDER BY c.position) AS seq_index,
                   c.id AS chapter_id, c.title AS title_src, min(p.page_start) AS page_start,
                   max(coalesce(p.page_end,p.page_start)) AS page_end, count(p.id) AS paragraph_count,
                   coalesce(sum(length(p.source_text)),0) AS char_count, {counts}
            FROM chapters c LEFT JOIN paragraphs p ON p.chapter_id=c.id
            WHERE c.book_id=? GROUP BY c.id ORDER BY c.position""",
            (book_id,),
        )
        return [ChapterStats(**row) for row in rows]

    def ordered_paragraph_ids(self, book_id):
        return [
            r[0]
            for r in self.db.execute(
                """
            SELECT p.id FROM paragraphs p JOIN chapters c ON p.chapter_id=c.id
            WHERE c.book_id=? ORDER BY c.position,p.position""",
                (book_id,),
            )
        ]

    def paragraph_browse_rows(
        self, book_id: str, *, chapter_id: str | None = None,
        role: ParagraphRole | None = None, status: ParagraphStatus | None = None,
    ):
        """Read the browse projection in chapter order without building full paragraph models."""
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(paragraphs)")}
        versions = ", ".join(
            f"CASE WHEN trim(p.{name},{_WHITESPACE})<>'' THEN p.{name} END"
            for name in ("text_final", "text_polished", "text_draft", "translation") if name in columns
        )
        asset = "p.asset_sha256" if "asset_sha256" in columns else "NULL AS asset_sha256"
        sql = f"""WITH ordered_chapters AS (
                     SELECT id, position, row_number() OVER (ORDER BY position) AS chapter_seq
                     FROM chapters WHERE book_id=?
                 )
                 SELECT p.id, p.chapter_id, c.chapter_seq, p.role, p.status, p.source_text,
                        coalesce({versions}, '') AS text_final, {asset}, p.page_start, p.page_end
                 FROM ordered_chapters c JOIN paragraphs p ON p.chapter_id=c.id WHERE 1=1"""
        params = [book_id]
        for column, value in (("chapter_id", chapter_id), ("role", role), ("status", status)):
            if value is not None:
                sql += f" AND p.{column}=?"
                params.append(value)
        return self.db.execute(sql + " ORDER BY c.position, p.position", params)

    def selected_chapters(self, book_id, chapter_seq_indices=None):
        chapters = self.chapters(book_id)
        if chapter_seq_indices is None:
            return chapters
        indices = set(chapter_seq_indices)
        if indices - set(range(1, len(chapters) + 1)):
            raise StorageError("Unknown chapter sequence number")
        return [c for i, c in enumerate(chapters, 1) if i in indices]

    def set_chapter_skipped(self, book_id, chapter_seq_indices, skipped=True):
        with self.atomic():
            chapters = self.selected_chapters(book_id, chapter_seq_indices)
            for chapter in chapters:
                if skipped:
                    self.db.execute(
                        "UPDATE paragraphs SET status='skipped' WHERE chapter_id=?", (chapter.id,)
                    )
                else:
                    self.db.execute(
                        """UPDATE paragraphs SET error_message='', status=CASE
                        WHEN text_polished<>'' THEN 'polished' WHEN text_draft<>'' THEN 'drafted'
                        ELSE 'pending' END WHERE chapter_id=? AND status='skipped'""",
                        (chapter.id,),
                    )

    def _update_one(self, sql, params):
        with self.atomic():
            if self.db.execute(sql, params).rowcount != 1:
                raise StorageError("Unknown record or translation state changed")

    def update_book_profile(self, book_id, profile, translated_title=None, *, prepared=False):
        self._update_one(
            "UPDATE books SET profile=?, brief_prepared=?, approved_title=coalesce(?,approved_title) WHERE id=?",
            (profile.model_dump_json(), prepared, translated_title, book_id),
        )

    def update_chapter_summary(self, chapter_id, summary_tgt):
        self._update_one("UPDATE chapters SET summary=? WHERE id=?", (summary_tgt, chapter_id))

    def save_chapter_title(self, chapter_id, title_tgt, *, previous_title=""):
        with self.atomic():
            self.db.execute(
                "UPDATE chapters SET title_tgt=? WHERE id=? AND title_tgt=?",
                (title_tgt, chapter_id, previous_title),
            )

    def save_draft_result(self, paragraph_id, text_draft, text_final, *, preset=None, meta_json=None):
        self._update_one(
            """UPDATE paragraphs SET text_draft=?,translation=?,text_final=?,text_polished='',
            status='drafted',error_message='',preset=coalesce(?,preset),meta_json=coalesce(?,meta_json)
            WHERE id=? AND status='pending'""",
            (text_draft, text_final, text_final, preset, meta_json, paragraph_id),
        )

    def save_polish_result(self, paragraph_id, text_polished, text_final, *, preset=None, meta_json=None):
        self._update_one(
            """UPDATE paragraphs SET text_polished=?,translation=?,text_final=?,
            status='polished',error_message='',preset=coalesce(?,preset),meta_json=coalesce(?,meta_json)
            WHERE id=? AND status='drafted' AND text_draft<>''""",
            (text_polished, text_final, text_final, preset, meta_json, paragraph_id),
        )

    def save_memory_result(self, paragraph_id, translation, *, preset):
        """A reused final translation is complete even when a literary run is resumed."""
        self._update_one(
            """UPDATE paragraphs SET text_draft=?,text_polished=?,text_final=?,translation=?,
            status='polished',error_message='',preset=? WHERE id=? AND status='pending'""",
            (translation, translation, translation, translation, preset, paragraph_id),
        )

    def mark_paragraph_failed(self, paragraph_id, error_message, *, expected_status=None):
        self._update_one(
            """UPDATE paragraphs SET status='failed',error_message=?
            WHERE id=? AND status IN ('pending','drafted') AND status=coalesce(?,status)""",
            (error_message, paragraph_id, expected_status),
        )

    def queue_for_polish(
        self,
        book_id,
        chapter_seq_indices=None,
        paragraph_ids=None,
        *,
        retry_failed=False,
        exclude_role=None,
    ):
        chapters = self.selected_chapters(book_id, chapter_seq_indices)
        ids = None if paragraph_ids is None else json.dumps(list(paragraph_ids))
        with self.atomic():
            return self.db.execute(
                """UPDATE paragraphs SET status=CASE WHEN text_draft<>'' THEN 'drafted'
                ELSE 'pending' END, error_message='' WHERE chapter_id IN (SELECT value FROM json_each(?))
                AND (? IS NULL OR id IN (SELECT value FROM json_each(?)))
                AND role <> 'divider' AND role <> coalesce(?, '')
                AND ((status='pending' AND text_draft<>'') OR (status='failed' AND ?))""",
                (json.dumps([c.id for c in chapters]), ids, ids, exclude_role, retry_failed),
            ).rowcount
