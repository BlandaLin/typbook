"""The cacheable wire format is UTF-8 with LF records and no BOM."""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256

from typbook.domain.errors import PrefixInvariantError
from typbook.domain.models import BookRecord, GlossaryTerm, ParagraphRecord
from typbook.translator.prompts import (
    NOTE_REFERENCE_RULE,
    SYSTEM_TRANSLATION_RULES,
    with_ocr_source_context,
)


@dataclass(frozen=True, slots=True)
class BookPrefix:
    book_prefix: bytes

    @property
    def book_prefix_sha256(self) -> str:
        return sha256(self.book_prefix).hexdigest()


@dataclass(frozen=True, slots=True)
class ChapterPrefix(BookPrefix):
    chapter_prefix: bytes

    def __post_init__(self) -> None:
        if not self.chapter_prefix.startswith(self.book_prefix):
            raise PrefixInvariantError("Chapter prefix diverges from the frozen book prefix")

    @property
    def chapter_prefix_sha256(self) -> str:
        return sha256(self.chapter_prefix).hexdigest()

    def verify(self, *, book_prefix_sha256: str, chapter_prefix_sha256: str) -> None:
        """Check a rebuilt request against a previously frozen pair of digests."""
        if self.book_prefix_sha256 != book_prefix_sha256:
            raise PrefixInvariantError("Frozen book prefix has changed")
        if self.chapter_prefix_sha256 != chapter_prefix_sha256:
            raise PrefixInvariantError("Frozen chapter summary has changed")


def _escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    )


def build_book_prefix(book: BookRecord, approved_terms: Iterable[GlossaryTerm]) -> BookPrefix:
    fields = (
        ("source_language", book.source_language),
        ("target_language", book.target_language),
        ("approved_title", book.approved_title),
        ("genre", book.profile.genre),
        ("era", book.profile.era),
        ("syntax", book.profile.syntax),
        ("extra_notes", book.profile.extra_notes),
    )
    lines = [
        with_ocr_source_context(SYSTEM_TRANSLATION_RULES, book.source_type),
        *(f"{k}\t{_escape(v)}" for k, v in fields if v),
    ]
    return _with_glossary(lines, book.id, approved_terms)


def _with_glossary(lines, book_id, approved_terms):
    lines.append("[glossary]")
    terms = sorted(
        (t for t in approved_terms if t.approved and not t.local_context.strip()),
        key=lambda t: (t.sort_key, t.term_src),
    )
    seen = set()
    for term in terms:
        if term.book_id != book_id or term.term_src in seen:
            raise PrefixInvariantError(
                "Global term belongs to another book or repeats a source term"
            )
        seen.add(term.term_src)
        lines.append(f"{_escape(term.term_src)}\t{_escape(term.term_tgt)}")
    return BookPrefix(("\n".join(lines) + "\n").encode("utf-8"))


def build_chapter_prefix(book_prefix: BookPrefix, chapter_summary: str) -> ChapterPrefix:
    section = f"[chapter_summary]\n{_escape(chapter_summary)}\n".encode()
    return ChapterPrefix(book_prefix.book_prefix, book_prefix.book_prefix + section)


def build_dynamic_suffix(
    paragraphs: Iterable[ParagraphRecord],
    local_terms: Iterable[GlossaryTerm] | None = None,
    anchor_context: str | None = None,
) -> bytes:
    payload = {
        "anchor_context": anchor_context,
        "local_terms": [
            (t.term_src, t.term_tgt, t.local_context) for t in local_terms or () if t.approved
        ],
        "source": [{"role": p.role.value, "text": p.source_text} for p in paragraphs],
    }
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def translation_prefix(book, terms, preset):
    if preset == "eco":
        lines = [
            f"忠实翻译，保留数字、语气并遵循核定术语。{book.source_language} → {book.target_language}",
            with_ocr_source_context(NOTE_REFERENCE_RULE, book.source_type),
        ]
        return _with_glossary(lines, book.id, terms)
    return build_book_prefix(book, terms)
