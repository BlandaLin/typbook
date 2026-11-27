from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated

import typer
from rich.panel import Panel
from rich.progress import Progress
from rich.table import Table
from rich.text import Text

from typbook.cli.common import (
    DatabaseArgument,
    DatabaseOption,
    TimeoutOption,
    cli_errors,
    destination_database,
    errors,
    page_range,
)
from typbook.domain.models import BookRecord, OCRPageStatus
from typbook.ocr.client import DEFAULT_PURPOSE, OCRApiStyle, PromptStyle, resolve_ocr_config
from typbook.ocr.runner import (
    OCRPricing,
    OCRRunReport,
    export_ocr_markdown,
    ingest_ocr_to_ir,
    run_ocr,
)
from typbook.parser.markdown_parser import MarkdownBookParser, clean_grounding, close_page_fence
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository

DEFAULT_PRICING = OCRPricing()


def _usd(value: str, option: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"{option} must be a nonnegative USD amount.") from None
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{option} must be a nonnegative USD amount.")
    return amount


def _same_file(first: Path, second: Path) -> bool:
    return first.resolve() == second.resolve() or (
        first.exists() and second.exists() and first.samefile(second)
    )


def _clean_page(raw: str, page_num: int, book: BookRecord) -> str:
    cleaned, _ = clean_grounding(raw, book=book, page=page_num)
    return cleaned


def _print_failures(report: OCRRunReport) -> None:
    if report.failures:
        by_reason: dict[str, list[str]] = {}
        for page_num, detail in sorted(report.failures)[:10]:
            by_reason.setdefault(detail, []).append(str(page_num))
        table = Table(title="OCR failures", title_style="bold red")
        table.add_column("Page", no_wrap=True)
        table.add_column("Error")
        for detail, numbers in by_reason.items():
            table.add_row(", ".join(numbers), Text(detail))
        errors.print(table)
        if len(report.failures) > 10:
            errors.print(f"Showing 10 of {len(report.failures)} failed pages.")
    if fatal := report.fatal_error:
        status = f"HTTP {fatal.status_code}" if fatal.status_code is not None else "Fatal error"
        errors.print(Panel(
            Text(
                f"{status}\nEndpoint: {fatal.endpoint}\nDetail: {fatal.detail}\n"
                f"Skipped remaining pages: {report.aborted_skipped_pages}\n"
                "Check the API key and --api-style for this endpoint."
            ),
            title="OCR aborted", border_style="red",
        ))


def ocr(
    pdf_path: Annotated[Path, typer.Argument(help="Scanned PDF input.")],
    db_path: DatabaseArgument = None,
    db: DatabaseOption = None,
    pages: Annotated[str | None, typer.Option(help="Inclusive pages, e.g. 1-20.")] = None,
    model: Annotated[
        str | None, typer.Option(help="OCR model. Defaults to the selected protocol's model.")
    ] = None,
    base_url: Annotated[str | None, typer.Option(help="OCR base URL or full endpoint.")] = None,
    api_key: Annotated[str | None, typer.Option(help="API key override. Prefer TYPBOOK_OCR_API_KEY.")] = None,
    api_style: Annotated[
        OCRApiStyle, typer.Option(envvar="TYPBOOK_OCR_API_STYLE", help="OCR API protocol.")
    ] = OCRApiStyle.AUTO,
    purpose: Annotated[str, typer.Option(help="Purpose field for DeepSeek Tools OCR.")] = DEFAULT_PURPOSE,
    prompt_style: PromptStyle = PromptStyle.DEEPSEEK_OCR,
    prompt: Annotated[str | None, typer.Option(help="Override the OCR prompt text.")] = None,
    dpi: Annotated[int, typer.Option(min=1)] = 150,
    color: Annotated[bool, typer.Option("--color", help="Rasterize in color.")] = False,
    concurrency: Annotated[int, typer.Option(min=1, help="Maximum in-flight OCR requests.")] = 3,
    timeout: TimeoutOption = 120.0,
    max_cost_usd: Annotated[
        str | None, typer.Option(help="Stop dispatching at the run budget (USD).")
    ] = None,
    input_usd_per_1m: Annotated[str, typer.Option(help="USD per million input tokens.")] = str(
        DEFAULT_PRICING.input_per_1m
    ),
    output_usd_per_1m: Annotated[str, typer.Option(help="USD per million output tokens.")] = str(
        DEFAULT_PRICING.output_per_1m
    ),
    usd_per_page: Annotated[str | None, typer.Option(help="Reference USD per Mistral OCR page.")] = None,
    retry_failed: Annotated[bool, typer.Option("--retry-failed", help="Run only failed pages.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Re-run completed pages too.")] = False,
    export_md: Annotated[Path | None, typer.Option(help="Export completed pages as UTF-8 Markdown.")] = None,
    no_ingest: Annotated[bool, typer.Option("--no-ingest", help="Save OCR pages for review.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Estimate offline without writing files.")] = False,
) -> None:
    """OCR a PDF page by page, then import completed pages into SQLite."""
    with cli_errors():
        db = destination_database(db_path, db)
        if _same_file(pdf_path, db):
            raise ValueError("Choose distinct PDF and database paths.")
        if not dry_run and export_md is not None:
            db_files = (Path(str(db.resolve()) + suffix) for suffix in ("", "-wal", "-shm", "-journal"))
            if any(_same_file(export_md, path) for path in (pdf_path, *db_files)):
                raise ValueError("Choose a Markdown output path separate from the PDF and database.")
        config = resolve_ocr_config(api_style=api_style, base_url=base_url, model=model, purpose=purpose)
        if usd_per_page is not None and config.api_style != OCRApiStyle.MISTRAL_OCR:
            raise ValueError("--usd-per-page requires Mistral OCR.")
        page_rate = _usd(usd_per_page, "--usd-per-page") if usd_per_page is not None else None
        if config.api_style == OCRApiStyle.MISTRAL_OCR and page_rate is None:
            page_rate = Decimal(0)
        pricing = OCRPricing(
            _usd(input_usd_per_1m, "--input-usd-per-1m"),
            _usd(output_usd_per_1m, "--output-usd-per-1m"),
            per_page=page_rate,
        )
        budget = _usd(max_cost_usd, "--max-cost-usd") if max_cost_usd is not None else None

        def client_factory():
            return config.connect(
                api_key=api_key, prompt_style=prompt_style, prompt=prompt,
                concurrency=concurrency, timeout=timeout,
            )

        with Progress(transient=True, disable=dry_run or budget == 0) as progress:
            task = progress.add_task("Preparing OCR", total=None)

            def update(report: OCRRunReport) -> None:
                progress.update(
                    task, completed=report.processed_pages, total=report.pending_pages,
                    description=f"OCR | failed {report.failed_pages} | USD {report.cost_usd:.9f}",
                )

            report = run_ocr(
                pdf_path, db, client_factory=client_factory, pages=page_range(pages),
                dpi=dpi, grayscale=not color, pricing=pricing, max_cost_usd=budget,
                concurrency=concurrency, retry_failed=retry_failed, force=force, dry_run=dry_run,
                clean_markdown=_clean_page, progress=update,
            )
        typer.echo(
            f"Target pages {report.total_target_pages} | skipped done {report.skipped_done_pages} "
            f"| planned {report.pending_pages} | estimated USD {report.estimated_cost_usd:.9f}"
        )
        if dry_run:
            settings = (
                f"purpose={config.purpose}" if config.api_style == OCRApiStyle.DEEPSEEK_TOOLS
                else f"model={config.model}"
            )
            typer.echo(f"OCR api_style={config.api_style} | endpoint={config.endpoint} | {settings}")
            return
        typer.echo(
            f"OCR attempted {report.processed_pages} | succeeded {report.succeeded_pages} "
            f"| failed {report.failed_pages} "
            f"| recorded USD {report.cost_usd:.9f}"
        )
        if report.budget_stopped:
            typer.echo("OCR stopped at the run budget. Saved pages can be resumed.")
        _print_failures(report)
        if report.book is not None and (export_md is not None or not no_ingest):
            _publish_ocr_pages(db, report.book.id, export_md, no_ingest)
        if report.fatal_error is not None or (report.processed_pages > 0 and report.succeeded_pages == 0):
            raise typer.Exit(1)


def _publish_ocr_pages(db: Path, book_id: str, export_md: Path | None, no_ingest: bool) -> None:
    with connect(db) as connection:
        repo = BookRepository(connection)
        if export_md is not None:
            markdown = export_ocr_markdown(repo, book_id, prepare_page=close_page_fence)
            if markdown:
                export_md.parent.mkdir(parents=True, exist_ok=True)
                export_md.write_text(markdown, encoding="utf-8", newline="\n")
                typer.echo(f"Exported OCR Markdown to {export_md}")
        if not no_ingest and repo.ocr_page_numbers(book_id, OCRPageStatus.DONE):
            parser = MarkdownBookParser()

            def parse_markdown(raw: str, book: BookRecord):
                return parser.parse_text(raw, book=book)

            if ingest_ocr_to_ir(
                repo, book_id, parse_markdown=parse_markdown, prepare_page=close_page_fence,
            ):
                typer.echo("Imported OCR Markdown into the book IR.")
