from contextlib import ExitStack
from xml.etree import ElementTree as ET

import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.models import BookRecord, ChapterRecord, GlossaryTerm, ParagraphRecord
from typbook.storage.db import connect, init_db
from typbook.storage.memory import MemoryStore
from typbook.storage.repository import BookRepository
from typbook.translator.client import LLMResponse
from typbook.translator.prefix import build_chapter_prefix, translation_prefix
from typbook.translator.pricing import estimate_book
from typbook.translator.scheduler import translate_book

SERIES = "russian-history"
QUOTE = "The municipal council preserved the mémoire of the people in its public archives.[^7]"
VARIANT = QUOTE.replace("preserved", "preserves").replace("archives.", "archives!")
TRANSLATION = "市议会将民众的记忆留在公共档案中。〔A & B <初版>〕[^7]"


@pytest.fixture
def volume(tmp_path):
    with ExitStack() as stack:
        def create(name, *passages, **languages):
            path = tmp_path / f"{name}.db"
            init_db(path)
            repo = BookRepository(stack.enter_context(connect(path)))
            repo.create_book(BookRecord(id=name, title=name, **languages))
            repo.add_chapters([ChapterRecord(id="chapter", book_id=name, position=1)])
            repo.add_paragraphs([
                ParagraphRecord(id=f"p{i}", chapter_id="chapter", position=i,
                                role="blockquote", source_text=text)
                for i, text in enumerate(passages, 1)
            ])
            return repo, path

        yield create


def save_term(repo, book_id, source, target, **options):
    repo.save_term(GlossaryTerm(book_id=book_id, term_src=source, term_tgt=target, **options))


def run_cli(*args):
    result = CliRunner().invoke(app, [str(x) for x in args])
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


@pytest.fixture
def shared(tmp_path, volume):
    path = tmp_path / "shared.db"
    repo, _ = volume("Origin", QUOTE)
    repo.save_draft_result("p1", TRANSLATION, TRANSLATION)
    with MemoryStore(path) as store:
        assert store.ingest_book_tm(repo, "Origin", SERIES) == 1
    return path


def test_cli_cross_book_round_trip_and_search(tmp_path, volume, monkeypatch):
    path = tmp_path / "memory.db"
    monkeypatch.setenv("TYPBOOK_MEMORY_DB", str(tmp_path / "elsewhere.db"))
    source, path_a = volume("First", QUOTE)
    dest, path_b = volume("Second", QUOTE)
    save_term(source, "First", "council", "议会", approved=True, category="机构", note="译注")
    save_term(source, "First", "archives", "档案馆", approved=True)
    save_term(source, "First", "proposal", "草案")
    source.save_draft_result("p1", TRANSLATION, TRANSLATION)
    save_term(dest, "Second", "archives", "本书档案局", approved=True)
    args = ["--series", SERIES, "--memory-db", path]
    for _ in range(2):
        run_cli("memory", "push", path_a, *args, "--include-tm")
    listing = run_cli("memory", "list", "--memory-db", path)
    assert SERIES in listing and "2 terms, 1 TM entries" in listing
    run_cli("memory", "pull", path_b, *args, "--no-approve")
    council, = [t for t in dest.list_glossary_terms("Second") if t.term_src == "council"]
    assert (council.approved, council.term_tgt, council.category, council.note) == (
        False, "议会", "机构", "译注",
    )
    run_cli("memory", "pull", path_b, *args)
    assert {t.term_tgt for t in dest.approved_terms("Second")} == {"本书档案局", "议会"}
    run_cli("memory", "pull", path_b, *args, "--overwrite")
    assert {t.term_tgt for t in dest.approved_terms("Second")} == {"档案馆", "议会"}
    search = run_cli("memory", "search", VARIANT, *args, "--limit", 1)
    assert "fuzzy" in search and TRANSLATION in search and QUOTE in search
    assert "1.00 exact" in run_cli("memory", "search", QUOTE, "--memory-db", path)
    assert not (tmp_path / "elsewhere.db").exists()


class CaptureDraft:
    def __init__(self):
        self.calls = []

    def chat(self, messages, *, model):
        self.calls.append(tuple(m.content for m in messages))
        return LLMResponse("新译文", model, 10, 0, 10, 3)


def test_legacy_language_tags_reuse_the_same_series_and_tm_rows(shared, volume):
    repo, _ = volume("Reprint", QUOTE, target_language="zh-Hans")
    repo.save_draft_result("p1", TRANSLATION, TRANSLATION)
    with MemoryStore(shared) as store:
        with store.db:
            store.db.execute("UPDATE series_glossaries SET target_language='zh-CN'")
            store.db.execute("UPDATE tm_entries SET target_language='zh-CN'")
        assert store.list_series()[0]["target_language"] == "zh-Hans"
        assert store.ingest_book_tm(repo, "Reprint", SERIES) == 1
        assert store.list_series()[0]["tm_count"] == 1
        for tag in ("zh-Hans", "ZH", "zh-CN"):
            match, = store.query_tm_candidates(QUOTE, series_name=SERIES, target_language=tag)
            assert match.exact and match.source_book == "Reprint"
        assert not store.query_tm_candidates(QUOTE, series_name=SERIES, target_language="zh-HK")


def test_fuzzy_match_is_dynamic_only_and_preserves_source(shared, volume):
    repo, _ = volume("New", VARIANT)
    baseline = build_chapter_prefix(translation_prefix(repo.get_book("New"), [], "eco"), "")
    with MemoryStore(shared) as store:
        match, = store.query_tm_candidates(VARIANT, series_name=SERIES)
        assert 0.78 <= match.score < 1 and not match.exact
        assert match.source_text == QUOTE and match.target_text == TRANSLATION
        assert not store.query_tm_candidates(VARIANT, series_name=SERIES, target_language="de")
        assert not store.query_tm_candidates("No relation to the council's archive", series_name=SERIES)
    client = CaptureDraft()
    report = translate_book(repo, "New", client, preset="eco", memory_db=shared,
                            series=SERIES, tm_reuse_exact=True)
    assert (report.requests, report.tm_reused_paragraphs) == (1, 0)
    (system, prompt), = client.calls
    assert system.encode() == baseline.chapter_prefix
    node = ET.fromstring(prompt[prompt.index('<p id='):])
    assert node.attrib["id"] == "p1" and (node.text or node.findtext("src")) == VARIANT
    (memory,) = node.findall("tm")
    assert memory.text == TRANSLATION and float(memory.attrib["score"]) >= 0.78
    assert repo.paragraphs("chapter")[0].source_text == VARIANT


def test_punctuation_match_respects_high_threshold_without_becoming_exact(shared):
    punctuation = QUOTE.replace("archives.", "archives!")
    with MemoryStore(shared) as store:
        hit, = store.query_tm_candidates(punctuation, series_name=SERIES, threshold=0.999)
        assert not hit.exact and 0.999 <= hit.score < 1 and hit.display_score == "0.99"
        assert not store.query_tm_candidates(punctuation, series_name=SERIES, threshold=1.0)


@pytest.mark.parametrize("preset", ["eco", "balanced", "literary"])
def test_exact_reuse_writes_final_with_zero_requests(shared, volume, preset):
    source = QUOTE.upper().replace("MÉMOIRE", "MEMOIRE").replace(" ", "  ")
    repo, _ = volume("Next", source)
    options = {"series": SERIES, "memory_db": shared, "tm_reuse_exact": True, "preset": preset}
    estimate, = estimate_book(repo, "Next", **options)
    assert (estimate.tm_reused_paragraphs, estimate.requests, estimate.total_tokens) == (1, 0, 0)
    assert repo.paragraphs("chapter")[0].status == "pending"
    report = translate_book(repo, "Next", None, **options)
    assert report.tm_reused_paragraphs == 1 and report.requests == report.cost_usd == 0
    row, = repo.paragraphs("chapter")
    assert row.text_draft == row.text_final == TRANSLATION and row.source_text == source
    assert repo.usage("Next").total_tokens == 0
    again = translate_book(repo, "Next", None, **options)
    assert again.requests == again.tm_reused_paragraphs == 0


@pytest.mark.parametrize("source,reuse", [(QUOTE.replace("[^7]", "[^8]"), True), (QUOTE, False)])
def test_note_mismatch_or_disabled_reuse_requires_translation(shared, volume, source, reuse):
    repo, _ = volume("Next", source)
    client = CaptureDraft()
    result = translate_book(repo, "Next", client, preset="eco", series=SERIES, memory_db=shared,
                            tm_reuse_exact=reuse)
    assert result.tm_reused_paragraphs == 0 and result.requests == len(client.calls) == 1
    assert repo.paragraphs("chapter")[0].text_final == "新译文"


def test_cli_exact_only_auto_mount_and_offline_estimate(shared, volume):
    origin, _ = volume("Terms")
    save_term(origin, "Terms", "council", "市议会", approved=True)
    with MemoryStore(shared) as store:
        store.push_book_to_series(origin, "Terms", SERIES)
    repo, path = volume("Next", QUOTE)
    flags = ["--series", SERIES, "--tm-reuse-exact", "--memory-db", shared, "--preset", "eco"]
    run_cli("estimate", path, *flags)
    preview = run_cli("translate", path, *flags, "--dry-run")
    assert "requests 0" in preview and "TM reused paragraphs: 1" in preview
    assert not repo.approved_terms("Next") and repo.paragraphs("chapter")[0].status == "pending"
    output = run_cli("translate", path, *flags)
    assert "TM reused paragraphs: 1" in output
    assert repo.approved_terms("Next")[0].term_tgt == "市议会"
    assert repo.paragraphs("chapter")[0].text_final == TRANSLATION


def test_without_series_avoids_shared_db(volume, tmp_path, monkeypatch):
    path = tmp_path / "unused" / "memory.db"
    monkeypatch.setenv("TYPBOOK_MEMORY_DB", str(path))
    repo, _ = volume("New", QUOTE)
    client = CaptureDraft()
    options = {"preset": "eco", "tm_reuse_exact": True}
    estimate, = estimate_book(repo, "New", **options)
    result = translate_book(repo, "New", client, **options)
    assert result.requests == estimate.requests == 1
    assert result.tm_reused_paragraphs == estimate.tm_reused_paragraphs == 0
    assert "<tm" not in client.calls[0][1] and not path.parent.exists()


def test_default_namespace_deduplicates_within_each_language_pair(volume, tmp_path):
    en, _ = volume("English", QUOTE)
    en.save_draft_result("p1", TRANSLATION, TRANSLATION)
    fr, _ = volume("French", QUOTE, target_language="fr")
    french = "Le conseil municipal conserve la mémoire du peuple.[^7]"
    fr.save_draft_result("p1", french, french)
    with MemoryStore(tmp_path / "memory.db") as store:
        for repo, book_id in ((en, "English"), (fr, "French"), (en, "English")):
            store.ingest_book_tm(repo, book_id, None)
        assert store.list_series()[0]["tm_count"] == 2
        found = store.query_tm_candidates(QUOTE, series_name="default", source_language="en",
                                          target_language="fr")
        assert [m.target_text for m in found] == [french]


def test_search_sees_committed_entries_during_memory_write(shared):
    with MemoryStore(shared) as writer:
        assert writer.db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert writer.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        with writer.db:
            writer.db.execute("DELETE FROM tm_entries")
            with MemoryStore(shared) as reader:
                assert reader.query_tm_candidates(QUOTE, series_name=SERIES)[0].exact


def test_interrupted_publication_rolls_back_terms_and_entries(tmp_path, volume, monkeypatch):
    repo, _ = volume("First", QUOTE)
    repo.save_draft_result("p1", TRANSLATION, TRANSLATION)
    save_term(repo, "First", "council", "议会", approved=True)
    browse = repo.paragraph_browse_rows

    def interrupted(book_id):
        yield from browse(book_id)
        raise OSError("Interrupted while reading the book")

    with MemoryStore(tmp_path / "memory.db") as store:
        with monkeypatch.context() as local:
            local.setattr(repo, "paragraph_browse_rows", interrupted)
            with pytest.raises(OSError, match="Interrupted"):
                store.publish_book(repo, "First", SERIES, include_tm=True)
        assert store.list_series() == []
        assert store.publish_book(repo, "First", SERIES, include_tm=True) == (1, 1)


def test_mixed_exact_and_fuzzy_work_in_one_run(shared, volume):
    repo, path = volume("Mixed", QUOTE, VARIANT)
    flags = ["--series", SERIES, "--tm-reuse-exact", "--memory-db", shared, "--preset", "eco"]
    preview = run_cli("translate", path, *flags, "--dry-run")
    assert "requests 1" in preview and "TM reused paragraphs: 1" in preview
    run_cli("translate", path, *flags, "--max-cost-usd", 0)
    first, second = repo.paragraphs("chapter")
    assert first.text_final == TRANSLATION and second.status == "pending"
    client = CaptureDraft()
    resumed = translate_book(repo, "Mixed", client, series=SERIES, tm_reuse_exact=True,
                             memory_db=shared, preset="eco")
    assert resumed.requests == 1 and resumed.tm_reused_paragraphs == 0
    assert repo.paragraphs("chapter")[1].text_final == "新译文"
