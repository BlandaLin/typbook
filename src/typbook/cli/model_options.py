"""Shared CLI model options and offline route display."""

from dataclasses import dataclass
from typing import Annotated

import httpx
import typer

from typbook.domain.models import ModelSlotConfig
from typbook.http_api import Redactor
from typbook.translator.client import TranslationProvider, resolve_route
from typbook.translator.polish import (
    SAME_REASONING_MODEL_WARNING,
    PolishReasoning,
    resolve_polish_route,
    same_reasoning_model,
)

FastModelOption = Annotated[
    str | None, typer.Option(help="Fast model. Defaults to TYPBOOK_FAST_MODEL or deepseek-chat.")
]
SmartModelOption = Annotated[
    str | None, typer.Option(help="Polish model fallback. Defaults to TYPBOOK_SMART_MODEL or deepseek-chat.")
]
ProviderOption = Annotated[
    TranslationProvider,
    typer.Option(envvar="TYPBOOK_PROVIDER", help="Select the main translation API protocol."),
]
ChatBaseUrlOption = Annotated[
    str | None, typer.Option(help="Chat API URL. Defaults to TYPBOOK_BASE_URL or the provider URL.")
]
TranslateReferencesOption = Annotated[
    bool, typer.Option("--translate-references", help="Include bibliography entries in translation.")
]
PolishProviderOption = Annotated[
    TranslationProvider | None,
    typer.Option(envvar="TYPBOOK_POLISH_PROVIDER", help="Independent polish API protocol."),
]
PolishBaseUrlOption = Annotated[
    str | None, typer.Option(envvar="TYPBOOK_POLISH_BASE_URL", help="Independent polish API URL.")
]
PolishApiKeyOption = Annotated[
    str | None,
    typer.Option(envvar="TYPBOOK_POLISH_API_KEY", help="Independent polish API key for this run."),
]
PolishModelOption = Annotated[
    str | None, typer.Option(envvar="TYPBOOK_POLISH_MODEL", help="Override the smart model for polish."),
]
PolishReasoningOption = Annotated[
    PolishReasoning,
    typer.Option(envvar="TYPBOOK_POLISH_REASONING", help="Reasoning on supported polish endpoints."),
]
PolishEndnotesOption = Annotated[
    bool, typer.Option("--polish-endnotes", help="Include endnotes in the literary polish pass.")
]


@dataclass(frozen=True)
class TranslationRoutes:
    slots: ModelSlotConfig
    provider: TranslationProvider
    endpoint: httpx.URL
    polish_provider: TranslationProvider
    polish_endpoint: httpx.URL
    independent_polish: bool

    def cache_options(self):
        return {
            "anthropic_cache": self.provider == TranslationProvider.ANTHROPIC,
            "polish_anthropic_cache": self.polish_provider == TranslationProvider.ANTHROPIC,
            "independent_polish": self.independent_polish,
        }

    def show(self, *, polish, api_key=None, polish_api_key=None, reasoning=PolishReasoning.LOW):
        secrets = Redactor(api_key), Redactor(polish_api_key)

        def display(value):
            for redactor in secrets:
                value = redactor.text(value)
            typer.echo(value)

        display(f"Provider {self.provider} | endpoint={self.endpoint}")
        if polish:
            display(
                f"Polish provider {self.polish_provider} | endpoint={self.polish_endpoint}"
                f" | model={self.slots.effective_polish_model} | reasoning={reasoning}"
            )
            if same_reasoning_model(self.slots):
                typer.echo(SAME_REASONING_MODEL_WARNING)


def translation_routes(
    *, fast_model, smart_model, provider, base_url, polish_model, polish_provider,
    polish_base_url, polish_api_key,
):
    slots = ModelSlotConfig.from_env(
        fast_model=fast_model, smart_model=smart_model, polish_model=polish_model,
    )
    separate_inference = polish_provider is not None or bool(polish_base_url)
    main = resolve_route(
        provider=provider, base_url=base_url, fast_model=slots.fast_model,
        smart_model="" if separate_inference else slots.smart_model,
    )
    polish = resolve_polish_route(
        main_provider=main[0], main_endpoint=main[1], provider=polish_provider,
        base_url=polish_base_url, model=slots.effective_polish_model,
    )
    return TranslationRoutes(slots, *main, *polish, main != polish or bool(polish_api_key))
