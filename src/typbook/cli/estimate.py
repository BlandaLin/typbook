"""Offline book cost estimates for the command line."""

from pathlib import Path
from typing import Annotated

import typer
from pydantic import TypeAdapter, ValidationError
from rich.console import Console
from rich.table import Table
from rich.text import Text

from typbook.cli.common import cli_errors, print_unpriced_models
from typbook.cli.memory import MemoryDBOption, ReuseOption, SeriesOption
from typbook.cli.model_options import (
    ChatBaseUrlOption,
    FastModelOption,
    PolishApiKeyOption,
    PolishBaseUrlOption,
    PolishEndnotesOption,
    PolishModelOption,
    PolishProviderOption,
    PolishReasoningOption,
    ProviderOption,
    SmartModelOption,
    TranslateReferencesOption,
    translation_routes,
)
from typbook.domain.models import ModelPricing, PresetName
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.translator.client import TranslationProvider
from typbook.translator.polish import PolishReasoning
from typbook.translator.pricing import estimate_book

console = Console()


def estimate(
    db_path: Path,
    preset: Annotated[
        PresetName | None, typer.Option(help="Estimate a single preset instead of comparing all three.")
    ] = None,
    pricing: Annotated[
        Path | None, typer.Option(help="Local JSON array of ModelPricing overrides.")
    ] = None,
    fast_model: FastModelOption = None,
    smart_model: SmartModelOption = None,
    base_url: ChatBaseUrlOption = None,
    provider: ProviderOption = TranslationProvider.AUTO,
    translate_references: TranslateReferencesOption = False,
    polish_provider: PolishProviderOption = None,
    polish_base_url: PolishBaseUrlOption = None,
    polish_api_key: PolishApiKeyOption = None,
    polish_model: PolishModelOption = None,
    polish_reasoning: PolishReasoningOption = PolishReasoning.LOW,
    polish_endnotes: PolishEndnotesOption = False,
    series: SeriesOption = None,
    memory_db: MemoryDBOption = None,
    tm_reuse_exact: ReuseOption = False,
) -> None:
    """Compare three offline whole-book budgets using the configured model slots."""
    with cli_errors(), connect(db_path) as db:
        routes = translation_routes(
            fast_model=fast_model, smart_model=smart_model, provider=provider, base_url=base_url,
            polish_model=polish_model, polish_provider=polish_provider,
            polish_base_url=polish_base_url, polish_api_key=polish_api_key,
        )
        cache = routes.cache_options()
        polish_enabled = preset in (None, PresetName.LITERARY)
        anthropic = cache["anthropic_cache"] or (polish_enabled and cache["polish_anthropic_cache"])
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
        routes.show(polish=polish_enabled, polish_api_key=polish_api_key, reasoning=polish_reasoning)
        unpriced_models = set()
        for book in books:
            table = Table(
                "Preset",
                "In hit",
                "In miss",
                *(("In write",) if anthropic else ()),
                "Out",
                "Total",
                "Polish batches",
                *(("TM reused",) if series and tm_reuse_exact else ()),
                "USD",
                title=Text(f"{book.title} · Offline dry-run"),
                title_justify="left",
            )
            for item in estimate_book(
                repo,
                book.id,
                pricing=rates,
                slots=routes.slots,
                preset=preset,
                retranslate=True,
                translate_references=translate_references,
                polish_endnotes=polish_endnotes,
                series=series, memory_db=memory_db, tm_reuse_exact=tm_reuse_exact,
                **cache,
            ):
                unpriced_models.update(item.unpriced_models)
                table.add_row(
                    item.preset.value.title(),
                    str(item.input_cache_hit_tokens),
                    str(item.input_cache_miss_tokens),
                    *((str(item.input_cache_write_tokens),) if anthropic else ()),
                    str(item.output_tokens),
                    str(item.total_tokens),
                    str(item.polish_batches),
                    *((str(item.tm_reused_paragraphs),) if series and tm_reuse_exact else ()),
                    f"{item.cost_usd:.8f}",
                )
            console.print(table)
        print_unpriced_models(unpriced_models)
        console.print("Eco uses a fast draft. Balanced adds preparation. Literary also polishes.")
        omitted = "skipped paragraphs" if translate_references else "skipped paragraphs and references"
        console.print(f"Full book except {omitted}. Cache starts cold per connection and model.")
        console.print("Token planning margin ±30%. Actual reuse and output length may vary.")
