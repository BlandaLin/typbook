"""Native Anthropic Messages transport with a cache breakpoint on the system text."""

import time
from collections.abc import Sequence
from dataclasses import asdict

import httpx

from typbook.domain.errors import TypbookError
from typbook.http_api import token_count
from typbook.translator.batcher import strip_thinking
from typbook.translator.client import (
    ChatHTTPClient,
    ChatMessage,
    LLMResponse,
    polish_vendor_key_env,
    resolve_route,
)

DEFAULT_MAX_TOKENS = 8192


class AnthropicClient(ChatHTTPClient):
    def __init__(
        self,
        *,
        base_url=None,
        api_key=None,
        transport=None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        timeout: float = 120.0,
        sleep=time.sleep,
        concurrency: int = 3,
        use_main_key_env: bool = True,
    ):
        if max_tokens < 1:
            raise ValueError("Max output tokens must be positive")
        provider, endpoint = resolve_route(
            provider="anthropic", base_url=base_url, use_env_base_url=use_main_key_env
        )
        native_key = polish_vendor_key_env(provider, endpoint)
        super().__init__(
            endpoint=endpoint,
            api_key=api_key,
            key_env=("TYPBOOK_API_KEY", "ANTHROPIC_API_KEY") if use_main_key_env
            else ((native_key,) if native_key else ()),
            key_header=lambda key: {"x-api-key": key},
            headers={"anthropic-version": "2023-06-01", "Content-Type": "application/json"},
            key_hint="Specify --api-key or configure TYPBOOK_API_KEY" if use_main_key_env
            else "Specify --polish-api-key or configure TYPBOOK_POLISH_API_KEY",
            transport=transport,
            timeout=timeout,
            sleep=sleep,
            concurrency=concurrency,
            abort_on_fatal=True,
        )
        self.max_tokens = max_tokens

    def chat(self, messages: Sequence[ChatMessage], *, model: str) -> LLMResponse:
        system = [message.content for message in messages if message.role == "system"]
        payload = {
            "model": model,
            "max_tokens": self.max_tokens,
            "messages": [asdict(message) for message in messages if message.role != "system"],
        }
        if system:
            payload["system"] = [{
                "type": "text",
                "text": "\n".join(system),
                "cache_control": {"type": "ephemeral"},
            }]
        return self._decode(self.post_chat(payload), model)

    @staticmethod
    def _decode(response: httpx.Response, model: str) -> LLMResponse:
        try:
            data = response.json()
            blocks = data["content"]
            if not isinstance(blocks, list):
                raise TypeError
            parts = [block["text"] for block in blocks if block["type"] == "text"]
            content = strip_thinking("".join(parts))
            usage = data.get("usage")
            miss = token_count(usage, "input_tokens") or 0
            hit = token_count(usage, "cache_read_input_tokens") or 0
            write = token_count(usage, "cache_creation_input_tokens") or 0
            output = token_count(usage, "output_tokens") or 0
            reported_model = data.get("model")
            if isinstance(reported_model, str) and reported_model.strip():
                model = reported_model
            return LLMResponse(content, model, miss + hit + write, hit, miss, output, cache_write_tokens=write)
        except (KeyError, TypeError, ValueError, RecursionError):
            raise TypbookError("Invalid Anthropic Messages response") from None
