"""Discover authorized SQLite books and summarize their preserved elements."""

import re
from collections import Counter
from hashlib import sha256
from pathlib import Path

from fastapi import HTTPException
from pydantic import ValidationError

from typbook.domain.errors import StorageError
from typbook.domain.headings import is_reference_heading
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
    r"^(?:front matter|front cover|cover|title page|copyright(?: page)?|dedication|"
    r"(?:table of )?contents|acknowledg(?:e)?ments|preface|foreword|"
    r"封面|版权页|版权|献词|目录|鸣谢|致谢|前言|序言|序)(?:$|\s*[:：—–])"
)
BACK_MATTER = re.compile(
    r"^(?:notes|end\s?notes|(?:subject |name |general )?index|"
    r"尾注|尾註|附注|注释|索引|人名索引|主题索引)(?:$|\s*[:：—–])"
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


def _databases(state):
    if state.external_db is not None:
        yield state.external_db
    seen = {state.external_db}
    for candidate in sorted(state.workspace.rglob("*.db")):
        try:
            path = candidate.resolve()
        except (OSError, RuntimeError):
            continue
        if path not in seen and path.is_relative_to(state.workspace) and path.is_file():
            seen.add(path)
            yield path


def catalog(state):
    ids = set()
    for path in _databases(state):
        try:
            with connect(path, read_only=True) as connection:
                records = BookRepository(connection).list_books()
        except (StorageError, ValidationError):
            continue
        tag = sha256(str(path).encode("utf-8")).hexdigest()
        for book in records:
            public_id = book.id if book.id not in ids else f"{tag}.{book.id}"
            ids.add(public_id)
            yield public_id, path, book


def find_book(state, book_id):
    for public_id, path, book in catalog(state):
        if public_id == book_id:
            return path, book
    raise HTTPException(404, "Book not found")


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
        "source_language": book.source_language, "target_language": book.target_language,
        "brief_prepared": book.brief_prepared, "chapter_count": chapter_count,
        "page_count": max((row["last_page"] for row in rows if row["last_page"]), default=None),
        "paragraph_count": sum(roles.values()),
        "cross_page_merges": sum(row["cross_page_merges"] for row in rows),
        "translated_count": sum(row["translated"] for row in rows), "assets": assets, **assets,
    }


def _skip_reason(title, roles):
    name = " ".join(title.casefold().split())
    if roles[ParagraphRole.REFERENCE] or is_reference_heading(name):
        return None
    if FRONT_MATTER.match(name):
        return "front_matter"
    if BACK_MATTER.match(name) or (
        roles[ParagraphRole.ENDNOTE] and not any(roles[role] for role in ASSET_ROLES.values())
        and roles[ParagraphRole.ENDNOTE] >= roles[ParagraphRole.BODY] * 3
    ):
        return "back_matter"
    return None


def chapter_details(repo, book_id):
    chapters = repo.chapters(book_id)
    stats = repo.list_chapter_stats(book_id)
    details = []
    for chapter, metrics in zip(chapters, stats, strict=True):
        paragraphs = repo.paragraphs(chapter.id)
        roles = Counter(paragraph.role for paragraph in paragraphs)
        reason = _skip_reason(chapter.title, roles)
        details.append({
            **metrics.model_dump(), "id": chapter.id, "title_tgt": chapter.title_tgt,
            "para_ids": [paragraph.id for paragraph in paragraphs],
            "translated_count": sum(bool(paragraph.text_final.strip()) for paragraph in paragraphs),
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
    summary = book_summary(repo, path, book, public_id)
    return {"book": summary, "assets": summary["assets"], "chapters": chapter_details(repo, book.id)}
