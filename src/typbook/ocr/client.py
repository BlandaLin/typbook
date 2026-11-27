"""HTTP clients and configuration for page OCR."""

import json
import time
from base64 import b64encode
from dataclasses import dataclass
from enum import StrEnum
from os import environ, getenv
from typing import Protocol
from urllib.parse import quote

import httpx

from typbook.domain.errors import TypbookError

DEFAULT_MODEL = "deepseek-ai/DeepSeek-OCR"
DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_PURPOSE = "rich_layout_recognition"
_TOOLS_PATH = "/tools/ocr"
_FATAL_STATUSES = {401, 403, 404}


class OCRApiStyle(StrEnum):
    AUTO = "auto"
    DEEPSEEK_TOOLS = "deepseek-tools"
    OPENAI_VISION = "openai-vision"


class FatalOCRError(RuntimeError):
    """The credentials or endpoint need attention before another page is sent."""

    def __init__(self, status_code: int | None, endpoint: str, detail: str):
        self.status_code = status_code
        self.endpoint = endpoint
        self.detail = detail
        status = f"HTTP {status_code}" if status_code is not None else "fatal error"
        super().__init__(f"OCR request failed ({status}): {detail}")


class PromptStyle(StrEnum):
    DEEPSEEK_OCR = "deepseek-ocr"
    GENERIC = "generic"


PROMPTS = {
    PromptStyle.DEEPSEEK_OCR: "<|grounding|>Convert the document to markdown.",
    PromptStyle.GENERIC: (
        "Transcribe this scanned page faithfully to Markdown in reading order. "
        "Preserve headings, paragraphs, lists, quotations, tables, captions, notes, and formulas. "
        "Use [^n] consistently for superscript footnote references in the text. "
        "Keep the > marker at the start of each line of a block quotation, including when it "
        "continues from the previous page. "
        "Omit running headers, footers, and standalone page numbers. Do not invent, summarize, "
        "translate, or omit any other legible text. Return only the transcribed Markdown."
    ),
}


@dataclass(frozen=True)
class OCRPageResult:
    raw_markdown: str
    model: str
    input_tokens: int
    output_tokens: int


class OCRClient(Protocol):
    """Recognize page images. Concurrent runs share one client across requests."""

    def recognize(self, jpeg_bytes: bytes) -> OCRPageResult: ...


@dataclass(frozen=True)
class OCRConfig:
    api_style: OCRApiStyle
    base_url: str
    model: str
    purpose: str

    @property
    def endpoint(self) -> str:
        return str(_ocr_endpoint(self.base_url, self.api_style))

    def connect(
        self, *, api_key: str | None = None, prompt_style: PromptStyle = PromptStyle.DEEPSEEK_OCR,
        prompt: str | None = None, concurrency: int = 3,
    ):
        if self.api_style == OCRApiStyle.DEEPSEEK_TOOLS:
            return DeepSeekToolsOCRClient(
                base_url=self.base_url, api_key=api_key, purpose=self.purpose, concurrency=concurrency,
            )
        return OpenAIVisionOCRClient(
            base_url=self.base_url, api_key=api_key, model=self.model,
            prompt_style=prompt_style, prompt=prompt, concurrency=concurrency,
        )


def resolve_ocr_config(
    *, api_style: OCRApiStyle | str | None = None, base_url: str | None = None,
    model: str | None = None, purpose: str = DEFAULT_PURPOSE,
) -> OCRConfig:
    style = OCRApiStyle(api_style or getenv("TYPBOOK_OCR_API_STYLE") or OCRApiStyle.AUTO)
    env_url = getenv("TYPBOOK_OCR_BASE_URL")
    url = base_url or env_url
    selected_model = model or getenv("TYPBOOK_OCR_MODEL")
    if style == OCRApiStyle.AUTO:
        style = OCRApiStyle.OPENAI_VISION
        if url and _TOOLS_PATH in url:
            style = OCRApiStyle.DEEPSEEK_TOOLS
        elif base_url is None and env_url is None:
            names = set(environ)  # Routing only needs to know whether credentials are configured.
            ocr_model = selected_model is None or "ocr" in selected_model.rsplit("/", 1)[-1].lower()
            if ocr_model and "DEEPSEEK_API_KEY" in names and not names.intersection(
                {"TYPBOOK_OCR_API_KEY", "SILICONFLOW_API_KEY"}
            ):
                style = OCRApiStyle.DEEPSEEK_TOOLS
    default_url = DEEPSEEK_BASE_URL if style == OCRApiStyle.DEEPSEEK_TOOLS else DEFAULT_BASE_URL
    return OCRConfig(style, url or default_url, selected_model or DEFAULT_MODEL, purpose)


def _ocr_endpoint(base_url: str, style: OCRApiStyle) -> httpx.URL:
    try:
        url = httpx.URL(base_url.rstrip("/"))
    except httpx.InvalidURL:
        raise TypbookError("Invalid OCR base URL") from None
    if (
        url.scheme not in {"http", "https"} or not url.host
        or url.userinfo or "?" in base_url or "#" in base_url
    ):
        raise TypbookError("Invalid OCR base URL")
    path = url.path.rstrip("/")
    if style == OCRApiStyle.DEEPSEEK_TOOLS:
        if _TOOLS_PATH in path:
            return url
        suffix = _TOOLS_PATH
    else:
        suffix = "/chat/completions"
    return url.copy_with(raw_path=url.raw_path.rstrip(b"/") + suffix.encode("ascii"))


class _HTTPOCRClient:
    def __init__(
        self, *, endpoint: httpx.URL, api_key: str | None, timeout: float, concurrency: int,
        transport: httpx.BaseTransport | None, sleep,
    ):
        if concurrency < 1:
            raise ValueError("OCR concurrency must be at least 1")
        if not api_key or not api_key.strip():
            raise TypbookError("Specify --api-key or configure TYPBOOK_OCR_API_KEY")
        if not api_key.isascii() or any(c.isspace() or not c.isprintable() for c in api_key):
            raise TypbookError("OCR API key must be an ASCII token without spaces")
        self.endpoint = endpoint
        self._secret_forms = sorted(
            {api_key, json.dumps(api_key)[1:-1], quote(api_key, safe="")}, key=len, reverse=True,
        )
        self.sleep = sleep
        self.http = httpx.Client(
            transport=transport,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            limits=httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency),
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

    def _safe_text(self, value: str) -> str:
        for secret in self._secret_forms:
            value = value.replace(secret, "[redacted]")
        return " ".join("".join(c if c.isprintable() else " " for c in value).split())

    def _detail(self, response: httpx.Response) -> str:
        detail = response.text
        try:
            data = response.json()
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(data, dict):
                error = data.get("error")
                for item in (error, data):
                    if isinstance(item, dict):
                        message = item.get("message") or item.get("detail") or item.get("msg")
                    else:
                        message = item
                    if isinstance(message, str) and message.strip():
                        detail = message
                        break
        summary = self._safe_text(detail)
        return (summary[:300] + ("…" if len(summary) > 300 else "")) or "No response body"

    def _post(self, **kwargs) -> httpx.Response:
        for attempt in range(3):
            try:
                response = self.http.post(self.endpoint, **kwargs)
            except httpx.TimeoutException:
                if attempt == 2:
                    raise TypbookError("OCR request timed out after three attempts") from None
            except (httpx.RequestError, httpx.InvalidURL, UnicodeError, ValueError):
                raise TypbookError("Could not send OCR request") from None
            else:
                if response.is_success:
                    return response
                if response.status_code in _FATAL_STATUSES:
                    raise FatalOCRError(
                        response.status_code, self._safe_text(str(self.endpoint)), self._detail(response),
                    )
                if attempt == 2 or not (response.status_code == 429 or response.is_server_error):
                    raise TypbookError(
                        f"OCR request failed (HTTP {response.status_code}): {self._detail(response)}"
                    )
            self.sleep(0.5 * 2**attempt)
        raise AssertionError("unreachable")


class OpenAIVisionOCRClient(_HTTPOCRClient):
    def __init__(
        self, *, base_url: str | None = None, api_key: str | None = None, model: str | None = None,
        prompt_style: PromptStyle | str = PromptStyle.DEEPSEEK_OCR, prompt: str | None = None,
        timeout: float = 90.0, concurrency: int = 3, transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
    ):
        self.model = model or getenv("TYPBOOK_OCR_MODEL") or DEFAULT_MODEL
        url = base_url or getenv("TYPBOOK_OCR_BASE_URL") or DEFAULT_BASE_URL
        key = (
            api_key or getenv("TYPBOOK_OCR_API_KEY") or getenv("SILICONFLOW_API_KEY")
            or getenv("OPENAI_API_KEY")
        )
        self.prompt = PROMPTS[PromptStyle(prompt_style)] if prompt is None else prompt
        super().__init__(
            endpoint=_ocr_endpoint(url, OCRApiStyle.OPENAI_VISION), api_key=key, timeout=timeout,
            concurrency=concurrency, transport=transport, sleep=sleep,
        )

    def recognize(self, jpeg_bytes: bytes) -> OCRPageResult:
        image = "data:image/jpeg;base64," + b64encode(jpeg_bytes).decode("ascii")
        payload = {
            "model": self.model,
            "messages": [
                {"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": image}},
                    {"type": "text", "text": self.prompt},
                ]},
            ],
        }
        return self._decode(self._post(json=payload))

    def _decode(self, response: httpx.Response) -> OCRPageResult:
        try:
            data = response.json()
            markdown = data["choices"][0]["message"]["content"]
            model = data.get("model") or self.model
            usage = data["usage"]
            inputs, outputs = usage["prompt_tokens"], usage["completion_tokens"]
            if not isinstance(markdown, str) or not isinstance(model, str):
                raise TypeError
            if any(type(count) is not int for count in (inputs, outputs)):
                raise TypeError
            if min(inputs, outputs) < 0:
                raise ValueError
            return OCRPageResult(markdown, model, inputs, outputs)
        except (IndexError, KeyError, TypeError, ValueError, AttributeError):
            raise TypbookError("Invalid OCR response or missing token usage") from None


def _ocr_text(value: object) -> str:
    if isinstance(value, str):
        return value if value.strip() else ""
    if isinstance(value, list):
        return "\n\n".join(filter(None, map(_ocr_text, value)))
    if isinstance(value, dict):
        for key in ("markdown", "text", "content", "data", "result", "blocks"):
            text = _ocr_text(value.get(key))
            if text:
                return text
        choices = value.get("choices")
        if isinstance(choices, list) and choices:
            choice = choices[0]
            if isinstance(choice, dict):
                return _ocr_text(choice.get("message")) or _ocr_text(choice)
    return ""


def _usage_count(usage: dict, *names: str) -> int:
    for name in names:
        count = usage.get(name)
        if type(count) is int and count >= 0:
            return count
    return 0


class DeepSeekToolsOCRClient(_HTTPOCRClient, OCRClient):
    def __init__(
        self, *, base_url: str | None = None, api_key: str | None = None, purpose: str = DEFAULT_PURPOSE,
        timeout: float = 90.0, concurrency: int = 3, transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
    ):
        url = base_url or getenv("TYPBOOK_OCR_BASE_URL") or DEEPSEEK_BASE_URL
        key = api_key or getenv("TYPBOOK_OCR_API_KEY") or getenv("DEEPSEEK_API_KEY")
        self.purpose = purpose
        super().__init__(
            endpoint=_ocr_endpoint(url, OCRApiStyle.DEEPSEEK_TOOLS), api_key=key, timeout=timeout,
            concurrency=concurrency, transport=transport, sleep=sleep,
        )

    def recognize(self, jpeg_bytes: bytes, page_num: int = 1) -> OCRPageResult:
        response = self._post(
            files={"file": (f"page_{page_num}.jpg", jpeg_bytes, "image/jpeg")},
            data={"purpose": self.purpose},
        )
        try:
            payload = response.json()
            markdown = _ocr_text(payload)
        except (ValueError, RecursionError):
            markdown = ""
        if not markdown:
            raise TypbookError(f"DeepSeek OCR response contains no text: {self._detail(response)}")
        data = payload if isinstance(payload, dict) else {}
        usage = data.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        model = data.get("model")
        return OCRPageResult(
            markdown, model if isinstance(model, str) and model else OCRApiStyle.DEEPSEEK_TOOLS.value,
            _usage_count(usage, "prompt_tokens", "input_tokens"),
            _usage_count(usage, "completion_tokens", "output_tokens"),
        )
