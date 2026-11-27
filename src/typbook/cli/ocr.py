from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated

import typer
from rich.progress import Progress

from typbook.cli.common import (
    DatabaseArgument,
    DatabaseOption,
    cli_errors,
    destination_database,
    page_range,
)
from typbook.domain.models import BookRecord
from typbook.ocr.client import OpenAIVisionOCRClient, PromptStyle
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


def ocr(
    pdf_path: Annotated[Path, typer.Argument(help="Scanned PDF input.")],
    db_path: DatabaseArgument = None,
    db: DatabaseOption = None,
    pages: Annotated[str | None, typer.Option(help="Inclusive pages, e.g. 1-20.")] = None,
    model: Annotated[str | None, typer.Option(help="Default model is deepseek-ai/DeepSeek-OCR.")] = None,
    base_url: Annotated[str | None, typer.Option(help="OpenAI-compatible API base URL.")] = None,
    api_key: Annotated[str | None, typer.Option(help="API key override. Prefer TYPBOOK_OCR_API_KEY.")] = None,
    prompt_style: PromptStyle = PromptStyle.DEEPSEEK_OCR,
    prompt: Annotated[str | None, typer.Option(help="Override the OCR prompt text.")] = None,
    dpi: Annotated[int, typer.Option(min=1)] = 150,
    color: Annotated[bool, typer.Option("--color", help="Rasterize in color.")] = False,
    concurrency: Annotated[int, typer.Option(min=1, help="Maximum in-flight OCR requests.")] = 3,
    max_cost_usd: Annotated[
        str | None, typer.Option(help="Stop dispatching at the run budget (USD).")
    ] = None,
    input_usd_per_1m: Annotated[str, typer.Option(help="USD per million input tokens.")] = str(
        DEFAULT_PRICING.input_per_1m
    ),
    output_usd_per_1m: Annotated[str, typer.Option(help="USD per million output tokens.")] = str(
        DEFAULT_PRICING.output_per_1m
    ),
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
        pricing = OCRPricing(
            _usd(input_usd_per_1m, "--input-usd-per-1m"),
            _usd(output_usd_per_1m, "--output-usd-per-1m"),
        )
        budget = _usd(max_cost_usd, "--max-cost-usd") if max_cost_usd is not None else None

        def client_factory():
            return OpenAIVisionOCRClient(
                base_url=base_url, api_key=api_key, model=model,
                prompt_style=prompt_style, prompt=prompt, concurrency=concurrency,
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
            return
        typer.echo(
            f"OCR attempted {report.processed_pages} | failed {report.failed_pages} "
            f"| recorded USD {report.cost_usd:.9f}"
        )
        if report.budget_stopped:
            typer.echo("OCR stopped at the run budget. Saved pages can be resumed.")
        if report.book is None or (export_md is None and no_ingest):
            return
        with connect(db) as connection:
            repo = BookRepository(connection)
            if export_md is not None:
                markdown = export_ocr_markdown(repo, report.book.id, prepare_page=close_page_fence)
                if markdown:
                    export_md.parent.mkdir(parents=True, exist_ok=True)
                    export_md.write_text(markdown, encoding="utf-8", newline="\n")
                    typer.echo(f"Exported OCR Markdown to {export_md}")
            if not no_ingest:
                parser = MarkdownBookParser()

                def parse_markdown(raw: str, book: BookRecord):
                    return parser.parse_text(raw, book=book)

                if ingest_ocr_to_ir(
                    repo, report.book.id, parse_markdown=parse_markdown, prepare_page=close_page_fence,
                ):
                    typer.echo("Imported OCR Markdown into the book IR.")
