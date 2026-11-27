"""Audit saved translations from the command line."""

from collections import Counter
from contextlib import nullcontext
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from typbook.cli.book_scope import (
    BookOption,
    ChapterSelection,
    selected_book,
    selected_chapter_indices,
)
from typbook.translator.audit import (
    RULE_CODES,
    AuditSeverity,
    audit_book,
    requeue_audited_paragraphs,
    validate_requeue_codes,
)

console = Console()


class AuditFilter(StrEnum):
    ALL = "all"
    HIGH = AuditSeverity.HIGH
    MEDIUM = AuditSeverity.MEDIUM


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
