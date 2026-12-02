"""Read-only discovery and integrity checks for local Typbook databases."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

from typbook.local_paths import local_path


def workspace_databases(workspace: Path, *, local_only: bool = False) -> Iterator[Path]:
    for directory in (workspace / ".typbook" / "books", workspace):
        if local_only and local_path(directory) is None:
            continue
        # Match the library's discovery scope and exclude links into other trees.
        for candidate in sorted(directory.glob("*.db")):
            try:
                if local_only and local_path(candidate) is None:
                    continue
                if candidate.resolve() == candidate and candidate.is_file():
                    yield candidate
            except (OSError, RuntimeError):
                continue


def _inspect(path: Path, *, memory: bool = False) -> dict:
    try:
        if not path.exists():
            return {"status": "missing"}
        # Diagnostics must also work when the book model dependencies are missing.
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            if (
                db.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok"
                or db.execute("PRAGMA foreign_key_check").fetchone() is not None
            ):
                return {"status": "error"}
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if memory:
                if not {"series_glossaries", "series_terms", "tm_entries"} <= tables:
                    return {"status": "unexpected_schema"}
                entries = db.execute("SELECT count(*) FROM tm_entries").fetchone()[0]
                return {"status": "ok", "entry_count": entries}
            if not {"books", "chapters", "paragraphs"} <= tables:
                return {"status": "unexpected_schema"}
            books = db.execute("SELECT count(*) FROM books").fetchone()[0]
            return {"status": "ok", "book_count": books}
    except (sqlite3.Error, OSError, ValueError):
        return {"status": "error"}


def storage_health(workspace: Path, memory: Path) -> tuple[dict, dict]:
    root = local_path(workspace)
    local_memory = local_path(memory)
    shared = {"status": "unavailable", "path": ""} if local_memory is None else {
        "path": str(local_memory), **_inspect(local_memory, memory=True),
    }
    if root is None:
        return shared, {"status": "unavailable", "database_count": 0, "book_count": 0, "databases": []}
    databases = [
        {"path": path.relative_to(root).as_posix(), **_inspect(path)}
        for path in workspace_databases(root, local_only=True) if path != local_memory
    ]
    return shared, {
        "status": "ok" if all(item["status"] == "ok" for item in databases) else "attention",
        "database_count": len(databases),
        "book_count": sum(item.get("book_count", 0) for item in databases),
        "databases": databases,
    }
