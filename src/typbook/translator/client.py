"""Minimal synchronous chat completions transport."""

import logging
import os
import re
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from threading import Lock
from typing import Literal, Protocol

import httpx

from typbook.domain.errors import TypbookError
from typbook.http_api import Redactor, is_loopback, token_count

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
_CHAT_PATH = b"/chat/completions"
_MESSAGES_PATH = b"/v1/messages"
_FATAL_STATUSES = {401, 403, 404}
_OPENAI_REASONING_MODEL = re.compile(r"(?:o[134]|gpt-[56])(?:[.-]|$)", re.IGNORECASE)
_LOG = logging.getLogger(__name__)


class FatalLLMError(RuntimeError):
    """The chat endpoint or its credentials need attention before another request."""

    def __init__(self, status_code: int | None, endpoint: str, detail: str):
        self.status_code = status_code
        self.endpoint = endpoint
        self.detail = detail
        status = f"HTTP {status_code}" if status_code is not None else "fatal error"
        super().__init__(f"Chat request failed ({status}): {detail}")


def _http_base_url(base_url: str) -> httpx.URL:
    try:
        url = httpx.URL(base_url)
    except httpx.InvalidURL:
        raise TypbookError("Invalid chat base URL") from None
    if (
        url.scheme not in {"http", "https"} or not url.host
        or url.userinfo or "?" in base_url or "#" in base_url
    ):
        raise TypbookError("Invalid chat base URL")
    return url.copy_with(raw_path=url.raw_path.rstrip(b"/"))


def _chat_endpoint(base_url: str) -> httpx.URL:
    url = _http_base_url(base_url)
    path = url.raw_path.rstrip(b"/")
    if path.endswith(_CHAT_PATH):
        return url.copy_with(raw_path=path)
    if not path and (is_loopback(url.host) or url.host == "api.openai.com"):
        path = b"/v1"
    return url.copy_with(raw_path=path + _CHAT_PATH)


def anthropic_endpoint(base_url: str) -> httpx.URL:
    url = _http_base_url(base_url)
    path = url.raw_path.rstrip(b"/")
    if path.endswith(_MESSAGES_PATH):
        return url
    suffix = b"/messages" if path.endswith(b"/v1") else _MESSAGES_PATH
    return url.copy_with(raw_path=path + suffix)


class TranslationProvider(StrEnum):
    AUTO = "auto"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"


def resolve_route(
    *, provider=TranslationProvider.AUTO, base_url=None, fast_model="", smart_model="",
    use_env_base_url=True,
) -> tuple[TranslationProvider, httpx.URL]:
    provider = TranslationProvider(provider)
    custom_url = base_url or (os.getenv("TYPBOOK_BASE_URL") if use_env_base_url else None)
    if provider == TranslationProvider.AUTO:
        if custom_url:
            url = _http_base_url(custom_url)
            host = url.host.lower().rstrip(".")
            use_anthropic = (
                host == "anthropic.com" or host.endswith(".anthropic.com")
                or url.raw_path.endswith(_MESSAGES_PATH)
            )
        else:
            use_anthropic = any(m.lower().startswith("claude-") for m in (fast_model, smart_model))
        provider = TranslationProvider.ANTHROPIC if use_anthropic else TranslationProvider.OPENAI
    if provider == TranslationProvider.ANTHROPIC:
        return provider, anthropic_endpoint(custom_url or DEFAULT_ANTHROPIC_BASE_URL)
    return provider, _chat_endpoint(custom_url or DEFAULT_BASE_URL)


def polish_vendor_key_env(provider, endpoint) -> str | None:
    if endpoint.scheme != "https" or endpoint.port is not None:
        return None
    return {
        ("anthropic", "api.anthropic.com"): "ANTHROPIC_API_KEY",
        ("openai", "api.openai.com"): "OPENAI_API_KEY",
        ("openai", "api.deepseek.com"): "DEEPSEEK_API_KEY",
    }.get((provider, endpoint.host))


def openai_reasoning_model(model):
    return bool(_OPENAI_REASONING_MODEL.match(model))


def _reasoning_effort(endpoint, model, reasoning):
    # Model names on an OpenAI-compatible proxy do not establish its capabilities.
    if (
        reasoning == "default"
        or endpoint.scheme != "https"
        or endpoint.host != "api.openai.com"
        or endpoint.port is not None
        or endpoint.path != "/v1/chat/completions"
        or not openai_reasoning_model(model)
    ):
        return None
    name = model.lower()
    if name.startswith(("o1-mini", "o1-preview")) or "-pro" in name or "-chat" in name:
        return None
    if reasoning == "off":
        if name.startswith(("gpt-5.1", "gpt-5.2", "gpt-5.3", "gpt-5.4")):
            return "none"
        if name == "gpt-5" or name.startswith("gpt-5-"):
            return "minimal"
    return "low"


@dataclass(frozen=True)
class ChatMessage:
    role: Literal["system", "user"]
    content: str


@dataclass(frozen=True)
class LLMResponse:
    """Input tokens include uncached input and both cache categories."""

    content: str
    model: str
    input_tokens: int
    cache_hit_tokens: int
    cache_miss_tokens: int
    output_tokens: int
    reasoning_tokens: int = 0
    cache_write_tokens: int = 0


class LLMClient(Protocol):
    def chat(self, messages: Sequence[ChatMessage], *, model: str) -> LLMResponse: ...


class ChatHTTPClient:
    """Share one thread-safe HTTP connection pool across translation workers."""

    def __init__(
        self,
        *,
        endpoint,
        api_key,
        key_env,
        key_header,
        headers,
        key_hint,
        transport,
        timeout,
        sleep,
        concurrency,
        abort_on_fatal=False,
    ):
        if concurrency < 1:
            raise ValueError("Concurrency must be positive")
        self.endpoint = endpoint
        local = is_loopback(endpoint.host)
        key = api_key
        if not local:
            for name in key_env:
                if key:
                    break
                key = os.getenv(name)
        if not key or not key.strip():
            key = None
        if not key and not local:
            raise TypbookError(key_hint)
        if key and (not key.isascii() or any(c.isspace() or not c.isprintable() for c in key)):
            raise TypbookError("Chat API key must be an ASCII token without spaces")
        self.redactor = Redactor(key)
        if key:
            headers = {**headers, **key_header(key)}
        self.http = httpx.Client(
            transport=transport, trust_env=not local, headers=headers,
            timeout=timeout,
            limits=httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency),
        )
        self.sleep = sleep
        self._fatal_lock = Lock() if abort_on_fatal else None
        self._fatal: tuple[int, str, str] | None = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

    def post_chat(self, payload):
        for attempt in range(3):
            if self._fatal is not None:
                raise FatalLLMError(*self._fatal)
            try:
                response = self.http.post(self.endpoint, json=payload)
            except httpx.TimeoutException:
                if attempt == 2:
                    raise TypbookError("Chat request timed out after three attempts") from None
            except (httpx.RequestError, httpx.InvalidURL, UnicodeError, ValueError):
                raise TypbookError("Could not send chat request") from None
            else:
                if response.is_success:
                    return response
                status = response.status_code
                detail = self.redactor.response_detail(response)
                if status in _FATAL_STATUSES:
                    failure = (status, self.redactor.text(str(self.endpoint)), detail)
                    if self._fatal_lock is not None:
                        with self._fatal_lock:
                            if self._fatal is None:
                                self._fatal = failure
                    raise FatalLLMError(*failure)
                if attempt == 2 or not (status == 429 or response.is_server_error):
                    raise TypbookError(f"Chat request failed (HTTP {status}): {detail}")
                _LOG.warning("Retrying chat request after HTTP %d: %s", status, detail)
            self.sleep(0.5 * 2**attempt)
        raise AssertionError("unreachable")


class OpenAICompatibleClient(ChatHTTPClient):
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
        use_main_key_env: bool = True,
    ):
        endpoint = _chat_endpoint(base_url or (
            os.getenv("TYPBOOK_BASE_URL") if use_main_key_env else None
        ) or DEFAULT_BASE_URL)
        native_key = polish_vendor_key_env(TranslationProvider.OPENAI, endpoint)
        super().__init__(
            endpoint=endpoint,
            api_key=api_key,
            key_env=("TYPBOOK_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY") if use_main_key_env
            else ((native_key,) if native_key else ()),
            key_header=lambda key: {"Authorization": f"Bearer {key}"},
            headers={},
            key_hint="Specify --api-key or configure TYPBOOK_API_KEY" if use_main_key_env
            else "Specify --polish-api-key or configure TYPBOOK_POLISH_API_KEY",
            transport=transport,
            timeout=timeout,
            sleep=sleep,
            concurrency=concurrency,
            abort_on_fatal=True,
        )
        self.temperature = temperature

    def chat(self, messages: Sequence[ChatMessage], *, model: str) -> LLMResponse:
        return self._chat(messages, model, "default")

    def chat_polish(self, messages: Sequence[ChatMessage], *, model: str, reasoning) -> LLMResponse:
        return self._chat(messages, model, reasoning)

    def _chat(self, messages, model, reasoning):
        payload = {"model": model, "messages": [asdict(message) for message in messages]}
        effort = _reasoning_effort(self.endpoint, model, reasoning)
        if effort is not None:
            payload["reasoning_effort"] = effort
        if (
            self.temperature is not None
            and "reasoner" not in model.lower()
            and not openai_reasoning_model(model)
        ):
            payload["temperature"] = self.temperature
        return self._decode(self.post_chat(payload), model)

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
