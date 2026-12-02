"""Route OCR requests to provider endpoints and handle HTTP retries and failures."""

from collections.abc import Collection
from enum import StrEnum

import httpx

from typbook.domain.errors import TypbookError
from typbook.http_api import Redactor, is_loopback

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


def infer_api_style(
    base_url: str | None, env_url: str | None, model: str | None, env_names: Collection[str],
) -> OCRApiStyle:
    url = base_url or env_url
    host = _parse_ocr_url(url).host.rstrip(".") if url else ""
    if (
        host == "mistral.ai" or host.endswith(".mistral.ai")
        or (model or "").lower().startswith("mistral-ocr")
    ):
        return OCRApiStyle.MISTRAL_OCR
    if url and _TOOLS_PATH in url:
        return OCRApiStyle.DEEPSEEK_TOOLS
    if base_url is None and env_url is None:
        names = set(env_names)  # Route by credential names without reading their values.
        ocr_model = model is None or "ocr" in model.rsplit("/", 1)[-1].lower()
        if ocr_model and "DEEPSEEK_API_KEY" in names and not names.intersection(
            {"TYPBOOK_OCR_API_KEY", "SILICONFLOW_API_KEY"}
        ):
            return OCRApiStyle.DEEPSEEK_TOOLS
    return OCRApiStyle.OPENAI_VISION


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


def ocr_endpoint(base_url: str, style: OCRApiStyle) -> httpx.URL:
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


class HTTPOCRClient:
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
