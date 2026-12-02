"""SQLite persistence and indexed candidate retrieval for translation memory."""

import heapq
import json
import math

from typbook.domain.languages import language_key
from typbook.translator.memory_match import (
    INDEX_THRESHOLD,
    MIN_FUZZY_LENGTH,
    Grams,
    TMMatch,
    norm_hash,
    normalize_text,
    note_markers,
)

TM_ROLES = frozenset({"blockquote", "footnote", "endnote", "body", "inset", "callout", "caption"})
TM_SCHEMA = """
CREATE TABLE IF NOT EXISTS tm_entries (
    id INTEGER PRIMARY KEY, series_id INTEGER REFERENCES series_glossaries(id) ON DELETE CASCADE,
    source_language TEXT NOT NULL, target_language TEXT NOT NULL,
    source_text TEXT NOT NULL, target_text TEXT NOT NULL, norm_hash TEXT NOT NULL,
    role TEXT NOT NULL, simhash INTEGER NOT NULL, token_count INTEGER NOT NULL,
    norm_length INTEGER NOT NULL, source_book TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (series_id, source_language, target_language, norm_hash)
);
CREATE UNIQUE INDEX IF NOT EXISTS tm_default_hash ON tm_entries
    (source_language, target_language, norm_hash) WHERE series_id IS NULL;
CREATE INDEX IF NOT EXISTS tm_hash ON tm_entries(norm_hash);
CREATE INDEX IF NOT EXISTS tm_length ON tm_entries(series_id,source_language,target_language,norm_length);
CREATE TABLE IF NOT EXISTS tm_gram_index (
    gram INTEGER NOT NULL, entry_id INTEGER NOT NULL REFERENCES tm_entries(id) ON DELETE CASCADE,
    PRIMARY KEY (gram, entry_id)
) WITHOUT ROWID;
"""


class TranslationMemoryMixin:
    def ingest_book_tm(self, book_repo, book_id, series_name=None, *, roles=TM_ROLES) -> int:
        book = book_repo.get_book(book_id)
        languages = (language_key(book.source_language), language_key(book.target_language, target=True))
        roles = frozenset(roles)
        with self._transaction():
            series = self._ensure_series(
                series_name, "", book.source_language, book.target_language, for_tm=True,
            )
            series_id = None if series["name"] == "default" else series["id"]
            ingested = set()
            for row in book_repo.paragraph_browse_rows(book_id):
                if row["role"] not in roles or row["status"] not in {"drafted", "polished"}:
                    continue
                source, target = row["source_text"], row["text_final"]
                if not target.strip() or note_markers(source) != note_markers(target):
                    continue
                normalized = normalize_text(source)
                if not normalized:
                    continue
                digest = norm_hash(normalized)
                features = Grams.from_normalized(normalized)
                # Reuse a legacy entry's stored tags so its existing unique key and gram index survive.
                existing = self.db.execute(
                    """SELECT source_language,target_language FROM tm_entries WHERE norm_hash=?
                    AND series_id IS ? AND source_key(source_language)=? AND target_key(target_language)=?
                    ORDER BY id LIMIT 1""", (digest, series_id, *languages),
                ).fetchone()
                entry_id = self.db.execute(
                    """INSERT INTO tm_entries
                    (series_id,source_language,target_language,source_text,target_text,norm_hash,
                     role,simhash,token_count,norm_length,source_book) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT DO UPDATE SET source_text=excluded.source_text,
                    target_text=excluded.target_text, role=excluded.role, source_book=excluded.source_book,
                    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') RETURNING id""",
                    (series_id, *(existing or languages), source, target, digest,
                     row["role"], features.simhash(), features.token_count, len(normalized), book.title),
                ).fetchone()[0]
                if len(normalized) >= MIN_FUZZY_LENGTH:
                    self.db.executemany(
                        "INSERT OR IGNORE INTO tm_gram_index(gram,entry_id) VALUES (?,?)",
                        ((key, entry_id) for key in features.index_keys()),
                    )
                ingested.add(digest)
            if ingested:
                self._touch(series["id"])
            return len(ingested)

    def query_tm_candidates(
        self, query: str, *, series_name=None, source_language=None, target_language=None,
        threshold: float = 0.78, limit: int = 1,
    ) -> list[TMMatch]:
        if not 0 <= threshold <= 1 or limit < 1:
            raise ValueError("Expected a threshold between 0 and 1 and a positive limit")
        normalized = normalize_text(query)
        if not normalized:
            return []
        scope, params = [], []
        if series_name is not None:
            series = self._get_series(series_name)
            scope.append("series_id IS ?")
            params.append(None if series["name"] == "default" else series["id"])
        if source_language is not None:
            scope.append("source_key(source_language)=?")
            params.append(language_key(source_language))
        if target_language is not None:
            scope.append("target_key(target_language)=?")
            params.append(language_key(target_language, target=True))
        select = "SELECT source_text,target_text,source_book FROM tm_entries WHERE "
        if scope:
            select += " AND ".join(scope) + " AND "
        digest = norm_hash(normalized)
        exact = [
            TMMatch(source, target, 1.0, book, True) for source, target, book in self.db.execute(
                select + "norm_hash=? ORDER BY id LIMIT ?", [*params, digest, limit],
            )
        ]
        length = len(normalized)
        if len(exact) == limit or length < MIN_FUZZY_LENGTH or threshold == 1.0:
            return exact
        features = Grams.from_normalized(normalized)
        # Prefilter gross length differences and then evaluate the closest signatures first.
        ratio = min(0.7, threshold)
        lower = max(MIN_FUZZY_LENGTH, math.ceil(length * ratio))
        select += "norm_hash<>? AND norm_length>=?"
        params.extend((digest, lower))
        if ratio:
            select += " AND norm_length<=?"
            params.append(math.floor(length / ratio))
        if threshold >= INDEX_THRESHOLD:
            select += """ AND id IN (SELECT entry_id FROM tm_gram_index WHERE gram IN
                         (SELECT value FROM json_each(?)))"""
            params.append(json.dumps(sorted(features.index_keys())))
        rows = self.db.execute(
            select + " ORDER BY hamming_distance(simhash,?), id", [*params, features.simhash()],
        )
        matches = (
            TMMatch(source, target, score, book, False) for source, target, book in rows
            if (score := features.similarity(Grams.from_normalized(normalize_text(source)))) >= threshold
        )
        return exact + heapq.nlargest(limit - len(exact), matches, key=lambda match: match.score)
