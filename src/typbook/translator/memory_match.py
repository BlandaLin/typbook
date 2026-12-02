"""Standard-library fingerprints and similarity scores for local translation memory."""

import hashlib
import math
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

_NOTE = re.compile(r"\[\^[^\[\]\r\n]+\]")
_WORD = re.compile(r"[^\W_]+")
_MASK = (1 << 64) - 1
MIN_FUZZY_LENGTH = 24
INDEX_THRESHOLD = 0.75


@dataclass(frozen=True, slots=True)
class TMMatch:
    source_text: str
    target_text: str
    score: float
    source_book: str
    exact: bool

    @property
    def display_score(self) -> str:
        """Keep a rounded fuzzy score distinguishable from an exact hit."""
        return f"{self.score:.2f}" if self.exact else f"{min(self.score, 0.99):.2f}"


def note_markers(text: str) -> set[str]:
    return set(_NOTE.findall(text))


def normalize_text(text: str) -> str:
    unaccented = (
        char for char in unicodedata.normalize("NFD", _NOTE.sub("", text).lower())
        if unicodedata.category(char) != "Mn"
    )
    return " ".join("".join(unaccented).split())


def norm_hash(normalized: str) -> str:
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


@lru_cache(maxsize=32768)
def _gram_hash(value: str) -> int:
    return int.from_bytes(hashlib.blake2b(value.encode(), digest_size=8).digest(), "big")


@dataclass(frozen=True, slots=True)
class Grams:
    characters: frozenset[int]
    words: frozenset[int]
    token_count: int

    @classmethod
    def from_normalized(cls, text: str) -> "Grams":
        words = _WORD.findall(text)
        # Punctuation and typography may differ between editions. Keep them in the exact hash.
        padded = "  " + " ".join(words) + "  " if words else ""
        characters = frozenset(_gram_hash(padded[i:i + 3]) for i in range(len(padded) - 2))
        word_grams = frozenset(
            _gram_hash("\0".join(words[i:i + 3])) for i in range(len(words) - 2)
        )
        return cls(characters, word_grams, len(words))

    def simhash(self) -> int:
        """Return a signed SQLite INTEGER carrying all 64 bits."""
        features = self.characters | self.words
        votes = [0] * 64
        for value in features:
            while value:
                bit = value & -value
                votes[bit.bit_length() - 1] += 1
                value ^= bit
        result = sum(1 << i for i, count in enumerate(votes) if count * 2 > len(features))
        return _signed(result)

    def index_keys(self) -> set[int]:
        """Qualifying sets must share a key from their globally ordered prefixes.

        For Jaccard >= t, at least ceil(t * |A|) elements of A also occur in B.
        The first shared element therefore occurs in both prefixes. Use the union
        of the two gram families since either family can produce a fuzzy match.
        """
        return {
            _signed(key)
            for family in (self.characters, self.words)
            for key in sorted(family)[:len(family) - math.ceil(INDEX_THRESHOLD * len(family)) + 1]
        }

    def similarity(self, other: "Grams") -> float:
        # Reserve 1.0 for equal normalized source text, even for identical gram sets.
        return min(math.nextafter(1.0, 0.0), max(
            _jaccard(self.characters, other.characters), _jaccard(self.words, other.words),
        ))


def _signed(value: int) -> int:
    return value if value < (1 << 63) else value - (1 << 64)


def hamming_distance(a: int, b: int) -> int:
    return ((a ^ b) & _MASK).bit_count()


def _jaccard(left: frozenset[int], right: frozenset[int]) -> float:
    common = len(left & right)
    return common / (len(left) + len(right) - common) if common else 0.0
