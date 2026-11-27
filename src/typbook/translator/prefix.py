"""The cacheable wire format is UTF-8 with LF records and no BOM."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256

from typbook.domain.errors import PrefixInvariantError
from typbook.domain.models import BookRecord, GlossaryTerm, ParagraphRecord
from typbook.translator.prompts import (
    BATCH_POLISH_INSTRUCTIONS,
    LATIN_APPENDIX_RULE,
    NOTE_REFERENCE_RULE,
    SYSTEM_TRANSLATION_RULES,
    with_ocr_source_context,
)

_APPENDIX_LETTER = re.compile(r"^\s*(?i:appendix)\s+([A-Z])\b(?!['’])")


def _appendix_rule(chapter_titles):
    letters = {ord(match[1]) for title in chapter_titles if (match := _APPENDIX_LETTER.match(title))}
    return [LATIN_APPENDIX_RULE] if any(letter + 1 in letters for letter in letters) else []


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


def build_book_prefix(
    book: BookRecord, approved_terms: Iterable[GlossaryTerm], chapter_titles=(), *, polish=False,
) -> BookPrefix:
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
        *_appendix_rule(chapter_titles),
    ]
    if polish:
        lines.extend(("[仅在请求润色时执行]", BATCH_POLISH_INSTRUCTIONS))
    return _with_glossary(lines, book.id, approved_terms, include_local=polish)


def _with_glossary(lines, book_id, approved_terms, *, include_local=False):
    lines.append("[glossary]")
    terms = sorted(
        (t for t in approved_terms if t.approved and (include_local or not t.local_context.strip())),
        key=lambda t: (t.sort_key, t.term_src, t.local_context),
    )
    seen = set()
    local = []
    for term in terms:
        context = term.local_context.strip()
        key = (term.term_src, term.local_context if context else "")
        if term.book_id != book_id or key in seen:
            raise PrefixInvariantError(
                "Approved term belongs to another book or repeats a source term in the same context"
            )
        seen.add(key)
        fields = [_escape(term.term_src), _escape(term.term_tgt)]
        if context:
            local.append("\t".join([*fields, _escape(term.local_context)]))
        else:
            lines.append("\t".join(fields))
    if local:
        lines.append("[语境限定词表，仅在语境匹配时锁定]")
        lines.extend(local)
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


def translation_prefix(book, terms, preset, chapter_titles=()):
    if preset == "eco":
        lines = [
            f"忠实翻译，保留数字、语气并遵循核定术语。{book.source_language} → {book.target_language}",
            with_ocr_source_context(NOTE_REFERENCE_RULE, book.source_type),
            *_appendix_rule(chapter_titles),
        ]
        return _with_glossary(lines, book.id, terms)
    return build_book_prefix(book, terms, chapter_titles, polish=preset == "literary")
