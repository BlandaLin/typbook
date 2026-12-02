"""HTTP clients and configuration for page OCR."""

import time
from base64 import b64encode
from dataclasses import dataclass
from enum import StrEnum
from os import environ, getenv
from typing import Protocol

import httpx

from typbook.domain.errors import TypbookError
from typbook.http_api import is_loopback, token_count
from typbook.ocr import routing
from typbook.ocr.routing import FatalOCRError, OCRApiStyle

__all__ = [
    "DEEPSEEK_BASE_URL", "DEFAULT_BASE_URL", "DEFAULT_MODEL", "DEFAULT_PURPOSE",
    "MISTRAL_BASE_URL", "MISTRAL_MODEL", "PROMPTS", "DeepSeekToolsOCRClient",
    "FatalOCRError", "MistralOCRClient", "OCRApiStyle", "OCRClient", "OCRConfig",
    "OCRPageResult", "OpenAIVisionOCRClient", "PromptStyle", "resolve_ocr_config",
]

DEFAULT_MODEL = "deepseek-ai/DeepSeek-OCR"
DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
MISTRAL_BASE_URL = "https://api.mistral.ai/v1"
MISTRAL_MODEL = "mistral-ocr-latest"
DEFAULT_PURPOSE = "rich_layout_recognition"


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
    pages_processed: int | None = None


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
        return str(routing.ocr_endpoint(self.base_url, self.api_style))

    def connect(
        self, *, api_key: str | None = None, prompt_style: PromptStyle = PromptStyle.DEEPSEEK_OCR,
        prompt: str | None = None, concurrency: int = 3, timeout: float = 120.0,
    ):
        if self.api_style == OCRApiStyle.DEEPSEEK_TOOLS:
            return DeepSeekToolsOCRClient(
                base_url=self.base_url, api_key=api_key, purpose=self.purpose,
                concurrency=concurrency, timeout=timeout,
            )
        if self.api_style == OCRApiStyle.MISTRAL_OCR:
            return MistralOCRClient(
                base_url=self.base_url, api_key=api_key, model=self.model,
                concurrency=concurrency, timeout=timeout,
            )
        return OpenAIVisionOCRClient(
            base_url=self.base_url, api_key=api_key, model=self.model,
            prompt_style=prompt_style, prompt=prompt, concurrency=concurrency, timeout=timeout,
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
        style = routing.infer_api_style(base_url, env_url, selected_model, environ)
    default_url = {
        OCRApiStyle.DEEPSEEK_TOOLS: DEEPSEEK_BASE_URL,
        OCRApiStyle.MISTRAL_OCR: MISTRAL_BASE_URL,
    }.get(style, DEFAULT_BASE_URL)
    default_model = MISTRAL_MODEL if style == OCRApiStyle.MISTRAL_OCR else DEFAULT_MODEL
    return OCRConfig(style, url or default_url, selected_model or default_model, purpose)


class OpenAIVisionOCRClient(routing.HTTPOCRClient):
    def __init__(
        self, *, base_url: str | None = None, api_key: str | None = None, model: str | None = None,
        prompt_style: PromptStyle | str = PromptStyle.DEEPSEEK_OCR, prompt: str | None = None,
        timeout: float = 120.0, concurrency: int = 3, transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
    ):
        self.model = model or getenv("TYPBOOK_OCR_MODEL") or DEFAULT_MODEL
        url = base_url or getenv("TYPBOOK_OCR_BASE_URL") or DEFAULT_BASE_URL
        endpoint = routing.ocr_endpoint(url, OCRApiStyle.OPENAI_VISION)
        key = api_key
        if not key and not is_loopback(endpoint.host):
            key = getenv("TYPBOOK_OCR_API_KEY") or getenv("SILICONFLOW_API_KEY") or getenv("OPENAI_API_KEY")
        self.prompt = PROMPTS[PromptStyle(prompt_style)] if prompt is None else prompt
        super().__init__(
            endpoint=endpoint, api_key=key, timeout=timeout,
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
            usage = data.get("usage")
            if not isinstance(markdown, str) or not isinstance(model, str):
                raise TypeError
            return OCRPageResult(
                markdown, model, token_count(usage, "prompt_tokens", "input_tokens") or 0,
                token_count(usage, "completion_tokens", "output_tokens") or 0,
            )
        except (IndexError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise TypbookError("Invalid OCR response") from None


class MistralOCRClient(routing.HTTPOCRClient, OCRClient):
    def __init__(
        self, *, base_url: str | None = None, api_key: str | None = None, model: str | None = None,
        timeout: float = 120.0, concurrency: int = 3, transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
    ):
        self.model = model or getenv("TYPBOOK_OCR_MODEL") or MISTRAL_MODEL
        url = base_url or getenv("TYPBOOK_OCR_BASE_URL") or MISTRAL_BASE_URL
        endpoint = routing.ocr_endpoint(url, OCRApiStyle.MISTRAL_OCR)
        key = api_key
        if not key and not is_loopback(endpoint.host):
            key = getenv("TYPBOOK_OCR_API_KEY") or getenv("MISTRAL_API_KEY")
        super().__init__(
            endpoint=endpoint, api_key=key, timeout=timeout,
            concurrency=concurrency, transport=transport, sleep=sleep, abort_on_fatal=True,
        )

    def recognize(self, jpeg_bytes: bytes) -> OCRPageResult:
        image = "data:image/jpeg;base64," + b64encode(jpeg_bytes).decode("ascii")
        response = self._post(json={
            "model": self.model, "document": {"type": "image_url", "image_url": image},
        })
        try:
            data = response.json()
            pages = data["pages"]
            model = data.get("model") or self.model
            if not isinstance(pages, list) or not pages or not isinstance(model, str):
                raise TypeError
            if all(isinstance(page, dict) and type(page.get("index")) is int for page in pages):
                pages = sorted(pages, key=lambda page: page["index"])
            markdown = "\n\n".join(page["markdown"] for page in pages)
            usage = data.get("usage_info")
        except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
            raise TypbookError("Invalid Mistral OCR response") from None
        return OCRPageResult(
            markdown, model, token_count(usage, "input_tokens") or 0,
            token_count(usage, "output_tokens") or 0, token_count(usage, "pages_processed"),
        )


def _ocr_text(value: object) -> str:
    if isinstance(value, str):
        return value if value.strip() else ""
    if isinstance(value, list):
        return "\n\n".join(filter(None, map(_ocr_text, value)))
    if isinstance(value, dict):
        pages = value.get("pages")
        if isinstance(pages, list):
            if all(isinstance(page, dict) and type(page.get("index")) is int for page in pages):
                pages = sorted(pages, key=lambda page: page["index"])
            if text := _ocr_text(pages):
                return text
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


class DeepSeekToolsOCRClient(routing.HTTPOCRClient, OCRClient):
    def __init__(
        self, *, base_url: str | None = None, api_key: str | None = None, purpose: str = DEFAULT_PURPOSE,
        timeout: float = 120.0, concurrency: int = 3, transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
    ):
        url = base_url or getenv("TYPBOOK_OCR_BASE_URL") or DEEPSEEK_BASE_URL
        endpoint = routing.ocr_endpoint(url, OCRApiStyle.DEEPSEEK_TOOLS)
        key = api_key
        if not key and not is_loopback(endpoint.host):
            key = getenv("TYPBOOK_OCR_API_KEY") or getenv("DEEPSEEK_API_KEY")
        self.purpose = purpose
        super().__init__(
            endpoint=endpoint, api_key=key, timeout=timeout,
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
            raise TypbookError(
                f"DeepSeek OCR response contains no text: {self.redactor.response_detail(response)}"
            )
        data = payload if isinstance(payload, dict) else {}
        usage = data.get("usage")
        model = data.get("model")
        return OCRPageResult(
            markdown, model if isinstance(model, str) and model else OCRApiStyle.DEEPSEEK_TOOLS.value,
            token_count(usage, "prompt_tokens", "input_tokens") or 0,
            token_count(usage, "completion_tokens", "output_tokens") or 0,
        )
