import csv
import json
from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256
from urllib.parse import quote
from xml.etree import ElementTree as ET

import httpx
import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.errors import BatchAlignmentError, TypbookError
from typbook.domain.models import (
    BookProfile,
    ChapterRecord,
    GlossaryTerm,
    ModelPricing,
    ModelSlotConfig,
    ParagraphRecord,
)
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.translator.batcher import batches, encode_batch, parse_batch, parse_single
from typbook.translator.client import (
    ChatMessage,
    FatalLLMError,
    LLMResponse,
    OpenAICompatibleClient,
)
from typbook.translator.prefix import build_book_prefix, translation_prefix
from typbook.translator.prep import book_samples
from typbook.translator.pricing import charge, estimate_book, model_rates, price_for
from typbook.translator.prompts import (
    CHAPTER_SUMMARY_PROMPT,
    CHAPTER_TITLE_PROMPT,
    PREP_BOOK_BRIEF_PROMPT,
    SINGLE_DRAFT_INSTRUCTIONS,
    SINGLE_POLISH_INSTRUCTIONS,
)
from typbook.translator.scheduler import translate_book


class Fake:
    def __init__(self, *, bad=None, interrupt=None, terms=None):
        self.calls = []
        self.bad = bad
        self.interrupt = interrupt
        self.terms = terms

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
                        "terms": (
                            self.terms if self.terms is not None else
                            [{"term_src": "river", "term_tgt": "河流", "approved": True}]
                        ),
                        "translated_title": "书名",
                    }
                )
                + "\n```"
            )
        elif system == CHAPTER_SUMMARY_PROMPT:
            stage = "summary"
            content = "摘要" * 110
        elif user.startswith(CHAPTER_TITLE_PROMPT + "\n\n"):
            stage = "title"
            content = "```text\n河流与城市\n```"
        elif user.startswith((SINGLE_DRAFT_INSTRUCTIONS, SINGLE_POLISH_INSTRUCTIONS)):
            sources = {
                "A river ran east.": "p1",
                "The rain stopped.": "p2",
                "They left the city.": "p3",
            }
            stage = "polish" if user.startswith(SINGLE_POLISH_INSTRUCTIONS) else "draft"
            if stage == "polish":
                source = ET.fromstring(user[user.index("<p id="):]).findtext("src")
            else:
                assert '<p id=' not in user
                source = user.split("\n原文\n", 1)[1]
            ids = [sources[source]]
            text = "润 译..." if stage == "polish" else "初 译..."
            content = "```\n```" if ids[0] == self.bad else f" ~~~text/plain\r\n {text}\r\n~~~ "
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


@pytest.mark.parametrize("fallback", [False, True])
def test_think_prefix_is_removed_from_prep_batch_and_single_translation(repo, book, fallback):
    repo.update_book_profile(book.id, BookProfile())

    class ThinkingModel(Fake):
        def chat(self, messages, *, model):
            reply = super().chat(messages, model=model)
            if fallback and '<p id=' in messages[-1].content:
                reply = replace(reply, content="Unaligned response")
            return replace(reply, content="<think>let me think...\n</think>\n" + reply.content)

    result = translate_book(repo, book.id, ThinkingModel(), preset="balanced")
    assert (result.requests, result.drafted, result.failed) == (3 + 2 * fallback, 3, 0)
    assert repo.get_book(book.id).approved_title == "书名"
    assert [term.term_tgt for term in repo.list_glossary_terms(book.id)] == ["河流"]
    assert [p.text_draft for c in ("c1", "c2") for p in repo.paragraphs(c)] == ["初 译..."] * 3


def test_unclosed_think_prefix_is_discarded_and_inline_literal_is_preserved():
    with pytest.raises(BatchAlignmentError, match="Empty single"):
        parse_single(" \n<think>Unclosed reasoning")
    assert parse_single("正文保留字面标签 <think>") == "正文保留字面标签 <think>"


def test_unknown_model_uses_zero_rates_with_explicit_unpriced_flag(repo, book):
    model = "qwen2.5:14b"
    rate = price_for(model_rates(), model)
    assert rate == ModelPricing.unpriced(model)
    assert rate.is_unpriced and charge(rate, 100, 100, 100) == 0
    slots = ModelSlotConfig(fast_model=model, smart_model=model)
    (estimate,) = estimate_book(repo, book.id, preset="literary", slots=slots)
    assert estimate.requests and estimate.cost_usd == 0 and estimate.unpriced_models == (model,)

    override = ModelPricing(
        model=model, input_cache_hit_per_1m=1, input_cache_miss_per_1m=2, output_per_1m=3,
    )
    (estimated_priced,) = estimate_book(
        repo, book.id, preset="eco", slots=slots, pricing={model: override},
    )
    assert estimated_priced.cost_usd > 0 and not estimated_priced.unpriced_models


def test_ollama_cli_smoke_without_auth_usage_or_thinking_in_translation(
    repo, book, db_path, monkeypatch,
):
    model = "deepseek-r1:8b"
    sent = []

    def respond(request):
        assert str(request.url) == "http://127.0.0.1:11434/v1/chat/completions"
        assert "Authorization" not in request.headers
        assert request.extensions["timeout"]["read"] == 333
        payload = json.loads(request.content)
        assert payload["model"] == model
        prompt = payload["messages"][-1]["content"]
        batch = ET.fromstring("<batch>" + prompt[prompt.index("<p id="):] + "</batch>")
        sent.append([item.attrib["id"] for item in batch])
        return httpx.Response(200, json={
            "object": "chat.completion",
            "model": model,
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": (
                        "<think>Align the two source passages.\n</think>\n"
                        '<p id="p1">河流向东流。</p>\n<p id="p2">雨停了。</p>'
                    ),
                },
                "finish_reason": "stop",
            }],
        })

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        "typbook.cli.translation.OpenAICompatibleClient",
        lambda **kwargs: OpenAICompatibleClient(**kwargs, transport=transport),
    )
    result = CliRunner().invoke(app, [
        "translate", str(db_path), "--preset", "eco", "--chapters", "1",
        "--base-url", "http://127.0.0.1:11434", "--fast-model", model, "--smart-model", model,
        "--timeout", "333",
    ])
    assert result.exit_code == 0, (result.output, result.exception)
    assert sent == [["p1", "p2"]]
    assert "Drafted 2, polished 0, failed 0" in result.output
    assert "USD 0.000000000" in result.output and "unpriced model" in result.output
    assert [(row.status, row.text_final) for row in repo.paragraphs("c1")] == [
        ("drafted", "河流向东流。"), ("drafted", "雨停了。"),
    ]
    assert repo.unpriced_models(book.id) == [model]
    usage = repo.usage(book.id)
    assert usage.total_tokens == usage.cost_usd == 0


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
        ["p1"],
        ["p2"],
        ["p2"],
        ["p3"],
    ]
    assert (result.requests, result.drafted, result.failed) == (5, 2, 1)
    assert repo.usage(book.id).total_tokens == 500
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
    assert {(c[0], c[1]) for c in literary.calls} == {("polish", "deepseek-chat")}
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
    odd = a.model_copy(
        update={"source_text": "A < B & C > D", "id": 'a"b', "text_draft": "甲 < 乙 & 丙 > 丁"}
    )
    node = ET.fromstring(encode_batch([odd], polish=True))
    assert (node.get("id"), node.findtext("src"), node.findtext("draft")) == (
        odd.id,
        odd.source_text,
        odd.text_draft,
    )
    assert list(batches([a, b], max_batch_chars=1)) == [[a], [b]]
    assert next(iter(batches([a, b.model_copy(update={"position": 3})]))) == [a]


def test_batch_translation_round_trip_and_single_plain_text(repo, book):
    source = "A < B & C > D"
    draft = "甲 < 乙 & 丙 > 丁"
    with repo.db:
        repo.db.execute("UPDATE paragraphs SET source_text=? WHERE id='p1'", (source,))

    class Echo:
        def chat(self, messages, *, model):
            user = messages[-1].content
            if user.startswith(SINGLE_DRAFT_INSTRUCTIONS):
                assert user.endswith("They left the city.") and '<p id=' not in user
                content = "  原样 < 保留 > &  "
            elif user.startswith(SINGLE_POLISH_INSTRUCTIONS):
                paragraph = ET.fromstring(user[user.index("<p id="):])
                assert paragraph.attrib == {"id": "p3", "role": "body"}
                assert paragraph.findtext("draft") == "原样 < 保留 > &"
                content = "  原样 < 定稿 > &  "
            else:
                xml = ET.fromstring("<batch>" + user[user.index("<p id=") :] + "</batch>")
                first, second = xml
                if first.find("draft") is None:
                    assert first.text == source
                else:
                    assert first.findtext("src") == source and first.findtext("draft") == draft
                assert [first.get("id"), second.get("id")] == ["p1", "p2"]
                content = (
                    "```xml\r\n  <p\r\n id = 'p2'> 另译 </p>\r\n"
                    '  <p id="p1" >\n甲 &lt; 乙 &amp; 丙 &gt; 丁\n</p> \r\n```'
                )
            return LLMResponse(content, model, 80, 30, 50, 20)

    result = translate_book(repo, book.id, Echo(), preset="literary")
    assert (result.requests, result.drafted, result.polished, result.failed) == (4, 3, 3, 0)
    first = repo.paragraphs("c1")[0]
    assert first.text_draft == first.text_polished == draft
    (single,) = repo.paragraphs("c2")
    assert single.text_draft == "原样 < 保留 > &"
    assert single.text_polished == "原样 < 定稿 > &"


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


@pytest.mark.parametrize(("base_url", "endpoint", "local"), [
    ("http://localhost:11434", "http://localhost:11434/v1/chat/completions", True),
    ("http://127.0.0.1:8000/", "http://127.0.0.1:8000/v1/chat/completions", True),
    ("http://[::1]:1234/v1", "http://[::1]:1234/v1/chat/completions", True),
    ("http://0.0.0.0:8000", "http://0.0.0.0:8000/v1/chat/completions", True),
    ("https://api.openai.com/v1///", "https://api.openai.com/v1/chat/completions", False),
    (
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", False,
    ),
    ("https://api.deepseek.com", "https://api.deepseek.com/chat/completions", False),
    ("https://mock.invalid/custom/chat/completions", "https://mock.invalid/custom/chat/completions", False),
])
def test_http_endpoint_normalization_and_optional_auth(base_url, endpoint, local):
    def handler(request):
        assert str(request.url) == endpoint
        assert request.headers.get("Authorization") == (None if local else "Bearer synthetic-key")
        assert request.extensions["timeout"]["read"] == 120
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    with OpenAICompatibleClient(
        base_url=base_url, api_key="" if local else "synthetic-key",
        transport=httpx.MockTransport(handler),
    ) as client:
        reply = client.chat([], model="qwen2.5:14b")
    assert reply == LLMResponse("ok", "qwen2.5:14b", 0, 0, 0, 0)


@pytest.mark.parametrize("base_url", [
    "https://synthetic-url-secret@mock.invalid/v1",
    "https://mock.invalid/v1?secret=synthetic-url-secret",
    "https://mock.invalid/v1#synthetic-url-secret",
])
def test_http_rejects_unsafe_endpoint_without_exposing_url(base_url):
    with pytest.raises(TypbookError, match="^Invalid chat base URL$"):
        OpenAICompatibleClient(base_url=base_url, api_key="synthetic-key")


@pytest.mark.parametrize(("usage", "expected"), [
    ([], (0, 0, 0, 0, 0)),
    ({"completion_tokens": 7}, (0, 0, 0, 7, 0)),
    ({"prompt_tokens": 30, "prompt_cache_miss_tokens": 10}, (30, 20, 10, 0, 0)),
    ({"prompt_cache_hit_tokens": 12, "completion_tokens_details": "bad"}, (0, 12, 0, 0, 0)),
])
def test_http_partial_usage_is_accepted(usage, expected):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={
        "choices": [{"message": {"content": "ok"}}], "usage": usage,
    }))
    with OpenAICompatibleClient(base_url="http://localhost", transport=transport) as client:
        result = client.chat([], model="model")
    assert result == LLMResponse("ok", "model", *expected)


@pytest.mark.parametrize(
    ("statuses", "count", "ok"),
    [
        ([429, 503, 200], 3, True),
        ([500, 500, 500], 3, False),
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


@pytest.mark.parametrize("status", [401, 403, 404, 429, 503])
def test_http_errors_are_bounded_and_redacted(status, caplog):
    key = "synthetic+secret/key"
    detail = f"Gateway rejected {key} ({quote(key, safe='')})\n" + "x" * 400
    calls, sleeps = [], []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={"error": {"message": detail}})

    fatal = status in (401, 403, 404)
    with (
        OpenAICompatibleClient(
            base_url="https://mock.invalid/v1", api_key=key,
            transport=httpx.MockTransport(handler), sleep=sleeps.append,
        ) as client,
        pytest.raises(FatalLLMError if fatal else TypbookError) as raised,
    ):
        client.chat([], model="model")
    error = raised.value
    assert f"HTTP {status}" in str(error)
    assert "Gateway rejected [redacted] ([redacted])" in str(error)
    assert str(error).endswith("…") and len(str(error)) < 345
    assert key not in str(error) + caplog.text and quote(key, safe="") not in str(error) + caplog.text
    if fatal:
        assert len(calls) == 1 and not sleeps
        assert error.status_code == status and error.endpoint == "https://mock.invalid/v1/chat/completions"
        assert len(error.detail) == 301
    else:
        assert len(calls) == 3 and sleeps == [0.5, 1.0]
        assert "Gateway rejected [redacted]" in caplog.text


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


def test_unpriced_metadata_migration_preserves_existing_billing(db_path, repo, book):
    first_run = translate_book(repo, book.id, Fake(), preset="eco")
    assert first_run.cost_usd > 0
    with repo.db:
        repo.db.execute("ALTER TABLE translation_runs DROP COLUMN unpriced_model")

    with connect(db_path) as db:
        migrated = BookRepository(db)
        assert migrated.usage(book.id).cost_usd == first_run.cost_usd
        assert migrated.unpriced_models(book.id) == []
        slots = ModelSlotConfig(fast_model="qwen2.5:14b")
        result = translate_book(
            migrated, book.id, Fake(), preset="eco", slots=slots, retranslate=True,
        )
        assert result.drafted == 3 and result.cost_usd == 0
        assert migrated.usage(book.id).cost_usd == first_run.cost_usd
        assert migrated.unpriced_models(book.id) == ["qwen2.5:14b"]


def test_v020_chapter_title_migration_and_scoped_backfill(db_path, repo, book):
    with repo.db:
        repo.db.execute("UPDATE chapters SET title='River and City'")
        repo.db.execute("ALTER TABLE chapters DROP COLUMN title_tgt")
    repo.save_draft_result("p1", "旧译", "旧译")
    repo.save_draft_result("p2", "另一段", "另一段")
    repo.set_chapter_skipped(book.id, [2])

    with connect(db_path, read_only=True) as db:
        old = BookRepository(db).chapters(book.id)[0]
        assert old.title == old.title_src == "River and City" and old.title_tgt == ""
        assert "title_tgt" not in {r["name"] for r in db.execute("PRAGMA table_info(chapters)")}

    fake = Fake()
    with connect(db_path) as db:
        migrated = BookRepository(db)
        opts = {"preset": "eco", "chapter_seq_indices": [1]}
        (estimate,) = estimate_book(migrated, book.id, **opts)
        assert estimate.prep_requests == estimate.requests == 1
        assert translate_book(migrated, book.id, fake, max_cost_usd=0, **opts).requests == 0
        result = translate_book(migrated, book.id, fake, max_cost_usd=1e-9, **opts)
        assert result.budget_reached and result.requests == 1 and result.drafted == 0
        assert result.cost_usd == migrated.usage(book.id).cost_usd > 0
        assert [r[0] for r in db.execute("SELECT stage FROM translation_runs")] == ["summary"]

    with connect(db_path) as db:
        reopened = BookRepository(db)
        first, skipped = reopened.chapters(book.id)
        assert first.title_src == "River and City" and first.title_tgt == "河流与城市"
        assert skipped.title_tgt == "" and reopened.paragraphs("c1")[0].text_final == "旧译"
        assert translate_book(reopened, book.id, fake).requests == 0
    assert [call[0] for call in fake.calls] == ["title"]


@pytest.mark.parametrize("preset", ["eco", "balanced"])
def test_title_request_checkpoints_before_draft(repo, book, preset):
    with repo.db:
        repo.db.execute("UPDATE chapters SET title='River and City' WHERE id='c1'")
    repo.save_term(GlossaryTerm(book_id=book.id, term_src="River", term_tgt="河流", approved=True))
    fake = Fake()
    opts = {"chapter_seq_indices": [1], "preset": preset}
    (estimate,) = estimate_book(repo, book.id, **opts)
    assert estimate.prep_requests == estimate.draft_batches == 1
    first = translate_book(repo, book.id, fake, max_cost_usd=1e-9, **opts)
    assert first.budget_reached and first.requests == 1 and first.drafted == 0
    assert repo.chapters(book.id)[0].title_tgt == "河流与城市"
    second = translate_book(repo, book.id, fake, **opts)
    assert second.requests == 1 and second.drafted == 2
    assert [call[0] for call in fake.calls] == ["title", "draft"]
    prefix = translation_prefix(repo.get_book(book.id), repo.approved_terms(book.id), preset)
    assert fake.calls[0][2].encode() == prefix.book_prefix
    assert "River\t河流" in fake.calls[0][2] and fake.calls[1][2].startswith(fake.calls[0][2])


def test_title_uses_newly_approved_glossary_and_preserves_source_case(repo, book):
    repo.update_book_profile(book.id, BookProfile())
    with repo.db:
        repo.db.execute("UPDATE chapters SET title='A Name and City' WHERE id='c1'")
        repo.db.execute("UPDATE paragraphs SET source_text='Vladimir Lenin wrote.' WHERE id='p1'")
    fake = Fake(terms=[
        {"term_src": "vladimir lenin", "term_tgt": "弗拉基米尔·列宁"},
        {"term_src": "Vladimir Lenin", "term_tgt": "重复词条"},
    ])
    translate_book(repo, book.id, fake, chapter_seq_indices=[1], auto_approve_glossary=True)
    assert [call[0] for call in fake.calls] == ["glossary", "title", "draft"]
    (term,) = repo.approved_terms(book.id)
    assert (term.term_src, term.term_tgt) == ("Vladimir Lenin", "弗拉基米尔·列宁")
    title_prefix = fake.calls[1][2]
    assert "Vladimir Lenin\t弗拉基米尔·列宁" in title_prefix
    assert fake.calls[2][2].startswith(title_prefix)
    title_run = repo.db.execute(
        "SELECT book_prefix_sha256, chapter_prefix_sha256 FROM translation_runs WHERE stage='summary'"
    ).fetchone()
    assert tuple(title_run) == (sha256(title_prefix.encode()).hexdigest(), None)


def test_references_skip_even_in_preparation_samples(repo, book):
    repo.update_book_profile(book.id, BookProfile())
    repo.update_chapter_summary("c1", "")
    baseline = estimate_book(repo, book.id, preset="balanced")
    repo.add_paragraphs([
        ParagraphRecord(
            id="ref", chapter_id="c1", position=3, role="reference", source_text="Original citation."
        ),
    ])
    assert estimate_book(repo, book.id, preset="balanced") == baseline
    assert "Original citation." not in {sample["text"] for sample in book_samples(repo, book.id)}
    fake = Fake()
    result = translate_book(repo, book.id, fake)
    assert all("ref" not in call[3] for call in fake.calls)
    assert result.requests == baseline[0].requests
    assert repo.paragraphs("c1")[-1].status == "pending"


def test_divider_consumes_no_requests_or_preparation_tokens(repo, book):
    repo.update_book_profile(book.id, BookProfile())
    repo.update_chapter_summary("c1", "")
    options = {"preset": "literary", "translate_references": True}
    baseline = estimate_book(repo, book.id, **options)
    divider = ParagraphRecord(
        id="scene-break", chapter_id="c1", position=3, role="divider", source_text="* * *",
    )
    repo.add_paragraphs([divider])
    assert estimate_book(repo, book.id, **options) == baseline
    assert divider.id not in {
        sample["id"] for sample in book_samples(repo, book.id, translate_references=True)
    }

    fake = Fake()
    result = translate_book(repo, book.id, fake, **options)
    assert result.requests == baseline[0].requests
    assert all(divider.id not in call[3] for call in fake.calls)
    assert repo.paragraphs("c1")[-1] == divider

    with repo.atomic():
        repo.db.execute("UPDATE chapters SET title='Untranslated chapter title' WHERE id='c1'")
    fake = Fake()
    scope = {"paragraph_ids": [divider.id], "retranslate": True}
    (estimate,) = estimate_book(repo, book.id, **options, **scope)
    result = translate_book(repo, book.id, fake, **options, **scope)
    assert estimate.requests == estimate.total_tokens == estimate.cost_usd == result.requests == 0
    assert not fake.calls and repo.paragraphs("c1")[-1] == divider


def test_reference_translation_flag_reaches_estimate_and_execution(
    repo, db_path, book, monkeypatch
):
    repo.set_chapter_skipped(book.id, [1])
    with repo.db:
        repo.db.execute("UPDATE paragraphs SET role='reference' WHERE id='p3'")
    scope = {"preset": "eco", "chapter_seq_indices": [2]}
    fake = Fake()
    (default,) = estimate_book(repo, book.id, **scope)
    assert default.requests == default.total_tokens == default.cost_usd == 0
    assert translate_book(repo, book.id, fake, **scope).requests == 0

    monkeypatch.setattr(
        "typbook.cli.translation.OpenAICompatibleClient", lambda **kwargs: nullcontext(fake)
    )
    runner = CliRunner()
    estimate_args = ["estimate", str(db_path)]
    skipped = runner.invoke(app, estimate_args)
    included = runner.invoke(app, [*estimate_args, "--translate-references"])
    assert skipped.exit_code == included.exit_code == 0
    assert "0.00000000" in skipped.output and "0.00000000" not in included.output
    repo.mark_paragraph_failed("p3", "mock error")
    args = ["translate", str(db_path), "--preset", "eco", "--retry-failed"]
    default_run = runner.invoke(app, args)
    assert default_run.exit_code == 0 and "No pending work" in default_run.output
    assert repo.paragraphs("c2")[0].status == "failed"
    assert not fake.calls and repo.usage(book.id).total_tokens == 0
    opted_in = runner.invoke(app, [*args, "--translate-references"])
    assert opted_in.exit_code == 0 and "Drafted 1" in opted_in.output
    assert [call[3] for call in fake.calls] == [["p3"]]
    assert repo.paragraphs("c2")[0].text_final == "初译……"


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

    synthetic = {
        "TYPBOOK_API_KEY": "test-typbook",
        "DEEPSEEK_API_KEY": "test-deepseek",
        "OPENAI_API_KEY": "test-openai",
    }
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
    for key in ("test-explicit", None, None, None):
        with OpenAICompatibleClient(api_key=key, transport=transport) as client:
            client.chat([], model="deepseek-chat")
        if len(seen) == 2:
            del synthetic["TYPBOOK_API_KEY"]
        if len(seen) == 3:
            del synthetic["DEEPSEEK_API_KEY"]
    assert seen == [
        "Bearer test-explicit", "Bearer test-typbook", "Bearer test-deepseek", "Bearer test-openai",
    ]


@pytest.mark.parametrize("explicit", [False, True])
def test_cli_model_and_transport_env_precedence(db_path, repo, book, monkeypatch, explicit):
    from types import SimpleNamespace

    monkeypatch.setenv("TYPBOOK_FAST_MODEL", "deepseek-chat")
    monkeypatch.setenv("TYPBOOK_SMART_MODEL", "deepseek-reasoner")
    monkeypatch.setattr("typbook.translator.client.os", SimpleNamespace(getenv={
        "TYPBOOK_BASE_URL": "https://env.invalid/v1",
        "TYPBOOK_API_KEY": "test-env",
    }.get))
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append((str(request.url), request.headers["Authorization"], body["model"]))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "```text\n汉语译文\n```"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 4},
        })

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "typbook.cli.translation.OpenAICompatibleClient",
        lambda **kwargs: OpenAICompatibleClient(**kwargs, transport=transport),
    )
    model_flags = ["--fast-model", "deepseek-reasoner", "--smart-model", "deepseek-chat"]
    connection_flags = ["--base-url", "https://cli.invalid/v1", "--api-key", "test-explicit"]
    runner = CliRunner()
    live = ["translate", str(db_path), "--preset", "literary", "--paragraphs", "p1"]
    dry = runner.invoke(app, [*live, "--dry-run", *(model_flags if explicit else [])])
    assert dry.exit_code == 0 and "requests 2" in dry.output and not seen
    expected_dry = estimate_book(
        repo, book.id, preset="literary", paragraph_ids=["p1"], slots=ModelSlotConfig(
            fast_model="deepseek-reasoner" if explicit else "deepseek-chat",
            smart_model="deepseek-chat" if explicit else "deepseek-reasoner",
        ),
    )[0]
    assert f"estimated USD {expected_dry.cost_usd:.9f}" in dry.output
    result = runner.invoke(app, [*live, *(model_flags + connection_flags if explicit else [])])
    assert result.exit_code == 0, (result.output, result.exception)
    url, key = ("cli", "explicit") if explicit else ("env", "env")
    models = ["deepseek-reasoner", "deepseek-chat"] if explicit else [
        "deepseek-chat", "deepseek-reasoner",
    ]
    assert seen == [(f"https://{url}.invalid/v1/chat/completions", f"Bearer test-{key}", m) for m in models]


def test_estimate_cli_model_defaults_and_env_precedence(db_path, book, monkeypatch):
    def estimate(*flags):
        result = CliRunner().invoke(app, ["estimate", str(db_path), *flags])
        assert result.exit_code == 0, (result.output, result.exception)
        return result.output

    monkeypatch.delenv("TYPBOOK_FAST_MODEL", raising=False)
    monkeypatch.delenv("TYPBOOK_SMART_MODEL", raising=False)
    defaults = estimate()
    monkeypatch.setenv("TYPBOOK_FAST_MODEL", "deepseek-reasoner")
    monkeypatch.setenv("TYPBOOK_SMART_MODEL", "deepseek-reasoner")
    from_env = estimate()
    assert defaults != from_env
    assert defaults == estimate("--fast-model", "deepseek-chat", "--smart-model", "deepseek-chat")
