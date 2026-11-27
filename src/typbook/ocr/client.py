"""HTTP clients and configuration for page OCR."""

import time
from base64 import b64encode
from dataclasses import dataclass
from enum import StrEnum
from os import environ, getenv
from typing import Protocol

import httpx

from typbook.domain.errors import TypbookError
from typbook.http_api import Redactor, is_loopback, token_count

DEFAULT_MODEL = "deepseek-ai/DeepSeek-OCR"
DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
MISTRAL_BASE_URL = "https://api.mistral.ai/v1"
MISTRAL_MODEL = "mistral-ocr-latest"
DEFAULT_PURPOSE = "rich_layout_recognition"
_TOOLS_PATH = "/tools/ocr"
_FATAL_STATUSES = {401, 403, 404}


class OCRApiStyle(StrEnum):
    AUTO = "auto"
    DEEPSEEK_TOOLS = "deepseek-tools"
    OPENAI_VISION = "openai-vision"
    MISTRAL_OCR = "mistral-ocr"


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
        return str(_ocr_endpoint(self.base_url, self.api_style))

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
        style = OCRApiStyle.OPENAI_VISION
        host = _parse_ocr_url(url).host.rstrip(".") if url else ""
        if (
            host == "mistral.ai" or host.endswith(".mistral.ai")
            or (selected_model or "").lower().startswith("mistral-ocr")
        ):
            style = OCRApiStyle.MISTRAL_OCR
        elif url and _TOOLS_PATH in url:
            style = OCRApiStyle.DEEPSEEK_TOOLS
        elif base_url is None and env_url is None:
            names = set(environ)  # Routing only needs to know whether credentials are configured.
            ocr_model = selected_model is None or "ocr" in selected_model.rsplit("/", 1)[-1].lower()
            if ocr_model and "DEEPSEEK_API_KEY" in names and not names.intersection(
                {"TYPBOOK_OCR_API_KEY", "SILICONFLOW_API_KEY"}
            ):
                style = OCRApiStyle.DEEPSEEK_TOOLS
    default_url = {
        OCRApiStyle.DEEPSEEK_TOOLS: DEEPSEEK_BASE_URL,
        OCRApiStyle.MISTRAL_OCR: MISTRAL_BASE_URL,
    }.get(style, DEFAULT_BASE_URL)
    default_model = MISTRAL_MODEL if style == OCRApiStyle.MISTRAL_OCR else DEFAULT_MODEL
    return OCRConfig(style, url or default_url, selected_model or default_model, purpose)


def _parse_ocr_url(base_url: str) -> httpx.URL:
    try:
        url = httpx.URL(base_url.rstrip("/"))
    except httpx.InvalidURL:
        raise TypbookError("Invalid OCR base URL") from None
    if (
        url.scheme not in {"http", "https"} or not url.host
        or url.userinfo or "?" in base_url or "#" in base_url
    ):
        raise TypbookError("Invalid OCR base URL")
    return url


def _ocr_endpoint(base_url: str, style: OCRApiStyle) -> httpx.URL:
    url = _parse_ocr_url(base_url)
    suffix = {
        OCRApiStyle.DEEPSEEK_TOOLS: _TOOLS_PATH.encode("ascii"),
        OCRApiStyle.MISTRAL_OCR: b"/v1/ocr",
    }.get(style, b"/chat/completions")
    path = url.raw_path.rstrip(b"/")
    if path.endswith(suffix):
        return url
    if style == OCRApiStyle.MISTRAL_OCR:
        path = path.removesuffix(b"/v1")
    elif not path and is_loopback(url.host):
        path = b"/v1"
    return url.copy_with(raw_path=path + suffix)


class _HTTPOCRClient:
    def __init__(
        self, *, endpoint: httpx.URL, api_key: str | None, timeout: float, concurrency: int,
        transport: httpx.BaseTransport | None, sleep, abort_on_fatal: bool = False,
    ):
        if concurrency < 1:
            raise ValueError("OCR concurrency must be at least 1")
        local = is_loopback(endpoint.host)
        key = api_key if api_key and api_key.strip() else None
        if not key and not local:
            raise TypbookError("Specify --api-key or configure TYPBOOK_OCR_API_KEY")
        if key and (not key.isascii() or any(c.isspace() or not c.isprintable() for c in key)):
            raise TypbookError("OCR API key must be an ASCII token without spaces")
        self.endpoint = endpoint
        self.redactor = Redactor(key)
        self.sleep = sleep
        self._abort_on_fatal = abort_on_fatal
        self._fatal: tuple[int, str, str] | None = None
        self.http = httpx.Client(
            transport=transport, trust_env=not local,
            headers={"Authorization": f"Bearer {key}"} if key else {},
            timeout=timeout,
            limits=httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency),
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

    def _post(self, **kwargs) -> httpx.Response:
        for attempt in range(3):
            if failure := self._fatal:
                raise FatalOCRError(*failure)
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
                    failure = (
                        response.status_code, self.redactor.text(str(self.endpoint)),
                        self.redactor.response_detail(response),
                    )
                    if self._abort_on_fatal:
                        self._fatal = failure
                    raise FatalOCRError(*failure)
                if attempt == 2 or not (response.status_code == 429 or response.is_server_error):
                    raise TypbookError(
                        f"OCR request failed (HTTP {response.status_code}): "
                        f"{self.redactor.response_detail(response)}"
                    )
            self.sleep(0.5 * 2**attempt)
        raise AssertionError("unreachable")


class OpenAIVisionOCRClient(_HTTPOCRClient):
    def __init__(
        self, *, base_url: str | None = None, api_key: str | None = None, model: str | None = None,
        prompt_style: PromptStyle | str = PromptStyle.DEEPSEEK_OCR, prompt: str | None = None,
        timeout: float = 120.0, concurrency: int = 3, transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
    ):
        self.model = model or getenv("TYPBOOK_OCR_MODEL") or DEFAULT_MODEL
        url = base_url or getenv("TYPBOOK_OCR_BASE_URL") or DEFAULT_BASE_URL
        endpoint = _ocr_endpoint(url, OCRApiStyle.OPENAI_VISION)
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


class MistralOCRClient(_HTTPOCRClient, OCRClient):
    def __init__(
        self, *, base_url: str | None = None, api_key: str | None = None, model: str | None = None,
        timeout: float = 120.0, concurrency: int = 3, transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
    ):
        self.model = model or getenv("TYPBOOK_OCR_MODEL") or MISTRAL_MODEL
        url = base_url or getenv("TYPBOOK_OCR_BASE_URL") or MISTRAL_BASE_URL
        endpoint = _ocr_endpoint(url, OCRApiStyle.MISTRAL_OCR)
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


class DeepSeekToolsOCRClient(_HTTPOCRClient, OCRClient):
    def __init__(
        self, *, base_url: str | None = None, api_key: str | None = None, purpose: str = DEFAULT_PURPOSE,
        timeout: float = 120.0, concurrency: int = 3, transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
    ):
        url = base_url or getenv("TYPBOOK_OCR_BASE_URL") or DEEPSEEK_BASE_URL
        endpoint = _ocr_endpoint(url, OCRApiStyle.DEEPSEEK_TOOLS)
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
