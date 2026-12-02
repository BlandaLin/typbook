"""Match glossary terms against source evidence without changing its spelling."""

import re
from collections import defaultdict
from collections.abc import Iterable
from functools import cached_property
from unicodedata import category, normalize

from typbook.domain.languages import is_cyrillic, is_latin

_GRAPHEME = re.compile(r".[\u0300-\u036f\u3099\u309a]*", re.DOTALL)


def _fold(group: str) -> str:
    # Latin accents can be lost in OCR. Keep Cyrillic letters and voiced kana distinct.
    if not is_latin(group[0]):
        return normalize("NFC", group.lower())
    return "".join(c for c in normalize("NFD", group.lower()) if category(c) != "Mn")


def normalize_term(text: str) -> str:
    return text.lower() if text.isascii() else _GRAPHEME.sub(lambda m: _fold(m[0]), text)


def _alphabet(word: str) -> str | None:
    if word.isascii():
        return "latin" if word.isalpha() else None
    if all(is_cyrillic(c) for c in word):
        return "cyrillic"
    return "latin" if all(is_latin(c) for c in word) else None


def _one_edit(left: str, right: str) -> bool:
    """A single Damerau-Levenshtein edit, including an adjacent swap."""
    if len(left) > len(right):
        left, right = right, left
    if len(right) - len(left) > 1:
        return False
    for i, (a, b) in enumerate(zip(left, right)):
        if a == b:
            continue
        if len(left) != len(right):
            return left[i:] == right[i + 1:]
        return (
            left[i + 1:] == right[i + 1:]
            or (left[i:i + 2] == right[i:i + 2][::-1] and left[i + 2:] == right[i + 2:])
        )
    return len(left) != len(right)


class _Source:
    def __init__(self, text: str):
        self.text = text
        self.normalized = normalize_term(text)

    @cached_property
    def offsets(self) -> list[int]:
        return [m.start() for m in _GRAPHEME.finditer(self.text) for _ in _fold(m[0])]

    def spelling(self, start: int, end: int) -> str:
        if self.text.isascii():
            return self.text[start:end]
        start = self.offsets[start]
        end = self.offsets[end - 1] + 1
        while end < len(self.text) and category(self.text[end]) == "Mn":
            end += 1
        return self.text[start:end]


class TermEvidence:
    def __init__(self, sources: Iterable[str]):
        self.sources = tuple(_Source(source) for source in sources)

    @cached_property
    def words(self) -> dict[tuple[str, int], dict[str, tuple[_Source, int, int]]]:
        by_length = defaultdict(dict)
        for source in self.sources:
            for match in re.finditer(r"\w+", source.normalized):
                word = match[0]
                if len(word) >= 6 and (alphabet := _alphabet(word)):
                    by_length[alphabet, len(word)].setdefault(word, (source, *match.span()))
        return by_length

    def match(self, term: str) -> str | None:
        normalized = normalize_term(term)
        if not normalized:
            return None
        left = r"(?<!\w)" if _alphabet(normalized[0]) else ""
        right = r"(?!\w)" if _alphabet(normalized[-1]) else ""
        pattern = re.compile(left + re.escape(normalized) + right)
        equivalent = None
        for source in self.sources:
            for match in pattern.finditer(source.normalized):
                spelling = source.spelling(*match.span())
                if spelling == term:
                    return spelling
                equivalent = equivalent or spelling
        if equivalent is not None:
            return equivalent

        length = len(normalized)
        if length >= 7 and (alphabet := _alphabet(normalized)):
            for size in (length, length - 1, length + 1):
                for word, (source, start, end) in self.words.get((alphabet, size), {}).items():
                    if _one_edit(normalized, word):
                        return source.spelling(start, end)
        return None
