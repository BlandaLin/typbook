from collections import Counter
from pathlib import Path
from time import perf_counter
from typing import Annotated

import typer
from pydantic import TypeAdapter, ValidationError
from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from typbook.cli.common import (
    DatabaseArgument,
    DatabaseOption,
    cli_errors,
    destination_database,
    errors,
    page_range,
    print_unpriced_models,
)
from typbook.cli.ocr import ocr
from typbook.cli.translation import (
    BookOption,
    ChapterSelection,
    ChatBaseUrlOption,
    FastModelOption,
    ProviderOption,
    SmartModelOption,
    TranslateReferencesOption,
    audit,
    chapters,
    glossary,
    selected_book,
    selected_chapter_indices,
    skip_chapter,
    translate,
)
from typbook.domain.errors import ScanOnlyPdfError, TypbookError
from typbook.domain.models import ModelPricing, ModelSlotConfig
from typbook.parser.markdown_parser import MarkdownBookParser
from typbook.parser.pymupdf_parser import PyMuPDFBookParser
from typbook.renderer.base import RenderFormat, RenderMode
from typbook.renderer.typst_renderer import TypstRenderer
from typbook.storage.db import connect, init_db
from typbook.storage.repository import BookRepository
from typbook.translator.client import TranslationProvider, resolve_route
from typbook.translator.pricing import estimate_book

app = typer.Typer(
    help="Parse, translate, and typeset books through a local SQLite IR.",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()


@app.command()
def ui(
    host: Annotated[str, typer.Option(help="Loopback host (127.0.0.1 or localhost).")] = "127.0.0.1",
    port: Annotated[int, typer.Option(min=1, max=65535, help="Local HTTP port.")] = 8765,
    workspace: Annotated[
        Path, typer.Option(file_okay=False, help="Directory for the local book library.")
    ] = Path("."),
    db: Annotated[
        Path | None, typer.Option(exists=True, dir_okay=False, help="Open an existing SQLite book database.")
    ] = None,
    no_browser: Annotated[
        bool, typer.Option("--no-browser", help="Print the URL without opening a browser.")
    ] = False,
) -> None:
    """Open the local Web Workbench."""
    if host not in {"127.0.0.1", "localhost"}:
        raise typer.BadParameter("Choose 127.0.0.1 or localhost.", param_hint="--host")
    try:
        from typbook.web.server import serve

        with cli_errors():
            serve(
                host=host, port=port, workspace=workspace, db=db,
                open_browser=not no_browser, announce=typer.echo,
            )
    except ModuleNotFoundError as exc:
        if (exc.name or "").split(".")[0] not in {
            "fastapi", "starlette", "uvicorn", "python_multipart", "multipart",
        }:
            raise
        typer.echo(
            'Install the Web Workbench with pip install "typbook[ui]" or uv sync --extra ui.',
            err=True,
        )
        raise typer.Exit(1) from exc


@app.command()
def init(db_path: Path) -> None:
    """Initialize a SQLite IR database."""
    with cli_errors():
        init_db(db_path)
    console.print(Text(f"Initialized {db_path}"))


@app.command()
def status(db_path: Path) -> None:
    """Show paragraph states and recorded billing by book."""
    with cli_errors(), connect(db_path) as db:
        db.execute("BEGIN")
        repo = BookRepository(db)
        books = repo.list_books()
        if not books:
            console.print("No books in the database.")
        for book in books:
            table = Table("Metric", "Recorded", title=Text(book.title), title_justify="left")
            for state, count in repo.status_counts(book.id, include_dividers=False).items():
                table.add_row(state.value, str(count))
            usage = repo.usage(book.id)
            table.add_row("Approved terms", str(len(repo.approved_terms(book.id))))
            table.add_row("Total tokens", str(usage.total_tokens))
            table.add_row("Input cache hit", f"{usage.cache_hit_rate:.2%}")
            if usage.input_cache_write_tokens:
                table.add_row("Input cache write tokens", str(usage.input_cache_write_tokens))
            table.add_row("Cost (USD)", f"{usage.cost_usd:.9f}")
            ocr_progress = repo.ocr_progress(book.id)
            if ocr_progress.done or ocr_progress.failed or ocr_progress.pending:
                table.add_row("OCR completed pages", str(ocr_progress.done))
                table.add_row("OCR failed pages", str(ocr_progress.failed))
                table.add_row("OCR cost (USD)", f"{ocr_progress.cost_usd:.9f}")
            console.print(table)
            print_unpriced_models(repo.unpriced_models(book.id))


@app.command()
def estimate(
    db_path: Path,
    pricing: Annotated[
        Path | None, typer.Option(help="Local JSON array of ModelPricing overrides.")
    ] = None,
    fast_model: FastModelOption = None,
    smart_model: SmartModelOption = None,
    base_url: ChatBaseUrlOption = None,
    provider: ProviderOption = TranslationProvider.AUTO,
    translate_references: TranslateReferencesOption = False,
) -> None:
    """Compare three offline whole-book budgets using the configured model slots."""
    with cli_errors(), connect(db_path) as db:
        slots = ModelSlotConfig.from_env(fast_model=fast_model, smart_model=smart_model)
        active_provider, _ = resolve_route(
            provider=provider, base_url=base_url,
            fast_model=slots.fast_model, smart_model=slots.smart_model,
        )
        anthropic = active_provider == TranslationProvider.ANTHROPIC
        rates = {}
        if pricing is not None:
            try:
                entries = TypeAdapter(list[ModelPricing]).validate_json(pricing.read_bytes())
            except ValidationError as exc:
                raise ValueError(f"Invalid pricing file {pricing}: {exc}") from exc
            rates = {rate.model: rate for rate in entries}
            if len(rates) != len(entries):
                raise ValueError("Duplicate model in pricing file")
        db.execute("BEGIN")
        repo = BookRepository(db)
        books = repo.list_books()
        if not books:
            console.print("No books in the database.")
            return
        unpriced_models = set()
        for book in books:
            table = Table(
                "Preset",
                "In hit",
                "In miss",
                *(("In write",) if anthropic else ()),
                "Out",
                "Total",
                "USD",
                title=Text(f"{book.title} · Offline dry-run"),
                title_justify="left",
            )
            for item in estimate_book(
                repo,
                book.id,
                pricing=rates,
                slots=slots,
                retranslate=True,
                translate_references=translate_references,
                anthropic_cache=anthropic,
            ):
                unpriced_models.update(item.unpriced_models)
                table.add_row(
                    item.preset.value.title(),
                    str(item.input_cache_hit_tokens),
                    str(item.input_cache_miss_tokens),
                    *((str(item.input_cache_write_tokens),) if anthropic else ()),
                    str(item.output_tokens),
                    str(item.total_tokens),
                    f"{item.cost_usd:.8f}",
                )
            console.print(table)
        print_unpriced_models(unpriced_models)
        console.print("Eco uses a fast draft. Balanced adds preparation. Literary also polishes.")
        omitted = "skipped paragraphs" if translate_references else "skipped paragraphs and references"
        console.print(f"Full book except {omitted}. Cache starts cold per model.")
        console.print("Token planning margin ±30%. Actual reuse and output length may vary.")


@app.command(no_args_is_help=True)
def parse(
    input_path: Path,
    db_path: DatabaseArgument = None,
    db: DatabaseOption = None,
    pages: Annotated[str | None, typer.Option(help="Inclusive physical or marked page range, e.g. 1-30.")] = None,
    title: str | None = None,
    author: str | None = None,
    source_lang: str = "en",
    target_lang: str = "zh-CN",
    replace: Annotated[bool, typer.Option("--replace", help="Replace the book with the same source SHA256.")] = False,
    allow_low_text: Annotated[bool, typer.Option("--allow-low-text", help="Accept sparse readable text.")] = False,
) -> None:
    """Import a text-layer PDF or a UTF-8 Markdown book into SQLite."""
    start = perf_counter()
    with cli_errors():
        db = destination_database(db_path, db)
        scope = page_range(pages)
        suffix = input_path.suffix.lower()
        if suffix == ".pdf":
            parser = PyMuPDFBookParser()
        elif suffix in {".md", ".markdown"}:
            parser = MarkdownBookParser()
        else:
            raise ValueError("Expected a .pdf, .md or .markdown input file.")
        try:
            parsed = parser.parse(
                input_path, pages=scope, title=title, author=author, source_lang=source_lang,
                target_lang=target_lang, allow_low_text=allow_low_text,
            )
        except ScanOnlyPdfError as exc:
            table = Table("Page", "Kind", "Valid chars", "Images", "PUA", "U+FFFD")
            for page in exc.diagnostics.pages:
                table.add_row(str(page.page), page.kind, str(page.effective_characters),
                              str(page.images), str(page.pua), str(page.replacements))
            next_steps = Text(
                f'Track C · Cloud OCR\n  typbook ocr "{input_path}" --db "{db}"\n'
                'Track B · Convert the PDF to Markdown with an external tool, then run\n'
                f'  typbook parse "<file.md>" --db "{db}"'
            )
            errors.print(Panel(Group(table, next_steps), title=str(exc), border_style="red"))
            raise typer.Exit(1) from exc
        if not parsed.paragraphs:
            raise TypbookError("No pages to translate in the selected range.")
        db.parent.mkdir(parents=True, exist_ok=True)
        init_db(db)
        with connect(db) as connection:
            BookRepository(connection).save_parsed_book(parsed, replace=replace)

    stats = parsed.diagnostics
    table = Table("Metric", "Count", title=Text(parsed.book.title))
    table.add_row("Pages (selected / total)", f"{len(stats.pages)} / {stats.total_pages}")
    table.add_row("Chapters", str(len(parsed.chapters)))
    for role, count in sorted(Counter(p.role for p in parsed.paragraphs).items()):
        table.add_row(role.value, str(count))
    removed = Counter(log.rule for log in parsed.clean_logs)
    for rule in ("running_header", "running_footer", "page_number"):
        table.add_row(f"Removed {rule}", str(removed[rule]))
    table.add_row("Cross-page merges", str(stats.cross_page_merges))
    pua = sum(page.pua for page in stats.pages)
    replacements = sum(page.replacements for page in stats.pages)
    table.add_row("PUA / U+FFFD", Text(f"{pua} / {replacements}", style="yellow" if pua or replacements else ""))
    table.add_row("Elapsed", f"{perf_counter() - start:.3f} s")
    console.print(table)
    console.print(Text(f'Next: typbook estimate "{db}"'))


app.command()(chapters)
app.command()(skip_chapter)
app.command()(glossary)
app.command()(audit)
app.command()(translate)
app.command(no_args_is_help=True)(ocr)


@app.command(no_args_is_help=True)
def render(
    db_path: Path,
    output: Annotated[
        Path | None, typer.Option(help="Output file (default: next to the database).")
    ] = None,
    format: RenderFormat = RenderFormat.PDF,
    mode: Annotated[
        RenderMode, typer.Option(help="Use source mode for an editable Markdown re-import.")
    ] = RenderMode.MONOLINGUAL,
    chapters: ChapterSelection = None,
    font_path: Annotated[
        list[Path] | None, typer.Option("--font-path", help="PDF font directory. Repeat as needed.")
    ] = None,
    typst: Annotated[str | None, typer.Option(help="Typst compiler path or executable name.")] = None,
    allow_partial: Annotated[
        bool, typer.Option("--allow-partial", help="Use source text for untranslated paragraphs.")
    ] = False,
    allow_fallback_fonts: Annotated[
        bool, typer.Option("--allow-fallback-fonts", help="Accept unknown font family warnings.")
    ] = False,
    toc: Annotated[bool, typer.Option(help="Add a table of contents to the Typst edition.")] = False,
    latin_font: Annotated[
        str | None, typer.Option(help="Preferred Western serif font for the Typst edition.")
    ] = None,
    recto: Annotated[
        bool, typer.Option("--recto", help="Start Typst chapters on odd-numbered pages.")
    ] = False,
    colophon: Annotated[
        bool, typer.Option("--colophon", help="Add the Chinese edition information page.")
    ] = False,
    book: BookOption = None,
) -> None:
    """Export a book to PDF, EPUB 3, portable Typst source, or Markdown."""
    with selected_book(db_path, book, read_only=True) as (repo, record):
        seq = selected_chapter_indices(repo, record.id, chapters)
        result = TypstRenderer().render(
            repo, record.id, output or db_path.with_suffix(format.suffix),
            format=format, mode=mode, font_paths=font_path or (), typst=typst,
            allow_partial=allow_partial, strict_fonts=not allow_fallback_fonts,
            chapter_seq_indices=seq, show_toc=toc, latin_font=latin_font,
            recto=recto, colophon=colophon,
        )
    table = Table(title=Text(record.approved_title or record.title))
    table.add_column("Metric")
    table.add_column("Result", overflow="fold")
    table.add_row("Output", Text(str(result.output_path)))
    if format == RenderFormat.PDF:
        table.add_row("Typst source", Text(str(result.source_path)))
    table.add_row("Format", format.value)
    table.add_row("Mode", mode.value)
    table.add_row("Chapters", str(result.chapter_count))
    table.add_row("Translated paragraphs", str(result.translated_count))
    table.add_row("Source fallbacks", str(result.fallback_count))
    if result.compiler_version is not None:
        table.add_row("Compiler", Text(result.compiler_version))
        table.add_row("Compiler warnings", Text("\n".join(result.diagnostics) or "None"))
    console.print(table)
