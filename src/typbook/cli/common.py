import re
from contextlib import contextmanager
from math import isfinite
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.text import Text

from typbook.domain.errors import TypbookError

errors = Console(stderr=True)
DatabaseArgument = Annotated[Path | None, typer.Argument(help="Destination SQLite database.")]
DatabaseOption = Annotated[Path | None, typer.Option("--db", help="Destination SQLite database.")]


def _positive_timeout(value: float) -> float:
    if not isfinite(value) or value <= 0:
        raise typer.BadParameter("Timeout must be a finite positive number of seconds.")
    return value


TimeoutOption = Annotated[
    float, typer.Option(help="HTTP request timeout in seconds.", callback=_positive_timeout)
]


def print_unpriced_models(models) -> None:
    for model in sorted(set(models)):
        typer.echo(
            f"{model} (unpriced model) — USD cost reported as $0.00. "
            "Pass --pricing <json> to set rates."
        )


@contextmanager
def cli_errors():
    try:
        yield
    except (TypbookError, OSError, ValueError) as exc:
        errors.print(Text(f"typbook: {exc}", style="red"))
        raise typer.Exit(1) from exc


def destination_database(db_path: Path | None, db: Path | None) -> Path:
    if db_path is None:
        if db is None:
            raise typer.BadParameter(
                "Provide the destination database as DB_PATH or --db.", param_hint="DB_PATH/--db"
            )
        return db
    if db is not None and db_path.resolve() != db.resolve():
        raise typer.BadParameter(
            "DB_PATH and --db point to different paths.", param_hint="DB_PATH/--db"
        )
    return db_path


def page_range(value: str | None) -> tuple[int, int] | None:
    if value is None:
        return None
    match = re.fullmatch(r"([0-9]+)(?:-([0-9]+))?", value)
    if not match:
        raise ValueError("Expected --pages START-END or a single page, e.g. 1-30.")
    return int(match[1]), int(match[2] or match[1])
