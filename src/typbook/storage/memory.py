"""Local, cross-book glossary and translation-memory database."""

import os
import sqlite3
import time
from collections import defaultdict
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from typbook.domain.errors import StorageError
from typbook.domain.languages import language_key
from typbook.domain.models import GlossaryTerm
from typbook.storage.memory_tm import TM_ROLES, TM_SCHEMA, TranslationMemoryMixin
from typbook.translator.memory_match import hamming_distance

__all__ = ["TM_ROLES", "MemoryStore"]

_GLOSSARY_SCHEMA = """
CREATE TABLE IF NOT EXISTS series_glossaries (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, description TEXT NOT NULL,
    source_language TEXT NOT NULL, target_language TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS series_terms (
    series_id INTEGER NOT NULL REFERENCES series_glossaries(id) ON DELETE CASCADE,
    term_src TEXT NOT NULL, term_tgt TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', source_book TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (series_id, term_src)
) WITHOUT ROWID;
"""
_SERIES_SUMMARY = """
SELECT s.*, (SELECT count(*) FROM series_terms WHERE series_id=s.id) AS term_count,
    (SELECT count(*) FROM tm_entries WHERE series_id=s.id OR
        (s.name='default' AND series_id IS NULL)) AS tm_count FROM series_glossaries s
"""


def _series_name(name):
    if name is None:
        return "default"
    if not name.strip():
        raise ValueError("Series name must contain text")
    return name.strip()


def _series_languages(row):
    return (language_key(row["source_language"]), language_key(row["target_language"], target=True))


def _series_info(row):
    source, target = _series_languages(row)
    return {**row, "source_language": source, "target_language": target}


def _enable_wal(db):
    # Simultaneous first opens can collide on SQLite's journal-mode lock upgrade,
    # which returns BUSY immediately even with a configured busy timeout.
    deadline = time.monotonic() + 15
    while True:
        try:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise StorageError("SQLite WAL mode is unavailable for translation memory")
            return
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


class MemoryStore(TranslationMemoryMixin):
    def __init__(self, memory_db: Path | str | None = None):
        path = Path(memory_db or os.getenv("TYPBOOK_MEMORY_DB") or "~/.typbook/memory.db").expanduser()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path, timeout=15)
        except (OSError, sqlite3.Error) as exc:
            raise StorageError(str(exc)) from exc
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            _enable_wal(self.db)
            self.db.create_function("hamming_distance", 2, hamming_distance, deterministic=True)
            self.db.create_function("source_key", 1, language_key, deterministic=True)
            self.db.create_function("target_key", 1, partial(language_key, target=True), deterministic=True)
            if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='tm_gram_index'").fetchone():
                self.db.executescript("BEGIN IMMEDIATE;\n" + _GLOSSARY_SCHEMA + TM_SCHEMA + "COMMIT;")
        except (StorageError, sqlite3.Error) as exc:
            self.db.close()
            raise StorageError(str(exc)) from exc

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()
        if isinstance(exc, sqlite3.Error):
            raise StorageError(str(exc)) from exc

    def close(self):
        self.db.close()

    @contextmanager
    def _transaction(self):
        if self.db.in_transaction:
            yield
        else:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                yield

    def list_series(self) -> list[dict]:
        return [_series_info(row) for row in self.db.execute(_SERIES_SUMMARY + " ORDER BY name")]

    def _get_series(self, name):
        row = self.db.execute(
            "SELECT * FROM series_glossaries WHERE name=?", (_series_name(name),),
        ).fetchone()
        if row is None:
            raise ValueError(f"Unknown series: {name}")
        return row

    def _ensure_series(self, name, description, source_language, target_language, *, for_tm=False):
        if not source_language.strip() or not target_language.strip():
            raise ValueError("Source and target languages are required")
        source_language = language_key(source_language)
        target_language = language_key(target_language, target=True)
        self.db.execute(
            """INSERT INTO series_glossaries(name,description,source_language,target_language)
            VALUES (?,?,?,?) ON CONFLICT(name) DO NOTHING""",
            (_series_name(name), description, source_language, target_language),
        )
        row = self._get_series(name)
        # The unscoped TM partitions by language pair within a single default namespace.
        if not for_tm or row["name"] != "default":
            self._check_languages(row, source_language, target_language)
        return row

    @staticmethod
    def _check_languages(row, source_language, target_language):
        if _series_languages(row) != (source_language, target_language):
            raise ValueError(f"Language pair does not match series {row['name']!r}")

    def create_or_get_series(
        self, name, description="", source_language="en", target_language="zh-Hans",
    ) -> dict:
        with self._transaction():
            series = self._ensure_series(name, description, source_language, target_language)
            return _series_info(self.db.execute(_SERIES_SUMMARY + " WHERE s.id=?", (series["id"],)).fetchone())

    def _touch(self, series_id):
        self.db.execute(
            "UPDATE series_glossaries SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
            (series_id,),
        )

    def list_series_terms(self, series_name) -> list[dict]:
        series_id = self._get_series(series_name)["id"]
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM series_terms WHERE series_id=? ORDER BY term_src", (series_id,),
        )]

    def upsert_series_terms(self, series_name, terms, *, source_book="") -> int:
        with self._transaction():
            return self._write_terms(self._get_series(series_name)["id"], terms, source_book)

    def _write_terms(self, series_id, terms, source_book):
        imported = set()
        for term in terms:
            row = term.model_dump() if isinstance(term, GlossaryTerm) else term
            source, target = row["term_src"], row["term_tgt"]
            if not source.strip() or not target.strip():
                raise ValueError("Both the source term and its translation are required")
            self.db.execute(
                """INSERT INTO series_terms(series_id,term_src,term_tgt,category,note,source_book)
                VALUES (?,?,?,?,?,?) ON CONFLICT(series_id,term_src) DO UPDATE SET
                term_tgt=excluded.term_tgt, category=excluded.category, note=excluded.note,
                source_book=excluded.source_book, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')""",
                (series_id, source, target, row.get("category") or "", row.get("note") or "",
                 source_book or row.get("source_book", "")),
            )
            imported.add(source)
        if imported:
            self._touch(series_id)
        return len(imported)

    def push_book_to_series(self, book_repo, book_id, series_name, *, approved_only=True) -> int:
        book = book_repo.get_book(book_id)
        grouped = defaultdict(list)
        for term in book_repo.list_glossary_terms(book_id, approved_only=approved_only):
            if term.term_src.strip() and term.term_tgt.strip():
                grouped[term.term_src].append(term)
        shared = []
        for variants in grouped.values():
            generic = next((term for term in variants if not term.local_context.strip()), None)
            if generic:
                shared.append(generic)
            elif len({term.term_tgt for term in variants}) == 1:
                shared.append(variants[0])
        with self._transaction():
            series = self._ensure_series(series_name, "", book.source_language, book.target_language)
            return self._write_terms(series["id"], shared, book.title)

    def publish_book(self, book_repo, book_id, series_name, *, include_tm=False) -> tuple[int, int]:
        """Publish a book's approved terms and optional memory entries in one transaction."""
        with self._transaction():
            terms = self.push_book_to_series(book_repo, book_id, series_name)
            entries = self.ingest_book_tm(book_repo, book_id, series_name) if include_tm else 0
            return terms, entries

    def series_terms_for_pull(
        self, book_repo, book_id, series_name, *, approve=True, overwrite=False,
    ) -> list[GlossaryTerm]:
        """Project the same merge for both read-only estimates and atomic book updates."""
        book = book_repo.get_book(book_id)
        series = self._get_series(series_name)
        languages = (language_key(book.source_language), language_key(book.target_language, target=True))
        if series["name"] == "default" and languages != _series_languages(series):
            return []
        self._check_languages(series, *languages)
        local = {
            t.term_src: t for t in book_repo.list_glossary_terms(book_id) if not t.local_context.strip()
        }
        changes = []
        for row in self.list_series_terms(series_name):
            current = local.get(row["term_src"])
            if current and current.approved and not overwrite:
                continue
            values = {key: row[key] for key in ("term_src", "term_tgt", "category", "note")}
            values["approved"] = approve
            term = current.model_copy(update=values) if current else GlossaryTerm(book_id=book_id, **values)
            if term != current:
                changes.append(term)
        return changes

    def pull_series_to_book(
        self, book_repo, book_id, series_name, *, approve=True, overwrite=False,
    ) -> int:
        with book_repo.atomic():
            terms = self.series_terms_for_pull(
                book_repo, book_id, series_name, approve=approve, overwrite=overwrite,
            )
            for term in terms:
                book_repo.save_term(term)
            return len(terms)
