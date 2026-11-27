import base64
import json
from contextlib import nullcontext
from decimal import Decimal
from hashlib import sha256
from threading import Event

import httpx
import pymupdf
import pytest
from typer.testing import CliRunner

import typbook.cli.ocr as cli_ocr
import typbook.ocr.client as vision
from typbook.cli.main import app
from typbook.domain.errors import TypbookError
from typbook.domain.models import OCRPageStatus
from typbook.ocr.client import OCRPageResult, OpenAIVisionOCRClient
from typbook.ocr.rasterizer import PDFRasterizer, rasterize_pages
from typbook.ocr.runner import run_ocr
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository

runner = CliRunner()


@pytest.fixture
def scan(tmp_path):
    path = tmp_path / "scanned.pdf"
    with pymupdf.open() as pdf:
        for rgb in (b"\xe0\x10\x20", b"\x03\xa0\x44", b"\x10\x20\xf0"):
            page = pdf.new_page(width=360, height=180)
            image = b"P6\n4 4\n255\n" + rgb * 16
            page.insert_image(page.rect, stream=image, keep_proportion=False)
        pdf.save(path)
    return path


def test_jpeg_rasterization_is_bounded_and_in_memory(scan):
    jpeg, digest, width, height = next(rasterize_pages(scan, (2, 2), dpi=300, max_edge_px=120))
    assert jpeg.startswith(b"\xff\xd8")
    assert digest == sha256(jpeg).hexdigest()
    assert (width, height) == (120, 60)
    assert pymupdf.Pixmap(jpeg).n == 1
    color, *_ = next(rasterize_pages(scan, (2, 2), grayscale=False))
    assert pymupdf.Pixmap(color).n == 3
    assert list(scan.parent.iterdir()) == [scan]


@pytest.mark.parametrize("pages", [(0, 1), (2, 1), (1, 4)])
def test_rasterizer_rejects_invalid_ranges(scan, pages):
    with pytest.raises(ValueError, match="Invalid page range"):
        list(rasterize_pages(scan, pages))


def test_rasterizer_rejects_encrypted_pdf(scan):
    encrypted = scan.with_name("protected.pdf")
    with pymupdf.open(scan) as pdf:
        pdf.save(
            encrypted, encryption=pymupdf.PDF_ENCRYPT_AES_256,
            owner_pw="synthetic-owner", user_pw="synthetic-reader",
        )
    with pytest.raises(TypbookError, match="Encrypted"):
        list(rasterize_pages(encrypted))


def _response():
    return httpx.Response(
        200, json={
            "choices": [{"message": {"content": "# OCR text"}}],
            "model": "provider-ocr",
            "usage": {"prompt_tokens": 45, "completion_tokens": 13},
        },
    )


@pytest.mark.parametrize(
    ("style", "override", "expected"),
    [
        ("deepseek-ocr", None, "<|grounding|>Convert the document to markdown."),
        ("generic", None, "Transcribe this scanned page faithfully to Markdown"),
        ("deepseek-ocr", "Custom prompt", "Custom prompt"),
    ],
)
def test_vision_payload_and_prompt_presets(scan, monkeypatch, style, override, expected):
    def no_env(key):
        pytest.fail(f"Explicit client options must take precedence for {key}")

    monkeypatch.setattr(vision, "getenv", no_env)
    jpeg, *_ = next(rasterize_pages(scan, (1, 1)))

    def handler(request):
        assert str(request.url) == "https://cli.invalid/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer synthetic-cli"
        payload = json.loads(request.content)
        assert payload["model"] == "cli-ocr"
        message, = payload["messages"]
        assert message["role"] == "user"
        image, text = message["content"]
        prefix, encoded = image["image_url"]["url"].split(",", 1)
        assert image["type"] == "image_url"
        assert prefix == "data:image/jpeg;base64"
        assert base64.b64decode(encoded, validate=True) == jpeg
        assert text["type"] == "text"
        assert text["text"].startswith(expected)
        return _response()

    with OpenAIVisionOCRClient(
        base_url="https://cli.invalid/v1/", api_key="synthetic-cli", model="cli-ocr",
        prompt_style=style, prompt=override, transport=httpx.MockTransport(handler),
    ) as client:
        assert client.recognize(jpeg) == OCRPageResult("# OCR text", "provider-ocr", 45, 13)


@pytest.mark.parametrize("key_index", [0, 1, 2])
def test_vision_env_priority_and_defaults(monkeypatch, key_index):
    keys = ("TYPBOOK_OCR_API_KEY", "SILICONFLOW_API_KEY", "OPENAI_API_KEY")
    env = {key: f"synthetic-{index}" for index, key in enumerate(keys) if index >= key_index}
    if key_index < 2:
        env["TYPBOOK_OCR_BASE_URL"] = "https://env.invalid/api"
        env["TYPBOOK_OCR_MODEL"] = "env-ocr"
    monkeypatch.setattr(vision, "getenv", env.get)

    def handler(request):
        expected_base = env.get("TYPBOOK_OCR_BASE_URL", vision.DEFAULT_BASE_URL)
        assert str(request.url) == f"{expected_base}/chat/completions"
        assert request.headers["Authorization"] == f"Bearer synthetic-{key_index}"
        assert json.loads(request.content)["model"] == env.get("TYPBOOK_OCR_MODEL", vision.DEFAULT_MODEL)
        return _response()

    with OpenAIVisionOCRClient(transport=httpx.MockTransport(handler)) as client:
        assert client.recognize(b"\xff\xd8").model == "provider-ocr"


@pytest.mark.parametrize("status_codes", [(429, 503), (None, 502)])
def test_vision_retries_back_off(monkeypatch, status_codes):
    monkeypatch.setattr(vision, "getenv", {}.get)
    statuses = iter((*status_codes, 200))
    sleeps = []

    def handler(request):
        status = next(statuses)
        if status is None:
            raise httpx.ReadTimeout("mock timeout", request=request)
        return _response() if status == 200 else httpx.Response(status)

    with OpenAIVisionOCRClient(
        api_key="synthetic", transport=httpx.MockTransport(handler), sleep=sleeps.append,
    ) as client:
        assert client.recognize(b"\xff\xd8").output_tokens == 13
    assert sleeps == [0.5, 1.0]


@pytest.mark.parametrize(("status", "max_attempts"), [(429, 3), (503, 3), (401, 1)])
def test_vision_terminal_error_and_retry_limit(monkeypatch, status, max_attempts):
    monkeypatch.setattr(vision, "getenv", {}.get)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, text="Do not leak server response or synthetic credential")

    with OpenAIVisionOCRClient(
        api_key="synthetic", transport=httpx.MockTransport(handler), sleep=lambda _: None,
    ) as client, pytest.raises(TypbookError, match=rf"^OCR request failed \(HTTP {status}\)$"):
        client.recognize(b"\xff\xd8")
    assert len(seen) == max_attempts


class FakeOCR:
    def __init__(self, *outcomes):
        self.outcomes = iter(outcomes)
        self.images = []

    def recognize(self, jpeg_bytes):
        self.images.append(sha256(jpeg_bytes).hexdigest())
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return OCRPageResult(outcome, "fake-ocr", 600, 400)


def _use_fake(monkeypatch, fake):
    monkeypatch.setattr(cli_ocr, "OpenAIVisionOCRClient", lambda **_: nullcontext(fake))


def _run_scan(scan, database, *args):
    result = runner.invoke(app, ["ocr", str(scan), "--db", str(database), *args])
    assert result.exit_code == 0, result.output + repr(result.exception)
    return result.output


def test_export_and_ingest_keep_the_next_page_outside_a_truncated_fence(scan, tmp_path, monkeypatch):
    database = tmp_path / "ocr.db"
    exported = tmp_path / "review.md"
    first = "````python\n    print('one')\n\n    print('two')\n"
    _use_fake(monkeypatch, FakeOCR(first, "Second page."))
    _run_scan(scan, database, "--pages", "1-2", "--export-md", str(exported), "--concurrency", "1")
    assert first + "````\n\n<!-- typbook:page 2 -->" in exported.read_text(encoding="utf-8")
    with connect(database) as db:
        repo = BookRepository(db)
        book, = repo.list_books()
        assert repo.done_ocr_pages(book.id)[0].raw_markdown == first
        chapter, = repo.chapters(book.id)
        code, text = repo.paragraphs(chapter.id)
        assert (code.source_text, code.page_start, code.page_end) == (first + "````", 1, 1)
        assert (text.source_text, text.page_start, text.page_end) == ("Second page.", 2, 2)


def test_ocr_retry_export_ingest_and_status(scan, tmp_path, monkeypatch):
    database = tmp_path / "ocr.db"
    exported = tmp_path / "review.md"
    grounded = (
        "<|ref|>header<|/ref|><|det|>[[0, 0, 8, 8]]<|/det|>Running title\n\n"
        "# Opening\n\nThe first page."
    )
    first = FakeOCR(grounded, TypbookError("Simulated vision failure"), "The third page.")
    _use_fake(monkeypatch, first)
    _run_scan(scan, database, "--no-ingest", "--concurrency", "1")
    assert len(set(first.images)) == 3

    with connect(database) as db:
        repo = BookRepository(db)
        book, = repo.list_books()
        assert repo.chapters(book.id) == []
        assert repo.ocr_page_numbers(book.id, OCRPageStatus.DONE) == {1, 3}
        assert repo.ocr_page_numbers(book.id, OCRPageStatus.FAILED) == {2}
        assert db.execute("SELECT error_message FROM ocr_pages WHERE page_num=2").fetchone()[0] == (
            "Simulated vision failure"
        )

    second = FakeOCR("The recovered second page.")
    _use_fake(monkeypatch, second)
    _run_scan(scan, database, "--retry-failed", "--export-md", str(exported))
    assert second.images == [first.images[1]]
    markdown = exported.read_text(encoding="utf-8")
    markers = [markdown.index(f"<!-- typbook:page {n} -->") for n in range(1, 4)]
    assert markers == sorted(markers)
    assert "The recovered second page." in markdown
    assert "<|ref|>" not in markdown and "Running title" not in markdown
    with connect(database) as db:
        repo = BookRepository(db)
        assert repo.list_books() == [book]
        raw_pages = repo.done_ocr_pages(book.id)
        assert [page.image_sha256 for page in raw_pages] == first.images
        assert raw_pages[0].raw_markdown == grounded
        assert "Running title" not in raw_pages[0].cleaned_markdown
        chapter, = repo.chapters(book.id)
        paragraphs = repo.paragraphs(chapter.id)
        assert [(p.page_start, p.source_text) for p in paragraphs] == [
            (1, "Opening"), (1, "The first page."), (2, "The recovered second page."),
            (3, "The third page."),
        ]
        log, = repo.cleaning_logs(book.id)
        assert log.rule == "running_header" and log.page == 1
        progress = repo.ocr_progress(book.id)
        assert (progress.done, progress.failed, progress.total_tokens, progress.cost_usd) == (
            3, 0, 3000, Decimal("0.000300000"),
        )
    status = runner.invoke(app, ["status", str(database)])
    assert status.exit_code == 0, status.output
    assert "OCR completed pages" in status.output
    assert "OCR failed pages" in status.output
    assert "0.000300000" in status.output


def test_ocr_budget_checkpoints_and_resume(scan, tmp_path, monkeypatch):
    database = tmp_path / "budget.db"
    fake = FakeOCR("The first page.")
    _use_fake(monkeypatch, fake)
    output = _run_scan(
        scan, database, "--max-cost-usd", "0.0004", "--no-ingest",
        "--input-usd-per-1m", "0.20", "--output-usd-per-1m", "0.70", "--concurrency", "1",
    )
    assert "stopped at the run budget" in output
    assert len(fake.images) == 1
    with connect(database) as db:
        repo = BookRepository(db)
        book, = repo.list_books()
        assert repo.ocr_page_numbers(book.id, OCRPageStatus.DONE) == {1}
        assert repo.ocr_progress(book.id, total_pages=3).pending == 2
        assert repo.ocr_progress(book.id).cost_usd == Decimal("0.000400000")
    report = run_ocr(scan, database, dry_run=True)
    assert (report.total_target_pages, report.skipped_done_pages, report.pending_pages) == (3, 1, 2)
    assert report.estimated_cost_usd == Decimal("0.000600000")
    remaining = FakeOCR("The second page.", "The third page.")
    report = run_ocr(scan, database, client=remaining)
    assert report.processed_pages == 2 and fake.images[0] not in remaining.images


def test_ocr_commits_before_the_next_page_and_preserves_progress_on_interrupt(scan, tmp_path):
    database = tmp_path / "interrupt.db"
    checkpointed = Event()

    def progress(_):
        with connect(database, read_only=True) as db:
            repo = BookRepository(db)
            book, = repo.list_books()
            assert repo.ocr_page_numbers(book.id, OCRPageStatus.DONE) == {1}
        checkpointed.set()

    class InterruptedOCR(FakeOCR):
        def recognize(self, jpeg_bytes):
            if not self.images:
                return super().recognize(jpeg_bytes)
            assert checkpointed.is_set()
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_ocr(scan, database, client=InterruptedOCR("First page."), concurrency=1, progress=progress)
    report = run_ocr(scan, database, dry_run=True)
    assert report.skipped_done_pages == 1
    assert report.pending_pages == 2


def test_force_can_refresh_done_page_without_reprocessing_other_pages(scan, tmp_path):
    database = tmp_path / "force.db"
    original = FakeOCR("Original OCR.")
    first = run_ocr(scan, database, client=original, pages=(1, 1))

    def unused_client():
        pytest.fail("A fully checkpointed scope needs no API credentials")

    report = run_ocr(scan, database, client_factory=unused_client, pages=(1, 1))
    assert report.skipped_done_pages == 1 and report.processed_pages == 0
    replacement = FakeOCR("Corrected OCR.")
    report = run_ocr(scan, database, client=replacement, pages=(1, 1), force=True)
    assert report.book == first.book
    assert replacement.images == original.images
    with connect(database) as db:
        page, = BookRepository(db).done_ocr_pages(first.book.id)
        assert page.raw_markdown == "Corrected OCR."


def test_dry_run_and_zero_budget_never_open_client_or_create_files(scan, tmp_path, monkeypatch):
    database = tmp_path / "absent" / "ocr.db"
    exported = tmp_path / "absent" / "output.md"

    def forbidden(*args, **kwargs):
        pytest.fail("Offline planning must not create a client or rasterize")

    monkeypatch.setattr(cli_ocr, "OpenAIVisionOCRClient", forbidden)
    monkeypatch.setattr(PDFRasterizer, "rasterize_page", forbidden)
    result = _run_scan(scan, database, "--dry-run", "--export-md", str(exported), "--pages", "2-3")
    assert "Target pages 2 | skipped done 0 | planned 2" in result
    result = _run_scan(scan, database, "--max-cost-usd", "0")
    assert "stopped at the run budget" in result
    assert not database.parent.exists()
