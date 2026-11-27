"""Polish slot route selection and reasoning preferences."""

from enum import StrEnum

from typbook.translator.client import TranslationProvider, openai_reasoning_model, resolve_route

SAME_REASONING_MODEL_WARNING = (
    "同模自审提醒：初译与润色使用同一推理模型。建议选用非同源模型，或调低润色推理强度以控制费用。"
)


class PolishReasoning(StrEnum):
    OFF = "off"
    LOW = "low"
    DEFAULT = "default"


def resolve_polish_route(*, main_provider, main_endpoint, provider=None, base_url=None, model=""):
    if provider is None and not base_url:
        return main_provider, main_endpoint
    chosen, endpoint = resolve_route(
        provider=provider or TranslationProvider.AUTO,
        base_url=base_url,
        fast_model=model,
        use_env_base_url=False,
    )
    if not base_url and chosen == TranslationProvider.OPENAI and (
        model.lower().startswith(("gpt-", "chatgpt-")) or openai_reasoning_model(model)
    ):
        return resolve_route(provider=chosen, base_url="https://api.openai.com/v1")
    return chosen, main_endpoint if not base_url and chosen == main_provider else endpoint


def same_reasoning_model(slots) -> bool:
    model = slots.fast_model.casefold()
    return model == slots.effective_polish_model.casefold() and (
        openai_reasoning_model(model)
        or "reasoner" in model
        or model.startswith(("deepseek-v4-pro", "gemini-2.5-pro", "gemini-3-", "qwq-", "qwen3-"))
    )
