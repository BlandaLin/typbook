"""The cacheable wire format is UTF-8 with LF records and no BOM."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256

from typbook.domain.errors import PrefixInvariantError
from typbook.domain.languages import language_key
from typbook.domain.models import BookRecord, GlossaryTerm, ParagraphRecord
from typbook.translator.prompts import (
    BATCH_POLISH_INSTRUCTIONS,
    EN_POLISH,
    EN_TRANSLATION,
    HANT_STYLE,
    LATIN_APPENDIX_RULE,
    NOTE_REFERENCE_RULE,
    SYSTEM_TRANSLATION_RULES,
    with_ocr_source_context,
)

_APPENDIX_LETTER = re.compile(r"^\s*(?i:appendix)\s+([A-Z])\b(?!['’])")


def _appendix_rule(chapter_titles, target):
    letters = {ord(match[1]) for title in chapter_titles if (match := _APPENDIX_LETTER.match(title))}
    if not any(letter + 1 in letters for letter in letters):
        return []
    if target == "en":
        return ["Preserve the uppercase Latin letters used to number appendices."]
    if target == "zh-Hant":
        return ["附錄標題及文內指稱均須保留大寫拉丁字母，例如「附錄 I」。"]
    return [LATIN_APPENDIX_RULE]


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
    target = language_key(book.target_language, target=True)
    source = language_key(book.source_language)
    # Keep the v0.9.0 wire spelling for the simplified edition's cache digests.
    fields = (
        ("source_language", source),
        ("target_language", "zh-CN" if target == "zh-Hans" else target),
        ("approved_title", book.approved_title),
        ("genre", book.profile.genre),
        ("era", book.profile.era),
        ("syntax", book.profile.syntax),
        ("extra_notes", book.profile.extra_notes),
    )
    lines = [
        with_ocr_source_context(EN_TRANSLATION if target == "en" else SYSTEM_TRANSLATION_RULES,
                                book.source_type, target),
        *([HANT_STYLE] if target == "zh-Hant" else []),
        *(f"{k}\t{_escape(v)}" for k, v in fields if v),
        *_appendix_rule(chapter_titles, target),
    ]
    if polish:
        if target == "en":
            lines.append(EN_POLISH)
        else:
            rules = BATCH_POLISH_INSTRUCTIONS
            if source != "en":
                rules = rules.replace("英文原文", "原文").replace("沿袭英文", "沿袭原文")
            lines.extend(("[仅在请求润色时执行]", rules))
    return _with_glossary(lines, book.id, approved_terms, include_local=polish, target=target)


def _with_glossary(lines, book_id, approved_terms, *, include_local=False, target="zh-Hans"):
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
        lines.append("[glossary: lock only in matching context]" if target == "en"
                     else "[语境限定词表，仅在语境匹配时锁定]")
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
        target = language_key(book.target_language, target=True)
        source = language_key(book.source_language)
        if target == "en":
            lines = [with_ocr_source_context(EN_TRANSLATION, book.source_type, target),
                     f"{source} → en"]
        else:
            wire_target = "zh-CN" if target == "zh-Hans" else target
            lines = [f"忠实翻译，保留数字、语气并遵循核定术语。{source} → {wire_target}",
                     with_ocr_source_context(NOTE_REFERENCE_RULE, book.source_type)]
            if target == "zh-Hant":
                lines.append(HANT_STYLE)
        lines.extend(_appendix_rule(chapter_titles, target))
        return _with_glossary(lines, book.id, terms)
    return build_book_prefix(book, terms, chapter_titles, polish=preset == "literary")
