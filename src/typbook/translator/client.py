"""Minimal synchronous chat completions transport."""

import logging
import os
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Literal, Protocol

import httpx

from typbook.domain.errors import TypbookError
from typbook.http_api import Redactor, is_loopback, token_count

DEFAULT_BASE_URL = "https://api.deepseek.com"
_CHAT_PATH = b"/chat/completions"
_FATAL_STATUSES = {401, 403, 404}
_LOG = logging.getLogger(__name__)


class FatalLLMError(RuntimeError):
    """The chat endpoint or its credentials need attention before another request."""

    def __init__(self, status_code: int | None, endpoint: str, detail: str):
        self.status_code = status_code
        self.endpoint = endpoint
        self.detail = detail
        status = f"HTTP {status_code}" if status_code is not None else "fatal error"
        super().__init__(f"Chat request failed ({status}): {detail}")


def _chat_endpoint(base_url: str) -> httpx.URL:
    try:
        url = httpx.URL(base_url)
    except httpx.InvalidURL:
        raise TypbookError("Invalid chat base URL") from None
    if (
        url.scheme not in {"http", "https"} or not url.host
        or url.userinfo or "?" in base_url or "#" in base_url
    ):
        raise TypbookError("Invalid chat base URL")
    path = url.raw_path.rstrip(b"/")
    if path.endswith(_CHAT_PATH):
        return url.copy_with(raw_path=path)
    if not path and is_loopback(url.host):
        path = b"/v1"
    return url.copy_with(raw_path=path + _CHAT_PATH)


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
        timeout: float = 120.0,
        sleep=time.sleep,
        concurrency: int = 3,
    ):
        if concurrency < 1:
            raise ValueError("Concurrency must be positive")
        self.endpoint = _chat_endpoint(base_url or os.getenv("TYPBOOK_BASE_URL") or DEFAULT_BASE_URL)
        local = is_loopback(self.endpoint.host)
        key = api_key
        if not key and not local:
            key = os.getenv("TYPBOOK_API_KEY") or os.getenv("DEEPSEEK_API_KEY") or os.getenv("OPENAI_API_KEY")
        if not key or not key.strip():
            key = None
        if not key and not local:
            raise TypbookError("Specify --api-key or configure TYPBOOK_API_KEY")
        if key and (not key.isascii() or any(c.isspace() or not c.isprintable() for c in key)):
            raise TypbookError("Chat API key must be an ASCII token without spaces")
        self.redactor = Redactor(key)
        self.http = httpx.Client(
            transport=transport, trust_env=not local,
            headers={"Authorization": f"Bearer {key}"} if key else {},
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
                response = self.http.post(self.endpoint, json=payload)
            except httpx.TimeoutException:
                if attempt == 2:
                    raise TypbookError("Chat request timed out after three attempts") from None
            except (httpx.RequestError, httpx.InvalidURL, UnicodeError, ValueError):
                raise TypbookError("Could not send chat request") from None
            else:
                if response.is_success:
                    return self._decode(response, model)
                status = response.status_code
                detail = self.redactor.response_detail(response)
                if status in _FATAL_STATUSES:
                    raise FatalLLMError(status, self.redactor.text(str(self.endpoint)), detail)
                if attempt == 2 or not (status == 429 or response.is_server_error):
                    raise TypbookError(f"Chat request failed (HTTP {status}): {detail}")
                _LOG.warning("Retrying chat request after HTTP %d: %s", status, detail)
            self.sleep(0.5 * 2**attempt)
        raise AssertionError("unreachable")

    @staticmethod
    def _decode(response, model):
        try:
            data = response.json()
            usage = data.get("usage")
            if not isinstance(usage, dict):
                usage = {}
            inputs = token_count(usage, "prompt_tokens", "input_tokens") or 0
            outputs = token_count(usage, "completion_tokens", "output_tokens") or 0
            hit = token_count(usage, "prompt_cache_hit_tokens")
            miss = token_count(usage, "prompt_cache_miss_tokens")
            if hit is None:
                hit = token_count(usage.get("prompt_tokens_details"), "cached_tokens")
            if hit is None:
                hit = max(0, inputs - miss) if miss is not None else 0
            if miss is None:
                miss = max(0, inputs - hit)
            reasoning = token_count(usage.get("completion_tokens_details"), "reasoning_tokens") or 0
            content = data["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise TypeError
            reported_model = data.get("model")
            if isinstance(reported_model, str) and reported_model.strip():
                model = reported_model
            return LLMResponse(content, model, inputs, hit, miss, outputs, reasoning)
        except (IndexError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise TypbookError("Invalid chat response") from None
