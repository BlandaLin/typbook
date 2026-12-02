"""Offline glossary scanning, review, and interchange commands."""

import csv
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text
from typer.core import TyperGroup

from typbook.cli.book_scope import (
    BookOption,
    ChapterSelection,
    selected_book,
    selected_chapter_indices,
)
from typbook.domain.models import GlossaryTerm
from typbook.storage.glossary import (
    GLOSSARY_FIELDS,
    read_glossary,
    write_glossary,
    write_glossary_rows,
)
from typbook.translator.consistency import scan_term_consistency, unify_term
from typbook.translator.term_cluster import scan_book_terms

TSV_FIELDS = ("id", "term_src", "term_tgt", "local_context", "sort_key", "approved")
SCAN_FIELDS = (*GLOSSARY_FIELDS, "frequency", "paragraph_count", "translated_paragraph_count", "context")
console = Console()


class GlossaryGroup(TyperGroup):
    def parse_args(self, ctx, args):
        # Retain `glossary DB_PATH [--import/--export/--approve-all]` for existing scripts.
        if args and args[0] not in self.commands and args[0] not in ctx.help_option_names:
            args = ["review", *args]
        return super().parse_args(ctx, args)


app = typer.Typer(
    cls=GlossaryGroup, help="Scan, audit, and manage a book's glossary.", no_args_is_help=True,
)


def _format(path: Path) -> str:
    return path.suffix.lower().removeprefix(".")


def _safe_destination(path: Path, db_path: Path, source_path: str) -> None:
    database = db_path.resolve()
    protected = [Path(str(database) + suffix) for suffix in ("", "-wal", "-shm", "-journal")]
    if source_path:
        protected.append(Path(source_path))
    if any(
        path.resolve() == other.resolve() or (path.exists() and other.exists() and path.samefile(other))
        for other in protected
    ):
        raise ValueError("Glossary destination must differ from the database and source files")


@app.command()
def scan(
    db_path: Path,
    min_freq: Annotated[int, typer.Option(min=1, help="Minimum source frequency.")] = 3,
    limit: Annotated[int, typer.Option(min=1, help="Maximum candidates to return.")] = 150,
    export: Annotated[Path | None, typer.Option(help="Write candidates to CSV or JSON.")] = None,
    book: BookOption = None,
):
    """Find recurring, unlocked terms across the book without using an API."""
    with selected_book(db_path, book, read_only=True) as (repo, record):
        candidates = scan_book_terms(repo, record.id, min_freq=min_freq, limit=limit)
        if export is not None:
            _safe_destination(export, db_path, record.source_path)
            rows = ({
                "term_src": term.term_src, "term_zh": "", "note": term.context, "approved": False,
                "frequency": term.frequency, "paragraph_count": term.paragraph_count,
                "translated_paragraph_count": term.translated_paragraph_count, "context": term.context,
            } for term in candidates)
            export.write_bytes(write_glossary_rows(rows, _format(export), SCAN_FIELDS))
        table = Table("Source", "Frequency", "Paragraphs", "Translated", "Context", title=Text(record.title))
        for term in candidates:
            table.add_row(
                Text(term.term_src), str(term.frequency), str(term.paragraph_count),
                str(term.translated_paragraph_count), Text(term.context),
            )
        console.print(table)
        typer.echo(f"Found {len(candidates)} candidates")


@app.command("import")
def import_terms(db_path: Path, input_file: Path, approve: bool = False, book: BookOption = None):
    """Upsert a CSV or JSON glossary. Pass --approve to lock the imported translations."""
    with selected_book(db_path, book) as (repo, record):
        entries = read_glossary(input_file.read_bytes(), _format(input_file))
        count = repo.import_glossary_terms(record.id, entries, approve=approve)
        typer.echo(f"Imported {count} terms")


@app.command()
def consistency(
    db_path: Path,
    chapters: ChapterSelection = None,
    min_chapters: Annotated[int, typer.Option(min=1, help="Minimum chapters for unlocked names.")] = 2,
    json_out: Annotated[Path | None, typer.Option(help="Write the full UTF-8 JSON report.")] = None,
    book: BookOption = None,
):
    """Audit locked-term drift and split translations across chapters offline."""
    with selected_book(db_path, book, read_only=True) as (repo, record):
        scope = selected_chapter_indices(repo, record.id, chapters)
        report = scan_term_consistency(repo, record.id, chapter_seqs=scope, min_chapters=min_chapters)
        if json_out is not None:
            _safe_destination(json_out, db_path, record.source_path)
            json_out.write_text(report.to_json() + "\n", encoding="utf-8")

    typer.echo(
        f"Checked {report.terms_checked} terms across {report.chapters_checked} chapters. "
        f"Found {len(report.findings)} consistency findings."
    )
    if report.findings:
        table = Table("Source", "Type", "Locked", "Affected", "Variants (chapters / paragraphs)")
        kinds = {"approved_drift": "Locked drift", "unapproved_split": "Cross-chapter split"}
        for finding in report.findings:
            variants = "\n".join(
                f"{variant.text or 'Unidentified'} ({', '.join(map(str, variant.chapter_seqs))}"
                f" / {variant.count})" for variant in finding.variants
            )
            table.add_row(
                Text(finding.term_src), kinds[finding.kind], Text(finding.canonical_tgt or "—"),
                str(len(finding.affected_paragraph_ids)), Text(variants or "—"),
            )
        console.print(table)


@app.command()
def unify(
    db_path: Path,
    term_src: str,
    term_tgt: str,
    replace: Annotated[
        list[str] | None, typer.Option(help="Exact old variant. Repeat as needed.")
    ] = None,
    requeue: Annotated[bool, typer.Option(help="Reset affected paragraphs to pending.")] = False,
    chapters: ChapterSelection = None,
    book: BookOption = None,
):
    """Lock a book-wide translation and repair affected paragraphs."""
    if bool(replace) == requeue:
        raise typer.BadParameter("Choose exactly one repair mode: --replace OLD_VARIANT or --requeue.")
    with selected_book(db_path, book) as (repo, record):
        scope = selected_chapter_indices(repo, record.id, chapters)
        result = unify_term(
            repo, record.id, term_src, term_tgt, mode="requeue" if requeue else "replace",
            replace_variants=replace, chapter_seqs=scope,
        )
    action = "Requeued" if requeue else "Updated"
    summary = f"{action} {result['updated_paragraphs']} paragraphs"
    if replace:
        summary += f" ({result['replacements']} replacements)"
    typer.echo(f"Locked {result['term_src']} → {result['term_tgt']}. {summary}.")


@app.command("export")
def export_terms(db_path: Path, output_file: Path, book: BookOption = None):
    """Export the complete glossary to UTF-8 CSV or JSON."""
    with selected_book(db_path, book, read_only=True) as (repo, record):
        _safe_destination(output_file, db_path, record.source_path)
        terms = repo.list_glossary_terms(record.id)
        output_file.write_bytes(write_glossary(terms, _format(output_file)))
        typer.echo(f"Exported {len(terms)} terms")


@app.command(hidden=True)
def review(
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
                    fields = {k: v for k, v in row.items() if k in TSV_FIELDS and v not in ("", None)}
                    fields.setdefault("term_tgt", "")
                    fields.setdefault("approved", bool(fields["term_tgt"]))
                    terms.append(GlossaryTerm(book_id=record.id, **fields))
            repo.upsert_glossary_terms(record.id, terms)
        if approve_all:
            repo.approve_glossary_terms(record.id, approve_all=True)
        terms = repo.list_glossary_terms(record.id)
        if export:
            _safe_destination(export, db_path, record.source_path)
            with export.open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=TSV_FIELDS, delimiter="\t", extrasaction="ignore")
                writer.writeheader()
                writer.writerows(t.model_dump() for t in terms)
            typer.echo(f"Exported {len(terms)} terms")
        else:
            table = Table("Source", "Translation", "Context", "Approved")
            for t in terms[:limit]:
                table.add_row(Text(t.term_src), Text(t.term_tgt), Text(t.local_context), str(t.approved))
            console.print(table)
