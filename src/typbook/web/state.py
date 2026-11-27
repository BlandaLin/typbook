"""Process-local workbench state and whitelisted user preferences."""

import json
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from typbook.http_api import is_loopback
from typbook.ocr.client import (
    DEEPSEEK_BASE_URL,
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    DEFAULT_PURPOSE,
    MISTRAL_BASE_URL,
    MISTRAL_MODEL,
)
from typbook.web.book_catalog import BookCatalog

Provider = Literal["deepseek", "openai", "anthropic", "gemini", "ollama"]
OCRStyle = Literal["deepseek-tools", "mistral-ocr", "openai-vision"]
PROVIDERS = {
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1", "fast_model": "deepseek-chat",
        "smart_model": "deepseek-chat", "key_env": ("DEEPSEEK_API_KEY",),
    },
    "openai": {
        "base_url": "https://api.openai.com/v1", "fast_model": "gpt-4o-mini",
        "smart_model": "gpt-4o", "key_env": ("OPENAI_API_KEY",),
    },
    "anthropic": {
        "base_url": "https://api.anthropic.com/v1", "fast_model": "claude-haiku-4-5",
        "smart_model": "claude-sonnet-4-5", "key_env": ("ANTHROPIC_API_KEY",),
    },
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "fast_model": "gemini-2.5-flash", "smart_model": "gemini-2.5-pro",
        "key_env": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    },
    "ollama": {
        "base_url": "http://localhost:11434/v1", "fast_model": "", "smart_model": "",
        "key_env": (),
    },
}
OCR_PROFILES = {
    "deepseek-tools": (DEEPSEEK_BASE_URL, DEFAULT_MODEL, ("DEEPSEEK_API_KEY",)),
    "mistral-ocr": (MISTRAL_BASE_URL, MISTRAL_MODEL, ("MISTRAL_API_KEY",)),
    "openai-vision": (DEFAULT_BASE_URL, DEFAULT_MODEL, ("SILICONFLOW_API_KEY", "OPENAI_API_KEY")),
}
KEY_NAMES = tuple(dict.fromkeys((
    "TYPBOOK_API_KEY", "TYPBOOK_OCR_API_KEY",
    *(key for item in PROVIDERS.values() for key in item["key_env"]),
    *(key for _, _, names in OCR_PROFILES.values() for key in names),
)))


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    provider: Provider = "deepseek"
    base_url: str = Field(default="", max_length=2048)
    fast_model: str = Field(default="", max_length=256)
    smart_model: str = Field(default="", max_length=256)
    ocr_api_style: OCRStyle = "deepseek-tools"
    ocr_base_url: str = Field(default="", max_length=2048)
    ocr_model: str = Field(default="", max_length=256)
    ocr_purpose: str = Field(default=DEFAULT_PURPOSE, max_length=120)
    concurrency: int = Field(default=3, ge=1, le=32)
    timeout: float = Field(default=120, gt=0, le=3600)
    typst_path: str = Field(default="", max_length=4096)
    font_paths: list[str] = Field(default_factory=list, max_length=32)
    toc: bool = True
    latin_font: str = Field(default="", max_length=256)
    allow_partial: bool = False

    @field_validator("base_url", "ocr_base_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        value = value.strip()
        if value:
            parts = urlsplit(value)
            if (
                parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username is not None or "?" in value or "#" in value
                or any(char.isspace() for char in value)
            ):
                raise ValueError("Enter an HTTP(S) base URL without credentials or parameters")
        return value


class ConfigPatch(Preferences):
    api_key: str | None = Field(default=None, max_length=4096, repr=False)
    ocr_api_key: str | None = Field(default=None, max_length=4096, repr=False)


class ConfigStore:
    def __init__(self, path: Path, environ: Mapping[str, str] | None = None):
        self.path = path
        self.environ = os.environ if environ is None else environ
        self._lock = RLock()
        self._session: dict[tuple[str, str], str] = {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            self._prefs = Preferences.model_validate({
                key: val for key, val in raw.items() if key in Preferences.model_fields
            }) if isinstance(raw, dict) else Preferences()
        except (OSError, ValueError):
            self._prefs = Preferences()

    def preferences(self) -> dict:
        with self._lock:
            values = self._prefs.model_dump()
        provider = PROVIDERS[values["provider"]]
        ocr_url, ocr_model, _ = OCR_PROFILES[values["ocr_api_style"]]
        for field, default in (
            ("base_url", provider["base_url"]), ("fast_model", provider["fast_model"]),
            ("smart_model", provider["smart_model"]), ("ocr_base_url", ocr_url),
            ("ocr_model", ocr_model), ("typst_path", shutil.which("typst") or ""),
        ):
            values[field] = values[field] or default
        return values

    def _slot(self, purpose, provider=None, ocr_api_style=None):
        if purpose == "ocr":
            name = ocr_api_style or self._prefs.ocr_api_style
            return (purpose, name), ("TYPBOOK_OCR_API_KEY", *OCR_PROFILES[name][2])
        name = provider or self._prefs.provider
        names = ("TYPBOOK_API_KEY", *PROVIDERS[name]["key_env"]) if name != "ollama" else ()
        return (purpose, name), names

    def credential(self, purpose="translation", *, provider=None, ocr_api_style=None):
        with self._lock:
            slot, names = self._slot(purpose, provider, ocr_api_style)
            if self._session.get(slot):
                return self._session[slot]
            for name in names:
                key = self.environ.get(name)
                if key:
                    return key
            if slot == ("ocr", "deepseek-tools"):
                return self._session.get(("translation", "deepseek"))
            return None

    def public(self):
        with self._lock:
            values = self.preferences()
            values["translation_requires_key"] = not is_loopback(urlsplit(values["base_url"]).hostname)
            names = {name for name in KEY_NAMES if self.environ.get(name)}
            key_sources = {name: "env" if name in names else "unset" for name in KEY_NAMES}
            for purpose, field, selector, profiles in (
                ("translation", "api_key", "provider", PROVIDERS),
                ("ocr", "ocr_api_key", "ocr_api_style", OCR_PROFILES),
            ):
                sources = {}
                for name in profiles:
                    slot, candidates = self._slot(purpose, name, name)
                    if self._session.get(slot):
                        sources[name] = "session"
                        if candidates:
                            key_sources[candidates[1] if len(candidates) > 1 else candidates[0]] = "session"
                    elif any(key in names for key in candidates):
                        sources[name] = "env"
                    elif slot == ("ocr", "deepseek-tools") and self._session.get(
                        ("translation", "deepseek")
                    ):
                        sources[name] = "session"
                    else:
                        sources[name] = "unset"
                values[f"{field}_sources"] = sources
                values[f"{field}_source"] = sources[values[selector]]
            return {**values, "key_sources": key_sources}

    def update(self, patch: ConfigPatch):
        with self._lock:
            incoming = patch.model_dump(exclude_unset=True)
            secrets = {key: incoming.pop(key) for key in ("api_key", "ocr_api_key") if key in incoming}
            previous = self._prefs.model_dump()
            if incoming.get("provider", previous["provider"]) != previous["provider"]:
                for field in ("base_url", "fast_model", "smart_model"):
                    previous[field] = ""
            if incoming.get("ocr_api_style", previous["ocr_api_style"]) != previous["ocr_api_style"]:
                previous.update(ocr_base_url="", ocr_model="")
            updated = Preferences.model_validate(previous | incoming)
            known = {*self._session.values(), *(key.strip() for key in secrets.values() if key)}
            # Reject accidental copies of a session key into a non-sensitive input.
            if any(key and key in value for key in known for value in _strings(updated)):
                raise ValueError("A credential belongs in the API key field")
            if incoming:
                self._write(updated)
            self._prefs = updated
            for field, value in secrets.items():
                purpose = "ocr" if field == "ocr_api_key" else "translation"
                slot, _ = self._slot(purpose)
                if value and value.strip():
                    self._session[slot] = value.strip()
                else:
                    self._session.pop(slot, None)
            return self.public()

    def _write(self, preferences: Preferences):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with NamedTemporaryFile(
                dir=self.path.parent, encoding="utf-8", mode="w", delete=False,
            ) as stream:
                temp = Path(stream.name)
                stream.write(preferences.model_dump_json(indent=2) + "\n")
            temp.replace(self.path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)


def _strings(preferences):
    for value in preferences.model_dump().values():
        if isinstance(value, str):
            yield value
        elif isinstance(value, list):
            yield from value


@dataclass
class Workbench:
    workspace: Path
    external_db: Path | None
    config: ConfigStore
    jobs: object
    work_dir: Path
    exports: dict = dataclass_field(default_factory=dict)
    catalog: BookCatalog = dataclass_field(init=False)

    def __post_init__(self):
        self.catalog = BookCatalog(self.workspace, self.external_db)
