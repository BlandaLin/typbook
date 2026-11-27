"""Offline planning, page checkpoints, and handoff of OCR text to the IR."""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, nullcontext
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from hashlib import file_digest
from pathlib import Path
from queue import SimpleQueue
from threading import Event

from typbook.domain.errors import TypbookError
from typbook.domain.models import AssetRecord, BookRecord, OCRPageRecord, OCRPageStatus, SourceType
from typbook.ocr.client import (
    DeepSeekToolsOCRClient,
    FatalOCRError,
    OCRClient,
    OCRPageResult,
    resolve_ocr_config,
)
from typbook.ocr.figures import extract_figure_assets
from typbook.ocr.markdown import export_ocr_markdown, ingest_ocr_to_ir
from typbook.ocr.rasterizer import PDFRasterizer
from typbook.storage.db import connect, init_db
from typbook.storage.repository import BookRepository

__all__ = ["OCRPricing", "OCRRunReport", "export_ocr_markdown", "ingest_ocr_to_ir", "run_ocr"]

_NANO_USD = Decimal("0.000000001")
_ESTIMATED_INPUT_TOKENS = 1500
_ESTIMATED_OUTPUT_TOKENS = 1500


def _validate_nonnegative(value: Decimal, name: str) -> None:
    if not value.is_finite() or value < 0:
        raise ValueError(f"{name} must be a finite non-negative amount")


@dataclass(frozen=True)
class OCRPricing:
    """Reference prices in USD per million tokens or per processed page."""

    input_per_1m: Decimal = Decimal("0.10")
    output_per_1m: Decimal = Decimal("0.10")
    per_page: Decimal | None = None

    def __post_init__(self):
        _validate_nonnegative(self.input_per_1m, "OCR input price")
        _validate_nonnegative(self.output_per_1m, "OCR output price")
        if self.per_page is not None:
            _validate_nonnegative(self.per_page, "OCR page price")

    def charge(
        self, input_tokens: int, output_tokens: int, *, pages_processed: int | None = None,
    ) -> Decimal:
        if self.per_page is None:
            total = (input_tokens * self.input_per_1m + output_tokens * self.output_per_1m) / 1_000_000
        else:
            total = (pages_processed or 0) * self.per_page
        return total.quantize(_NANO_USD, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class OCRRunReport:
    book: BookRecord | None
    total_target_pages: int
    skipped_done_pages: int
    pending_pages: int
    estimated_cost_usd: Decimal
    processed_pages: int = 0
    failed_pages: int = 0
    cost_usd: Decimal = Decimal(0)
    budget_stopped: bool = False
    aborted_reason: str | None = None
    fatal_error: FatalOCRError | None = None
    aborted_skipped_pages: int = 0
    failures: list[tuple[int, str]] = field(default_factory=list)

    @property
    def succeeded_pages(self) -> int:
        return self.processed_pages - self.failed_pages


def _recognize_page(
    client: OCRClient, image: bytes, page_num: int, aborted: Event, stopping, activity,
) -> OCRPageResult | None:
    if stopping():
        return None
    try:
        with activity() if activity else nullcontext():
            if isinstance(client, DeepSeekToolsOCRClient):
                return client.recognize(image, page_num=page_num)
            return client.recognize(image)
    except FatalOCRError:
        aborted.set()
        raise


def _submit_page(
    executor: ThreadPoolExecutor,
    rasterizer: PDFRasterizer,
    page_num: int,
    book_id: str,
    client: OCRClient,
    aborted: Event,
    stopping,
    activity,
) -> tuple[Future[OCRPageResult | None], OCRPageRecord] | None:
    page = OCRPageRecord(book_id=book_id, page_num=page_num, status=OCRPageStatus.FAILED)
    try:
        image, digest, _, _ = rasterizer.rasterize_page(page_num)
    except Exception as exc:  # noqa: BLE001 - checkpoint an unreadable page like a failed request
        failed: Future[OCRPageResult | None] = Future()
        failed.set_exception(exc)
        return failed, page
    if stopping():
        return None
    future = executor.submit(_recognize_page, client, image, page_num, aborted, stopping, activity)
    return future, page.model_copy(update={"image_sha256": digest})


def _finish_page(
    page: OCRPageRecord,
    future: Future[OCRPageResult | None],
    book: BookRecord,
    pricing: OCRPricing,
    clean_markdown: Callable[[str, int, BookRecord], str] | None,
    rasterizer: PDFRasterizer,
) -> tuple[OCRPageRecord | None, tuple[AssetRecord, ...]]:
    if future.cancelled():
        return None, ()
    try:
        result = future.result()
        if result is None:
            return None, ()
        raw = result.raw_markdown
        page = OCRPageRecord(
            book_id=book.id, page_num=page.page_num, status=OCRPageStatus.FAILED,
            image_sha256=page.image_sha256, raw_markdown=raw, model=result.model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=pricing.charge(
                result.input_tokens, result.output_tokens, pages_processed=result.pages_processed,
            ),
        )
        marked, assets = extract_figure_assets(raw, rasterizer.document, page.page_num, book.id)
        cleaned = clean_markdown(marked, page.page_num, book) if clean_markdown is not None else marked
        if not isinstance(cleaned, str):
            raise TypeError("OCR cleaner must return text")
        return page.model_copy(update={
            "status": OCRPageStatus.DONE, "cleaned_markdown": cleaned,
            "asset_markdown": marked if assets else None,
        }), assets
    except FatalOCRError:
        raise
    except Exception as exc:  # noqa: BLE001 - each injected recognizer failure is checkpointed
        # Transport errors have safe messages. Arbitrary injected errors can carry secrets.
        error = str(exc) if isinstance(exc, TypbookError) else f"OCR page failed ({type(exc).__name__})"
        return page.model_copy(update={"error_message": error}), ()


def run_ocr(
    pdf_path: Path,
    db_path: Path,
    *,
    client: OCRClient | None = None,
    client_factory: Callable[[], AbstractContextManager[OCRClient]] | None = None,
    pages: tuple[int, int] | None = None,
    dpi: int = 150,
    grayscale: bool = True,
    max_edge_px: int = 2048,
    jpeg_quality: int = 85,
    pricing: OCRPricing = OCRPricing(),
    max_cost_usd: Decimal | None = None,
    concurrency: int = 3,
    retry_failed: bool = False,
    force: bool = False,
    dry_run: bool = False,
    clean_markdown: Callable[[str, int, BookRecord], str] | None = None,
    progress: Callable[[OCRRunReport], None] | None = None,
    cancel: Event | None = None,
    activity: Callable[[], AbstractContextManager] | None = None,
    expected_source_sha256: str | None = None,
    redact_error: Callable[[str], str] | None = None,
) -> OCRRunReport:
    """Checkpoint each page and stop dispatching on a fatal error or at the budget."""
    if concurrency < 1:
        raise ValueError("OCR concurrency must be at least 1")
    if max_cost_usd is not None:
        _validate_nonnegative(max_cost_usd, "OCR budget")
    if client is not None and client_factory is not None:
        raise ValueError("Specify one OCR client or client factory")
    pdf_path, db_path = Path(pdf_path).resolve(), Path(db_path)
    if pdf_path == db_path.resolve():
        raise ValueError("OCR database must be a separate file from the PDF")
    with PDFRasterizer(
        pdf_path, dpi=dpi, grayscale=grayscale, max_edge_px=max_edge_px, jpeg_quality=jpeg_quality
    ) as rasterizer:
        targets = rasterizer.page_numbers(pages)
        with pdf_path.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        if expected_source_sha256 is not None and digest != expected_source_sha256:
            raise TypbookError("The OCR source no longer matches the book")
        book, done, failed = _checkpoints(db_path, digest, retry_failed)
        skipped = done.intersection(targets) if retry_failed or not force else set()
        pending = [n for n in targets if n not in skipped and (not retry_failed or n in failed)]
        estimate = pricing.charge(
            len(pending) * _ESTIMATED_INPUT_TOKENS, len(pending) * _ESTIMATED_OUTPUT_TOKENS,
            pages_processed=len(pending),
        )
        report = OCRRunReport(book, len(targets), len(skipped), len(pending), estimate)
        if dry_run or not pending or (cancel is not None and cancel.is_set()):
            return report
        if max_cost_usd == 0:
            return replace(report, budget_stopped=True)

        book = book or BookRecord(
            id=digest, source_sha256=digest, source_path=str(pdf_path),
            source_type=SourceType.OCR,
            title=rasterizer.metadata.get("title") or pdf_path.stem,
            author=rasterizer.metadata.get("author") or "",
        )
        with ExitStack() as lifetime:
            if client is None:
                client = lifetime.enter_context(
                    client_factory() if client_factory else resolve_ocr_config().connect(concurrency=concurrency)
                )
            db_path.parent.mkdir(parents=True, exist_ok=True)
            if not db_path.exists():
                init_db(db_path)
            repo = BookRepository(lifetime.enter_context(connect(db_path)))
            book = repo.get_or_create_ocr_book(book)
            return _process_pages(
                rasterizer, pending, book, repo, client, pricing, max_cost_usd,
                concurrency, force, retry_failed, clean_markdown, replace(report, book=book), progress,
                cancel, activity, redact_error,
            )


def _checkpoints(
    db_path: Path, digest: str, retry_failed: bool,
) -> tuple[BookRecord | None, set[int], set[int]]:
    if not db_path.exists():
        return None, set(), set()
    with connect(db_path, read_only=True) as db:
        repo = BookRepository(db)
        book = repo.find_book_by_source_sha256(digest)
        if book is None:
            return None, set(), set()
        done = repo.ocr_page_numbers(book.id, OCRPageStatus.DONE)
        failed = repo.ocr_page_numbers(book.id, OCRPageStatus.FAILED) if retry_failed else set()
        return book, done, failed


def _process_pages(
    rasterizer, pending, book, repo, client, pricing, max_cost_usd,
    concurrency, force, retry_failed, clean_markdown, report, progress, cancel, activity, redact_error,
) -> OCRRunReport:
    pages = iter(pending)
    in_flight: dict[Future[OCRPageResult | None], OCRPageRecord] = {}
    completed: SimpleQueue[Future[OCRPageResult | None]] = SimpleQueue()
    aborted = Event()
    excluded = 0

    def stopping():
        return aborted.is_set() or (cancel is not None and cancel.is_set())

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        while True:
            # Prefer ready checkpoints over refilling the window, including when draining a budget stop.
            while (
                not stopping() and not report.budget_stopped
                and len(in_flight) < concurrency and completed.empty()
            ):
                page_num = next(pages, None)
                if page_num is None:
                    break
                status = repo.ocr_page_status(book.id, page_num)
                if (not force and status == OCRPageStatus.DONE) or (
                    retry_failed and status != OCRPageStatus.FAILED
                ):
                    excluded += 1
                    continue
                submitted = _submit_page(
                    executor, rasterizer, page_num, book.id, client, aborted, stopping, activity,
                )
                if submitted is None:
                    break
                future, page = submitted
                in_flight[future] = page
                future.add_done_callback(completed.put)
            if not in_flight:
                break
            if stopping():
                for queued in tuple(in_flight):
                    queued.cancel()
            future = completed.get()
            page = in_flight.pop(future)
            assets = ()
            try:
                page, assets = _finish_page(page, future, book, pricing, clean_markdown, rasterizer)
            except FatalOCRError as exc:
                if report.fatal_error is None:
                    aborted.set()
                    for queued in in_flight:
                        queued.cancel()
                    report = replace(report, aborted_reason=str(exc), fatal_error=exc.with_traceback(None))
                page = page.model_copy(update={"error_message": str(exc)})
            if page is None:
                continue
            if redact_error and page.error_message:
                page = page.model_copy(update={"error_message": redact_error(page.error_message)})
            repo.upsert_ocr_page(page, preserve_done=not force, assets=assets)
            cost = report.cost_usd + page.cost_usd
            failed = page.status == OCRPageStatus.FAILED
            report = replace(
                report, processed_pages=report.processed_pages + 1,
                failed_pages=report.failed_pages + failed,
                failures=[*report.failures, (page.page_num, page.error_message)] if failed else report.failures,
                cost_usd=cost, budget_stopped=max_cost_usd is not None and cost >= max_cost_usd,
            )
            if progress:
                progress(report)
    if report.fatal_error is not None:
        report = replace(report, aborted_skipped_pages=len(pending) - report.processed_pages - excluded)
    return report
