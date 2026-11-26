import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path

from typbook.domain.errors import StorageError


@contextmanager
def connect(
    db_path: str | Path, *, create: bool = False, read_only: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Read-only callers see a consistent snapshot, including pre-migration IRs."""
    if create and read_only:
        raise ValueError("Cannot create a read-only database")
    mode = "ro" if read_only else "rwc" if create else "rw"
    uri = f"{Path(db_path).resolve().as_uri()}?mode={mode}"
    try:
        db = sqlite3.connect(uri, uri=True)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            if read_only:
                db.execute("BEGIN")
                yield db
                return
            if db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                raise StorageError("SQLite WAL mode is unavailable")
            if not create:
                columns = {r["name"] for r in db.execute("PRAGMA table_info(paragraphs)")}
                runs = {r["name"] for r in db.execute("PRAGMA table_info(translation_runs)")}
                books = {r["name"] for r in db.execute("PRAGMA table_info(books)")}
                chapters = {r["name"] for r in db.execute("PRAGMA table_info(chapters)")}
                if columns and (not {"text_final", "text_draft", "text_polished", "error_message"} <= columns
                                or "reasoning_tokens" not in runs
                                or not {"brief_prepared", "ocr_ingest_sha256"} <= books
                                or "title_tgt" not in chapters
                                or not db.execute("PRAGMA table_info(ocr_pages)").fetchone()):
                    _migrate(db)
            yield db
        finally:
            db.close()
    except sqlite3.Error as exc:
        raise StorageError(str(exc)) from exc


def init_db(db_path: str | Path) -> None:
    with connect(db_path, create=True) as db:
        _migrate(db)


def _migrate(db: sqlite3.Connection) -> None:
    sql = files("typbook.storage").joinpath("schema.sql").read_text(encoding="utf-8")
    with db:
        db.execute("BEGIN IMMEDIATE")
        books = {r["name"] for r in db.execute("PRAGMA table_info(books)")}
        if books and "source_sha256" not in books:
            for col in ("author", "source_path", "source_sha256"):
                db.execute(f"ALTER TABLE books ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE clean_audit_logs ADD COLUMN evidence_json TEXT NOT NULL DEFAULT '{}'")

        # SQLite needs a table rebuild to extend the Phase 1 paragraph role CHECK.
        old_columns = [r["name"] for r in db.execute("PRAGMA table_info(paragraphs)")]
        rebuild = old_columns and "bboxes_json" not in old_columns
        if rebuild:
            db.execute("ALTER TABLE paragraphs RENAME TO paragraphs_phase1")
            db.execute("DROP INDEX IF EXISTS paragraphs_chapter_status")

        # executescript() implicitly commits. Keep DDL and row migration in one transaction.
        statement = ""
        for line in sql.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                db.execute(statement)
                statement = ""
        if rebuild:
            columns = ", ".join('"' + c.replace('"', '""') + '"' for c in old_columns)
            db.execute(f"INSERT INTO paragraphs ({columns}) SELECT {columns} FROM paragraphs_phase1")
            db.execute("DROP TABLE paragraphs_phase1")

        columns = {r["name"] for r in db.execute("PRAGMA table_info(paragraphs)")}
        for column in ("text_final", "text_draft", "text_polished", "error_message"):
            if column not in columns:
                db.execute(f"ALTER TABLE paragraphs ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        db.execute("""UPDATE paragraphs SET text_final=translation,
                      text_draft=CASE WHEN status IN ('drafted','failed','skipped')
                                      THEN translation ELSE text_draft END,
                      text_polished=CASE WHEN status='polished' THEN translation ELSE text_polished END
                      WHERE text_final='' AND translation<>''""")

        runs = {r["name"] for r in db.execute("PRAGMA table_info(translation_runs)")}
        if "reasoning_tokens" not in runs:
            db.execute("ALTER TABLE translation_runs ADD COLUMN reasoning_tokens INTEGER NOT NULL DEFAULT 0")

        if books and "brief_prepared" not in books:
            db.execute("ALTER TABLE books ADD COLUMN brief_prepared INTEGER NOT NULL DEFAULT 0")
        if books and "ocr_ingest_sha256" not in books:
            db.execute("ALTER TABLE books ADD COLUMN ocr_ingest_sha256 TEXT NOT NULL DEFAULT ''")

        chapters = {r["name"] for r in db.execute("PRAGMA table_info(chapters)")}
        if "title_tgt" not in chapters:
            db.execute("ALTER TABLE chapters ADD COLUMN title_tgt TEXT NOT NULL DEFAULT ''")
