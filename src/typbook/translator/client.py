"""Minimal synchronous chat completions transport."""

import os
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Literal, Protocol

import httpx

from typbook.domain.errors import TypbookError

DEFAULT_BASE_URL = "https://api.deepseek.com"


@dataclass(frozen=True)
class ChatMessage:
    role: Literal["system", "user"]
    content: str


@dataclass(frozen=True)
class LLMResponse:
    content: str
    model: str
    input_tokens: int
    cache_hit_tokens: int
    cache_miss_tokens: int
    output_tokens: int
    reasoning_tokens: int = 0


class LLMClient(Protocol):
    def chat(self, messages: Sequence[ChatMessage], *, model: str) -> LLMResponse: ...


class OpenAICompatibleClient:
    """Share one thread-safe HTTP connection pool across translation workers."""

    def __init__(
        self,
        *,
        base_url=None,
        api_key=None,
        transport=None,
        temperature=0.2,
        timeout=90.0,
        sleep=time.sleep,
        concurrency: int = 3,
    ):
        if concurrency < 1:
            raise ValueError("Concurrency must be positive")
        key = (
            api_key
            or os.getenv("TYPBOOK_API_KEY")
            or os.getenv("DEEPSEEK_API_KEY")
            or os.getenv("OPENAI_API_KEY")
        )
        if not key:
            raise TypbookError("Specify --api-key or configure TYPBOOK_API_KEY")
        url = base_url or os.getenv("TYPBOOK_BASE_URL") or DEFAULT_BASE_URL
        self.http = httpx.Client(
            base_url=url.rstrip("/") + "/",
            transport=transport,
            headers={"Authorization": f"Bearer {key}"},
            timeout=timeout,
            limits=httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency),
        )
        self.temperature = temperature
        self.sleep = sleep

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

    def chat(self, messages: Sequence[ChatMessage], *, model: str) -> LLMResponse:
        payload = {"model": model, "messages": [asdict(message) for message in messages]}
        if (
            self.temperature is not None
            and "reasoner" not in model.lower()
            and not model.lower().startswith(("o1", "o3", "o4"))
        ):
            payload["temperature"] = self.temperature
        for attempt in range(3):
            try:
                response = self.http.post("chat/completions", json=payload)
            except httpx.TimeoutException:
                if attempt == 2:
                    raise TypbookError("Chat request timed out after three attempts") from None
            except httpx.RequestError:
                raise TypbookError("Could not send chat request") from None
            else:
                if response.is_success:
                    return self._decode(response, model)
                if attempt == 2 or not (response.status_code == 429 or response.is_server_error):
                    raise TypbookError(f"Chat request failed (HTTP {response.status_code})")
            self.sleep(0.5 * 2**attempt)
        raise AssertionError("unreachable")

    @staticmethod
    def _decode(response, model):
        try:
            data = response.json()
            usage = data["usage"]
            inputs = int(usage["prompt_tokens"])
            nested = usage.get("prompt_tokens_details") or {}
            fallback_hit = inputs - int(usage.get("prompt_cache_miss_tokens", inputs))
            hit = int(
                usage.get("prompt_cache_hit_tokens", nested.get("cached_tokens", fallback_hit))
            )
            miss = int(usage.get("prompt_cache_miss_tokens", inputs - hit))
            outputs = int(usage["completion_tokens"])
            reasoning = int(
                (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
            )
            content = data["choices"][0]["message"]["content"]
            if not isinstance(content, str) or min(hit, miss, inputs, outputs, reasoning) < 0:
                raise ValueError
            return LLMResponse(
                content, data.get("model") or model, inputs, hit, miss, outputs, reasoning
            )
        except (IndexError, KeyError, TypeError, ValueError, AttributeError):
            raise TypbookError("Invalid chat response or missing token usage") from None
