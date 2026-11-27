"""Match glossary terms against source evidence without changing its spelling."""

import re
from collections import defaultdict
from collections.abc import Iterable
from functools import cached_property
from unicodedata import category, name, normalize


def normalize_term(text: str) -> str:
    lowered = text.lower()
    return lowered if lowered.isascii() else "".join(
        c for c in normalize("NFD", lowered) if category(c) != "Mn"
    )


def _latin_word(word: str) -> bool:
    return word.isalpha() and (word.isascii() or all("LATIN " in name(c, "") for c in word))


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
        return [i for i, c in enumerate(self.text) for _ in normalize_term(c)]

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
    def words(self) -> dict[int, dict[str, tuple[_Source, int, int]]]:
        by_length = defaultdict(dict)
        for source in self.sources:
            for match in re.finditer(r"\w+", source.normalized):
                word = match[0]
                if len(word) >= 6 and _latin_word(word):
                    by_length[len(word)].setdefault(word, (source, *match.span()))
        return by_length

    def match(self, term: str) -> str | None:
        normalized = normalize_term(term)
        if not normalized:
            return None
        left = r"(?<!\w)" if _latin_word(normalized[0]) else ""
        right = r"(?!\w)" if _latin_word(normalized[-1]) else ""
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
        if length >= 7 and _latin_word(normalized):
            for size in (length, length - 1, length + 1):
                for word, (source, start, end) in self.words.get(size, {}).items():
                    if _one_edit(normalized, word):
                        return source.spelling(start, end)
        return None
