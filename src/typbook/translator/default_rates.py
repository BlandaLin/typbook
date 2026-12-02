"""Built-in offline reference prices for translation model slots."""

from decimal import Decimal
from types import MappingProxyType

from typbook.domain.models import ModelPricing


def _claude_rate(model: str, input_per_m: int, output_per_m: int) -> ModelPricing:
    return ModelPricing(
        model=model,
        input_cache_hit_per_1m=input_per_m * Decimal("0.1"),
        input_cache_miss_per_1m=input_per_m,
        cache_write_per_m=input_per_m * Decimal("1.25"),
        output_per_1m=output_per_m,
    )


# Reference USD per million. Use --pricing for provider, tier or gateway-specific rates.
# https://api-docs.deepseek.com/news/news1226/ and https://api-docs.deepseek.com/news/news250120/
DEFAULT_PRICING = MappingProxyType(
    {
        "deepseek-chat": ModelPricing(
            model="deepseek-chat",
            input_cache_hit_per_1m="0.07",
            input_cache_miss_per_1m="0.27",
            output_per_1m="1.10",
        ),
        "deepseek-reasoner": ModelPricing(
            model="deepseek-reasoner",
            input_cache_hit_per_1m="0.14",
            input_cache_miss_per_1m="0.55",
            output_per_1m="2.19",
            reasoning_output_multiplier="5.0",
        ),
        "deepseek-flash": ModelPricing(
            model="deepseek-flash",
            input_cache_hit_per_1m="0.006",
            input_cache_miss_per_1m="0.30",
            output_per_1m="1.20",
        ),
        "deepseek-v4-pro": ModelPricing(
            model="deepseek-v4-pro",
            input_cache_hit_per_1m="0.044",
            input_cache_miss_per_1m="1.32",
            output_per_1m="3.96",
        ),
        "gpt-4o": ModelPricing(
            model="gpt-4o",
            input_cache_hit_per_1m="1.25",
            input_cache_miss_per_1m="2.50",
            output_per_1m="10.00",
        ),
        "gpt-4o-mini": ModelPricing(
            model="gpt-4o-mini",
            input_cache_hit_per_1m="0.075",
            input_cache_miss_per_1m="0.15",
            output_per_1m="0.60",
        ),
        "gemini-2.5-flash": ModelPricing(
            model="gemini-2.5-flash",
            input_cache_hit_per_1m="0.03",
            input_cache_miss_per_1m="0.30",
            output_per_1m="2.50",
        ),
        "claude-sonnet-4-5": _claude_rate("claude-sonnet-4-5", 3, 15),
        "claude-opus-4-5": _claude_rate("claude-opus-4-5", 5, 25),
        "claude-haiku-4-5": _claude_rate("claude-haiku-4-5", 1, 5),
    }
)
