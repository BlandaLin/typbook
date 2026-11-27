import csv
import json
import re
from decimal import Decimal
from functools import partial
from io import StringIO

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.models import (
    BookRecord,
    ChapterRecord,
    GlossaryTerm,
    ParagraphRecord,
    ParagraphRole,
    ParagraphStatus,
)
from typbook.translator import pricing, scheduler
from typbook.translator.anthropic_client import AnthropicClient
from typbook.translator.client import ChatMessage, LLMResponse, OpenAICompatibleClient
from typbook.translator.polish import PolishReasoning
from typbook.translator.prefix import translation_prefix
from typbook.translator.prompts import BATCH_POLISH_INSTRUCTIONS, LATIN_APPENDIX_RULE
from typbook.translator.term_cluster import scan_book_terms
from typbook.web.app import create_app

PRIMARY_KEY = "test-key-ds"
POLISH_KEY = "test-key-ant"
PRIMARY_MODEL = "deepseek-chat"
POLISH_MODEL = "claude-sonnet-4-5"


def invoke(*args, **kwargs):
    result = CliRunner().invoke(app, list(map(str, args)), **kwargs)
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def translated_reply(prompt):
    ids = re.findall(r'<p id="([^"]+)" role="[^"]+">', prompt)
    if len(ids) < 2:
        return "译文。"
    return "\n".join(f'<p id="{pid}">译文。</p>' for pid in ids)


@pytest.mark.parametrize("outcome", ["success", "fatal", "budget"])
def test_heterogeneous_cli_routes_cache_billing_and_circuit(repo, book, db_path, monkeypatch, outcome):
    sent = []

    def handle(request):
        payload = json.loads(request.content)
        sent.append((request, payload))
        assert "reasoning_effort" not in payload
        content = translated_reply(payload["messages"][-1]["content"])
        if request.url.host == "api.deepseek.com":
            assert request.url.path == "/chat/completions"
            assert request.headers["authorization"] == f"Bearer {PRIMARY_KEY}"
            assert "x-api-key" not in request.headers
            assert payload["model"] == PRIMARY_MODEL
            return httpx.Response(200, json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_cache_hit_tokens": 30, "prompt_cache_miss_tokens": 70,
                          "completion_tokens": 10},
            })
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert request.headers["x-api-key"] == POLISH_KEY
        assert "authorization" not in request.headers
        assert payload["model"] == POLISH_MODEL
        assert payload["system"][0]["cache_control"] == {"type": "ephemeral"}
        assert BATCH_POLISH_INSTRUCTIONS in payload["system"][0]["text"]
        if outcome == "fatal":
            return httpx.Response(401, json={"error": {"message": f"Invalid token {POLISH_KEY}"}})
        if request_tag := re.search(r'<p id="p3" role="body">', payload["messages"][-1]["content"]):
            content = request_tag[0] + "定稿。</p>"
        return httpx.Response(200, json={
            "content": [{"type": "text", "text": content}],
            "usage": {"input_tokens": 20, "cache_read_input_tokens": 50,
                      "cache_creation_input_tokens": 100, "output_tokens": 5},
        })

    transport = httpx.MockTransport(handle)
    for constructor in (OpenAICompatibleClient, AnthropicClient):
        monkeypatch.setattr(
            f"typbook.cli.translation.{constructor.__name__}",
            partial(constructor, transport=transport, sleep=pytest.fail),
        )
    args = [
        "translate", str(db_path), "--preset", "literary", "--provider", "openai",
        "--base-url", "https://api.deepseek.com", "--api-key", PRIMARY_KEY,
        "--smart-model", "unselected-model", "--concurrency", "1",
    ]
    env = {"TYPBOOK_POLISH_PROVIDER": "anthropic", "TYPBOOK_POLISH_MODEL": POLISH_MODEL,
           "TYPBOOK_POLISH_API_KEY": POLISH_KEY, "TYPBOOK_POLISH_REASONING": "off"}
    preview = invoke(*args, "--dry-run", env=env)
    assert "Provider openai | endpoint=https://api.deepseek.com/chat/completions" in preview
    assert f"Polish provider anthropic | endpoint=https://api.anthropic.com/v1/messages | model={POLISH_MODEL}" in preview
    assert "reasoning=off" in preview and "cache write" in preview
    assert PRIMARY_KEY not in preview and POLISH_KEY not in preview
    assert not sent
    if outcome == "budget":
        args += ["--max-cost-usd", "0.0004"]
    result = CliRunner().invoke(app, args, env=env)
    assert result.exit_code == int(outcome == "fatal"), (result.output, result.exception)
    assert len(sent) == (4 if outcome == "success" else 2)
    rows = repo.db.execute(
        "SELECT stage,model,input_cache_write_tokens,cost_nanousd FROM translation_runs ORDER BY rowid"
    ).fetchall()
    one_chapter = [("draft", PRIMARY_MODEL, 0, 32000)]
    if outcome == "fatal":
        assert "HTTP 401 during polish" in result.output and POLISH_KEY not in result.output
        assert repo.usage(book.id).cost_usd == Decimal("0.000032")
        assert repo.paragraphs("c1")[0].status == ParagraphStatus.DRAFTED
    else:
        one_chapter += [("polish", POLISH_MODEL, 100, 525000)]
        assert repo.paragraphs("c1")[0].status == ParagraphStatus.POLISHED
    if outcome == "budget":
        assert "Budget reached" in result.output
        assert repo.paragraphs("c2")[0].status == ParagraphStatus.PENDING
    elif outcome == "success":
        assert repo.paragraphs("c2")[0].text_final == "定稿。"
    assert [tuple(row) for row in rows] == one_chapter * (2 if outcome == "success" else 1)


@pytest.mark.parametrize(("url", "model", "setting", "effort"), [
    ("https://api.openai.com/v1", "o3", "low", "low"),
    ("https://api.openai.com/v1", "gpt-5", "off", "minimal"),
    ("https://api.openai.com/v1", "gpt-5.1", "off", "none"),
    ("https://api.openai.com/v1", "gpt-5", "default", None),
    ("https://api.deepseek.com", "deepseek-chat", "low", None),
    ("http://localhost:11434", "gpt-5", "low", None),
])
def test_reasoning_field_only_on_supported_models_and_endpoints(url, model, setting, effort):
    def handle(request):
        payload = json.loads(request.content)
        assert payload.get("reasoning_effort") == effort
        assert ("reasoning_effort" in payload) == (effort is not None)
        return httpx.Response(200, json={"choices": [{"message": {"content": "定稿"}}]})

    with OpenAICompatibleClient(
        base_url=url, api_key=PRIMARY_KEY, transport=httpx.MockTransport(handle),
    ) as client:
        assert client.chat_polish(
            [ChatMessage("user", "润色")], model=model, reasoning=PolishReasoning(setting),
        ).content == "定稿"


def test_cli_same_reasoning_model_advisory(book, db_path):
    output = invoke(
        "translate", db_path, "--preset", "literary", "--fast-model", "deepseek-reasoner",
        "--dry-run",
        env={"TYPBOOK_POLISH_MODEL": "DeepSeek-Reasoner",
             "TYPBOOK_POLISH_BASE_URL": "http://localhost:11434"},
    )
    assert "同模自审提醒" in output
    assert "endpoint=http://localhost:11434/v1/chat/completions" in output


def make_book(repo, titles=("",), *, book_id="test-book"):
    book = BookRecord(id=book_id, title="History Reader", brief_prepared=True)
    repo.create_book(book)
    chapters = [
        ChapterRecord(id=f"{book_id}-{i}", book_id=book.id, position=i,
                      title=title, title_tgt=title, summary="章摘要。")
        for i, title in enumerate(titles, 1)
    ]
    repo.add_chapters(chapters)
    return book, chapters


class RecordingClient:
    def __init__(self):
        self.requests = []

    def chat(self, messages, *, model):
        self.requests.append(messages)
        return LLMResponse(translated_reply(messages[-1].content), model, 30, 10, 20, 5)


def test_role_filter_and_static_polish_prompt(repo, db_path, monkeypatch):
    book, (chapter,) = make_book(repo)
    roles = [ParagraphRole.BODY, ParagraphRole.BLOCKQUOTE, ParagraphRole.ENDNOTE,
             ParagraphRole.REFERENCE, ParagraphRole.DIVIDER, ParagraphRole.VERBATIM,
             ParagraphRole.FIGURE]
    repo.add_paragraphs([
        ParagraphRecord(id=role, chapter_id=chapter.id, position=i, role=role,
                        source_text="" if role == ParagraphRole.FIGURE else f"Evidence {role}",
                        text_draft="初译。", status=ParagraphStatus.DRAFTED)
        for i, role in enumerate(roles, 1)
    ])
    repo.save_term(GlossaryTerm(
        book_id=book.id, term_src="Evidence", term_tgt="证据", approved=True,
        local_context="文献语境",
    ))
    options = {"preset": "literary", "translate_references": True}
    both_notes = {"paragraph_ids": {"endnote", "reference"}}
    (empty,) = pricing.estimate_book(repo, book.id, **options, **both_notes)
    assert (empty.requests, empty.cost_usd) == (0, Decimal(0))
    client = RecordingClient()
    idle = scheduler.translate_book(repo, book.id, client, **options, **both_notes)
    assert (idle.requests, idle.cost_usd) == (0, Decimal(0)) and not client.requests
    (ordinary,) = pricing.estimate_book(repo, book.id, **options)
    (with_notes,) = pricing.estimate_book(repo, book.id, **options, polish_endnotes=True)
    assert (ordinary.draft_batches, ordinary.polish_batches) == (0, 1)
    assert with_notes.cost_usd > ordinary.cost_usd
    estimates = []
    estimate_book = pricing.estimate_book

    def capture_estimates(*args, **kwargs):
        estimates.extend(estimate_book(*args, **kwargs))
        return estimates[-1:]

    monkeypatch.setattr("typbook.cli.estimate.estimate_book", capture_estimates)
    for flags in ([], ["--polish-endnotes"]):
        assert "Offline dry-run" in invoke(
            "estimate", db_path, "--preset", "literary", "--translate-references", *flags,
        )
    assert estimates[0].preset == estimates[1].preset == "literary"
    assert estimates[1].cost_usd > estimates[0].cost_usd
    result = scheduler.translate_book(repo, book.id, client, **options)
    assert (result.requests, result.polished) == (1, 2)
    system, user = client.requests[0]
    assert '<p id="body" role="body">' in user.content
    assert '<p id="blockquote" role="blockquote">' in user.content
    assert "Evidence\t证据\t文献语境" in system.content
    for rule in ("无病不改", "拆解双破折号", "非必要“被”字句", "密集“的”字", "超长复句气口"):
        assert rule in system.content
    outcome = scheduler.translate_book(repo, book.id, client, **options, polish_endnotes=True)
    assert (outcome.requests, outcome.polished) == (1, 1)
    assert '<p id="endnote" role="endnote">' in client.requests[-1][-1].content
    assert repo.paragraphs(chapter.id)[3].status == ParagraphStatus.DRAFTED


@pytest.mark.parametrize(("titles", "protected"), [
    (("Appendix A", "Appendix H: Documents", "Appendix I — Letters"), True),
    (("Chapter I", "Chapter II", "Part I", "Part II"), False),
])
def test_appendix_rule_agrees_between_estimate_and_scheduler(repo, monkeypatch, titles, protected):
    book, chapters = make_book(repo, titles)
    repo.add_paragraphs([
        ParagraphRecord(id="text", chapter_id=chapters[-1].id, position=1, source_text="Evidence.")
    ])
    seen = []

    def capture(*args, **kwargs):
        prefix = translation_prefix(*args, **kwargs)
        seen.append(prefix.book_prefix)
        return prefix

    monkeypatch.setattr(pricing, "translation_prefix", capture)
    monkeypatch.setattr(scheduler, "translation_prefix", capture)
    options = {"preset": "literary", "chapter_seq_indices": {len(titles)}}
    pricing.estimate_book(repo, book.id, **options)
    client = RecordingClient()
    scheduler.translate_book(repo, book.id, client, **options)
    assert len(seen) == 2 and seen[0] == seen[1]
    assert (LATIN_APPENDIX_RULE.encode() in seen[0]) is protected
    assert all(messages[0].content.encode().startswith(seen[0]) for messages in client.requests)


def term_book(repo, *, book_id="term-book"):
    book, (chapter,) = make_book(repo, book_id=book_id)
    passages = [
        (
            ("However, Legien joined the Constituent Assembly and opposed the Black Hundreds. "
             "The Central Committee met on Monday."),
            ParagraphRole.BODY, ParagraphStatus.DRAFTED,
        ),
        (
            ("However, Légien’s account of the Constituent Assembly and Black Hundreds reached "
             "the Central Committee on Monday."),
            ParagraphRole.BODY, ParagraphStatus.DRAFTED,
        ),
        (
            ("However, Legien named the Constituent Assembly, the Black Hundreds and "
             "the Central Committee on Monday."),
            ParagraphRole.BODY, ParagraphStatus.PENDING,
        ),
        ("Excluded Excluded Excluded. Legien spoke.", ParagraphRole.REFERENCE, ParagraphStatus.DRAFTED),
        ("Skipped Example Skipped Example Skipped Example.", ParagraphRole.BODY, ParagraphStatus.SKIPPED),
    ]
    repo.add_paragraphs([
        ParagraphRecord(chapter_id=chapter.id, position=i, source_text=text, role=role, status=status,
                        text_draft="已有初译。" if status == ParagraphStatus.DRAFTED else "")
        for i, (text, role, status) in enumerate(passages, 1)
    ])
    return book


def test_term_cluster_and_cli_csv_json_round_trip(repo, db_path, tmp_path):
    book = term_book(repo)
    repo.save_term(GlossaryTerm(
        book_id=book.id, term_src="Céntral Committees", term_tgt="中央委员会", approved=True,
    ))
    indexed = {row.term_src: row for row in scan_book_terms(repo, book.id)}
    assert {"Constituent Assembly", "Legien", "Black Hundreds"} <= indexed.keys()
    assert {"However", "Monday", "Central Committee", "Excluded", "Skipped Example"}.isdisjoint(indexed)
    assert indexed["Legien"].frequency == indexed["Legien"].paragraph_count == 3
    assert indexed["Legien"].translated_paragraph_count == 2
    assert "Legien" in indexed["Legien"].context

    scan_csv, scan_json = tmp_path / "candidates.csv", tmp_path / "candidates.json"
    for destination in (scan_csv, scan_json):
        out = invoke("glossary", "scan", db_path, "--limit", "10", "--export", destination)
        assert "Legien" in out
    candidates = json.loads(scan_json.read_text(encoding="utf-8"))
    assert {row["term_src"] for row in candidates} == indexed.keys()
    assert "Legien" in scan_csv.read_text(encoding="utf-8-sig")

    curated = tmp_path / "curated.csv"
    with curated.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["term_src", "term_tgt", "category", "note"])
        writer.writerow(["Legien", "列金", "人物", '书中用法, "核定"\n第二行'])
    invoke("glossary", "import", db_path, curated, "--approve")
    exported = tmp_path / "export.json"
    invoke("glossary", "export", db_path, exported)
    entries = {item["term_src"]: item for item in json.loads(exported.read_text(encoding="utf-8"))}
    assert entries["Legien"]["term_zh"] == "列金" and entries["Legien"]["approved"]
    assert entries["Legien"]["category"] == "人物"
    assert entries["Legien"]["note"] == '书中用法, "核定"\n第二行'
    other, _ = make_book(repo, book_id="second-book")
    invoke("glossary", "import", db_path, exported, "--book", other.id)
    terms = repo.list_glossary_terms(other.id)
    assert len(terms) == len(entries) and not any(term.approved for term in terms)
    exported_csv = tmp_path / "roundtrip.csv"
    invoke("glossary", "export", db_path, exported_csv, "--book", other.id)
    rows = {row["term_src"]: row for row in csv.DictReader(StringIO(
        exported_csv.read_bytes().decode("utf-8-sig"), newline="",
    ))}
    assert rows["Legien"]["note"] == entries["Legien"]["note"]


def test_term_cluster_filters_capitalization_noise_and_phrase_fragments(repo):
    book, (chapter,) = make_book(repo)
    headings = [
        "Notes on Workers and Elections",
        "Notes on Political Party",
        "Working Class",
    ] + ["AGAINST BOYCOTT"] * 3
    body = [
        "The Constituent Assembly heard from the Black Hundreds, Legien, and the Mensheviks.",
        "Legien spoke before the Third Duma and disputed the Mensheviks.",
        "The Mensheviks answered Legien in the Third Duma.",
        "Delegates from the Constituent Assembly challenged the Black Hundreds.",
        "The Constituent Assembly met after a statement from the Black Hundreds.",
        "Observers in the Third Duma questioned the Constituent Assembly and the Black Hundreds.",
        "One account cites Constituent and lists Black as a surname.",
        "The court debated the Boycott policy.",
    ]
    lowercase_usage = (
        "Local workers discussed elections, political reform, and party strategy with the "
        "working class. The third duma received the report."
    )
    body.extend([lowercase_usage] * 12)
    body.extend(["The Conference reviewed the record before the conference resumed."] * 3)
    passages = [(ParagraphRole.HEADING_3, text) for text in headings]
    passages.extend((ParagraphRole.BODY, text) for text in body)
    repo.add_paragraphs([
        ParagraphRecord(chapter_id=chapter.id, position=i, source_text=text, role=role)
        for i, (role, text) in enumerate(passages, 1)
    ])

    terms = [row.term_src for row in scan_book_terms(repo, book.id, min_freq=3, limit=50)]
    assert {"Constituent Assembly", "Black Hundreds", "Legien", "Mensheviks", "Third Duma"} <= set(terms)
    noise = {
        "workers", "elections", "political", "party", "working class", "conference",
        "against", "boycott", "against boycott", "constituent", "black",
    }
    assert not noise.intersection(term.casefold() for term in terms)
    assert terms.index("Constituent Assembly") < terms.index("Third Duma")


def test_web_glossary_and_private_polish_config(repo, db_path, tmp_path):
    term_book(repo)
    config = tmp_path / "prefs.json"
    headers = {"X-Typbook-Token": "local-test-token"}
    app_options = {"workspace": tmp_path, "db": db_path, "config_path": config,
                   "session_token": headers["X-Typbook-Token"]}
    api = create_app(**app_options, environ={"TYPBOOK_POLISH_API_KEY": "test-key-env"})
    with TestClient(api, headers=headers) as client:
        initial = client.get("/api/config")
        assert initial.json()["polish_api_key_source"] == "env"
        configured = client.patch("/api/config", json={
            "fast_model": "deepseek-reasoner", "polish_provider": "anthropic",
            "polish_model": "deepseek-reasoner", "polish_reasoning": "off",
            "polish_api_key": POLISH_KEY,
        })
        assert configured.status_code == 200, configured.text
        saved = client.get("/api/config")
        assert saved.json()["polish_api_key_source"] == "session"
        assert saved.json()["polish_reasoning"] == "off"
        disk = config.read_text(encoding="utf-8")
        assert "polish_api_key" not in disk
        for content in (initial.text, configured.text, saved.text, disk):
            assert POLISH_KEY not in content and "test-key-env" not in content

        book_id = client.get("/api/books").json()["default_book_id"]
        path = f"/api/books/{book_id}"
        estimate = client.post(f"{path}/estimate", json={"preset": "literary"})
        assert estimate.status_code == 200, estimate.text
        assert "同模自审提醒" in estimate.text
        endpoint = f"{path}/glossary"
        scanned = client.post(f"{endpoint}/scan", json={"limit": 2, "add_pending": True})
        assert scanned.status_code == 200, scanned.text
        assert len(scanned.json()["candidates"]) == scanned.json()["added_count"] == 2
        repeated = client.post(f"{endpoint}/scan", json={"limit": 2, "add_pending": True})
        assert repeated.json()["added_count"] == 0
        imported = client.post(f"{endpoint}/import", json={"terms": [
            {"term_src": "Legien", "term_zh": "列金", "category": "人物", "note": "核定"},
        ], "approve": True})
        assert imported.status_code == 200 and imported.json()["imported_count"] == 1
        uploaded = client.post(f"{endpoint}/import", files={"file": (
            "external.csv", "term_src,term_zh\nConstituent Assembly,制宪会议\n".encode(), "text/csv",
        )}, data={"approve": "true"})
        assert uploaded.status_code == 200, uploaded.text
        assert uploaded.json()["imported_count"] == 1
        uploaded_json = client.post(f"{endpoint}/import?approve=true", files={"file": (
            "external.json", json.dumps([{"term_src": "Black Hundreds", "term_tgt": "黑色百人团"}]),
            "application/json",
        )})
        assert uploaded_json.status_code == 200, uploaded_json.text
        export = client.get(f"{endpoint}/export", params={"format": "json"})
        assert "attachment;" in export.headers["content-disposition"]
        assert {term["term_zh"] for term in export.json() if term["approved"]} == {
            "列金", "制宪会议", "黑色百人团",
        }
        export = client.get(f"{endpoint}/export", params={"format": "csv"})
        assert "text/csv" in export.headers["content-type"]
        assert "制宪会议" in export.content.decode("utf-8-sig")

    with TestClient(create_app(**app_options, environ={}), headers=headers) as restarted:
        assert restarted.get("/api/config").json()["polish_api_key_source"] == "unset"
