import csv
import json
from hashlib import sha256
from xml.etree import ElementTree as ET

import httpx
import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.errors import BatchAlignmentError, TypbookError
from typbook.domain.models import BookProfile, ChapterRecord, GlossaryTerm, ParagraphRecord
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.translator.batcher import batches, encode_batch, parse_batch
from typbook.translator.client import ChatMessage, LLMResponse, OpenAICompatibleClient
from typbook.translator.prefix import build_book_prefix
from typbook.translator.prep import book_samples
from typbook.translator.pricing import estimate_book
from typbook.translator.prompts import CHAPTER_SUMMARY_PROMPT, PREP_BOOK_BRIEF_PROMPT
from typbook.translator.scheduler import translate_book


class Fake:
    def __init__(self, *, bad=None, interrupt=None):
        self.calls = []
        self.bad = bad
        self.interrupt = interrupt

    def chat(self, messages, *, model):
        if len(self.calls) == self.interrupt:
            raise KeyboardInterrupt
        system, user = [m.content for m in messages]
        ids = []
        if system == PREP_BOOK_BRIEF_PROMPT:
            stage = "glossary"
            content = (
                "```json\n"
                + json.dumps(
                    {
                        "profile": {"genre": "历史"},
                        "terms": [{"term_src": "river", "term_tgt": "河流", "approved": True}],
                        "translated_title": "书名",
                    }
                )
                + "\n```"
            )
        elif system == CHAPTER_SUMMARY_PROMPT:
            stage = "summary"
            content = "摘要" * 110
        else:
            xml = ET.fromstring("<batch>" + user[user.index("<p id=") :] + "</batch>")
            ids = [p.attrib["id"] for p in xml]
            stage = "polish" if xml[0].find("draft") is not None else "draft"
            content = "\n".join(
                f'<p id="{pid}">{"润" if stage == "polish" else "初"} 译...</p>'
                for pid in ids
                if pid != self.bad
            )
            content = "```xml\n" + content + "\n```"
        self.calls.append((stage, model, system, ids))
        return LLMResponse(content, model, 80, 30, 50, 20)


def test_prefix_and_persisted_usage(repo, book):
    fake = Fake()
    result = translate_book(repo, book.id, fake, max_batch_items=1)
    first, second, third = [c[2].encode() for c in fake.calls]
    assert first == second and first != third
    assert first.startswith(build_book_prefix(book, []).book_prefix)
    assert third.startswith(build_book_prefix(book, []).book_prefix)
    runs = repo.db.execute("SELECT * FROM translation_runs ORDER BY rowid").fetchall()
    assert [r["chapter_prefix_sha256"] for r in runs] == [
        sha256(p).hexdigest() for p in (first, second, third)
    ]
    assert len({r["book_prefix_sha256"] for r in runs}) == 1
    assert [r["input_cache_hit_tokens"] for r in runs] == [30] * 3
    usage = repo.usage(book.id)
    assert result.requests == result.drafted == 3
    assert usage.cost_usd == result.cost_usd and usage.total_tokens == 300
    assert len(repo.cleaning_logs(book.id)) == 6
    for p in repo.paragraphs("c1"):
        assert p.text_draft == "初 译..." and p.text_final == p.translation == "初译……"


@pytest.mark.parametrize("auto", [False, True])
def test_prep_fences_scope_and_reuse(repo, book, auto):
    repo.update_book_profile(book.id, BookProfile())
    repo.update_chapter_summary("c1", "")
    repo.update_chapter_summary("c2", "")
    repo.set_chapter_skipped(book.id, [2])
    fake = Fake()
    kwargs = {"auto_approve_glossary": auto}
    (estimate,) = estimate_book(repo, book.id, preset="balanced")
    result = translate_book(repo, book.id, fake, **kwargs)
    assert estimate.prep_requests == 2 and estimate.requests == result.requests == 3
    assert [c[0] for c in fake.calls] == ["glossary", "summary", "draft"]
    assert [
        row[0] for row in repo.db.execute("SELECT stage FROM translation_runs ORDER BY rowid")
    ] == ["glossary", "summary", "draft"]
    (term,) = repo.list_glossary_terms(book.id)
    assert term.term_src == "river" and term.approved is auto
    assert ("river\t河流" in fake.calls[-1][2]) is auto
    assert repo.get_book(book.id).approved_title == "书名"
    assert [len(c.summary) for c in repo.chapters(book.id)] == [200, 0]
    assert translate_book(repo, book.id, fake, **kwargs).requests == 0
    assert translate_book(repo, book.id, fake, **kwargs, retranslate=True).requests == 1


def test_sample_bounds_skips_and_representatives(repo, book):
    repo.set_chapter_skipped(book.id, [1, 2])
    for i in range(21):
        cid = f"s{i}"
        repo.add_chapters([ChapterRecord(id=cid, book_id=book.id, position=i + 3)])
        repo.add_paragraphs(
            [
                ParagraphRecord(id=f"{cid}-{j}", chapter_id=cid, position=j, source_text="x" * 1901)
                for j in range(5)
            ]
        )
    sample = book_samples(repo, book.id)
    assert len(sample) == 40 and all(len(s["text"]) == 1800 for s in sample)
    assert [s["id"] for s in sample[:6]] == ["s0-0", "s0-2", "s0-4", "s1-0", "s1-2", "s1-4"]


def test_alignment_isolation_charges_every_response(repo, book):
    fake = Fake(bad="p2")
    result = translate_book(repo, book.id, fake, preset="eco")
    assert [c[3] for c in fake.calls] == [
        ["p1", "p2"],
        ["p1", "p2"],
        ["p1"],
        ["p2"],
        ["p2"],
        ["p3"],
    ]
    assert (result.requests, result.drafted, result.failed) == (6, 2, 1)
    assert repo.usage(book.id).total_tokens == 600
    good, bad = repo.paragraphs("c1")
    assert good.status == "drafted" and bad.status == "failed" and bad.error_message
    retry = Fake()
    assert translate_book(repo, book.id, retry, preset="eco", retry_failed=True).drafted == 1
    assert retry.calls[0][3] == ["p2"]


def test_resume_after_interrupt_and_in_place_upgrade(repo, book):
    with pytest.raises(KeyboardInterrupt):
        translate_book(repo, book.id, Fake(interrupt=1), preset="eco", max_batch_items=1)
    assert [p.status for p in repo.paragraphs("c1")] == ["drafted", "pending"]
    second = Fake()
    translate_book(repo, book.id, second, preset="eco")
    assert [c[3] for c in second.calls] == [["p2"], ["p3"]]
    old = {p.id: p.text_draft for c in repo.chapters(book.id) for p in repo.paragraphs(c.id)}
    literary = Fake()
    (estimate,) = estimate_book(repo, book.id, preset="literary")
    assert estimate.requests == estimate.polish_batches == 2
    result = translate_book(repo, book.id, literary, preset="literary")
    assert result.drafted == 0 and result.polished == 3
    assert {(c[0], c[1]) for c in literary.calls} == {("polish", "deepseek-reasoner")}
    for c in repo.chapters(book.id):
        for p in repo.paragraphs(c.id):
            assert p.text_draft == old[p.id] and p.text_polished == "润 译..."
            assert p.text_final == p.translation == "润译……" and p.status == "polished"
    assert translate_book(repo, book.id, literary, preset="literary").requests == 0


@pytest.mark.parametrize("stage", ["draft", "glossary", "summary", "bad"])
def test_budget_stops_before_next_call(repo, book, stage):
    if stage == "glossary":
        repo.update_book_profile(book.id, BookProfile())
    if stage == "summary":
        repo.update_chapter_summary("c1", "")
    fake = Fake(bad="p2" if stage == "bad" else None)
    result = translate_book(repo, book.id, fake, max_cost_usd=1e-9)
    assert result.budget_reached and result.requests == len(fake.calls) == 1
    assert result.cost_usd == repo.usage(book.id).cost_usd > 0
    assert result.drafted == (2 if stage == "draft" else 0)
    assert repo.status_counts(book.id)["failed"] == 0
    assert translate_book(repo, book.id, fake, retranslate=True, max_cost_usd=0).requests == 0
    assert repo.status_counts(book.id)["drafted"] == result.drafted


def test_range_and_retranslate_dry_run(repo, book):
    translate_book(repo, book.id, Fake(), preset="eco")
    repo.mark_paragraph_failed("p1", "polish failed")
    repo.set_chapter_skipped(book.id, [2])
    scoped = {"chapter_seq_indices": [1], "paragraph_ids": ["p1", "p3"]}
    (estimate,) = estimate_book(repo, book.id, preset="literary", retry_failed=True, **scoped)
    assert estimate.polish_batches == 1 and estimate.draft_batches == 0
    assert repo.paragraphs("c1")[0].status == "failed"
    fake = Fake()
    translate_book(repo, book.id, fake, preset="literary", retry_failed=True, **scoped)
    assert fake.calls[0][3] == ["p1"]
    translate_book(repo, book.id, fake, preset="eco", retranslate=True, **scoped)
    assert [p.status for p in repo.paragraphs("c1")] == ["drafted", "drafted"]
    assert (
        repo.paragraphs("c1")[0].text_polished == ""
        and repo.paragraphs("c2")[0].status == "skipped"
    )


@pytest.mark.parametrize(
    "content",
    [
        "",
        '<p id="a"> </p>',
        '<p id="b">x</p>',
        '<p id="a">x</p><p id="a">y</p>',
        '<p id="a">x</p>trailing',
        '<p id="a"><src>x</src></p>',
    ],
)
def test_strict_alignment(content):
    with pytest.raises(BatchAlignmentError):
        parse_batch(content, ["a"])


def test_batch_caps_and_escaping(repo, book):
    a, b = repo.paragraphs("c1")
    odd = a.model_copy(update={"source_text": "A < B & C", "id": 'a"b', "text_draft": "译&"})
    node = ET.fromstring(encode_batch([odd], polish=True))
    assert (node.get("id"), node.findtext("src"), node.findtext("draft")) == (
        odd.id,
        odd.source_text,
        odd.text_draft,
    )
    assert list(batches([a, b], max_batch_chars=1)) == [[a], [b]]
    assert next(iter(batches([a, b.model_copy(update={"position": 3})]))) == [a]


def test_cli_workflow(db_path, repo, book, tmp_path, monkeypatch):
    def forbid(*args, **kwargs):
        raise AssertionError("Dry-run constructed an HTTP client")

    monkeypatch.setattr("typbook.cli.translation.OpenAICompatibleClient", forbid)
    runner = CliRunner()

    def invoke(command, *opts):
        result = runner.invoke(app, [command, str(db_path), *opts])
        assert result.exit_code == 0, (result.output, result.exception)
        return result.output

    assert "Test Book" in invoke("chapters")
    repo.save_draft_result("p1", "初译", "初译")
    repo.save_draft_result("p2", "初译", "初译")
    repo.save_polish_result("p2", "润色", "润色")
    invoke("skip-chapter", "--chapter", "1", "--chapter", "2")
    assert repo.status_counts(book.id)["skipped"] == 3
    invoke("skip-chapter", "--chapter", "1", "--unskip")
    assert [p.status for p in repo.paragraphs("c1")] == ["drafted", "polished"]
    repo.save_term(GlossaryTerm(book_id=book.id, term_src="a\tb", term_tgt="初稿"))
    path = tmp_path / "terms.tsv"
    invoke("glossary", "--export", str(path))
    with path.open(encoding="utf-8", newline="") as f:
        (row,) = csv.DictReader(f, delimiter="\t")
    row.update(term_tgt="定译")
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=row.keys(), delimiter="\t")
        writer.writeheader()
        writer.writerow(row)
    invoke("glossary", "--import", str(path))
    assert "定译" in invoke("glossary", "--approve-all")
    assert repo.approved_terms(book.id)[0].term_src == "a\tb"
    assert "polish batches 1" in invoke(
        "translate",
        "--preset",
        "literary",
        "--chapters",
        "1-2",
        "--paragraphs",
        "p1,p3",
        "--dry-run",
    )
    assert "draft batches 1" in invoke(
        "translate", "--paragraphs", "1-3", "--retranslate", "--dry-run"
    )
    assert repo.usage(book.id).total_tokens == 0 and repo.paragraphs("c1")[1].status == "polished"


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        (
            {
                "prompt_cache_hit_tokens": 75,
                "prompt_cache_miss_tokens": 25,
                "prompt_tokens_details": {"cached_tokens": 10},
            },
            (75, 25),
        ),
        ({"prompt_tokens_details": {"cached_tokens": 30}}, (30, 70)),
        ({}, (0, 100)),
    ],
)
def test_http_usage_and_reasoner(extra, expected):
    def handler(request):
        assert request.url == httpx.URL("https://mock.invalid/v1/chat/completions")
        assert request.headers["Authorization"] == "Bearer offline-test"
        body = json.loads(request.content)
        assert "temperature" not in body and body["messages"][0]["content"] == "test"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "completion_tokens_details": {"reasoning_tokens": 9},
                    **extra,
                },
            },
        )

    with OpenAICompatibleClient(
        api_key="offline-test",
        base_url="https://mock.invalid/v1",
        transport=httpx.MockTransport(handler),
    ) as client:
        response = client.chat([ChatMessage("user", "test")], model="deepseek-reasoner")
    assert (response.input_tokens, response.output_tokens, response.reasoning_tokens) == (
        100,
        20,
        9,
    )
    assert (response.cache_hit_tokens, response.cache_miss_tokens) == expected


@pytest.mark.parametrize(
    ("statuses", "count", "ok"),
    [
        ([429, 503, 200], 3, True),
        ([500, 500, 500], 3, False),
        ([401], 1, False),
        (["timeout", 200], 2, True),
        (["connect"], 1, False),
    ],
)
def test_http_retry_boundaries(statuses, count, ok):
    attempts, sleeps = [], []

    def handler(request):
        status = statuses[len(attempts)]
        attempts.append(status)
        assert json.loads(request.content)["temperature"] == 0.2
        if status == "timeout":
            raise httpx.ReadTimeout("mock timeout")
        if status == "connect":
            raise httpx.ConnectError("mock connect")
        return httpx.Response(
            status,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            },
        )

    with OpenAICompatibleClient(
        api_key="offline-test", transport=httpx.MockTransport(handler), sleep=sleeps.append
    ) as client:
        if ok:
            assert client.chat([], model="deepseek-chat").content == "ok"
        else:
            with pytest.raises(TypbookError):
                client.chat([], model="deepseek-chat")
    assert len(attempts) == count and sleeps == [0.5, 1.0][: count - 1]


def test_automatic_phase_two_migration_on_open(db_path, repo, book):
    # Construct an old database in tmp_path, including a completed translation.
    with repo.db:
        repo.db.execute("UPDATE paragraphs SET translation='旧稿',status='drafted' WHERE id='p1'")
        repo.db.execute("UPDATE paragraphs SET translation='定稿',status='polished' WHERE id='p2'")
        for column in ("text_draft", "text_polished", "text_final", "error_message"):
            repo.db.execute(f"ALTER TABLE paragraphs DROP COLUMN {column}")
    for _ in range(2):
        with connect(db_path) as db:
            old, polished = BookRepository(db).paragraphs("c1")
            assert old.text_draft == old.text_final == old.translation == "旧稿"
            assert polished.text_polished == polished.text_final == polished.translation == "定稿"
            assert not polished.text_draft and not old.error_message


def test_invalid_prep_is_billed_and_can_resume(repo, book):
    repo.update_book_profile(book.id, BookProfile())

    class Broken:
        def chat(self, messages, *, model):
            return LLMResponse("{}", model, 20, 0, 20, 1)

    with pytest.raises(TypbookError):
        translate_book(repo, book.id, Broken())
    assert repo.usage(book.id).total_tokens == 21
    assert not repo.get_book(book.id).profile.genre and not repo.list_glossary_terms(book.id)
    assert translate_book(repo, book.id, Fake()).drafted == 3


def test_cold_upgrade_prepares_only_missing_metadata(repo, book):
    repo.update_book_profile(book.id, BookProfile())
    repo.update_chapter_summary("c2", "")
    translate_book(repo, book.id, Fake(), preset="eco")
    fake = Fake()
    (estimate,) = estimate_book(repo, book.id, preset="literary")
    result = translate_book(repo, book.id, fake, preset="literary")
    assert estimate.requests == result.requests == 4
    assert [c[0] for c in fake.calls] == ["glossary", "summary", "polish", "polish"]
    assert result.drafted == 0 and result.polished == 3


def test_complete_literary_uses_same_prefix_for_both_passes(repo, book):
    fake = Fake()
    result = translate_book(repo, book.id, fake, preset="literary", max_batch_items=1)
    assert result.drafted == result.polished == 3
    draft = {tuple(ids): sys for stage, _, sys, ids in fake.calls if stage == "draft"}
    polish = {tuple(ids): sys for stage, _, sys, ids in fake.calls if stage == "polish"}
    assert draft == polish and set(draft) == {("p1",), ("p2",), ("p3",)}


def test_atomic_batch_on_storage_failure(repo, book, monkeypatch):
    save = repo.save_draft_result

    def fail_second(pid, *args, **kwargs):
        if pid == "p2":
            raise OSError("simulated disk write error")
        return save(pid, *args, **kwargs)

    monkeypatch.setattr(repo, "save_draft_result", fail_second)
    with pytest.raises(OSError, match="simulated"):
        translate_book(repo, book.id, Fake(), preset="eco")
    assert repo.status_counts(book.id)["pending"] == 3 and repo.cleaning_logs(book.id) == []
    assert repo.usage(book.id).total_tokens == 100


def test_cli_live_transport_progress_and_resume(repo, db_path, book, monkeypatch):
    from contextlib import nullcontext

    fake = Fake()
    monkeypatch.setattr(
        "typbook.cli.translation.OpenAICompatibleClient", lambda **kwargs: nullcontext(fake)
    )
    args = ["translate", str(db_path), "--preset", "eco", "--chapters", "1,2"]
    first = CliRunner().invoke(app, [*args, "--max-cost-usd", "0.000000001"])
    assert first.exit_code == 0, first.output
    assert "Drafted 2" in first.output and "Budget reached" in first.output
    assert "cache hit 37.5%" in first.output and "USD" in first.output
    second = CliRunner().invoke(app, args)
    assert second.exit_code == 0 and "Drafted 1" in second.output
    assert [c[3] for c in fake.calls] == [["p1", "p2"], ["p3"]]


def test_approved_selection_and_stats(repo, book):
    chapter, other = repo.list_chapter_stats(book.id)
    assert [chapter.seq_index, other.seq_index] == [1, 2]
    assert (chapter.chapter_id, chapter.paragraph_count, chapter.pending) == ("c1", 2, 2)
    assert chapter.char_count == sum(len(p.source_text) for p in repo.paragraphs("c1"))
    terms = [GlossaryTerm(book_id=book.id, term_src=s, term_tgt="译名") for s in ("east", "river")]
    repo.upsert_glossary_terms(book.id, terms)
    repo.approve_glossary_terms(book.id, [terms[0].id])
    assert [t.id for t in repo.list_glossary_terms(book.id, approved_only=True)] == [terms[0].id]


def test_http_credential_precedence_without_process_environment(monkeypatch):
    from types import SimpleNamespace

    synthetic = {"DEEPSEEK_API_KEY": "test-deepseek", "OPENAI_API_KEY": "test-openai"}
    monkeypatch.setattr("typbook.translator.client.os", SimpleNamespace(getenv=synthetic.get))
    seen = []

    def handler(request):
        seen.append(request.headers["Authorization"])
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    transport = httpx.MockTransport(handler)
    for key in ("test-explicit", None, None):
        with OpenAICompatibleClient(api_key=key, transport=transport) as client:
            client.chat([], model="deepseek-chat")
        if len(seen) == 2:
            del synthetic["DEEPSEEK_API_KEY"]
    assert seen == ["Bearer test-explicit", "Bearer test-deepseek", "Bearer test-openai"]
