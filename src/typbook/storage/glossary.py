"""Atomic glossary storage and UTF-8 interchange shared by the CLI and workbench."""

import csv
import io
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from typbook.domain.errors import StorageError
from typbook.domain.models import GlossaryTerm

GLOSSARY_FIELDS = ("term_src", "term_zh", "category", "note", "local_context", "sort_key", "approved")


@dataclass(frozen=True)
class GlossaryEntry:
    term_src: str
    term_zh: str
    local_context: str = ""
    category: str | None = None
    note: str | None = None
    sort_key: str | None = None


class GlossaryFormatError(ValueError):
    """The input is not a glossary document."""


def _entry(row: object) -> GlossaryEntry:
    if not isinstance(row, dict) or not all(isinstance(key, str) for key in row):
        raise ValueError("Expected a glossary object with named fields")
    fields = {key.strip().lower(): value for key, value in row.items()}

    def value(key):
        field = fields.get(key)
        if field is not None and not isinstance(field, str):
            raise ValueError(f"{key} must be text")
        return field

    source, target = value("term_src"), value("term_zh")
    if not source or not source.strip():
        raise ValueError("term_src is required")
    if target is None:
        target = value("term_tgt")
    if target is None:
        raise ValueError("term_zh or term_tgt is required")
    return GlossaryEntry(
        source, target, value("local_context") or "", value("category"), value("note"), value("sort_key"),
    )


def _parse_rows(rows: Iterable[object]) -> list[GlossaryEntry]:
    entries = []
    for index, row in enumerate(rows, 1):
        try:
            entries.append(_entry(row))
        except ValueError as exc:
            raise ValueError(f"Glossary entry {index}: {exc}") from exc
    return entries


def parse_glossary(rows: object) -> list[GlossaryEntry]:
    if not isinstance(rows, list):
        raise GlossaryFormatError("Expected a JSON array of glossary objects")
    return _parse_rows(rows)


def read_glossary(data: bytes, format: str) -> list[GlossaryEntry]:
    kind = format.lower()
    if kind == "json":
        return parse_glossary(json.loads(data.decode("utf-8-sig")))
    if kind != "csv":
        raise ValueError("Expected CSV or JSON glossary format")
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    try:
        columns = [name.strip().lower() for name in reader.fieldnames or ()]
        if len(columns) != len(set(columns)):
            raise ValueError("CSV glossary contains duplicate columns")
        if "term_src" not in columns or not ({"term_zh", "term_tgt"} & set(columns)):
            raise ValueError("CSV glossary requires term_src and term_zh (or term_tgt) columns")
        return _parse_rows(reader)
    except csv.Error as exc:
        raise ValueError(f"Invalid CSV: {exc}") from exc


def write_glossary(terms: Iterable[GlossaryTerm], format: str) -> bytes:
    return write_glossary_rows(
        ({
            "term_src": term.term_src, "term_zh": term.term_tgt, "category": term.category,
            "note": term.note, "local_context": term.local_context, "sort_key": term.sort_key,
            "approved": term.approved,
        } for term in terms),
        format, GLOSSARY_FIELDS,
    )


def write_glossary_rows(rows: Iterable[dict], format: str, fields: tuple[str, ...]) -> bytes:
    kind = format.lower()
    if kind == "json":
        return (json.dumps(list(rows), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if kind != "csv":
        raise ValueError("Expected CSV or JSON glossary format")
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


class GlossaryRepositoryMixin:
    def save_term(self, term: GlossaryTerm) -> None:
        target = term.term_tgt if term.term_tgt.strip() else ""
        if term.approved and not target:
            raise StorageError("An approved term requires a translation")
        with self.atomic():
            values = term.model_dump()
            values["term_tgt"] = target
            self.db.execute(
                """INSERT INTO glossary_terms
                   (id,book_id,term_src,term_tgt,sort_key,approved,local_context,category,note)
                   VALUES (:id,:book_id,:term_src,:term_tgt,:sort_key,:approved,:local_context,:category,:note)
                   ON CONFLICT(id) DO UPDATE SET term_src=excluded.term_src, term_tgt=excluded.term_tgt,
                   sort_key=excluded.sort_key, approved=excluded.approved, local_context=excluded.local_context,
                   category=excluded.category, note=excluded.note
                   WHERE glossary_terms.book_id=excluded.book_id""",
                values,
            )
            if not self.db.execute("SELECT changes()").fetchone()[0]:
                raise StorageError("Term ID already belongs to another book")

    def upsert_glossary_terms(self, book_id, terms):
        with self.atomic():
            for term in terms:
                if term.book_id != book_id:
                    raise StorageError("Term belongs to another book")
                existing = self.db.execute(
                    """SELECT id,category,note FROM glossary_terms WHERE book_id=?
                    AND term_src=? AND local_context=?""",
                    (book_id, term.term_src, term.local_context),
                ).fetchone()
                if existing:
                    if existing["id"] != term.id and self.db.execute(
                        "SELECT 1 FROM glossary_terms WHERE id=?", (term.id,)
                    ).fetchone():
                        raise StorageError("Term ID conflicts with an existing glossary entry")
                    term = term.model_copy(update={
                        "id": existing["id"], "category": term.category or existing["category"],
                        "note": term.note or existing["note"],
                    })
                self.save_term(term)

    def import_glossary_terms(
        self, book_id: str, entries: Iterable[GlossaryEntry], *, approve: bool = False,
    ) -> int:
        """Upsert by source and scope. An ordinary import preserves locked translations."""
        with self.atomic():
            self.get_book(book_id)
            existing = {(t.term_src, t.local_context): t for t in self.list_glossary_terms(book_id)}
            imported = set()
            for entry in entries:
                key = entry.term_src, entry.local_context
                current = existing.get(key)
                if approve and not entry.term_zh.strip():
                    raise ValueError(f"A translation is required to approve {entry.term_src!r}")
                target = entry.term_zh if entry.term_zh.strip() else (current.term_tgt if current else "")
                if current and current.approved and not approve and target != current.term_tgt:
                    continue
                values = {"term_tgt": target, "approved": approve or bool(current and current.approved)}
                for field in ("category", "note", "sort_key"):
                    if (value := getattr(entry, field)) is not None:
                        values[field] = value
                term = (
                    current.model_copy(update=values) if current else GlossaryTerm(
                        book_id=book_id, term_src=entry.term_src, local_context=entry.local_context, **values,
                    )
                )
                self.save_term(term)
                existing[key] = term
                imported.add(key)
            return len(imported)

    def approve_glossary_terms(self, book_id, term_ids=None, approve_all=False):
        with self.atomic():
            if approve_all:
                return self.db.execute(
                    "UPDATE glossary_terms SET approved=1 WHERE book_id=? AND term_tgt<>''", (book_id,),
                ).rowcount
            ids = set(term_ids or ())
            count = self.db.execute(
                """UPDATE glossary_terms SET approved=1 WHERE book_id=? AND term_tgt<>''
                AND id IN (SELECT value FROM json_each(?))""",
                (book_id, json.dumps(sorted(ids))),
            ).rowcount
            if count != len(ids):
                raise StorageError("Glossary approval includes an unknown ID or an untranslated term")
            return count

    def list_glossary_terms(self, book_id, approved_only=False):
        rows = self.db.execute(
            """SELECT * FROM glossary_terms WHERE book_id=? AND approved>=?
            ORDER BY sort_key,term_src,local_context""",
            (book_id, int(approved_only)),
        )
        return [GlossaryTerm(**row) for row in rows]

    def approved_terms(self, book_id: str) -> list[GlossaryTerm]:
        return self.list_glossary_terms(book_id, approved_only=True)

    def glossary_scan_sources(self, book_id: str) -> Iterator[tuple[str, bool]]:
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(paragraphs)")}
        texts = [column for column in ("text_draft", "text_final", "translation") if column in columns]
        has_translation = " OR ".join(f"trim(p.{column})<>''" for column in texts)
        rows = self.db.execute(
            f"""SELECT p.source_text, ({has_translation or '0'}) FROM paragraphs p
            JOIN chapters c ON c.id=p.chapter_id
            WHERE c.book_id=? AND p.status<>'skipped' AND p.role NOT IN ('reference','verbatim','divider')
            ORDER BY c.position,p.position""",
            (book_id,),
        )
        for source, translated in rows:
            yield source, bool(translated)
