"""Discover authorized SQLite books and summarize their preserved elements."""

import re
from collections import Counter
from hashlib import sha256
from pathlib import Path
from threading import Lock

from fastapi import HTTPException
from pydantic import ValidationError

from typbook.domain.errors import StorageError
from typbook.domain.headings import is_reference_heading
from typbook.domain.languages import language_key
from typbook.domain.models import ParagraphRole, ParagraphStatus
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository

ASSET_ROLES = {
    "figures": ParagraphRole.FIGURE,
    "tables": ParagraphRole.TABLE,
    "verses": ParagraphRole.VERSE,
    "verbatims": ParagraphRole.VERBATIM,
    "callouts": ParagraphRole.CALLOUT,
}
FRONT_MATTER = re.compile(
    r"^(?:front matter|front cover|cover|half title(?: page)?|title page|copyright(?: page)?|dedication|"
    r"(?:table of )?contents|acknowledg(?:e)?ments|preface|foreword|"
    r"封面|版权页|版权|献词|目录|鸣谢|致谢|前言|序言|序)(?:$|\s*[:：—–])"
)
INDEX = re.compile(r"^(?:(?:subject |name |general )?index|索引|人名索引|主题索引)(?:$|\s*[:：—–])")
NOTES = re.compile(
    r"^(?:notes|end\s?notes|尾注|尾註|附注|注释)(?:$|\s*[:：—–])"
)


def workspace_path(workspace: Path, path: Path) -> Path:
    candidate = workspace / path
    if ".." in path.parts or not candidate.is_relative_to(workspace):
        raise HTTPException(400, "Path must stay within the workspace")
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(400, "Invalid workspace path") from exc
    if not resolved.is_relative_to(workspace):
        raise HTTPException(400, "Path must stay within the workspace")
    return resolved


def _databases(workspace):
    for directory in (workspace / ".typbook" / "books", workspace):
        # These two directories are the entire discovery scope. Reject links into other trees.
        for candidate in sorted(directory.glob("*.db")):
            try:
                if candidate.resolve() == candidate and candidate.is_file():
                    yield candidate
            except (OSError, RuntimeError):
                continue


def _fingerprint(path):
    def stamp(file, *, minimum_size=0):
        try:
            stat = file.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size) if stat.st_size >= minimum_size else None

    # Opening a WAL database for reading can create an empty sidecar.
    return path, stamp(path), stamp(path.with_name(path.name + "-wal"), minimum_size=33)


class BookCatalog:
    def __init__(self, workspace, external_db):
        self.workspace = workspace
        self.external_db = external_db
        self._lock = Lock()
        self._paths = {}
        self._registered = {}
        self._index = {}
        self._ids = {}
        self._summaries = {}
        self._discover()
        for path in self._paths:
            self._load(path)

    def _discover(self):
        paths = dict.fromkeys(path for path in (
            self.external_db, *_databases(self.workspace), *self._registered,
        ) if path is not None)
        for path in self._paths.keys() - paths.keys():
            for public_id in self._ids.pop(path, {}).values():
                del self._index[public_id]
            self._summaries.pop(path, None)
        self._paths = paths

    def _load(self, path):
        fingerprint = _fingerprint(path)
        cached = self._summaries.get(path)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        try:
            with connect(path, read_only=True) as connection:
                repo = BookRepository(connection)
                records = [(book, book_summary(repo, path, book, book.id)) for book in repo.list_books()]
        except (StorageError, ValidationError):
            records = []
        previous = self._ids.get(path, {})
        ids, summaries = {}, []
        for book, summary in records:
            public_id = previous.get(book.id, book.id)
            if book.id not in previous and public_id in self._index:
                tag = sha256(str(path).encode("utf-8")).hexdigest()
                public_id = f"{tag}.{book.id}"
                while public_id in self._index:
                    public_id = f"{tag}.{public_id}"
            ids[book.id] = public_id
            self._index[public_id] = path, book
            summaries.append(summary | {"id": public_id})
        for book_id in previous.keys() - ids.keys():
            del self._index[previous[book_id]]
        self._ids[path] = ids
        self._summaries[path] = fingerprint, summaries
        return summaries

    def list(self, *, refresh=False):
        with self._lock:
            if refresh:
                self._discover()
            books = [summary for path in self._paths for summary in self._load(path)]
            default = next(iter(self._ids.get(self.external_db, {}).values()), None)
            return {"books": books, "default_book_id": default}

    def find(self, book_id):
        with self._lock:
            entry = self._index.get(book_id)
            if entry is None:
                raise HTTPException(404, "Book not found")
            return entry

    def register(self, path, book_id):
        with self._lock:
            self._registered[path] = None
            self._paths[path] = None
            summaries = self._load(path)
            public_id = self._ids[path][book_id]
            return next(summary for summary in summaries if summary["id"] == public_id)

    def invalidate(self, path, book=None):
        with self._lock:
            self._summaries.pop(path, None)
            if book is not None and (public_id := self._ids.get(path, {}).get(book.id)) is not None:
                self._index[public_id] = path, book


def find_book(state, book_id):
    return state.catalog.find(book_id)


def book_summary(repo, path, book, public_id):
    rows = repo.db.execute(
        """SELECT p.role, count(*) AS total,
           count(CASE WHEN p.translation<>'' THEN 1 END) AS translated,
           sum(p.continues_from_prev) AS cross_page_merges,
           max(coalesce(p.page_end,p.page_start)) AS last_page
           FROM paragraphs p JOIN chapters c ON p.chapter_id=c.id
           WHERE c.book_id=? GROUP BY p.role""",
        (book.id,),
    ).fetchall()
    roles = {row["role"]: row["total"] for row in rows}
    has_assets = repo.db.execute("PRAGMA table_info(assets)").fetchone() is not None
    asset_count = repo.db.execute(
        "SELECT count(*) FROM assets WHERE book_id=?", (book.id,)
    ).fetchone()[0] if has_assets else 0
    assets = {kind: roles.get(role, 0) for kind, role in ASSET_ROLES.items()}
    assets["assets_count"] = asset_count
    chapter_count = repo.db.execute(
        "SELECT count(*) FROM chapters WHERE book_id=?", (book.id,),
    ).fetchone()[0]
    # An OCR placeholder can exist before any pages have produced an IR.
    source_type = "scanned_pdf" if book.source_type == "ocr" and not chapter_count else book.source_type
    return {
        "id": public_id, "title": book.title, "author": book.author,
        "approved_title": book.approved_title, "db_path": str(path), "source_type": source_type,
        "source_language": language_key(book.source_language),
        "target_language": language_key(book.target_language, target=True),
        "brief_prepared": book.brief_prepared, "chapter_count": chapter_count,
        "page_count": max((row["last_page"] for row in rows if row["last_page"]), default=None),
        "paragraph_count": sum(roles.values()),
        "cross_page_merges": sum(row["cross_page_merges"] for row in rows),
        "translated_count": sum(row["translated"] for row in rows), "assets": assets, **assets,
    }


def _skip_reason(title, roles, *, automatic=False):
    name = " ".join(title.casefold().split())
    if roles[ParagraphRole.REFERENCE] or is_reference_heading(name):
        return None
    if FRONT_MATTER.match(name):
        return "front_matter"
    if INDEX.match(name):
        return "back_matter"
    if not automatic and (NOTES.match(name) or (
        roles[ParagraphRole.ENDNOTE] and not any(roles[role] for role in ASSET_ROLES.values())
        and roles[ParagraphRole.ENDNOTE] >= roles[ParagraphRole.BODY] * 3
    )):
        return "back_matter"
    return None


def auto_skipped_chapters(parsed):
    roles = {chapter.id: Counter() for chapter in parsed.chapters}
    for paragraph in parsed.paragraphs:
        roles[paragraph.chapter_id][paragraph.role] += 1
    return [
        index for index, chapter in enumerate(sorted(parsed.chapters, key=lambda ch: ch.position), 1)
        if roles[chapter.id] and _skip_reason(chapter.title, roles[chapter.id], automatic=True)
    ]


def chapter_details(repo, book_id):
    chapters = repo.chapters(book_id)
    stats = repo.list_chapter_stats(book_id)
    details = []
    for chapter, metrics in zip(chapters, stats, strict=True):
        paragraphs = repo.paragraphs(chapter.id)
        roles = Counter(paragraph.role for paragraph in paragraphs)
        included = [p for p in paragraphs if p.status != ParagraphStatus.SKIPPED]
        translatable = Counter(p.role for p in included if not p.translation_exempt)
        reason = _skip_reason(chapter.title, roles)
        details.append({
            **metrics.model_dump(), "id": chapter.id, "title_tgt": chapter.title_tgt,
            "para_ids": [paragraph.id for paragraph in paragraphs],
            "translated_count": sum(bool(p.text_final.strip()) for p in included),
            "translatable_count": translatable.total() - translatable[ParagraphRole.REFERENCE],
            "translatable_references": translatable[ParagraphRole.REFERENCE],
            "cross_page_merges": sum(paragraph.continues_from_prev for paragraph in paragraphs),
            "skipped_count": metrics.skipped,
            "skipped": bool(paragraphs) and all(
                paragraph.status == ParagraphStatus.SKIPPED for paragraph in paragraphs
            ),
            "suggested_skip": reason is not None, "skip_reason": reason,
            "reference_chapter": is_reference_heading(chapter.title)
            or bool(paragraphs) and roles[ParagraphRole.REFERENCE] == len(paragraphs),
            "reference": roles[ParagraphRole.REFERENCE],
            **{role.value: roles[role] for role in ASSET_ROLES.values()},
        })
    return details


def chapters_payload(repo, path, book, public_id):
    summary = book_summary(repo, path, repo.get_book(book.id), public_id)
    return {"book": summary, "assets": summary["assets"], "chapters": chapter_details(repo, book.id)}
