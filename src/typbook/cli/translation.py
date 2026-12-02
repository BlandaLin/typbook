"""Run or preview translation from the command line."""

from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import typer
from pydantic import TypeAdapter
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress
from rich.text import Text

from typbook.cli.book_scope import (
    BookOption,
    ChapterSelection,
    _select,
    selected_book,
    selected_chapter_indices,
)
from typbook.cli.common import TimeoutOption, errors, print_unpriced_models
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
from typbook.domain.models import (
    ModelPricing,
    ParagraphRole,
    PresetName,
)
from typbook.translator.anthropic_client import DEFAULT_MAX_TOKENS, AnthropicClient
from typbook.translator.client import OpenAICompatibleClient, TranslationProvider
from typbook.translator.polish import PolishReasoning
from typbook.translator.pricing import estimate_book
from typbook.translator.scheduler import translate_book

console = Console()


def _paragraph_selection_help(db_path: Path, book: str | None) -> None:
    command = f'typbook chapters "{db_path}"'
    if book is not None:
        command += f' --book "{book}"'
    console.print(Text(
        "The --paragraphs option uses global 1-based paragraph IDs.\n"
        f"Check the Para IDs column with this command.\n{command}",
        style="yellow",
    ), soft_wrap=True)


def _client(provider, *, max_tokens, **options):
    if provider == TranslationProvider.ANTHROPIC:
        return AnthropicClient(**options, max_tokens=max_tokens)
    return OpenAICompatibleClient(**options)


def _estimate_with_languages(repo, book_id, source, target, dry_run, **options):
    if source is None and target is None:
        return estimate_book(repo, book_id, **options)
    # Preparation, memory lookup and prefix estimation must all see the same edition.
    with repo.atomic():
        repo.set_translation_languages(book_id, source=source, target=target)
        estimates = estimate_book(repo, book_id, **options)
        if dry_run:
            repo.db.rollback()
        return estimates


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
    polish_provider: PolishProviderOption = None,
    polish_base_url: PolishBaseUrlOption = None,
    polish_api_key: PolishApiKeyOption = None,
    polish_model: PolishModelOption = None,
    polish_reasoning: PolishReasoningOption = PolishReasoning.LOW,
    polish_endnotes: PolishEndnotesOption = False,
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
    series: SeriesOption = None,
    memory_db: MemoryDBOption = None,
    tm_reuse_exact: ReuseOption = False,
    book: BookOption = None,
    source_lang: Annotated[str | None, typer.Option(help="Override the stored source language.")] = None,
    target_lang: Annotated[str | None, typer.Option(help="Publication language: zh-Hans, zh-Hant, or en.")] = None,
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
        routes = translation_routes(
            fast_model=fast_model, smart_model=smart_model, provider=provider, base_url=base_url,
            polish_model=polish_model, polish_provider=polish_provider,
            polish_base_url=polish_base_url, polish_api_key=polish_api_key,
        )
        polish_enabled = preset == PresetName.LITERARY
        options = {
            "preset": preset,
            "chapter_seq_indices": seq,
            "paragraph_ids": ids,
            "retry_failed": retry_failed,
            "retranslate": retranslate,
            "translate_references": translate_references,
            "polish_endnotes": polish_endnotes,
            "slots": routes.slots,
            "pricing": rates,
            "series": series, "memory_db": memory_db, "tm_reuse_exact": tm_reuse_exact,
        }
        cache = routes.cache_options()
        (estimate,) = _estimate_with_languages(
            repo, record.id, source_lang, target_lang, dry_run, **options, **cache,
        )
        print_unpriced_models(estimate.unpriced_models)
        empty_paragraph_scope = paragraphs is not None and not (
            estimate.requests or estimate.tm_reused_paragraphs
        )
        if empty_paragraph_scope:
            console.print(Text("No pending work matches the selected paragraph IDs.", style="yellow"))
            _paragraph_selection_help(db_path, book)
        if dry_run:
            routes.show(polish=polish_enabled, api_key=api_key, polish_api_key=polish_api_key,
                        reasoning=polish_reasoning)
            if not empty_paragraph_scope:
                cache_write = (
                    f" | cache write {estimate.input_cache_write_tokens}"
                    if cache["anthropic_cache"] or (polish_enabled and cache["polish_anthropic_cache"])
                    else ""
                )
                typer.echo(
                    f"{preset.value} | prep {estimate.prep_requests} | draft batches {estimate.draft_batches}"
                    f" | polish batches {estimate.polish_batches} | requests {estimate.requests}"
                    f" | input hit/miss {estimate.input_cache_hit_tokens}/{estimate.input_cache_miss_tokens}"
                    f"{cache_write}"
                    f" | output {estimate.output_tokens} | estimated USD {estimate.cost_usd:.9f}"
                )
            if max_cost_usd is not None:
                typer.echo(f"Run budget USD {Decimal(str(max_cost_usd))}")
            if series and tm_reuse_exact:
                typer.echo(f"TM reused paragraphs: {estimate.tm_reused_paragraphs}")
            return
        if max_cost_usd == 0 and not estimate.tm_reused_paragraphs:
            typer.echo("Budget reached. No requests sent.")
            return
        if not estimate.requests and series is None:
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
            "max_tokens": max_tokens, "concurrency": concurrency, "timeout": timeout,
        }
        with ExitStack() as stack:
            polish_client = None
            can_dispatch = estimate.requests > 0 and max_cost_usd != 0
            if can_dispatch and routes.independent_polish and estimate.polish_batches:
                polish_client = stack.enter_context(_client(
                    routes.polish_provider, base_url=str(routes.polish_endpoint),
                    api_key=polish_api_key, use_main_key_env=False, **client_options,
                ))
            if can_dispatch and (polish_client is None or estimate.prep_requests or estimate.draft_batches):
                client = stack.enter_context(_client(
                    routes.provider, base_url=str(routes.endpoint), api_key=api_key, **client_options,
                ))
            else:
                client = polish_client
            progress = stack.enter_context(Progress())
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
                polish_client=polish_client,
                polish_reasoning=polish_reasoning,
                concurrency=concurrency,
                max_cost_usd=max_cost_usd,
                auto_approve_glossary=auto_approve_glossary,
                progress=update,
            )
        typer.echo(
            f"Drafted {result.drafted}, polished {result.polished}, failed {result.failed}, "
            f"cache hit {result.cache_hit_rate:.1%}, USD {result.cost_usd:.9f}"
        )
        if series and tm_reuse_exact:
            typer.echo(f"TM reused paragraphs: {result.tm_reused_paragraphs}")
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
                    "Check the API key, model name, and base URL for this stage. Completed work is saved."
                ),
                title="Translation aborted", border_style="red",
            ))
            raise typer.Exit(1)
