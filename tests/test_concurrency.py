"""Exercise bounded translation and OCR I/O with offline clients."""

from collections import Counter
from contextlib import nullcontext
from decimal import Decimal
from functools import partial
from hashlib import sha256
from threading import Barrier, Event, Lock, get_ident
from time import monotonic_ns, perf_counter
from xml.etree import ElementTree as ET

import httpx
import pymupdf
import pytest
from typer.testing import CliRunner

import typbook.ocr.client as ocr_clients
from typbook.cli.main import app
from typbook.domain.errors import TypbookError
from typbook.domain.models import BookRecord, ChapterRecord, OCRPageStatus, ParagraphRecord
from typbook.ocr.client import DeepSeekToolsOCRClient, OCRPageResult
from typbook.ocr.rasterizer import PDFRasterizer
from typbook.ocr.runner import run_ocr
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.translator import batch_execution
from typbook.translator.client import FatalLLMError, LLMResponse, OpenAICompatibleClient
from typbook.translator.prompts import SINGLE_POLISH_INSTRUCTIONS
from typbook.translator.scheduler import translate_book


def _add_translation_book(repo, count):
    repo.create_book(BookRecord(id="b", title="Book", brief_prepared=True))
    repo.add_chapters([ChapterRecord(id="c", book_id="b", position=1, summary="Prepared")])
    repo.add_paragraphs([
        ParagraphRecord(id=f"p{i}", chapter_id="c", position=i, source_text=str(i))
        for i in range(1, count + 1)
    ])


class _ConcurrentLLM:
    def __init__(self, *, parallel=True, stalled_empty=False):
        self.owner = get_ident()
        self.lock = Lock()
        self.meet = {stage: Barrier(3) for stage in ("draft", "polish")} if parallel else {}
        self.warmed = {stage: Event() for stage in self.meet}
        self.release = {stage: Event() for stage in self.meet}
        self.stalled_empty = stalled_empty
        self.started = {}
        self.finished = {}
        self.prompts = {}
        self.active = Counter()
        self.peaks = Counter()

    def chat(self, messages, *, model):
        system, user = (message.content for message in messages)
        stage = "polish" if user.startswith(SINGLE_POLISH_INSTRUCTIONS) else "draft"
        if stage == "polish":
            index = int(ET.fromstring(user[user.index("<p id="):]).findtext("src"))
        else:
            index = int(user.split("\n原文\n", 1)[1])
        if stage in self.warmed and index > 1:
            assert self.warmed[stage].is_set()
        key = stage, index
        with self.lock:
            self.started[key] = monotonic_ns()
            self.prompts[key] = system, user
            self.active[stage] += 1
            self.peaks[stage] = max(self.peaks[stage], self.active[stage])
        assert (get_ident() != self.owner) == (bool(self.meet) and index > 1)
        if stage in self.meet and 2 <= index <= 4:
            self.meet[stage].wait(timeout=5)
            if index == 2:
                assert self.release[stage].wait(timeout=5)
        with self.lock:
            self.finished[key] = monotonic_ns()
            self.active[stage] -= 1
        content = "" if self.stalled_empty and index == 2 else f"首句。尾 句{index}。[^1]"
        return LLMResponse(content, model, 0, 0, 0, 1, index)


def test_translation_warms_each_stage_then_commits_in_completion_order(repo, db_path):
    _add_translation_book(repo, 6)
    client = _ConcurrentLLM()
    owner = get_ident()
    committed = {}
    saved_order = {}

    def progress(stage, _summary):
        assert get_ident() == owner
        # A separate connection observes the committed paragraph, usage and cleaning log.
        with connect(db_path, read_only=True) as reader:
            runs = [r[0] for r in reader.execute(
                "SELECT reasoning_tokens FROM translation_runs WHERE stage=? ORDER BY rowid", (stage,)
            )]
            if len(runs) == 1:
                saved = reader.execute(
                    "SELECT status, text_final FROM paragraphs WHERE id='p1'"
                ).fetchone()
                assert tuple(saved) == (stage + "ed", "首句。尾句1。[^1]")
                assert reader.execute(
                    "SELECT count(*) FROM clean_audit_logs "
                    "WHERE json_extract(evidence_json, '$.stage')=?",
                    (stage,),
                ).fetchone()[0] == 1
                committed[stage] = monotonic_ns()
                client.warmed[stage].set()
            elif len(runs) == 2:
                assert runs[1] in (3, 4)
                client.release[stage].set()
        saved_order[stage] = runs

    result = translate_book(
        repo, "b", client, preset="literary", concurrency=3, max_batch_items=1, progress=progress
    )

    assert (result.requests, result.drafted, result.polished, result.failed) == (12, 6, 6, 0)
    assert repo.usage("b").cost_usd == result.cost_usd
    for stage in ("draft", "polish"):
        assert client.peaks[stage] == 3
        assert saved_order[stage][:2] in ([1, 3], [1, 4])
        assert set(saved_order[stage]) == set(range(1, 7))
        assert client.finished[stage, 1] <= committed[stage]
        for index in range(2, 7):
            assert committed[stage] <= client.started[stage, index]
        assert len({client.prompts[stage, index][0] for index in range(1, 7)}) == 1
    assert all("上一批末句" not in user for _, user in client.prompts.values())
    assert [p.text_final for p in repo.paragraphs("c")] == [
        f"首句。尾句{i}。[^1]" for i in range(1, 7)
    ]


@pytest.mark.parametrize("stalled_empty", [False, True])
def test_translation_budget_drains_only_dispatched_batches(repo, stalled_empty):
    _add_translation_book(repo, 8)
    client = _ConcurrentLLM(stalled_empty=stalled_empty)
    limit = Decimal("0.0000022")

    def progress(stage, summary):
        if summary.requests == 1:
            client.warmed[stage].set()
        elif summary.requests == 2:
            assert summary.cost_usd == limit and summary.budget_reached
            client.release[stage].set()

    result = translate_book(
        repo, "b", client, preset="eco", concurrency=3, max_batch_items=1,
        max_cost_usd=limit, progress=progress,
    )

    assert (result.requests, result.drafted, result.budget_reached) == (4, 4 - stalled_empty, True)
    assert result.cost_usd == repo.usage("b").cost_usd == limit * 2
    assert set(client.started) == {("draft", i) for i in range(1, 5)}
    statuses = ["drafted"] * 4 + ["pending"] * 4
    if stalled_empty:
        statuses[1] = "pending"
    assert [p.status for p in repo.paragraphs("c")] == statuses


def test_translation_serial_stage_keeps_previous_tail_sentence(repo):
    _add_translation_book(repo, 3)
    client = _ConcurrentLLM(parallel=False)
    translate_book(repo, "b", client, preset="literary", concurrency=1, max_batch_items=1)

    for stage in ("draft", "polish"):
        assert client.peaks[stage] == 1
        assert "上一批末句" not in client.prompts[stage, 1][1]
        for index in (2, 3):
            assert f"上一批末句（只读参考） 尾句{index - 1}。[^1]" in client.prompts[stage, index][1]


def test_translation_partial_fallback_error_drains_other_batches(repo):
    _add_translation_book(repo, 10)
    first_window = Barrier(3)
    release = Event()

    class FailingLLM:
        def chat(self, messages, *, model):
            user = messages[-1].content
            if "<p id=" in user:
                group = ET.fromstring("<batch>" + user[user.index("<p id="):] + "</batch>")
                ids = [node.attrib["id"] for node in group]
                if ids[0] != "p1":
                    first_window.wait(timeout=5)
                    if ids[0] == "p3":
                        return LLMResponse("<invalid", model, 0, 0, 0, 1)
                    assert release.wait(timeout=5)
                content = "".join(f'<p id="{pid}">译文。</p>' for pid in ids)
            else:
                index = int(user.split("\n原文\n", 1)[1])
                if index == 4:
                    raise TypbookError("Synthetic network error in fallback")
                assert index == 3
                content = "译文。"
            return LLMResponse(content, model, 0, 0, 0, 1)

    def progress(_stage, summary):
        if summary.requests == 3:
            release.set()

    with pytest.raises(TypbookError, match="Synthetic network error"):
        translate_book(
            repo, "b", FailingLLM(), preset="eco", concurrency=3, max_batch_items=2, progress=progress
        )

    assert [p.id for p in repo.paragraphs("c") if p.status == "drafted"] == [
        "p1", "p2", "p3", "p5", "p6", "p7", "p8",
    ]
    assert repo.db.execute("SELECT count(*) FROM translation_runs").fetchone()[0] == 5


@pytest.mark.parametrize("status", [401, 403, 404])
@pytest.mark.parametrize("concurrency", [1, 3])
@pytest.mark.parametrize("preset", ["eco", "balanced"])
def test_translation_first_fatal_response_aborts_cli(
    repo, book, db_path, monkeypatch, status, concurrency, preset,
):
    key = "synthetic-translation-secret"
    requests = []
    repo.update_chapter_summary("c1", "")

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json={"error": {"message": f"Gateway refused {key}"}})

    monkeypatch.setattr(
        "typbook.cli.translation.OpenAICompatibleClient",
        partial(OpenAICompatibleClient, transport=httpx.MockTransport(handler), sleep=pytest.fail),
    )
    result = CliRunner().invoke(app, [
        "translate", str(db_path), "--base-url", "https://mock.invalid/v1", "--api-key", key,
        "--preset", preset, "--concurrency", str(concurrency),
    ])
    assert len(requests) == 1 and result.exit_code == 1
    stage = "draft" if preset == "eco" else "summary"
    assert "Translation aborted" in result.output and f"HTTP {status} during {stage}" in result.output
    assert "https://mock.invalid/v1/chat/completions" in result.output
    assert "Gateway refused [redacted]" in result.output and key not in result.output
    assert "Unfinished paragraphs: 3" in result.output
    assert f"Unfinished preparation requests: {int(preset == 'balanced')}" in result.output
    assert "Check the API key" in result.output
    assert repo.status_counts(book.id)["pending"] == 3


def test_translation_parallel_fatal_drains_in_flight_without_dispatching_more(repo, monkeypatch):
    _add_translation_book(repo, 8)
    window = Barrier(3, timeout=5)
    fatal_seen = Event()
    starts = []
    collect = batch_execution._collect_batch_responses

    def observe_fatal(responses):
        result, error = collect(responses)
        if isinstance(error, FatalLLMError):
            fatal_seen.set()
        return result, error

    monkeypatch.setattr(batch_execution, "_collect_batch_responses", observe_fatal)

    class ParallelLLM:
        def chat(self, messages, *, model):
            index = int(messages[-1].content.split("\n原文\n", 1)[1])
            starts.append(index)
            if index > 1:
                assert 2 <= index <= 4
                window.wait()
                if index == 2:
                    raise FatalLLMError(404, "https://mock.invalid/v1/chat/completions", "Model missing")
                assert fatal_seen.wait(5)
            return LLMResponse("译文。", model, 0, 0, 0, 1)

    result = translate_book(repo, "b", ParallelLLM(), preset="eco", concurrency=3, max_batch_items=1)
    assert starts[0] == 1 and sorted(starts) == [1, 2, 3, 4]
    assert result.fatal_error.status_code == 404 and result.fatal_stage == "draft"
    assert (result.requests, result.drafted, result.aborted_remaining_paragraphs) == (3, 3, 5)
    assert result.aborted_remaining_prep_requests == 0
    assert [p.id for p in repo.paragraphs("c") if p.status == "drafted"] == ["p1", "p3", "p4"]
    assert repo.usage("b").output_tokens == 3


@pytest.fixture
def five_page_scan(tmp_path):
    path = tmp_path / "scan.pdf"
    with pymupdf.open() as document:
        for brightness in range(32, 192, 32):
            page = document.new_page(width=96, height=72)
            image = b"P6\n4 4\n255\n" + bytes([brightness]) * 48
            page.insert_image(page.rect, stream=image, keep_proportion=False)
        document.save(path)
    return path


class ConcurrentOCR:
    def __init__(self, failure_page):
        self.failure_page = failure_page
        self.lock = Lock()
        self.page_by_digest = {}
        self.started = {}
        self.finished = {}
        self.first_wave = Barrier(3, timeout=5)
        self.first_checkpoint = Event()

    def recognize(self, jpeg_bytes):
        with self.lock:
            page_num = self.page_by_digest[sha256(jpeg_bytes).hexdigest()]
            self.started[page_num] = (get_ident(), perf_counter())
        if page_num <= 3:
            self.first_wave.wait()
            if page_num != 2:
                assert self.first_checkpoint.wait(5), "Completed page was not checkpointed promptly"
        with self.lock:
            self.finished[page_num] = perf_counter()
        if page_num == self.failure_page:
            raise RuntimeError("fake OCR failure")
        return OCRPageResult(f"Page {page_num}.", "fake-vision", 600, 400)


@pytest.mark.parametrize(
    ("failure_page", "budget", "attempts"),
    [(None, None, 5), (3, None, 5), (3, "0.0001", 3)],
    ids=["all-success", "one-failure", "budget-drains-in-flight"],
)
def test_ocr_cli_bounded_concurrency_checkpoints_each_page(
    five_page_scan, tmp_path, monkeypatch, failure_page, budget, attempts,
):
    database = tmp_path / "ocr.db"
    fake = ConcurrentOCR(failure_page)
    main_thread = get_ident()
    rasterized = []
    written = []
    original_rasterize = PDFRasterizer.rasterize_page
    original_upsert = BookRepository.upsert_ocr_page

    def rasterize(rasterizer, page_num):
        assert get_ident() == main_thread
        assert len(rasterized) - len(written) < 3
        result = original_rasterize(rasterizer, page_num)
        jpeg, digest, _, _ = result
        assert jpeg.startswith(b"\xff\xd8") and digest == sha256(jpeg).hexdigest()
        with fake.lock:
            fake.page_by_digest[digest] = page_num
        rasterized.append(page_num)
        return result

    def upsert(repo, page, *, preserve_done, assets=()):
        assert get_ident() == main_thread
        saved = original_upsert(repo, page, preserve_done=preserve_done, assets=assets)
        assert saved
        with connect(database, read_only=True) as db:
            rows = db.execute("SELECT page_num, status, image_sha256 FROM ocr_pages").fetchall()
        assert {row["page_num"] for row in rows} == {*written, page.page_num}
        written.append(page.page_num)
        if page.page_num == 2:
            fake.first_checkpoint.set()
        return saved

    def client_factory(*, concurrency, **kwargs):
        assert concurrency == 3
        return nullcontext(fake)

    monkeypatch.setattr(PDFRasterizer, "rasterize_page", rasterize)
    monkeypatch.setattr(BookRepository, "upsert_ocr_page", upsert)
    monkeypatch.setattr(ocr_clients, "OpenAIVisionOCRClient", client_factory)
    args = [
        "ocr", str(five_page_scan), "--db", str(database), "--concurrency", "3", "--no-ingest",
        "--api-style", "openai-vision",
    ]
    if budget is not None:
        args += ["--max-cost-usd", budget]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output + repr(result.exception)

    assert rasterized == list(range(1, attempts + 1))
    assert written[0] == 2
    assert set(fake.started) == set(fake.finished) == set(written) == set(rasterized)
    assert all(thread != main_thread for thread, _ in fake.started.values())
    assert len({fake.started[n][0] for n in range(1, 4)}) == 3
    assert max(fake.started[n][1] for n in range(1, 4)) <= fake.finished[2]
    assert ("stopped at the run budget" in result.output) == (budget is not None)

    with connect(database, read_only=True) as db:
        rows = db.execute("SELECT * FROM ocr_pages ORDER BY page_num").fetchall()
        repo = BookRepository(db)
        book, = repo.list_books()
        progress = repo.ocr_progress(book.id, total_pages=5)
    assert len(rows) == attempts
    failed_count = int(failure_page is not None)
    assert progress.done == attempts - failed_count
    assert progress.failed == failed_count
    assert progress.pending == 5 - attempts
    assert progress.cost_usd == (attempts - failed_count) * Decimal("0.0001")
    for row in rows:
        page_num = row["page_num"]
        assert fake.page_by_digest[row["image_sha256"]] == page_num
        if page_num == failure_page:
            assert row["status"] == OCRPageStatus.FAILED
            assert row["error_message"] == "OCR page failed (RuntimeError)"
        else:
            assert row["status"] == OCRPageStatus.DONE
            assert row["raw_markdown"] == f"Page {page_num}."
            assert row["cleaned_markdown"] == f"Page {page_num}."


def test_ocr_cli_rejects_zero_concurrency(five_page_scan, tmp_path):
    database = tmp_path / "absent.db"
    result = CliRunner().invoke(
        app, ["ocr", str(five_page_scan), "--db", str(database), "--concurrency", "0"],
    )
    assert result.exit_code == 2
    assert "--concurrency" in result.output
    assert not database.exists()


@pytest.mark.parametrize("status", [401, 403, 404])
@pytest.mark.parametrize("concurrency", [1, 3])
def test_ocr_fatal_error_stops_dispatch_and_checkpoints_in_flight_pages(
    five_page_scan, tmp_path, status, concurrency,
):
    database = tmp_path / "fatal.db"
    key = "synthetic-fatal-secret"
    first_wave = Barrier(concurrency, timeout=5)
    fatal_checkpointed = Event()
    requests = []
    lock = Lock()

    def handler(request):
        page = int(request.content.split(b'filename="page_', 1)[1].split(b".jpg", 1)[0])
        with lock:
            requests.append(page)
        assert page <= concurrency
        first_wave.wait()
        if page == 1:
            return httpx.Response(status, json={"error": {"message": f"OCR access refused for {key}"}})
        assert fatal_checkpointed.wait(5), "Fatal checkpoint should be saved before draining other pages"
        if page == 2:
            return httpx.Response(200, json={"markdown": "Already in flight."})
        return httpx.Response(400, json={"message": "Image rejected"})

    def progress(report):
        if report.fatal_error is not None:
            with connect(database, read_only=True) as db:
                row = db.execute("SELECT status, error_message FROM ocr_pages WHERE page_num=1").fetchone()
                assert tuple(row) == ("failed", report.aborted_reason)
            fatal_checkpointed.set()

    with DeepSeekToolsOCRClient(
        base_url="https://ocr.invalid/v1", api_key=key,
        transport=httpx.MockTransport(handler), sleep=pytest.fail, concurrency=concurrency,
    ) as client:
        report = run_ocr(five_page_scan, database, client=client, concurrency=concurrency, progress=progress)

    assert sorted(requests) == list(range(1, concurrency + 1))
    assert report.aborted_skipped_pages == 5 - concurrency
    assert report.processed_pages == concurrency
    assert report.failed_pages == (1 if concurrency == 1 else 2)
    assert report.fatal_error.status_code == status
    assert report.fatal_error.endpoint == "https://ocr.invalid/v1/tools/ocr"
    assert report.fatal_error.detail == "OCR access refused for [redacted]"
    assert report.aborted_reason == f"OCR request failed (HTTP {status}): OCR access refused for [redacted]"
    assert report.failures[0] == (1, report.aborted_reason)
    if concurrency > 1:
        assert report.failures[1:] == [(3, "OCR request failed (HTTP 400): Image rejected")]
    with connect(database, read_only=True) as db:
        rows = db.execute("SELECT page_num, status FROM ocr_pages ORDER BY page_num").fetchall()
        assert [tuple(row) for row in rows] == (
            [(1, "failed")] if concurrency == 1 else [(1, "failed"), (2, "done"), (3, "failed")]
        )
