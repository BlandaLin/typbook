"""Offline series glossaries and translation memory commands."""

from pathlib import Path
from typing import Annotated

import typer

from typbook.cli.book_scope import BookOption, selected_book
from typbook.cli.common import cli_errors

app = typer.Typer(help="Share terminology and translations between books.", no_args_is_help=True)

MemoryDBOption = Annotated[
    Path | None, typer.Option(dir_okay=False, help="Shared SQLite file (or TYPBOOK_MEMORY_DB).")
]
SeriesOption = Annotated[str | None, typer.Option(help="Enable the named series glossary and memory.")]
ReuseOption = Annotated[
    bool, typer.Option("--tm-reuse-exact", help="Reuse exact matches with matching note markers.")
]


def _open_memory(path):
    from typbook.storage.memory import MemoryStore

    return MemoryStore(path)


@app.command("list")
def list_memory(memory_db: MemoryDBOption = None):
    """List local series and their glossary and translation memory sizes."""
    with cli_errors(), _open_memory(memory_db) as store:
        rows = store.list_series()
        if not rows:
            typer.echo("No series in the shared memory.")
        for row in rows:
            typer.echo(
                f"{row['name']} ({row['source_language']} → {row['target_language']}): "
                f"{row['term_count']} terms, {row['tm_count']} TM entries"
            )


@app.command()
def push(
    db_path: Path, series: Annotated[str, typer.Option("--series")],
    include_tm: bool = False, memory_db: MemoryDBOption = None, book: BookOption = None,
):
    """Publish approved terms and optionally translated paragraphs to a series."""
    with selected_book(db_path, book, read_only=True) as (repo, record), _open_memory(memory_db) as store:
        terms, entries = store.publish_book(repo, record.id, series, include_tm=include_tm)
        typer.echo(f"{series}: pushed {terms} terms, {entries} TM entries.")


@app.command()
def pull(
    db_path: Path, series: Annotated[str, typer.Option("--series")], approve: bool = True,
    overwrite: bool = False, memory_db: MemoryDBOption = None, book: BookOption = None,
):
    """Import series terms into a book, preserving approved translations by default."""
    with selected_book(db_path, book) as (repo, record), _open_memory(memory_db) as store:
        count = store.pull_series_to_book(repo, record.id, series, approve=approve, overwrite=overwrite)
        typer.echo(f"{series}: pulled {count} terms.")


@app.command()
def search(
    query: str, series: SeriesOption = None, limit: Annotated[int, typer.Option(min=1)] = 10,
    memory_db: MemoryDBOption = None,
):
    """Find matching source passages and show their translations, scores and books."""
    with cli_errors(), _open_memory(memory_db) as store:
        matches = store.query_tm_candidates(query, series_name=series, limit=limit)
        if not matches:
            typer.echo("No matching passages.")
        for match in matches:
            typer.echo(
                f"{match.display_score} {'exact' if match.exact else 'fuzzy'} · {match.source_book}\n"
                f"{match.source_text}\n{match.target_text}"
            )
