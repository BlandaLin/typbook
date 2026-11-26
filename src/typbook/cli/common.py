import re
from contextlib import contextmanager

import typer
from rich.console import Console
from rich.text import Text

from typbook.domain.errors import TypbookError

errors = Console(stderr=True)


@contextmanager
def cli_errors():
    try:
        yield
    except (TypbookError, OSError, ValueError) as exc:
        errors.print(Text(f"typbook: {exc}", style="red"))
        raise typer.Exit(1) from exc


def page_range(value: str | None) -> tuple[int, int] | None:
    if value is None:
        return None
    match = re.fullmatch(r"([0-9]+)(?:-([0-9]+))?", value)
    if not match:
        raise ValueError("Expected --pages START-END or a single page, e.g. 1-30.")
    return int(match[1]), int(match[2] or match[1])
