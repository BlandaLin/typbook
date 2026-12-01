import sqlite3
from dataclasses import replace
from decimal import Decimal
from importlib.resources import files

import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.errors import StorageError
from typbook.domain.models import (
    AssetRecord,
    BookRecord,
    ChapterRecord,
    CleanAuditRecord,
    GlossaryTerm,
    OCRPageRecord,
    OCRPageStatus,
    ParagraphRecord,
    ParagraphRole,
    ParagraphStatus,
    PresetName,
    SourceType,
    TranslationRunRecord,
)
from typbook.parser.base import ParseDiagnostics, ParseResult
from typbook.storage.db import connect, init_db
from typbook.storage.glossary import GlossaryEntry
from typbook.storage.repository import BookRepository

TABLES = {
    "assets",
    "books",
    "chapters",
    "paragraphs",
    "glossary_terms",
    "translation_runs",
    "clean_audit_logs",
    "ocr_pages",
}


def test_init_is_idempotent_and_enforces_constraints(db_path, repo, book):
    init_db(db_path)
    with connect(db_path) as second:
        assert second.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert second.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert {
            r[0] for r in second.execute("SELECT name FROM sqlite_master WHERE type='table'")
        } == TABLES
    assert repo.get_book(book.id) == book
    assert repo.list_books() == [book]
    with pytest.raises(sqlite3.IntegrityError):
        repo.add_paragraphs(
            [
                ParagraphRecord(chapter_id="c1", position=4, source_text="Roll back this row."),
                ParagraphRecord(chapter_id="absent", position=1, source_text="Broken foreign key."),
            ]
        )
    assert len(repo.paragraphs("c1")) == 2


def test_legacy_source_type_and_cache_write_migrate_from_status(db_path, repo, book):
    ocr_book = repo.create_book(BookRecord(title="Legacy scan"))
    repo.record_run(TranslationRunRecord(
        book_id=book.id, stage="draft", model="example", preset="eco",
        input_cache_hit_tokens=2, input_cache_miss_tokens=4, output_tokens=1,
        cost_usd=Decimal("0.000001234"),
    ))
    with repo.db:
        repo.db.execute("UPDATE books SET ocr_ingest_sha256='legacy-ocr' WHERE id=?", (ocr_book.id,))
        repo.db.execute("ALTER TABLE books DROP COLUMN source_type")
        repo.db.execute("ALTER TABLE translation_runs DROP COLUMN input_cache_write_tokens")

    runner = CliRunner()
    audit = runner.invoke(app, ["audit", str(db_path), "--book", book.id])
    assert audit.exit_code == 0, audit.output
    with connect(db_path, read_only=True) as db:
        readonly = BookRepository(db)
        assert readonly.get_book(book.id) == book
        assert readonly.get_book(ocr_book.id).source_type == SourceType.OCR
        assert readonly.usage(book.id).input_cache_write_tokens == 0
        assert readonly.usage(book.id).total_tokens == 7
        assert "source_type" not in {row["name"] for row in db.execute("PRAGMA table_info(books)")}

    status = runner.invoke(app, ["status", str(db_path)])
    assert status.exit_code == 0, status.output
    assert "0.000001234" in status.output
    with connect(db_path, read_only=True) as db:
        assert db.execute(
            "SELECT source_type FROM books WHERE id=?", (book.id,)
        ).fetchone()[0] == SourceType.NATIVE_PDF
        assert db.execute(
            "SELECT source_type FROM books WHERE id=?", (ocr_book.id,)
        ).fetchone()[0] == SourceType.OCR
        assert db.execute(
            "SELECT input_cache_write_tokens FROM translation_runs"
        ).fetchone()[0] == 0
        assert BookRepository(db).paragraphs("c1")[0].source_text == "A river ran east."


def test_epub_source_type_migration_preserves_books_and_dependents(tmp_path):
    path = tmp_path / "legacy.db"
    schema = files("typbook.storage").joinpath("schema.sql").read_text(encoding="utf-8")
    legacy = BookRecord(id="legacy", title="Legacy", source_sha256="legacy-file", source_type="ocr")
    chapter = ChapterRecord(id="chapter", book_id=legacy.id, position=1)
    asset = AssetRecord(
        sha256="a" * 64, book_id=legacy.id, mime_type="image/png", width=64, height=64, data=b"image",
    )
    paragraph = ParagraphRecord(
        id="paragraph", chapter_id=chapter.id, position=1, source_text="A diagram.",
        role="figure", asset_sha256=asset.sha256,
    )
    audit = CleanAuditRecord(book_id=legacy.id, rule="example", before_text="before", after_text="after")
    ebook = BookRecord(id="epub", title="EPUB Edition", source_sha256="epub-file", source_type="epub")
    with connect(path, create=True) as db:
        db.executescript(schema.replace(",'epub'", "", 1))
        repo = BookRepository(db)
        repo.save_parsed_book(
            ParseResult(legacy, (chapter,), (paragraph,), ParseDiagnostics(1, (), False), (audit,), [asset])
        )
        repo.update_translation(paragraph.id, "一幅图。", ParagraphStatus.DRAFTED)
        repo.save_term(GlossaryTerm(book_id=legacy.id, term_src="diagram", term_tgt="图"))
        repo.upsert_ocr_page(OCRPageRecord(book_id=legacy.id, page_num=1, status="done"))
        repo.record_run(TranslationRunRecord(
            book_id=legacy.id, stage="draft", model="example", preset="eco",
            input_cache_hit_tokens=1, input_cache_miss_tokens=2, output_tokens=3,
        ))
        db.executescript("""
            CREATE INDEX book_titles_index ON books(title);
            CREATE VIEW book_titles AS SELECT title FROM books;
            CREATE TABLE book_insertions (id TEXT NOT NULL);
            CREATE TRIGGER record_book_insert AFTER INSERT ON books BEGIN
                INSERT INTO book_insertions VALUES (new.id);
            END;
        """)
        snapshot = {table: db.execute(f"SELECT * FROM {table}").fetchall() for table in TABLES}
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            repo.create_book(ebook)

    with connect(path, read_only=True) as db:
        assert BookRepository(db).get_book(legacy.id) == legacy
        assert "'epub'" not in db.execute("SELECT sql FROM sqlite_master WHERE name='books'").fetchone()[0]

    with connect(path) as db:
        assert {table: db.execute(f"SELECT * FROM {table}").fetchall() for table in TABLES} == snapshot
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert {row["name"] for row in db.execute("PRAGMA index_list(books)")} >= {
            "books_source_sha", "book_titles_index",
        }
        BookRepository(db).create_book(ebook)

    with connect(path) as db:
        repo = BookRepository(db)
        assert repo.get_book(ebook.id) == ebook
        assert db.execute("SELECT id FROM book_insertions").fetchone()[0] == ebook.id
        assert {row[0] for row in db.execute("SELECT title FROM book_titles")} == {legacy.title, ebook.title}
        repo.delete_book(legacy.id)
        for table in TABLES - {"books"}:
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_epub_source_type_migration_rolls_back_on_invalid_foreign_key(tmp_path):
    path = tmp_path / "legacy.db"
    schema = files("typbook.storage").joinpath("schema.sql").read_text(encoding="utf-8")
    with connect(path, create=True) as db:
        db.executescript(schema.replace(",'epub'", "", 1))
        db.execute("PRAGMA foreign_keys = OFF")
        with db:
            db.execute("INSERT INTO chapters(id,book_id,position,title,summary) VALUES ('c','b',1,'','')")

    with pytest.raises(StorageError, match="migration failed foreign key validation"), connect(path):
        pytest.fail("An invalid migration was committed")

    with connect(path, read_only=True) as db:
        assert "'epub'" not in db.execute("SELECT sql FROM sqlite_master WHERE name='books'").fetchone()[0]
        assert db.execute("SELECT book_id FROM chapters WHERE id='c'").fetchone()[0] == "b"
        assert db.execute("SELECT name FROM sqlite_master WHERE name='books_new'").fetchone() is None


def test_run_cache_writes_are_persisted_and_counted_in_input_usage(repo, book):
    repo.record_run(TranslationRunRecord(
        book_id=book.id, stage="draft", model="example", preset="eco",
        input_cache_hit_tokens=2, input_cache_miss_tokens=4, input_cache_write_tokens=2,
        output_tokens=1, cost_usd=Decimal("0.000001234"),
    ))
    usage = repo.usage(book.id)
    assert usage.input_cache_write_tokens == 2
    assert usage.total_tokens == 9
    assert usage.cache_hit_rate == 0.25
    assert usage.cost_usd == Decimal("0.000001234")


def test_glossary_metadata_migrates_and_locked_terms_survive_import(db_path, repo, book):
    locked = GlossaryTerm(book_id=book.id, term_src="Assembly", term_tgt="议会", approved=True)
    repo.save_term(locked)
    with repo.db:
        repo.db.execute("ALTER TABLE glossary_terms DROP COLUMN category")
        repo.db.execute("ALTER TABLE glossary_terms DROP COLUMN note")

    with connect(db_path, read_only=True) as db:
        assert BookRepository(db).approved_terms(book.id) == [locked]

    entries = [GlossaryEntry("Assembly", "集会"), GlossaryEntry("Committee", "", note="Candidate")]
    with connect(db_path) as db:
        upgraded = BookRepository(db)
        assert upgraded.import_glossary_terms(book.id, entries) == 1
        assert upgraded.approve_glossary_terms(book.id, approve_all=True) == 1
        assert upgraded.approved_terms(book.id) == [locked]
        assert upgraded.list_glossary_terms(book.id)[1].note == "Candidate"
        with pytest.raises(ValueError, match="translation is required"):
            upgraded.import_glossary_terms(book.id, entries, approve=True)
        assert upgraded.approved_terms(book.id) == [locked]


@pytest.mark.parametrize("role", [ParagraphRole.REFERENCE, ParagraphRole.DIVIDER])
def test_paragraph_role_migrates_on_writable_open(tmp_path, role):
    path = tmp_path / "legacy.db"
    schema = files("typbook.storage").joinpath("schema.sql").read_text(encoding="utf-8")
    legacy = ParagraphRecord(
        id="legacy", chapter_id="c", position=1, source_text="A result.[^1]", page_start=2,
        page_end=2, bboxes_json='[{"page":2}]', note_refs_json='[{"label":"1","offset":9}]',
    )
    with connect(path, create=True) as db:
        db.executescript(schema.replace(f",'{role.value}'", ""))
        repo = BookRepository(db)
        repo.create_book(BookRecord(id="b", title="Legacy"))
        repo.add_chapters([ChapterRecord(id="c", book_id="b", position=1)])
        repo.add_paragraphs([legacy])
        repo.update_translation(legacy.id, "实验结果。[^1]", ParagraphStatus.DRAFTED)
        saved, = repo.paragraphs("c")
        db.executescript("""
            CREATE INDEX paragraphs_custom ON paragraphs(role) WHERE page_start IS NOT NULL;
            CREATE TABLE paragraph_links (
                paragraph_id TEXT NOT NULL REFERENCES paragraphs(id) ON DELETE CASCADE
            );
            INSERT INTO paragraph_links VALUES ('legacy');
            CREATE VIEW paragraph_sources AS SELECT source_text FROM paragraphs;
        """)

    with connect(path, read_only=True) as db:
        assert f"'{role.value}'" not in db.execute(
            "SELECT sql FROM sqlite_master WHERE name='paragraphs'"
        ).fetchone()[0]
        assert BookRepository(db).paragraphs("c") == [saved]

    source_text = "* * *" if role == ParagraphRole.DIVIDER else "Lee. Collected Essays."
    inserted = ParagraphRecord(chapter_id="c", position=2, source_text=source_text, role=role)
    with connect(path) as db:
        repo = BookRepository(db)
        repo.add_paragraphs([inserted])
        assert repo.paragraphs("c") == [saved, inserted]
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT paragraph_id FROM paragraph_links").fetchone()[0] == legacy.id
        assert db.execute("SELECT source_text FROM paragraph_sources").fetchone()[0] == legacy.source_text
        assert {row["name"] for row in db.execute("PRAGMA index_list(paragraphs)")} >= {
            "paragraphs_chapter_status", "paragraphs_custom",
        }

    with connect(path) as db:
        assert BookRepository(db).paragraphs("c") == [saved, inserted]
        with db:
            db.execute("DELETE FROM chapters WHERE id='c'")
        assert db.execute("SELECT count(*) FROM paragraphs").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM paragraph_links").fetchone()[0] == 0


def test_status_transitions_and_scoped_resets(repo, book):
    with pytest.raises(StorageError):
        repo.update_translation("p1", "未经初译", ParagraphStatus.POLISHED)
    repo.update_translation("p1", "河水东流。", ParagraphStatus.DRAFTED)
    assert repo.paragraphs("c1")[0].status == ParagraphStatus.DRAFTED
    repo.update_translation("p1", "河水向东流去。", ParagraphStatus.POLISHED)
    polished = repo.paragraphs("c1", status=ParagraphStatus.POLISHED)
    assert [(p.id, p.translation) for p in polished] == [("p1", "河水向东流去。")]
    repo.update_translation("p3", "他们离开了。", ParagraphStatus.DRAFTED)
    assert repo.status_counts("b")[ParagraphStatus.POLISHED] == 1
    assert repo.reset_paragraphs(chapter_id="c1", preset=PresetName.BALANCED) == 2
    assert all(
        p.status == ParagraphStatus.PENDING
        and not p.translation
        and p.preset == PresetName.BALANCED
        for p in repo.paragraphs("c1")
    )
    assert repo.paragraphs("c2")[0].status == ParagraphStatus.DRAFTED
    assert repo.reset_paragraphs(paragraph_ids=["p1", "p3"], preset=PresetName.LITERARY) == 2
    assert repo.paragraphs("c1")[1].preset == PresetName.BALANCED
    assert repo.paragraphs("c2")[0].preset == PresetName.LITERARY
    with pytest.raises(StorageError):
        repo.reset_paragraphs(paragraph_ids=["p3", "missing"], preset=PresetName.ECO)
    assert repo.paragraphs("c2")[0].preset == PresetName.LITERARY
    assert repo.reset_paragraphs(paragraph_ids=[]) == 0


def test_terms_audit_billing_and_cascade(repo, book):
    term = GlossaryTerm(book_id="b", term_src="river", term_tgt="河流")
    repo.save_term(term)
    assert repo.approved_terms("b") == []
    approved = term.model_copy(update={"approved": True})
    repo.save_term(approved)
    assert repo.approved_terms("b") == [approved]
    log = CleanAuditRecord(
        book_id="b", rule="join", before_text="sun-\nrise", after_text="sunrise", page=3
    )
    repo.log_cleaning(log)
    assert repo.cleaning_logs("b") == [log]
    assert repo.usage("b").cache_hit_rate == 0
    for hit, miss, cost in [(90, 10, "0.001000001"), (10, 290, "0.000000009")]:
        repo.record_run(
            TranslationRunRecord(
                book_id="b",
                stage="draft",
                model="deepseek-chat",
                preset="eco",
                input_cache_hit_tokens=hit,
                input_cache_miss_tokens=miss,
                output_tokens=30,
                cost_usd=cost,
            )
        )
    usage = repo.usage("b")
    assert usage.total_tokens == 460
    assert usage.cache_hit_rate == 0.25
    assert usage.cost_usd == Decimal("0.001000010")
    repo.create_book(BookRecord(id="other", title="Independent"))
    assert repo.usage("other").total_tokens == 0
    repo.delete_book("b")
    for table in TABLES - {"books"}:
        assert repo.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert [b.id for b in repo.list_books()] == ["other"]


def test_ocr_page_progress_upsert_and_cascade(repo):
    book = repo.get_or_create_ocr_book(BookRecord(title="Scan", source_sha256="scan"))
    assert repo.get_or_create_ocr_book(BookRecord(title="Other name", source_sha256="scan")) == book
    done = OCRPageRecord(
        book_id=book.id, page_num=3, status=OCRPageStatus.DONE, raw_markdown="Page Three",
        input_tokens=100, output_tokens=12, cost_usd=Decimal("0.001000001"),
    )
    repo.upsert_ocr_page(done)
    page2 = OCRPageRecord(
        book_id=book.id, page_num=2, status=OCRPageStatus.FAILED, error_message="timed out"
    )
    repo.upsert_ocr_page(page2)
    assert repo.ocr_page_numbers(book.id, OCRPageStatus.FAILED) == {2}
    assert repo.ocr_page_status(book.id, 1) is None
    progress = repo.ocr_progress(book.id, total_pages=4)
    assert (progress.done, progress.failed, progress.pending) == (1, 1, 2)
    assert progress.total_tokens == 112
    assert progress.cost_usd == Decimal("0.001000001")
    recovered = OCRPageRecord(book_id=book.id, page_num=2, status=OCRPageStatus.DONE)
    repo.upsert_ocr_page(recovered)
    assert repo.ocr_page_status(book.id, 2) is OCRPageStatus.DONE
    assert [r.id for r in repo.done_ocr_pages(book.id)] == [page2.id, done.id]
    assert not repo.upsert_ocr_page(page2, preserve_done=True)
    assert repo.ocr_page_numbers(book.id, OCRPageStatus.DONE) == {2, 3}
    with pytest.raises(sqlite3.IntegrityError), repo.atomic():
        repo.db.execute(
            "INSERT INTO ocr_pages(id,book_id,page_num,status) VALUES (?,?,0,'pending')",
            ("invalid-page", book.id),
        )
    repo.delete_book(book.id)
    assert repo.done_ocr_pages(book.id) == []
    assert repo.ocr_progress(book.id).total_tokens == 0


def test_ocr_table_migrates_on_writable_open(db_path):
    with connect(db_path) as db:
        book = BookRepository(db).create_book(BookRecord(title="Legacy", source_sha256="old"))
        db.execute("DROP TABLE ocr_pages")
        db.execute("ALTER TABLE books DROP COLUMN ocr_ingest_sha256")
    with connect(db_path, read_only=True) as db:
        repo = BookRepository(db)
        assert repo.find_book_by_source_sha256("old") == book
        assert repo.ocr_progress(book.id, total_pages=3).pending == 3
        assert repo.ocr_page_numbers(book.id, OCRPageStatus.DONE) == set()
        assert not db.execute("PRAGMA table_info(ocr_pages)").fetchone()
    with connect(db_path) as db:
        repo = BookRepository(db)
        assert repo.get_book(book.id) == book
        repo.upsert_ocr_page(OCRPageRecord(book_id=book.id, page_num=1, status=OCRPageStatus.DONE))
    init_db(db_path)
    with connect(db_path) as db:
        repo = BookRepository(db)
        assert repo.get_book(book.id) == book
        assert repo.ocr_page_numbers(book.id, OCRPageStatus.DONE) == {1}


def test_ocr_ingest_resumes_without_erasing_other_ir(repo, book):
    def parsed(target, text):
        chapter = ChapterRecord(id=f"{target.id}:c1", book_id=target.id, position=1, title="OCR")
        paragraph = ParagraphRecord(
            id=f"{target.id}:p1", chapter_id=chapter.id, position=1, source_text=text
        )
        log = CleanAuditRecord(book_id=target.id, rule="header", before_text=text, after_text="")
        return ParseResult(target, (chapter,), (paragraph,), ParseDiagnostics(0, (), False), (log,))

    with pytest.raises(StorageError, match="Existing native IR"):
        repo.save_ocr_parse(parsed(book, "Should not overwrite"))
    assert repo.paragraphs("c1")[0].id == "p1"
    assert repo.get_book(book.id).source_type == SourceType.NATIVE_PDF

    scan = repo.get_or_create_ocr_book(BookRecord(title="Scan", source_sha256="scan"))
    assert scan.source_type == SourceType.OCR
    manual = CleanAuditRecord(book_id=scan.id, rule="manual", before_text="a", after_text="b")
    repo.log_cleaning(manual)
    imported = parsed(scan, "Page One")
    assert repo.save_ocr_parse(imported)
    initial_chapters = repo.chapters(scan.id)
    initial_paragraph = repo.paragraphs(initial_chapters[0].id)[0]
    assert not repo.save_ocr_parse(parsed(scan, "Page One"))
    assert repo.chapters(scan.id) == initial_chapters

    resumed = parsed(scan, "Pages One and Two")
    assert repo.save_ocr_parse(resumed)
    resumed_chapter = repo.chapters(scan.id)[0]
    resumed_paragraph = repo.paragraphs(resumed_chapter.id)[0]
    assert resumed_chapter.id != initial_chapters[0].id
    assert resumed_paragraph.source_text == "Pages One and Two"
    with pytest.raises(StorageError, match="Unknown record"):
        repo.save_draft_result(initial_paragraph.id, "已过时", "已过时")
    assert [log.before_text for log in repo.cleaning_logs(scan.id)] == ["a", "Pages One and Two"]
    repo.update_translation(resumed_paragraph.id, "译文", ParagraphStatus.DRAFTED)
    assert not repo.save_ocr_parse(replace(resumed, diagnostics=ParseDiagnostics(9, (), False)))
    with pytest.raises(StorageError, match="Existing translation work"):
        repo.save_ocr_parse(parsed(scan, "Page Three"))
    assert repo.paragraphs(resumed_chapter.id)[0].translation == "译文"
