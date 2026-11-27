import base64
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from functools import partial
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
from typbook.ocr.client import (
    DeepSeekToolsOCRClient,
    FatalOCRError,
    MistralOCRClient,
    OCRPageResult,
    OpenAIVisionOCRClient,
)
from typbook.ocr.rasterizer import PDFRasterizer, rasterize_pages
from typbook.ocr.runner import run_ocr
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository

runner = CliRunner()


@pytest.fixture(autouse=True)
def isolate_ocr_config(monkeypatch):
    env = {}
    monkeypatch.setattr(vision, "environ", env)
    monkeypatch.setattr(vision, "getenv", env.get)
    monkeypatch.delenv("TYPBOOK_OCR_API_STYLE", raising=False)
    return env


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


@pytest.mark.parametrize("client_type", [OpenAIVisionOCRClient, DeepSeekToolsOCRClient])
@pytest.mark.parametrize("status_codes", [(429, 503), (None, 502)])
def test_ocr_http_retries_back_off(client_type, status_codes):
    statuses = iter((*status_codes, 200))
    sleeps = []

    def handler(request):
        status = next(statuses)
        if status is None:
            raise httpx.ReadTimeout("mock timeout", request=request)
        return _response() if status == 200 else httpx.Response(status)

    with client_type(
        api_key="synthetic", transport=httpx.MockTransport(handler), sleep=sleeps.append,
    ) as client:
        assert client.recognize(b"\xff\xd8").output_tokens == 13
    assert sleeps == [0.5, 1.0]


@pytest.mark.parametrize("client_type", [OpenAIVisionOCRClient, DeepSeekToolsOCRClient])
@pytest.mark.parametrize(("status", "max_attempts"), [(429, 3), (503, 3), (400, 1)])
def test_ocr_http_terminal_error_and_retry_limit(client_type, status, max_attempts):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, json={"error": {"message": "Rejected synthetic-credential"}})

    with client_type(
        api_key="synthetic-credential", transport=httpx.MockTransport(handler), sleep=lambda _: None,
    ) as client, pytest.raises(TypbookError, match=rf"HTTP {status}.*Rejected \[redacted\]"):
        client.recognize(b"\xff\xd8")
    assert len(seen) == max_attempts


@pytest.mark.parametrize("client_type", [OpenAIVisionOCRClient, DeepSeekToolsOCRClient, MistralOCRClient])
@pytest.mark.parametrize("status", [401, 403, 404])
def test_ocr_fatal_http_errors_never_retry_and_sanitize_detail(client_type, status):
    seen = []
    key = 'synthetic-"credential"'

    def handler(request):
        seen.append(request.url)
        return httpx.Response(status, json={"error": {"message": f"Bad credential\n{key}\x00"}})

    with (
        client_type(api_key=key, transport=httpx.MockTransport(handler), sleep=pytest.fail) as client,
        pytest.raises(FatalOCRError) as raised,
    ):
        client.recognize(b"\xff\xd8")
    error = raised.value
    assert len(seen) == 1 and error.endpoint == str(seen[0])
    assert error.status_code == status
    assert error.detail == "Bad credential [redacted]"
    assert key not in str(error)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"markdown": "# Markdown"}, "# Markdown"),
        ({"text": "Top-level text"}, "Top-level text"),
        ({"content": "Top-level content"}, "Top-level content"),
        ({"data": {"markdown": "Data markdown"}}, "Data markdown"),
        ({"data": {"text": "Data text"}}, "Data text"),
        ({"result": {"markdown": "Result markdown"}}, "Result markdown"),
        ({"content": [{"type": "text", "text": "First"}, {"markdown": "Second"}]}, "First\n\nSecond"),
        ([{"text": "First"}, {"content": "Second"}], "First\n\nSecond"),
        ({"choices": [{"message": {"content": "Chat response"}}]}, "Chat response"),
    ],
)
def test_deepseek_tools_multipart_and_response_shapes(scan, payload, expected):
    jpeg, *_ = next(rasterize_pages(scan, (2, 2)))

    def handler(request):
        assert request.method == "POST"
        assert str(request.url) == "https://api.deepseek.com/v1/tools/ocr"
        assert request.headers["Authorization"] == "Bearer synthetic-tools"
        content_type = request.headers["Content-Type"]
        assert content_type.startswith("multipart/form-data; boundary=")
        form = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
        )
        parts = {part.get_param("name", header="Content-Disposition"): part for part in form.iter_parts()}
        assert parts["purpose"].get_payload(decode=True) == b"rich_layout_recognition"
        uploaded = parts["file"]
        assert uploaded.get_filename() == "page_2.jpg" and uploaded.get_content_type() == "image/jpeg"
        assert uploaded.get_payload(decode=True) == jpeg and pymupdf.Pixmap(jpeg).width > 0
        return httpx.Response(200, json=payload)

    with DeepSeekToolsOCRClient(api_key="synthetic-tools", transport=httpx.MockTransport(handler)) as client:
        assert client.recognize(jpeg, page_num=2) == OCRPageResult(expected, "deepseek-tools", 0, 0)


@pytest.mark.parametrize("key_source", ["argument", "TYPBOOK_OCR_API_KEY", "DEEPSEEK_API_KEY"])
def test_deepseek_tools_full_endpoint_purpose_and_usage(isolate_ocr_config, key_source):
    env = isolate_ocr_config
    env["DEEPSEEK_API_KEY"] = "synthetic-deepseek"
    if key_source != "DEEPSEEK_API_KEY":
        env["TYPBOOK_OCR_API_KEY"] = "synthetic-ocr"
    keys = {"argument": "synthetic-argument", **env}
    endpoint = "https://api.deepseek.com/v1/tools/ocr"

    def handler(request):
        assert str(request.url) == endpoint
        assert request.headers["Authorization"] == f"Bearer {keys[key_source]}"
        assert b'name="purpose"\r\n\r\ncustom-ocr\r\n' in request.content
        return httpx.Response(200, json={
            "result": {"markdown": "OCR text"}, "model": "provider-ocr",
            "usage": {"input_tokens": 31, "output_tokens": 9},
        })

    with DeepSeekToolsOCRClient(
        base_url=endpoint, api_key=keys["argument"] if key_source == "argument" else None,
        purpose="custom-ocr", transport=httpx.MockTransport(handler),
    ) as client:
        assert client.recognize(b"\xff\xd8") == OCRPageResult("OCR text", "provider-ocr", 31, 9)


@pytest.mark.parametrize("response_is_json", [False, True])
def test_deepseek_tools_no_text_has_a_bounded_redacted_summary(response_is_json):
    key = 'synthetic-"credential"'
    body = f"Invalid OCR response for {key}\x00\n" + "x" * 500 + "end of response"
    response = httpx.Response(200, json={"message": {"reason": body}}) if response_is_json else (
        httpx.Response(200, text=body)
    )
    with DeepSeekToolsOCRClient(
        api_key=key, transport=httpx.MockTransport(lambda _: response),
    ) as client, pytest.raises(TypbookError, match="contains no text") as raised:
        client.recognize(b"\xff\xd8")
    message = str(raised.value)
    assert "Invalid OCR response for [redacted]" in message
    assert key not in message and json.dumps(key)[1:-1] not in message
    assert "end of response" not in message and message.endswith("…")


def test_deepseek_tools_does_not_treat_a_status_message_as_ocr_text():
    response = httpx.Response(200, json={"message": "Invalid image"})
    with (
        DeepSeekToolsOCRClient(
            api_key="synthetic-tools", transport=httpx.MockTransport(lambda _: response),
        ) as client,
        pytest.raises(TypbookError, match="contains no text: Invalid image"),
    ):
        client.recognize(b"\xff\xd8")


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
    monkeypatch.setattr(vision, "OpenAIVisionOCRClient", lambda **_: nullcontext(fake))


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

    monkeypatch.setattr(vision, "OpenAIVisionOCRClient", forbidden)
    monkeypatch.setattr(PDFRasterizer, "rasterize_page", forbidden)
    result = _run_scan(scan, database, "--dry-run", "--export-md", str(exported), "--pages", "2-3")
    assert "Target pages 2 | skipped done 0 | planned 2" in result
    result = _run_scan(scan, database, "--max-cost-usd", "0")
    assert "stopped at the run budget" in result
    assert not database.parent.exists()


def _use_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    for client_type in (OpenAIVisionOCRClient, DeepSeekToolsOCRClient, MistralOCRClient):
        monkeypatch.setattr(vision, client_type.__name__, partial(client_type, transport=transport))


@pytest.mark.parametrize(
    ("base_url", "api_key", "ocr_key", "expected_key"),
    [
        (None, "synthetic-explicit", "synthetic-ocr", "synthetic-explicit"),
        ("https://api.mistral.ai", None, "synthetic-ocr", "synthetic-ocr"),
        ("https://api.mistral.ai/v1/", None, None, "synthetic-mistral"),
        ("https://api.mistral.ai/v1/ocr", None, None, "synthetic-mistral"),
        ("http://localhost:11434", None, "synthetic-ocr", None),
    ],
)
def test_mistral_ocr_payload_and_page_order(
    isolate_ocr_config, base_url, api_key, ocr_key, expected_key,
):
    isolate_ocr_config.update(TYPBOOK_OCR_API_KEY=ocr_key, MISTRAL_API_KEY="synthetic-mistral")
    jpeg = b"\xff\xd8\xff\xd9"

    def handler(request):
        assert request.method == "POST" and request.url.path == "/v1/ocr"
        assert request.headers["Content-Type"] == "application/json"
        assert request.headers.get("Authorization") == (
            f"Bearer {expected_key}" if expected_key else None
        )
        payload = json.loads(request.content)
        assert payload["model"] == "mistral-ocr-latest"
        assert payload["document"]["type"] == "image_url"
        prefix, encoded = payload["document"]["image_url"].split(",", 1)
        assert prefix == "data:image/jpeg;base64"
        assert base64.b64decode(encoded, validate=True) == jpeg
        return httpx.Response(200, json={
            "model": "mistral-ocr-provider-revision",
            "pages": [
                {"index": 1, "markdown": "Second page.", "footer": "Running footer"},
                {"index": 0, "markdown": "First page.", "header": "Running header"},
            ],
            "usage_info": {"pages_processed": 2},
        })

    with MistralOCRClient(
        base_url=base_url, api_key=api_key, transport=httpx.MockTransport(handler),
    ) as client:
        assert client.recognize(jpeg) == OCRPageResult(
            "First page.\n\nSecond page.", "mistral-ocr-provider-revision", 0, 0, pages_processed=2,
        )


def test_mistral_ocr_fatal_response_cancels_an_inflight_retry():
    delayed = Event()
    resume = Event()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(429 if len(requests) == 1 else 401)

    def sleep(_):
        delayed.set()
        assert resume.wait(5)

    with (
        MistralOCRClient(
            api_key="synthetic-concurrent", transport=httpx.MockTransport(handler), sleep=sleep,
        ) as client,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        future = executor.submit(client.recognize, b"\xff\xd8")
        assert delayed.wait(5)
        try:
            with pytest.raises(FatalOCRError, match="HTTP 401"):
                client.recognize(b"\xff\xd8")
        finally:
            resume.set()
        with pytest.raises(FatalOCRError, match="HTTP 401"):
            future.result(timeout=5)
        assert len(requests) == 2


@pytest.mark.parametrize(
    ("options", "expected_style", "endpoint", "model"),
    [
        ({"api_style": "mistral-ocr"}, "mistral-ocr", "https://api.mistral.ai/v1/ocr", "mistral-ocr-latest"),
        (
            {"base_url": "https://api.mistral.ai"},
            "mistral-ocr", "https://api.mistral.ai/v1/ocr", "mistral-ocr-latest",
        ),
        (
            {"model": "mistral-ocr-2505"},
            "mistral-ocr", "https://api.mistral.ai/v1/ocr", "mistral-ocr-2505",
        ),
        (
            {"base_url": "http://localhost:11434", "model": "mistral-ocr-2505"},
            "mistral-ocr", "http://localhost:11434/v1/ocr", "mistral-ocr-2505",
        ),
        (
            {"api_style": "openai-vision", "base_url": "https://api.mistral.ai/v1"},
            "openai-vision", "https://api.mistral.ai/v1/chat/completions", "deepseek-ai/DeepSeek-OCR",
        ),
        (
            {"base_url": "https://api.mistral.ai.invalid/v1"},
            "openai-vision", "https://api.mistral.ai.invalid/v1/chat/completions", "deepseek-ai/DeepSeek-OCR",
        ),
    ],
)
def test_mistral_ocr_routing(options, expected_style, endpoint, model):
    config = vision.resolve_ocr_config(**options)
    assert (config.api_style, config.endpoint, config.model) == (expected_style, endpoint, model)


@pytest.mark.parametrize(("page_rate", "pages_processed"), [(None, 1), ("0.004", 1), ("0.004", None)])
def test_mistral_ocr_cli_dry_run_and_ingest(
    scan, tmp_path, monkeypatch, isolate_ocr_config, page_rate, pages_processed,
):
    isolate_ocr_config.update(
        TYPBOOK_OCR_BASE_URL="https://api.mistral.ai", MISTRAL_API_KEY="synthetic-route",
    )
    database = tmp_path / "mistral.db"
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.path == "/v1/ocr"
        assert request.headers["Authorization"] == "Bearer synthetic-route"
        return httpx.Response(200, json={
            "pages": [{"markdown": "The scanned text.", "header": "Running header"}],
            "usage_info": {"pages_processed": pages_processed},
        })

    _use_transport(monkeypatch, handler)
    args = ["--pages", "1", "--usd-per-page", page_rate] if page_rate else ["--pages", "1"]
    output = _run_scan(scan, database, *args, "--dry-run")
    assert (
        "api_style=mistral-ocr | endpoint=https://api.mistral.ai/v1/ocr | model=mistral-ocr-latest"
        in output
    )
    assert f"estimated USD {Decimal(page_rate or '0'):.9f}" in output
    assert not requests and not database.exists()

    output = _run_scan(scan, database, *args)
    assert len(requests) == 1 and "Imported OCR Markdown" in output
    with connect(database, read_only=True) as db:
        page = db.execute("SELECT raw_markdown, input_tokens, output_tokens, cost_nanousd FROM ocr_pages")
        expected_cost = int(Decimal(page_rate or "0") * (pages_processed or 0) * 1_000_000_000)
        assert tuple(page.fetchone()) == ("The scanned text.", 0, 0, expected_cost)
        assert db.execute("SELECT source_type FROM books").fetchone()[0] == "ocr"
        assert db.execute("SELECT source_text FROM paragraphs").fetchone()[0] == "The scanned text."


@pytest.fixture
def sanitized_deepseek_response():
    return {
        "object": "ocr.result",
        "pages": [{
            "index": 0,
            "text": (
                "<｜ref｜>header<｜/ref｜><｜box｜>[[0,0,80,6]]<｜/box｜>Running header\n"
                "<｜ref｜>sub_title<｜/ref｜><｜box｜>[[132,81,395,111]]<｜/box｜>\n"
                "Prologue\n"
                "<｜ref｜>text<｜/ref｜><｜box｜>[[132,120,395,500]]<｜/box｜>\n"
                "The first paragraph begins here.\n"
                "<｜ref｜>footer<｜/ref｜><｜box｜>[[1,90,60,95]]<｜/box｜>Running footer\n"
                "<｜ref｜>page_number<｜/ref｜><｜box｜>[[1,95,10,99]]<｜/box｜>12\n"
                "<｜ref｜>stamp<｜/ref｜><｜box｜>[[11,95,50,99]]<｜/box｜>Library stamp"
            ),
        }],
    }


def test_deepseek_tools_real_shape_ingests_clean_text_and_audit(
    scan, tmp_path, monkeypatch, sanitized_deepseek_response,
):
    def handler(request):
        assert request.url.path == "/v1/tools/ocr"
        assert request.extensions["timeout"]["read"] == 225
        return httpx.Response(200, json=sanitized_deepseek_response)

    _use_transport(monkeypatch, handler)
    database = tmp_path / "ocr.db"
    output = _run_scan(
        scan, database, "--api-style", "deepseek-tools", "--api-key", "synthetic-tools",
        "--pages", "1", "--timeout", "225",
    )
    assert "OCR attempted 1 | succeeded 1" in output
    with connect(database, read_only=True) as db:
        repo = BookRepository(db)
        (book,) = repo.list_books()
        page = db.execute("SELECT * FROM ocr_pages").fetchone()
        assert page["raw_markdown"] == sanitized_deepseek_response["pages"][0]["text"]
        assert (page["input_tokens"], page["output_tokens"], page["cost_nanousd"]) == (0, 0, 0)
        assert page["cleaned_markdown"].strip() == "## Prologue\n\nThe first paragraph begins here."
        paragraphs = [
            p.source_text for chapter in repo.chapters(book.id) for p in repo.paragraphs(chapter.id)
        ]
        assert paragraphs == ["Prologue", "The first paragraph begins here."]
        assert [(log.rule, log.before_text, log.page) for log in repo.cleaning_logs(book.id)] == [
            ("running_header", "Running header", 1), ("running_footer", "Running footer", 1),
            ("page_number", "12", 1), ("stamp", "Library stamp", 1),
        ]


@pytest.mark.parametrize("api_style", ["openai-vision", "deepseek-tools"])
def test_ocr_loopback_omits_auth_and_accepts_nonstandard_usage(
    scan, tmp_path, monkeypatch, isolate_ocr_config, api_style,
):
    isolate_ocr_config["TYPBOOK_OCR_API_KEY"] = "synthetic-cloud-key"

    def handler(request):
        assert "Authorization" not in request.headers
        assert request.extensions["timeout"]["read"] == 120
        if api_style == "openai-vision":
            assert request.url.path == "/v1/chat/completions"
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "Local text."}}],
                "usage": {"input_tokens": "12", "completion_tokens": "unknown"},
            })
        assert request.url.path == "/v1/tools/ocr"
        return httpx.Response(200, json={
            "pages": [
                {"index": 2, "text": "Local text."},
                {"index": 1, "text": "  "},
                {"index": 0, "text": "Earlier text."},
            ],
            "usage": [],
        })

    _use_transport(monkeypatch, handler)
    database = tmp_path / "local.db"
    _run_scan(
        scan, database, "--api-style", api_style, "--base-url", "http://localhost:11434/v1",
        "--pages", "1", "--no-ingest",
    )
    with connect(database, read_only=True) as db:
        row = db.execute("SELECT raw_markdown, input_tokens, output_tokens FROM ocr_pages").fetchone()
        expected = ("Local text.", 12, 0) if api_style == "openai-vision" else (
            "Earlier text.\n\nLocal text.", 0, 0,
        )
        assert tuple(row) == expected


@pytest.mark.parametrize(
    ("env", "args", "expected_style", "endpoint", "settings"),
    [
        (
            {"DEEPSEEK_API_KEY": "synthetic-route"}, [],
            "deepseek-tools", "https://api.deepseek.com/v1/tools/ocr", "purpose=rich_layout_recognition",
        ),
        (
            {"DEEPSEEK_API_KEY": "synthetic-route"},
            ["--base-url", "https://api.deepseek.com/v1", "--model", "deepseek-flash"],
            "openai-vision", "https://api.deepseek.com/v1/chat/completions", "model=deepseek-flash",
        ),
        (
            {"DEEPSEEK_API_KEY": "synthetic-route"}, ["--model", "deepseek-flash"],
            "openai-vision", "https://api.siliconflow.cn/v1/chat/completions", "model=deepseek-flash",
        ),
        (
            {"DEEPSEEK_API_KEY": "synthetic-route", "TYPBOOK_OCR_BASE_URL": "https://api.deepseek.com/v1"}, [],
            "openai-vision", "https://api.deepseek.com/v1/chat/completions", "model=deepseek-ai/DeepSeek-OCR",
        ),
        (
            {"DEEPSEEK_API_KEY": "synthetic-route", "SILICONFLOW_API_KEY": "synthetic-route"}, [],
            "openai-vision", "https://api.siliconflow.cn/v1/chat/completions", "model=deepseek-ai/DeepSeek-OCR",
        ),
        (
            {"DEEPSEEK_API_KEY": "synthetic-route", "TYPBOOK_OCR_API_KEY": "synthetic-route"}, [],
            "openai-vision", "https://api.siliconflow.cn/v1/chat/completions", "model=deepseek-ai/DeepSeek-OCR",
        ),
        (
            {"TYPBOOK_OCR_BASE_URL": "https://openrouter.invalid/api/v1", "TYPBOOK_OCR_MODEL": "google/gemini"},
            [], "openai-vision", "https://openrouter.invalid/api/v1/chat/completions", "model=google/gemini",
        ),
        (
            {"DEEPSEEK_API_KEY": "synthetic-route"}, ["--base-url", "https://ocr.invalid/v1/tools/ocr"],
            "deepseek-tools", "https://ocr.invalid/v1/tools/ocr", "purpose=rich_layout_recognition",
        ),
        (
            {"DEEPSEEK_API_KEY": "synthetic-route", "TYPBOOK_OCR_BASE_URL": "https://ocr.invalid/v1/tools/ocr"},
            [], "deepseek-tools", "https://ocr.invalid/v1/tools/ocr", "purpose=rich_layout_recognition",
        ),
        (
            {"DEEPSEEK_API_KEY": "synthetic-route", "SILICONFLOW_API_KEY": "synthetic-route"},
            ["--api-style", "deepseek-tools", "--purpose", "custom-purpose"],
            "deepseek-tools", "https://api.deepseek.com/v1/tools/ocr", "purpose=custom-purpose",
        ),
        (
            {"DEEPSEEK_API_KEY": "synthetic-route"}, ["--api-style", "openai-vision"],
            "openai-vision", "https://api.siliconflow.cn/v1/chat/completions", "model=deepseek-ai/DeepSeek-OCR",
        ),
    ],
)
def test_ocr_cli_routes_dry_run_and_requests(
    scan, tmp_path, monkeypatch, isolate_ocr_config, env, args, expected_style, endpoint, settings,
):
    isolate_ocr_config.update(env)
    database = tmp_path / "routing.db"
    requests = []

    def handler(request):
        requests.append(request)
        assert str(request.url) == endpoint
        assert request.headers["Authorization"] == "Bearer synthetic-route"
        setting, value = settings.split("=", 1)
        if setting == "model":
            assert json.loads(request.content)["model"] == value
        else:
            assert f'name="purpose"\r\n\r\n{value}\r\n'.encode() in request.content
            assert b'filename="page_2.jpg"' in request.content
        return _response()

    _use_transport(monkeypatch, handler)
    output = _run_scan(scan, database, *args, "--dry-run")
    assert f"api_style={expected_style} | endpoint={endpoint} | {settings}" in output
    assert not requests and not database.exists()
    if expected_style == "openai-vision" and not env.keys() & {"SILICONFLOW_API_KEY", "TYPBOOK_OCR_API_KEY"}:
        args = [*args, "--api-key", "synthetic-route"]
    _run_scan(scan, database, *args, "--pages", "2", "--no-ingest")
    assert len(requests) == 1


def test_ocr_cli_validates_api_style_and_honors_env_override(scan, tmp_path, monkeypatch):
    database = tmp_path / "routing.db"
    monkeypatch.setenv("TYPBOOK_OCR_API_STYLE", "deepseek-tools")
    assert "api_style=deepseek-tools" in _run_scan(scan, database, "--dry-run")
    output = _run_scan(scan, database, "--api-style", "openai-vision", "--dry-run")
    assert "api_style=openai-vision" in output
    result = runner.invoke(app, ["ocr", str(scan), str(database), "--api-style", "unsupported"])
    assert result.exit_code == 2
    assert "--api-style" in result.output and "unsupported" in result.output
    assert not database.exists()


@pytest.mark.parametrize("concurrency", [1, 2, 3])
@pytest.mark.parametrize(
    ("args", "endpoint"), [
        ([], "https://api.siliconflow.cn/v1/chat/completions"),
        (["--api-style", "mistral-ocr"], "https://api.mistral.ai/v1/ocr"),
    ],
)
def test_ocr_cli_shows_fatal_error_and_never_ingests_empty_pages(
    scan, tmp_path, monkeypatch, concurrency, args, endpoint,
):
    key = "synthetic-cli-secret"
    database = tmp_path / "failed.db"
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(401, json={"error": {"message": f"Invalid OCR credential: {key}"}})

    def forbidden(*args, **kwargs):
        pytest.fail("Empty OCR pages must not be ingested")

    _use_transport(monkeypatch, handler)
    monkeypatch.setattr(cli_ocr, "ingest_ocr_to_ir", forbidden)
    result = runner.invoke(app, [
        "ocr", str(scan), str(database), "--api-key", key, "--concurrency", str(concurrency), *args,
    ])
    assert result.exit_code == 1, result.output + repr(result.exception)
    assert 1 <= len(requests) <= concurrency
    assert "OCR aborted" in result.output and "HTTP 401" in result.output
    assert endpoint in result.output
    assert "Invalid OCR credential: [redacted]" in result.output
    assert f"Skipped remaining pages: {3 - len(requests)}" in result.output
    assert "Check the API key and --api-style" in result.output and key not in result.output
    with connect(database, read_only=True) as db:
        rows = db.execute("SELECT status, error_message FROM ocr_pages").fetchall()
        assert len(rows) == len(requests)
        assert all(row["status"] == "failed" and key not in row["error_message"] for row in rows)


@pytest.mark.parametrize("existing_done", [False, True])
def test_ocr_cli_shows_nonfatal_failure_and_only_ingests_done_pages(scan, tmp_path, monkeypatch, existing_done):
    database = tmp_path / "failed.db"
    if existing_done:
        run_ocr(scan, database, client=FakeOCR("Saved OCR from page one."), pages=(1, 1))
    else:
        def forbidden(*args, **kwargs):
            pytest.fail("Empty OCR pages must not be ingested")

        monkeypatch.setattr(cli_ocr, "ingest_ocr_to_ir", forbidden)
    key = "synthetic-cli-secret"
    _use_transport(monkeypatch, lambda _: httpx.Response(400, json={
        "error": {"message": f"Image rejected for {key}"},
    }))

    result = runner.invoke(app, ["ocr", str(scan), str(database), "--pages", "2", "--api-key", key])
    assert result.exit_code == 1, result.output
    output = result.output
    assert "OCR failures" in output and "Page" in output
    assert "succeeded 0" in output and key not in output and "[redacted]" in output
    assert any("│ 2 " in row and "HTTP 400" in row and "Image rejected" in row for row in output.splitlines())
    assert ("Imported OCR Markdown into the book IR." in output) == existing_done
