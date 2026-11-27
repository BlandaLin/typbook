"""OpenAI-compatible vision requests, with no SDK or local OCR model."""

import time
from base64 import b64encode
from dataclasses import dataclass
from enum import StrEnum
from os import getenv
from typing import Protocol

import httpx

from typbook.domain.errors import TypbookError

DEFAULT_MODEL = "deepseek-ai/DeepSeek-OCR"
DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"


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


class OpenAIVisionOCRClient:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        prompt_style: PromptStyle | str = PromptStyle.DEEPSEEK_OCR,
        prompt: str | None = None,
        timeout: float = 90.0,
        concurrency: int = 3,
        transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
    ):
        if concurrency < 1:
            raise ValueError("OCR concurrency must be at least 1")
        self.model = model or getenv("TYPBOOK_OCR_MODEL") or DEFAULT_MODEL
        url = base_url or getenv("TYPBOOK_OCR_BASE_URL") or DEFAULT_BASE_URL
        key = (
            api_key
            or getenv("TYPBOOK_OCR_API_KEY")
            or getenv("SILICONFLOW_API_KEY")
            or getenv("OPENAI_API_KEY")
        )
        if not key or not key.strip():
            raise TypbookError("Specify --api-key or configure TYPBOOK_OCR_API_KEY")
        if not key.isascii() or any(char.isspace() or not char.isprintable() for char in key):
            raise TypbookError("OCR API key must be an ASCII token without spaces")
        try:
            endpoint = httpx.URL(url.rstrip("/") + "/")
        except httpx.InvalidURL:
            raise TypbookError("Invalid OCR base URL") from None
        if (
            endpoint.scheme not in {"http", "https"} or not endpoint.host
            or endpoint.userinfo or endpoint.query or endpoint.fragment
        ):
            raise TypbookError("Invalid OCR base URL")
        self.prompt = PROMPTS[PromptStyle(prompt_style)] if prompt is None else prompt
        self.sleep = sleep
        self.http = httpx.Client(
            base_url=endpoint,
            transport=transport,
            headers={"Authorization": f"Bearer {key}"},
            timeout=timeout,
            limits=httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency),
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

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
        for attempt in range(3):
            try:
                response = self.http.post("chat/completions", json=payload)
            except httpx.TimeoutException:
                if attempt == 2:
                    raise TypbookError("OCR request timed out after three attempts") from None
            except (httpx.RequestError, httpx.InvalidURL, UnicodeError, ValueError):
                raise TypbookError("Could not send OCR request") from None
            else:
                if response.is_success:
                    return self._decode(response)
                if attempt == 2 or not (response.status_code == 429 or response.is_server_error):
                    raise TypbookError(f"OCR request failed (HTTP {response.status_code})")
            self.sleep(0.5 * 2**attempt)
        raise AssertionError("unreachable")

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
