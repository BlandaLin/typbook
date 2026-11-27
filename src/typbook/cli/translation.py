"""Chapter selection, glossary review, and translation CLI."""

import csv
import re
from collections import Counter
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
from pydantic import TypeAdapter
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress
from rich.table import Column, Table
from rich.text import Text

from typbook.cli.common import TimeoutOption, errors, print_unpriced_models
from typbook.domain.errors import TypbookError
from typbook.domain.models import (
    GlossaryTerm,
    ModelPricing,
    ModelSlotConfig,
    ParagraphRole,
    ParagraphStatus,
    PresetName,
)
from typbook.http_api import Redactor
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.translator.anthropic_client import DEFAULT_MAX_TOKENS, AnthropicClient
from typbook.translator.audit import (
    RULE_CODES,
    AuditSeverity,
    audit_book,
    requeue_audited_paragraphs,
    validate_requeue_codes,
)
from typbook.translator.client import OpenAICompatibleClient, TranslationProvider, resolve_route
from typbook.translator.pricing import estimate_book
from typbook.translator.scheduler import translate_book

console = Console()
BookOption = Annotated[
    str | None, typer.Option("--book", help="Book ID for a multi-book database.")
]
ChapterSelection = Annotated[
    str | None, typer.Option("--chapters", help="1-based chapter numbers, e.g. 1,3-5.")
]
FastModelOption = Annotated[
    str | None, typer.Option(help="Fast model. Defaults to TYPBOOK_FAST_MODEL or deepseek-chat.")
]
SmartModelOption = Annotated[
    str | None, typer.Option(help="Polish model. Defaults to TYPBOOK_SMART_MODEL or deepseek-chat.")
]
ProviderOption = Annotated[
    TranslationProvider,
    typer.Option(envvar="TYPBOOK_PROVIDER", help="Select the translation API protocol."),
]
ChatBaseUrlOption = Annotated[
    str | None, typer.Option(help="Chat API URL. Defaults to TYPBOOK_BASE_URL or the provider URL.")
]
TranslateReferencesOption = Annotated[
    bool, typer.Option("--translate-references", help="Include bibliography entries in translation.")
]
TSV_FIELDS = ("id", "term_src", "term_tgt", "local_context", "sort_key", "approved")


class AuditFilter(StrEnum):
    ALL = "all"
    HIGH = AuditSeverity.HIGH
    MEDIUM = AuditSeverity.MEDIUM


@contextmanager
def selected_book(db_path, book, *, read_only=False):
    try:
        with connect(db_path, read_only=read_only) as db:
            repo = BookRepository(db)
            if book is None:
                books = repo.list_books()
                if not books:
                    raise ValueError("No books in the database.")
                if len(books) != 1:
                    raise ValueError("Select --book from: " + ", ".join(b.id for b in books))
                book = books[0].id
            yield repo, repo.get_book(book)
    except (TypbookError, ValueError, OSError, csv.Error) as exc:
        typer.echo(f"typbook: {exc}", err=True)
        raise typer.Exit(1) from exc


def _select(expression, values, *, literal_ids=False):
    if expression is None:
        return None
    selected = set()
    for entry in expression.split(","):
        item = entry.strip()
        if literal_ids and item in values:
            selected.add(item)
            continue
        match = re.fullmatch(r"([0-9]+)(?:-([0-9]+))?", item)
        if not match:
            raise ValueError(f"Unknown selection: {item}")
        start, end = int(match[1]), int(match[2] or match[1])
        if not 1 <= start <= end <= len(values):
            raise ValueError(f"Selection outside 1–{len(values)}: {item}")
        selected.update(values[start - 1 : end])
    return selected


def selected_chapter_indices(
    repo: BookRepository, book_id: str, expression: str | None
) -> set[int] | None:
    if expression is None:
        return None
    numbers = list(range(1, len(repo.chapters(book_id)) + 1))
    return _select(expression, numbers)


def chapters(db_path: Path, book: BookOption = None):
    """List chapter numbers, page spans, global paragraph IDs and translation states."""
    with selected_book(db_path, book) as (repo, record):
        table = Table(
            "#",
            "Title",
            "Pages",
            "Paras",
            Column("Para IDs", no_wrap=True),
            "Chars",
            *(s.value for s in ParagraphStatus),
            title=Text(record.title),
        )
        offset = 0
        for c in repo.list_chapter_stats(record.id, include_dividers=False):
            end = offset + c.paragraph_count
            table.add_row(
                str(c.seq_index),
                Text(c.title_src),
                f"{c.page_start or '–'}–{c.page_end or '–'}",
                str(c.paragraph_count),
                f"{offset + 1}–{end}" if c.paragraph_count else "-",
                str(c.char_count),
                *(str(getattr(c, s.value)) for s in ParagraphStatus),
            )
            offset = end
        console.print(table)


def skip_chapter(
    db_path: Path,
    chapter: Annotated[
        list[int] | None, typer.Option("--chapter", min=1, help="One chapter. Repeat as needed.")
    ] = None,
    chapters: ChapterSelection = None,
    unskip: bool = False,
    book: BookOption = None,
):
    """Skip selected chapters or restore their saved translation states."""
    with selected_book(db_path, book) as (repo, record):
        selected = selected_chapter_indices(repo, record.id, chapters)
        indices = sorted(set(chapter or ()) | (selected or set()))
        if not indices:
            raise ValueError("Choose chapters with --chapters or --chapter.")
        repo.set_chapter_skipped(record.id, indices, skipped=not unskip)
        typer.echo(
            ("Restored" if unskip else "Skipped") + " chapters " + ", ".join(map(str, indices))
        )


def glossary(
    db_path: Path,
    export: Annotated[Path | None, typer.Option("--export")] = None,
    import_file: Annotated[Path | None, typer.Option("--import")] = None,
    approve_all: bool = False,
    book: BookOption = None,
    limit: Annotated[int | None, typer.Option(min=0, help="Maximum terms to display.")] = None,
):
    """Review terms, round-trip a UTF-8 TSV, or approve all candidates."""
    with selected_book(db_path, book) as (repo, record):
        if import_file:
            with import_file.open(encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f, delimiter="\t", strict=True)
                if not {"term_src", "term_tgt"} <= set(reader.fieldnames or []):
                    raise ValueError("TSV requires term_src and term_tgt columns")
                terms = []
                for row in reader:
                    fields = {k: v for k, v in row.items() if k in TSV_FIELDS and v != ""}
                    fields.setdefault("approved", True)
                    terms.append(GlossaryTerm(book_id=record.id, **fields))
            repo.upsert_glossary_terms(record.id, terms)
        if approve_all:
            repo.approve_glossary_terms(record.id, approve_all=True)
        terms = repo.list_glossary_terms(record.id)
        if export:
            if export.resolve() == db_path.resolve():
                raise ValueError("TSV destination must differ from the database")
            with export.open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(
                    f, fieldnames=TSV_FIELDS, delimiter="\t", extrasaction="ignore"
                )
                writer.writeheader()
                writer.writerows(t.model_dump() for t in terms)
            typer.echo(f"Exported {len(terms)} terms")
        else:
            table = Table("Source", "Translation", "Context", "Approved")
            for t in terms[:limit]:
                table.add_row(
                    Text(t.term_src), Text(t.term_tgt), Text(t.local_context), str(t.approved)
                )
            console.print(table)


def audit(
    db_path: Path,
    chapters: ChapterSelection = None,
    book: BookOption = None,
    severity: Annotated[AuditFilter, typer.Option(help="Severity to display.")] = AuditFilter.ALL,
    limit: Annotated[int, typer.Option(min=0, help="Maximum issues to display.")] = 50,
    json_out: Annotated[
        Path | None, typer.Option(help="Write the complete UTF-8 JSON report.")
    ] = None,
    requeue: Annotated[bool, typer.Option(help="Reset flagged paragraphs to pending.")] = False,
    requeue_severity: Annotated[
        AuditSeverity, typer.Option(help="Minimum severity to requeue.")
    ] = AuditSeverity.HIGH,
    requeue_code: Annotated[
        list[str] | None,
        typer.Option(help="Rule codes to requeue at any severity. Repeat or separate with commas."),
    ] = None,
) -> None:
    """Audit saved translations locally with deterministic checks."""
    codes = None
    if requeue_code is not None:
        codes = {code.strip() for value in requeue_code for code in value.split(",")}
        try:
            validate_requeue_codes(codes)
            if not requeue:
                raise ValueError("--requeue-code requires --requeue.")
        except ValueError as exc:
            typer.echo(f"typbook: {exc}", err=True)
            raise typer.Exit(1) from exc
    with (
        selected_book(db_path, book, read_only=not requeue) as (repo, record),
        repo.atomic() if requeue else nullcontext(),
    ):
        seq = selected_chapter_indices(repo, record.id, chapters)
        report = audit_book(repo, record.id, chapter_seqs=seq)
        if json_out is not None:
            database = db_path.resolve()
            destination = json_out.resolve()
            protected = [Path(f"{database}{suffix}") for suffix in ("", "-wal", "-shm", "-journal")]
            if record.source_path:
                protected.append(Path(record.source_path))
            if any(
                destination == path.resolve()
                or (destination.exists() and path.exists() and destination.samefile(path))
                for path in protected
            ):
                raise ValueError("JSON destination must differ from the database and book input")
            json_out.write_text(report.to_json() + "\n", encoding="utf-8")
        reset_ids = (
            requeue_audited_paragraphs(repo, report, requeue_severity, codes=codes) if requeue else []
        )

    console.print(
        f"Audited {report.paragraphs_checked} paragraphs and {report.titles_checked} titles "
        f"in {report.chapters_checked} chapters."
    )
    counts = Counter((issue.code, issue.severity) for issue in report.issues)
    summary = Table("Code", "High", "Medium")
    for code in RULE_CODES:
        summary.add_row(code, *(str(counts[code, level]) for level in AuditSeverity))
    totals = Counter(issue.severity for issue in report.issues)
    summary.add_row("Total", *(str(totals[level]) for level in AuditSeverity))
    console.print(summary)
    visible = [
        issue for issue in report.issues
        if severity == AuditFilter.ALL or issue.severity == severity
    ]
    visible.sort(key=lambda issue: issue.severity)
    if visible:
        details = Table("Severity", "Code", "Ch", "Para ID", "Detail")
        for issue in visible[:limit]:
            details.add_row(
                issue.severity, issue.code, str(issue.chapter_seq),
                Text(issue.paragraph_id or "—"), Text(issue.detail),
            )
        console.print(f"Showing {min(len(visible), limit)} of {len(visible)} matching issues.")
        if limit:
            console.print(details)
    if requeue:
        typer.echo(f"Requeued {len(reset_ids)} paragraphs.")


def _paragraph_selection_help(db_path: Path, book: str | None) -> None:
    command = f'typbook chapters "{db_path}"'
    if book is not None:
        command += f' --book "{book}"'
    console.print(Text(
        "The --paragraphs option uses global 1-based paragraph IDs.\n"
        f"Check the Para IDs column with this command.\n{command}",
        style="yellow",
    ), soft_wrap=True)


def translate(
    db_path: Path,
    preset: PresetName = PresetName.BALANCED,
    chapters: ChapterSelection = None,
    paragraphs: Annotated[
        str | None, typer.Option(help="Global 1-based paragraph IDs, ranges, or stored record IDs.")
    ] = None,
    fast_model: FastModelOption = None,
    smart_model: SmartModelOption = None,
    base_url: ChatBaseUrlOption = None,
    provider: ProviderOption = TranslationProvider.AUTO,
    api_key: Annotated[str | None, typer.Option(help="API key override. Prefer TYPBOOK_API_KEY.")] = None,
    max_tokens: Annotated[
        int, typer.Option(envvar="TYPBOOK_MAX_TOKENS", min=1, help="Anthropic maximum output tokens.")
    ] = DEFAULT_MAX_TOKENS,
    max_cost_usd: Annotated[
        float | None, typer.Option(min=0, help="Stop dispatching at the run budget (USD).")
    ] = None,
    concurrency: Annotated[
        int, typer.Option("--concurrency", min=1, help="Maximum concurrent batch requests.")
    ] = 3,
    timeout: TimeoutOption = 120.0,
    auto_approve_glossary: bool = False,
    retry_failed: bool = False,
    retranslate: bool = False,
    translate_references: TranslateReferencesOption = False,
    dry_run: bool = False,
    book: BookOption = None,
    pricing: Annotated[
        Path | None, typer.Option(help="Local JSON rates for custom model names.")
    ] = None,
):
    """Translate the selected work, resume a draft, or estimate offline."""
    with selected_book(db_path, book) as (repo, record):
        seq = selected_chapter_indices(repo, record.id, chapters)
        ids = None
        if paragraphs is not None:
            try:
                ids = _select(paragraphs, repo.ordered_paragraph_ids(record.id), literal_ids=True)
            except ValueError:
                _paragraph_selection_help(db_path, book)
                raise
        rates = None
        if pricing:
            rates = {
                r.model: r
                for r in TypeAdapter(list[ModelPricing]).validate_json(pricing.read_bytes())
            }
        slots = ModelSlotConfig.from_env(fast_model=fast_model, smart_model=smart_model)
        active_provider, endpoint = resolve_route(
            provider=provider, base_url=base_url,
            fast_model=slots.fast_model, smart_model=slots.smart_model,
        )
        anthropic = active_provider == TranslationProvider.ANTHROPIC
        options = {
            "preset": preset,
            "chapter_seq_indices": seq,
            "paragraph_ids": ids,
            "retry_failed": retry_failed,
            "retranslate": retranslate,
            "translate_references": translate_references,
            "slots": slots,
            "pricing": rates,
        }
        (estimate,) = estimate_book(repo, record.id, **options, anthropic_cache=anthropic)
        print_unpriced_models(estimate.unpriced_models)
        empty_paragraph_scope = paragraphs is not None and not estimate.requests
        if empty_paragraph_scope:
            console.print(Text("No pending work matches the selected paragraph IDs.", style="yellow"))
            _paragraph_selection_help(db_path, book)
        if dry_run:
            typer.echo(f"Provider {active_provider} | endpoint={Redactor(api_key).text(str(endpoint))}")
            if not empty_paragraph_scope:
                cache_write = f" | cache write {estimate.input_cache_write_tokens}" if anthropic else ""
                typer.echo(
                    f"{preset.value} | prep {estimate.prep_requests} | draft batches {estimate.draft_batches}"
                    f" | polish batches {estimate.polish_batches} | requests {estimate.requests}"
                    f" | input hit/miss {estimate.input_cache_hit_tokens}/{estimate.input_cache_miss_tokens}"
                    f"{cache_write}"
                    f" | output {estimate.output_tokens} | estimated USD {estimate.cost_usd:.9f}"
                )
            if max_cost_usd is not None:
                typer.echo(f"Run budget USD {Decimal(str(max_cost_usd))}")
            return
        if max_cost_usd == 0:
            typer.echo("Budget reached. No requests sent.")
            return
        if not estimate.requests:
            if retry_failed:
                repo.queue_for_polish(
                    record.id,
                    seq,
                    ids,
                    retry_failed=True,
                    exclude_role=None if translate_references else ParagraphRole.REFERENCE,
                )
            if not empty_paragraph_scope:
                typer.echo("No pending work in this scope.")
            return
        client_options = {
            "base_url": str(endpoint), "api_key": api_key,
            "concurrency": concurrency, "timeout": timeout,
        }
        transport_client = (
            AnthropicClient(**client_options, max_tokens=max_tokens)
            if anthropic else OpenAICompatibleClient(**client_options)
        )
        with transport_client as client, Progress() as progress:
            task = progress.add_task("Preparing translation", total=estimate.requests)

            def update(stage, result):
                progress.update(
                    task,
                    completed=result.requests,
                    total=max(estimate.requests, result.requests),
                    description=f"{stage.value} | hit {result.cache_hit_rate:.1%} | USD {result.cost_usd:.9f}",
                )

            result = translate_book(
                repo,
                record.id,
                client,
                **options,
                concurrency=concurrency,
                max_cost_usd=max_cost_usd,
                auto_approve_glossary=auto_approve_glossary,
                progress=update,
            )
        typer.echo(
            f"Drafted {result.drafted}, polished {result.polished}, failed {result.failed}, "
            f"cache hit {result.cache_hit_rate:.1%}, USD {result.cost_usd:.9f}"
        )
        if result.budget_reached:
            typer.echo("Budget reached. Completed work is saved.")
        if fatal := result.fatal_error:
            status = f"HTTP {fatal.status_code}" if fatal.status_code is not None else "Fatal error"
            errors.print(Panel(
                Text(
                    f"{status} during {result.fatal_stage.value}\n"
                    f"Endpoint: {fatal.endpoint}\nDetail: {fatal.detail}\n"
                    f"Unfinished paragraphs: {result.aborted_remaining_paragraphs}\n"
                    f"Unfinished preparation requests: {result.aborted_remaining_prep_requests}\n"
                    "Check the API key, model name, and --base-url. Completed work is saved."
                ),
                title="Translation aborted", border_style="red",
            ))
            raise typer.Exit(1)
