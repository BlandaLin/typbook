"""Use identical provider routing for workbench estimates and translation jobs."""

from dataclasses import dataclass

import httpx

from typbook.translator.client import TranslationProvider, resolve_route
from typbook.translator.polish import resolve_polish_route


@dataclass(frozen=True)
class TranslationRoutes:
    provider: TranslationProvider
    endpoint: httpx.URL
    polish_provider: TranslationProvider
    polish_endpoint: httpx.URL

    @property
    def independent_endpoint(self):
        return (self.polish_provider, self.polish_endpoint) != (self.provider, self.endpoint)

    def estimate_options(self, *, independent_polish):
        return {
            "anthropic_cache": self.provider == TranslationProvider.ANTHROPIC,
            "polish_anthropic_cache": self.polish_provider == TranslationProvider.ANTHROPIC,
            "independent_polish": independent_polish,
        }


def translation_routes(preferences, *, provider=None, base_url=None, polish_model=None):
    provider = provider or preferences["provider"]
    transport = TranslationProvider.ANTHROPIC if provider == "anthropic" else TranslationProvider.OPENAI
    main, endpoint = resolve_route(provider=transport, base_url=base_url or preferences["base_url"])
    polish_provider, polish_endpoint = resolve_polish_route(
        main_provider=main, main_endpoint=endpoint, provider=preferences["polish_provider"],
        base_url=preferences["polish_base_url"],
        model=polish_model or preferences["polish_model"] or preferences["smart_model"] or preferences["fast_model"],
    )
    return TranslationRoutes(main, endpoint, polish_provider, polish_endpoint)
