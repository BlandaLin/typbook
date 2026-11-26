import sqlite3
from decimal import Decimal

import pytest

from typbook.domain.errors import StorageError
from typbook.domain.models import (
    BookRecord,
    CleanAuditRecord,
    GlossaryTerm,
    ParagraphRecord,
    ParagraphStatus,
    PresetName,
    TranslationRunRecord,
)
from typbook.storage.db import connect, init_db

TABLES = {
    "books",
    "chapters",
    "paragraphs",
    "glossary_terms",
    "translation_runs",
    "clean_audit_logs",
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
