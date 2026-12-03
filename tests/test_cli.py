import json
from contextlib import nullcontext
from functools import partial
from xml.etree import ElementTree as ET

import httpx
import pymupdf
import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.models import (
    BookRecord,
    ChapterRecord,
    ParagraphRecord,
    ParagraphRole,
    SourceType,
)
from typbook.ocr.client import OCRPageResult
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.translator.client import LLMResponse, OpenAICompatibleClient

runner = CliRunner()


def test_translate_language_override_preview_execution_and_resume(repo, db_path, monkeypatch):
    book = repo.create_book(BookRecord(title="文献"))
    chapter = ChapterRecord(book_id=book.id, position=1)
    repo.add_chapters([chapter])
    repo.add_paragraphs([ParagraphRecord(chapter_id=chapter.id, position=1, source_text="汇集史料。")])
    messages_sent = []

    class Translator:
        def chat(self, messages, *, model):
            messages_sent.append(messages)
            return LLMResponse("The sources were collected.", model, 10, 0, 10, 5)

    monkeypatch.setattr("typbook.cli.translation._client", lambda *a, **kw: nullcontext(Translator()))
    command = ["translate", str(db_path), "--base-url", "http://localhost:11434", "--preset", "eco"]
    languages = ["--source-lang", "zh-CN", "--target-lang", "EN-us"]
    preview = runner.invoke(app, [*command, *languages, "--dry-run"])
    assert preview.exit_code == 0, preview.output + repr(preview.exception)
    assert not messages_sent and repo.get_book(book.id) == book

    run = runner.invoke(app, [*command, *languages])
    assert run.exit_code == 0, run.output + repr(run.exception)
    (messages,) = messages_sent
    assert "zh-Hans → en" in messages[0].content
    saved = repo.get_book(book.id)
    assert (saved.source_language, saved.target_language) == ("zh-Hans", "en")
    (paragraph,) = repo.paragraphs(chapter.id)
    assert paragraph.text_final == "The sources were collected."

    wrong_edition = runner.invoke(app, [*command, "--target-lang", "zh-HK"])
    assert wrong_edition.exit_code and "new database" in wrong_edition.output
    assert repo.get_book(book.id) == saved and repo.paragraphs(chapter.id) == [paragraph]
    assert len(messages_sent) == 1


def test_chapters_show_global_paragraph_ids_including_dividers(repo, book, db_path, monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")
    repo.add_chapters([ChapterRecord(id="empty", book_id=book.id, position=0, title="Empty")])
    repo.add_paragraphs([
        ParagraphRecord(
            chapter_id="c1", position=4, role=ParagraphRole.DIVIDER, source_text="* * *",
        ),
    ])
    result = runner.invoke(app, ["chapters", str(db_path)])
    assert result.exit_code == 0, result.output
    assert "Para IDs" in result.output
    rows = [
        [cell.strip() for cell in line.split("│")[1:-1]]
        for line in result.output.splitlines()
        if line.startswith("│")
    ]
    empty, first, second = [row for row in rows if row[0] != "#"]
    assert [row[4] for row in (empty, first, second)] == ["-", "1–3", "4–4"]
    assert first[6] == "2"

    result = runner.invoke(app, [
        "translate", str(db_path), "--chapters", "3", "--paragraphs", "4",
        "--preset", "eco", "--dry-run",
    ])
    assert result.exit_code == 0 and "requests 1" in result.output


@pytest.mark.parametrize(
    ("selection", "exit_code"),
    [
        (["--chapters", "1", "--paragraphs", "3", "--dry-run"], 0),
        (["--chapters", "1", "--paragraphs", "999", "--dry-run"], 1),
        (["--paragraphs", "2"], 0),
    ],
)
def test_translate_empty_paragraph_scope_shows_global_ids_hint(
    repo, book, db_path, selection, exit_code,
):
    repo.update_translation("p2", "雨停了。", "drafted")
    result = runner.invoke(app, ["translate", str(db_path), *selection])
    assert result.exit_code == exit_code, result.output
    assert "global 1-based paragraph IDs" in result.output
    assert "typbook chapters " in result.output and "Para IDs" in result.output
    assert "requests 0" not in result.output
    if exit_code == 0:
        assert "No pending work" in result.output
    else:
        assert "Selection outside" in result.output


@pytest.fixture
def input_pdf(tmp_path):
    path = tmp_path / "input.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((50, 100), "A short sample of native text for the command-line import.")
        pdf.save(path)
    return path


@pytest.mark.parametrize("command", ["parse", "ocr"])
@pytest.mark.parametrize("spelling", ["positional", "option", "both", "conflict", "missing"])
def test_ingest_database_parameter(command, spelling, input_pdf, tmp_path, monkeypatch):
    class FakeOCR:
        def recognize(self, jpeg):
            return OCRPageResult("A page from offline OCR.", "test-ocr", 10, 5)

    monkeypatch.setattr(
        "typbook.ocr.client.OpenAIVisionOCRClient", lambda **_: nullcontext(FakeOCR()),
    )
    database = tmp_path / "book.db"
    other = tmp_path / "other.db"
    arguments = {
        "positional": [str(database)],
        "option": ["--db", str(database)],
        "both": [str(database), "--db", str(database)],
        "conflict": [str(database), "--db", str(other)],
        "missing": [],
    }
    protocol = ["--api-style", "openai-vision"] if command == "ocr" else []
    result = runner.invoke(app, [command, str(input_pdf), *arguments[spelling], *protocol])
    if spelling in {"conflict", "missing"}:
        assert result.exit_code == 2, result.output
        message = "point to different paths" if spelling == "conflict" else "destination database"
        assert message in result.output and "--db" in result.output
        assert not database.exists() and not other.exists()
    else:
        assert result.exit_code == 0, result.output
        assert database.is_file()
        with connect(database, read_only=True) as db:
            repo = BookRepository(db)
            book, = repo.list_books()
            assert book.source_type == (SourceType.OCR if command == "ocr" else SourceType.NATIVE_PDF)
            chapter, = repo.chapters(book.id)
            assert len(repo.paragraphs(chapter.id)) == 1


@pytest.mark.parametrize("command", ["translate", "ocr"])
@pytest.mark.parametrize("timeout", ["0", "-1", "nan", "inf"])
def test_timeout_must_be_finite_and_positive(command, timeout, db_path, input_pdf):
    args = [str(db_path)] if command == "translate" else [str(input_pdf), str(db_path)]
    result = runner.invoke(app, [command, *args, "--timeout", timeout, "--dry-run"])
    assert result.exit_code == 2 and "finite positive" in result.output


def test_unknown_local_model_estimate_dry_run_translate_and_status(repo, book, db_path, monkeypatch):
    model = "qwen2.5:14b"
    requests = []

    def handler(request):
        requests.append(request)
        assert str(request.url) == "http://localhost:11434/v1/chat/completions"
        assert "Authorization" not in request.headers
        assert request.extensions["timeout"]["read"] == 270
        payload = json.loads(request.content)
        assert payload["model"] == model
        prompt = payload["messages"][-1]["content"]
        if '<p id=' in prompt:
            batch = ET.fromstring("<batch>" + prompt[prompt.index('<p id='):] + "</batch>")
            content = "\n".join(f'<p id="{node.attrib["id"]}">译文。</p>' for node in batch)
        else:
            content = "译文。"
        return httpx.Response(200, json={
            "choices": [{"message": {"content": content}}], "model": "gateway-model-alias",
        })

    monkeypatch.setattr(
        "typbook.cli.translation.OpenAICompatibleClient",
        partial(OpenAICompatibleClient, transport=httpx.MockTransport(handler), sleep=pytest.fail),
    )
    args = [
        "translate", str(db_path), "--preset", "eco", "--fast-model", model,
        "--base-url", "http://localhost:11434", "--timeout", "270",
    ]

    def invoke(*command):
        result = runner.invoke(app, list(command))
        assert result.exit_code == 0, result.output + repr(result.exception)
        assert f"{model} (unpriced model)" in result.output and "USD cost reported as $0.00" in result.output
        return result.output

    assert "0.00000000" in invoke("estimate", str(db_path), "--fast-model", model, "--smart-model", model)
    assert "estimated USD 0.000000000" in invoke(*args, "--dry-run")
    assert requests == []
    assert "Drafted 3" in invoke(*args) and len(requests) == 2
    assert "0.000000000" in invoke("status", str(db_path))
    assert repo.usage(book.id).cost_usd == repo.usage(book.id).total_tokens == 0
    assert repo.status_counts(book.id)["drafted"] == 3
