"""Deterministic checks of translations stored in the local book IR."""

import json
import re
from collections import Counter
from collections.abc import Collection, Iterator
from dataclasses import asdict, dataclass
from decimal import Decimal
from enum import StrEnum
from unicodedata import category

from typbook.domain.models import ParagraphRole, ParagraphStatus
from typbook.storage.repository import BookRepository


class AuditSeverity(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"


RULE_CODES = (
    "untranslated_or_english_leak",
    "note_ref_mismatch",
    "number_year_mismatch",
    "ocr_fused_year_suspect",
    "glossary_drift",
)


@dataclass(frozen=True)
class AuditIssue:
    severity: AuditSeverity
    code: str
    chapter_seq: int
    paragraph_id: str | None
    detail: str
    src_excerpt: str
    tgt_excerpt: str


@dataclass(frozen=True)
class AuditReport:
    book_id: str
    chapters_checked: int
    paragraphs_checked: int
    titles_checked: int
    issues: tuple[AuditIssue, ...]

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)


_NOTE_REF = re.compile(r"\[\^([^\[\]\r\n]+)\]")
_LATIN = r"A-Za-zÀ-ÖØ-öø-ÿĀ-ɏḀ-ỿ"
_LATIN_WORD = re.compile(rf"[{_LATIN}]+(?:['’][{_LATIN}]+)*")
_LATIN_LETTER = re.compile(rf"[{_LATIN}]")
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]")
_CJK = re.compile(rf"{_HAN.pattern}|[\u3040-\u30ff\u31f0-\u31ff\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]")
_LINK = re.compile(
    r"""(?:https?://|ftp://|www\.)[A-Z0-9._~:/?#@!$&*+,;=%-]+"""
    r"""|[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}"""
    r"""|(?<![\w@])(?:[A-Z0-9-]+\.)+(?:com|org|net|edu|gov|info|io|cn|jp|kr|uk)"""
    r"""(?![A-Z0-9-])(?:[/?#][A-Z0-9._~:/?#@!$&*+,;=%-]*)?""",
    re.IGNORECASE | re.ASCII,
)
_FOREIGN_BRACKET_ASIDE = re.compile(
    r"""（(?:[^（）]|（[^（）]*）)*）|\((?:[^()]|\([^()]*\))*\)"""
    r"""|\[[^\[\]]*\]|［[^［］]*］|【[^【】]*】"""
)
_FOREIGN_QUOTE = re.compile(
    r"""《[^《》]*》|“[^“”]*”|‘[^‘’]*’|「[^「」]*」|『[^『』]*』"""
    r"""|"[^"\n]*"|(?<![A-Za-z])'[^'\n]*'(?![A-Za-z])"""
)
_ASIDE_LABEL = re.compile(r"^.\s*(?:原文|英文)\s*[：:]\s*")
_ACRONYM = re.compile(rf"(?<![{_LATIN}0-9_])[A-Z]{{2,}}[0-9]*(?:\([a-z]+\))?(?![{_LATIN}0-9_])")
_ENGLISH_RUN = re.compile(
    rf"(?<![{_LATIN}0-9_'’-])(?:[A-Za-z][a-z]+|[aAI])"
    rf"(?:[ \t]+(?:[a-z]{{2,}}|a))*(?![{_LATIN}0-9_'’-])"
)
_YEAR_RANGE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<start>1[0-9]{3}|20[0-9]{2})(?:\s*年)?\s*[-‐‑‒–—−~～至到]\s*"
    r"(?P<end>[0-9]{2})(?![A-Za-z0-9_]|[-.][0-9])"
)
_NUMBER = re.compile(
    r"(?<![A-Za-z0-9_])(?<![0-9]\.)(?P<prefix>(?:百分之|%)\s*)?"
    r"(?P<value>[-+−]?(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+))"
    r"(?![A-Za-z0-9_]|\.[0-9])(?P<suffix>\s*%)?"
)
_FULLWIDTH_NUMERIC = str.maketrans("０１２３４５６７８９％＋－．，", "0123456789%+-.,")
_FUSED_YEAR = re.compile(r"(?<![A-Za-z\d_])(?P<year>[0-9]{4})[0-9]{1,2}(?![A-Za-z\d_])")
_TABLE_GAP = r"(?:\s+|\s*[,.'’/:;|\-–—−，．：；]+\s*)"
_PREVIOUS_NUMBER = re.compile(rf"\d{_TABLE_GAP}$")
_NEXT_NUMBER = re.compile(rf"^{_TABLE_GAP}[-+−]?\d")
_CURRENCY = r"(?:USD|GBP|EUR|JPY|CNY|RMB|RUB|INR|CAD|AUD|NZD|HKD|SGD|CHF|SEK|NOK|DKK|PLN)"
_NUMBER_PREFIX = re.compile(rf"(?:\b{_CURRENCY}|百分之|[%％‰‱])\s*$|[+\-−.．]$")
_NUMBER_SUFFIX = re.compile(
    rf"^\s*(?:{_CURRENCY}\b|[%％‰‱]|元"
    r"|(?i:dollars?|francs?|pounds?|rubles?|roubles?|yen|percent|per cent)\b)"
)
_MASK = "\0"


def _term_pattern(term: str) -> re.Pattern[str]:
    literal = re.escape(term)
    if term.isascii():
        return re.compile(rf"(?<![A-Za-z0-9_]){literal}(?![A-Za-z0-9_])", re.IGNORECASE | re.ASCII)
    return re.compile(literal)


def _mask_aside(match: re.Match[str]) -> str:
    aside = _ASIDE_LABEL.sub("", match[0])
    return _MASK if _LATIN_WORD.search(aside) and not _CJK.search(aside) else match[0]


def _english_leak(
    source: str, target: str, approved: list[re.Pattern[str]]
) -> tuple[AuditSeverity, str] | None:
    visible = _NOTE_REF.sub(_MASK, _LINK.sub(_MASK, target))
    # Mask brackets before quotes. Repeat when masking exposes an enclosing aside.
    while True:
        masked = _FOREIGN_BRACKET_ASIDE.sub(_mask_aside, visible)
        masked = _FOREIGN_QUOTE.sub(_mask_aside, masked)
        if masked == visible:
            break
        visible = masked
    words = _LATIN_WORD.findall(visible)
    if not words:
        return None
    name = visible.replace(_MASK, " ").strip()
    short_name = (
        len(words) <= 4
        and len(name) <= 48
        and all(word.istitle() for word in words)
        and re.fullmatch(rf"[{_LATIN}\s.'’\-]+", name)
    )
    if short_name:
        return None
    if (
        re.sub(r"\s+", "", source) == re.sub(r"\s+", "", target)
        and len(_LATIN_WORD.findall(source)) >= 3
    ):
        return AuditSeverity.HIGH, "Translation repeats the source verbatim."
    mixed = bool(_CJK.search(visible))
    if mixed:
        visible = _ACRONYM.sub(_MASK, visible)
        for term in approved:
            visible = term.sub(_MASK, visible)
    elif _ACRONYM.fullmatch(name) or any(term.fullmatch(name) for term in approved):
        return None
    letters = _LATIN_LETTER.findall(visible)
    if not letters:
        return None
    size = len(re.sub(r"[\s\0]", "", visible))
    if len(letters) * 100 >= 45 * size and len(_HAN.findall(visible)) * 100 < 15 * size:
        return AuditSeverity.HIGH, "Translation is predominantly Latin text."
    if mixed:
        for match in _ENGLISH_RUN.finditer(visible):
            run = match[0]
            if len(run.split()) >= 2 or (len(run) >= 5 and run.islower()):
                return AuditSeverity.MEDIUM, f"English text in translation ({run})"
    return None


def _expand_year_range(match: re.Match[str]) -> str:
    start, short_end = int(match["start"]), int(match["end"])
    end = start // 100 * 100 + short_end
    return f"{start}–{end if end >= start else end + 100}"


def _significant_numbers(text: str) -> set[tuple[Decimal, bool]]:
    text = _LINK.sub(_MASK, _NOTE_REF.sub(_MASK, text))
    text = re.sub(r"(?<=\d)[\u00a0\u2009\u202f](?=\d{3}(?!\d))", ",", text)
    text = text.translate(_FULLWIDTH_NUMERIC)
    text = _YEAR_RANGE.sub(_expand_year_range, text)
    numbers = set()
    for match in _NUMBER.finditer(text):
        value = match["value"].replace(",", "").replace("−", "-")
        percent = bool(match["prefix"] or match["suffix"])
        if percent or "." in value or len(value.lstrip("+-")) >= 3:
            numbers.add((Decimal(value), percent))
    return numbers


def _separate_fused_years(text: str, *, ocr: bool) -> tuple[str, dict[str, str]]:
    """Separate suspected OCR artifacts from confirmed numerical values."""
    text = _LINK.sub(_MASK, _NOTE_REF.sub(_MASK, text))
    if ocr:
        text = text.translate(_FULLWIDTH_NUMERIC)
    suspects = {}

    def separate(match: re.Match[str]) -> str:
        year = match["year"]
        if not 1700 <= int(year) <= 2030:
            return match[0]
        left, right = text[:match.start()], text[match.end():]
        before, after = left.rstrip()[-1:], right.lstrip()[:1]
        if (
            category(before or _MASK) == "Sc"
            or category(after or _MASK) == "Sc"
            or _NUMBER_PREFIX.search(left)
            or _NUMBER_SUFFIX.search(right)
            or _PREVIOUS_NUMBER.search(left)
            or _NEXT_NUMBER.match(right)
        ):
            return match[0]
        suspects[match[0]] = year
        return _MASK

    return _FUSED_YEAR.sub(separate, text), suspects


def _marker_list(markers: Counter[str]) -> str:
    return ", ".join(f"[^{label}]" for label in sorted(markers.elements())) or "none"


def _find_issues(
    source: str,
    target: str,
    *,
    cjk: bool,
    ocr: bool,
    approved: list[re.Pattern[str]],
    glossary: list[tuple[re.Pattern[str], str, str]],
) -> Iterator[tuple[AuditSeverity, str, str]]:
    if cjk and (leak := _english_leak(source, target, approved)):
        yield leak[0], "untranslated_or_english_leak", leak[1]

    src_refs = Counter(_NOTE_REF.findall(source))
    tgt_refs = Counter(_NOTE_REF.findall(target))
    if src_refs != tgt_refs:
        missing = _marker_list(src_refs - tgt_refs)
        extra = _marker_list(tgt_refs - src_refs)
        yield AuditSeverity.HIGH, "note_ref_mismatch", f"Missing {missing}. Extra {extra}."

    source_numbers, suspects = _separate_fused_years(source, ocr=ocr)
    target_numbers = _significant_numbers(target)
    for fused, year in suspects.items():
        if (Decimal(fused), False) in target_numbers:
            detail = f"Translation retains {fused}, a possible year {year} fused with a note number."
        elif (Decimal(year), False) not in target_numbers:
            detail = f"Possible year {year} fused with a note number ({fused}); year missing in translation."
        else:
            continue
        yield AuditSeverity.MEDIUM, "ocr_fused_year_suspect", detail

    missing_numbers = _significant_numbers(source_numbers) - target_numbers
    if missing_numbers:
        labels = [
            format(value, "f") + ("%" if percent else "")
            for value, percent in sorted(missing_numbers)
        ]
        yield AuditSeverity.MEDIUM, "number_year_mismatch", "Missing " + ", ".join(labels)

    for pattern, term_src, term_tgt in glossary:
        if pattern.search(source) and term_tgt not in target:
            yield AuditSeverity.MEDIUM, "glossary_drift", f"{term_src} → {term_tgt}"


def _excerpt(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def audit_book(
    repo: BookRepository, book_id: str, *, chapter_seqs: Collection[int] | None = None
) -> AuditReport:
    """Scan the chosen chapters using the repository's resolved final translations."""
    book = repo.get_book(book_id)
    cjk = book.target_language.lower().startswith(("zh", "ja", "ko"))
    approved = []
    glossary = []
    for term in repo.approved_terms(book_id):
        pattern = _term_pattern(term.term_src)
        if term.term_src.isascii():
            approved.append(pattern)
        if not term.local_context.strip() and len(term.term_src.split()) < 4:
            glossary.append((pattern, term.term_src, term.term_tgt))

    issues = []
    chapters_checked = paragraphs_checked = titles_checked = 0

    def check(chapter_seq: int, paragraph_id: str | None, source: str, target: str) -> None:
        for severity, code, detail in _find_issues(
            source, target, cjk=cjk, ocr=book.source_type == "ocr",
            approved=approved, glossary=glossary,
        ):
            issues.append(AuditIssue(
                severity, code, chapter_seq, paragraph_id, detail, _excerpt(source), _excerpt(target)
            ))

    for seq, chapter in enumerate(repo.chapters(book_id), 1):
        if chapter_seqs is not None and seq not in chapter_seqs:
            continue
        rows = repo.paragraphs(chapter.id)
        active = [p for p in rows if p.status != ParagraphStatus.SKIPPED]
        if rows and not active:
            continue
        chapters_checked += 1
        if chapter.title_tgt.strip():
            titles_checked += 1
            check(seq, None, chapter.title, chapter.title_tgt)
        for row in active:
            if (
                row.role not in (ParagraphRole.REFERENCE, ParagraphRole.DIVIDER)
                and row.status in (ParagraphStatus.DRAFTED, ParagraphStatus.POLISHED)
                and row.text_final.strip()
            ):
                paragraphs_checked += 1
                check(seq, row.id, row.source_text, row.text_final)
    return AuditReport(book_id, chapters_checked, paragraphs_checked, titles_checked, tuple(issues))


def validate_requeue_codes(codes: Collection[str]) -> None:
    unknown = sorted(set(codes).difference(RULE_CODES))
    if unknown:
        names = ", ".join(repr(code) for code in unknown)
        raise ValueError(f"Unknown --requeue-code {names}. Legal rule codes: {', '.join(RULE_CODES)}")


def requeue_audited_paragraphs(
    repo: BookRepository,
    report: AuditReport,
    min_severity: AuditSeverity | str = AuditSeverity.HIGH,
    codes: Collection[str] | None = None,
) -> list[str]:
    """Reset flagged paragraphs by code, or by severity when no codes are given."""
    minimum = AuditSeverity(min_severity) if codes is None else None
    if codes is not None:
        validate_requeue_codes(codes)
    ids = list(dict.fromkeys(
        issue.paragraph_id for issue in report.issues
        if issue.paragraph_id is not None
        and (issue.code in codes if codes is not None else (
            minimum == AuditSeverity.MEDIUM or issue.severity == AuditSeverity.HIGH
        ))
    ))
    if ids:
        repo.reset_paragraphs(paragraph_ids=ids)
    return ids
