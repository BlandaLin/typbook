"""Select books, chapters, and paragraph scopes for CLI commands."""

import csv
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Column, Table
from rich.text import Text

from typbook.domain.errors import TypbookError
from typbook.domain.models import ParagraphStatus
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository

console = Console()
BookOption = Annotated[
    str | None, typer.Option("--book", help="Book ID for a multi-book database.")
]
ChapterSelection = Annotated[
    str | None, typer.Option("--chapters", help="1-based chapter numbers, e.g. 1,3-5.")
]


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
