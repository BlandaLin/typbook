import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path

from typbook.domain.errors import StorageError
from typbook.domain.models import ParagraphRole, SourceType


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
            if _needs_migration(db):
                _migrate(db)
            yield db
        finally:
            db.close()
    except sqlite3.Error as exc:
        raise StorageError(str(exc)) from exc


def init_db(db_path: str | Path) -> None:
    with connect(db_path, create=True) as db:
        _migrate(db)


def _table_schema(db: sqlite3.Connection, table: str) -> str:
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row["sql"] if row else ""


def _books_need_rebuild(schema: str) -> bool:
    if not schema:
        return False
    allowed = re.search(r"\bCHECK\s*\(\s*source_type\s+IN\s*\(([^()]*)\)", schema, re.IGNORECASE)
    return allowed is None or any(f"'{kind}'" not in allowed[1] for kind in SourceType)


def _paragraphs_need_rebuild(schema: str) -> bool:
    return bool(schema) and any(f"'{role}'" not in schema for role in ParagraphRole)


def _needs_migration(db: sqlite3.Connection) -> bool:
    if _books_need_rebuild(_table_schema(db, "books")):
        return True
    schema = _table_schema(db, "paragraphs")
    if not schema:
        return False
    paragraphs = {row["name"] for row in db.execute("PRAGMA table_info(paragraphs)")}
    runs = {row["name"] for row in db.execute("PRAGMA table_info(translation_runs)")}
    books = {row["name"] for row in db.execute("PRAGMA table_info(books)")}
    chapters = {row["name"] for row in db.execute("PRAGMA table_info(chapters)")}
    ocr = {row["name"] for row in db.execute("PRAGMA table_info(ocr_pages)")}
    glossary = {row["name"] for row in db.execute("PRAGMA table_info(glossary_terms)")}
    return (
        _paragraphs_need_rebuild(schema)
        or not {"text_final", "text_draft", "text_polished", "error_message"} <= paragraphs
        or not {"asset_sha256", "meta_json"} <= paragraphs
        or not {"reasoning_tokens", "unpriced_model", "input_cache_write_tokens"} <= runs
        or not {"brief_prepared", "ocr_ingest_sha256", "source_type"} <= books
        or "title_tgt" not in chapters
        or "asset_markdown" not in ocr
        or not {"category", "note"} <= glossary
        or not db.execute("PRAGMA table_info(assets)").fetchone()
    )


def _rebuild_table(db: sqlite3.Connection, table: str, statement: str) -> None:
    definitions = db.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name=?"
        " AND type IN ('index','trigger') AND sql IS NOT NULL ORDER BY type, name",
        (table,),
    ).fetchall()
    old_columns = [row["name"] for row in db.execute(f"PRAGMA table_info({table})")]
    columns = ", ".join('"' + name.replace('"', '""') + '"' for name in old_columns)
    replacement = f"{table}_new"
    db.execute(statement.replace(f"IF NOT EXISTS {table} (", f"{replacement} (", 1))
    db.execute(f"INSERT INTO {replacement} ({columns}) SELECT {columns} FROM {table}")
    db.execute(f"DROP TABLE {table}")
    # Existing views and child tables continue to refer to the final table name.
    db.execute("PRAGMA legacy_alter_table = ON")
    try:
        db.execute(f"ALTER TABLE {replacement} RENAME TO {table}")
    finally:
        db.execute("PRAGMA legacy_alter_table = OFF")
    for row in definitions:
        db.execute(row["sql"])


@contextmanager
def _migration_transaction(db: sqlite3.Connection) -> Iterator[None]:
    # Disable cascades for the table swap and validate foreign keys before committing.
    db.execute("PRAGMA foreign_keys = OFF")
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise StorageError("SQLite migration failed foreign key validation")
    finally:
        db.execute("PRAGMA foreign_keys = ON")


def _migrate(db: sqlite3.Connection) -> None:
    sql = files("typbook.storage").joinpath("schema.sql").read_text(encoding="utf-8")
    with _migration_transaction(db):
        books = {r["name"] for r in db.execute("PRAGMA table_info(books)")}
        if books and "source_sha256" not in books:
            for col in ("author", "source_path", "source_sha256"):
                db.execute(f"ALTER TABLE books ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE clean_audit_logs ADD COLUMN evidence_json TEXT NOT NULL DEFAULT '{}'")

        # executescript() implicitly commits. Keep DDL and row migration in one transaction.
        rebuild = {
            "books": _books_need_rebuild(_table_schema(db, "books")),
            "paragraphs": _paragraphs_need_rebuild(_table_schema(db, "paragraphs")),
        }
        statement = ""
        for line in sql.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                for table, needs_rebuild in rebuild.items():
                    prefix = f"CREATE TABLE IF NOT EXISTS {table} ("
                    if needs_rebuild and statement.lstrip().startswith(prefix):
                        _rebuild_table(db, table, statement)
                        break
                else:
                    db.execute(statement)
                statement = ""

        columns = {r["name"] for r in db.execute("PRAGMA table_info(paragraphs)")}
        for column in ("text_final", "text_draft", "text_polished", "error_message"):
            if column not in columns:
                db.execute(f"ALTER TABLE paragraphs ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        if "asset_sha256" not in columns:
            db.execute("ALTER TABLE paragraphs ADD COLUMN asset_sha256 TEXT")
        if "meta_json" not in columns:
            db.execute("ALTER TABLE paragraphs ADD COLUMN meta_json TEXT CHECK (meta_json IS NULL OR json_valid(meta_json))")
        db.execute("""UPDATE paragraphs SET text_final=translation,
                      text_draft=CASE WHEN status IN ('drafted','failed','skipped')
                                      THEN translation ELSE text_draft END,
                      text_polished=CASE WHEN status='polished' THEN translation ELSE text_polished END
                      WHERE text_final='' AND translation<>''""")

        runs = {r["name"] for r in db.execute("PRAGMA table_info(translation_runs)")}
        if "reasoning_tokens" not in runs:
            db.execute("ALTER TABLE translation_runs ADD COLUMN reasoning_tokens INTEGER NOT NULL DEFAULT 0")
        if "unpriced_model" not in runs:
            db.execute("ALTER TABLE translation_runs ADD COLUMN unpriced_model TEXT")
        if "input_cache_write_tokens" not in runs:
            db.execute(
                "ALTER TABLE translation_runs ADD COLUMN input_cache_write_tokens"
                " INTEGER NOT NULL DEFAULT 0 CHECK (input_cache_write_tokens >= 0)"
            )

        book_columns = {r["name"] for r in db.execute("PRAGMA table_info(books)")}
        if "brief_prepared" not in book_columns:
            db.execute("ALTER TABLE books ADD COLUMN brief_prepared INTEGER NOT NULL DEFAULT 0")
        if "ocr_ingest_sha256" not in book_columns:
            db.execute("ALTER TABLE books ADD COLUMN ocr_ingest_sha256 TEXT NOT NULL DEFAULT ''")
        if books and "source_type" not in books:
            db.execute("UPDATE books SET source_type='ocr' WHERE ocr_ingest_sha256<>''")

        chapters = {r["name"] for r in db.execute("PRAGMA table_info(chapters)")}
        if "title_tgt" not in chapters:
            db.execute("ALTER TABLE chapters ADD COLUMN title_tgt TEXT NOT NULL DEFAULT ''")
        if "asset_markdown" not in {r["name"] for r in db.execute("PRAGMA table_info(ocr_pages)")}:
            db.execute("ALTER TABLE ocr_pages ADD COLUMN asset_markdown TEXT")

        glossary = {r["name"] for r in db.execute("PRAGMA table_info(glossary_terms)")}
        for column in {"category", "note"} - glossary:
            db.execute(f"ALTER TABLE glossary_terms ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
