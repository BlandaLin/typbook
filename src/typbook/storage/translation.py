"""Translation-specific operations on the book repository's connection."""

import json

from typbook.domain.errors import StorageError
from typbook.domain.models import ChapterStats, GlossaryTerm, ParagraphStatus

# Match Python str.strip() for directly inserted captionless figure records.
_WHITESPACE = "char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)"
STATUS_FOR_COUNTS = (
    "CASE WHEN p.role='verbatim' OR "
    f"(p.role='figure' AND trim(p.source_text,{_WHITESPACE})='') "
    "THEN 'skipped' ELSE p.status END"
)


class TranslationRepositoryMixin:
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

    def upsert_glossary_terms(self, book_id, terms):
        with self.atomic():
            for term in terms:
                if term.book_id != book_id:
                    raise StorageError("Term belongs to another book")
                existing = self.db.execute(
                    """SELECT id FROM glossary_terms WHERE book_id=?
                    AND term_src=? AND local_context=?""",
                    (book_id, term.term_src, term.local_context),
                ).fetchone()
                if existing and existing["id"] != term.id:
                    if self.db.execute(
                        "SELECT 1 FROM glossary_terms WHERE id=?", (term.id,)
                    ).fetchone():
                        raise StorageError("Term ID conflicts with an existing glossary entry")
                    term = term.model_copy(update={"id": existing["id"]})
                self.save_term(term)

    def approve_glossary_terms(self, book_id, term_ids=None, approve_all=False):
        with self.atomic():
            if approve_all:
                return self.db.execute(
                    "UPDATE glossary_terms SET approved=1 WHERE book_id=?", (book_id,)
                ).rowcount
            ids = set(term_ids or ())
            count = self.db.execute(
                """UPDATE glossary_terms SET approved=1 WHERE book_id=?
                AND id IN (SELECT value FROM json_each(?))""",
                (book_id, json.dumps(sorted(ids))),
            ).rowcount
            if count != len(ids):
                raise StorageError("Unknown glossary ID for this book")
            return count

    def list_glossary_terms(self, book_id, approved_only=False):
        rows = self.db.execute(
            """SELECT * FROM glossary_terms WHERE book_id=? AND approved>=?
            ORDER BY sort_key,term_src,local_context""",
            (book_id, int(approved_only)),
        )
        return [GlossaryTerm(**row) for row in rows]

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
