"""Language tags, publication labels and Unicode script predicates shared across layers."""

import re
import unicodedata
from dataclasses import dataclass

SOURCE_LANGUAGES = ("en", "fr", "de", "ru", "ja", "zh", "zh-Hans", "zh-Hant")
TARGET_LANGUAGES = ("zh-Hans", "zh-Hant", "en")


def language_key(code: str, *, target: bool = False) -> str:
    """Canonical comparison key. Retain unknown legacy tags for existing libraries."""
    tag = code.strip().replace("_", "-").lower()
    parts = tag.split("-")
    base = parts[0]
    if not re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})*", tag):
        return tag
    if base == "zh":
        # An explicit script takes precedence over the region (e.g. zh-Hans-HK).
        for script in parts[1:]:
            if script in {"hans", "hant"}:
                return "zh-" + script.title()
        if any(part in {"tw", "hk", "mo"} for part in parts[1:]):
            return "zh-Hant"
        if target or any(part in {"cn", "sg", "my"} for part in parts[1:]):
            return "zh-Hans"
    return base if base in SOURCE_LANGUAGES else tag


def normalize_source_language(code: str | None = None) -> str:
    key = language_key("en" if code is None else code)
    if key not in SOURCE_LANGUAGES:
        raise ValueError(f"Unsupported source language: {code!r}. Choose from {', '.join(SOURCE_LANGUAGES)}")
    return key


def normalize_target_language(code: str | None = None) -> str:
    key = language_key("zh-Hans" if code is None else code, target=True)
    if key not in TARGET_LANGUAGES:
        raise ValueError(f"Unsupported target language: {code!r}. Choose from {', '.join(TARGET_LANGUAGES)}")
    return key


@dataclass(frozen=True)
class PublicationLabels:
    toc_title: str
    notes_title: str
    colophon_title: str
    imprint: str
    cover_title: str


_LABELS = {
    "zh-Hans": PublicationLabels("目录", "注释", "译本说明与版权信息", "中文排版 · Typbook", "封面"),
    "zh-Hant": PublicationLabels("目錄", "註釋", "譯本說明與版權資訊", "繁體排版 · Typbook", "封面"),
    "en": PublicationLabels("Contents", "Notes", "Colophon & Edition Note", "Typeset with Typbook", "Cover"),
}


def publication_labels(code: str | None = None) -> PublicationLabels:
    return _LABELS[normalize_target_language(code)]


def is_latin(char: str) -> bool:
    return char.isalpha() and "LATIN" in unicodedata.name(char, "")


def is_cyrillic(char: str) -> bool:
    return char.isalpha() and "CYRILLIC" in unicodedata.name(char, "")


def is_kana(char: str) -> bool:
    name = unicodedata.name(char, "")
    return char.isalpha() and ("HIRAGANA" in name or "KATAKANA" in name)


def is_han(char: str) -> bool:
    return unicodedata.name(char, "").startswith(("CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH"))
