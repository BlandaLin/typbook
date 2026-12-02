"""Text-level audit checks applied to paragraphs and individual table cells."""

import re
from collections import Counter
from collections.abc import Iterator
from decimal import Decimal
from enum import StrEnum
from unicodedata import category

from typbook.domain.languages import is_cyrillic, is_han, is_kana, is_latin


class AuditSeverity(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"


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
_EUROPEAN_WORD = rf"[{_LATIN}]+(?:['’‑-][{_LATIN}]+)*"
_EUROPEAN_RUN = re.compile(rf"{_EUROPEAN_WORD}(?:[ \t]+{_EUROPEAN_WORD})*")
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
    word = rf"[{_LATIN}\u0400-\u052f0-9_]"
    left = rf"(?<!{word})" if is_latin(term[0]) or is_cyrillic(term[0]) else ""
    right = rf"(?!{word})" if is_latin(term[-1]) or is_cyrillic(term[-1]) else ""
    return re.compile(left + literal + right, re.IGNORECASE)


def _mask_aside(match: re.Match[str]) -> str:
    aside = _ASIDE_LABEL.sub("", match[0])
    return _MASK if _LATIN_WORD.search(aside) and not _CJK.search(aside) else match[0]


def _latin_leak(
    source: str, target: str, approved: list[re.Pattern[str]], language: str,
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
        if language in {"fr", "de"}:
            label = "French" if language == "fr" else "German"
            for match in _EUROPEAN_RUN.finditer(visible):
                words = match[0].split()
                if any(w.islower() for w in words) and (len(words) > 1 or len(words[0]) >= 5):
                    return AuditSeverity.MEDIUM, f"{label} text in translation ({match[0]})"
            return None
        for match in _ENGLISH_RUN.finditer(visible):
            run = match[0]
            if len(run.split()) >= 2 or (len(run) >= 5 and run.islower()):
                return AuditSeverity.MEDIUM, f"English text in translation ({run})"
    return None


# x marks a source-script character, h a shared Han character in Japanese.
# Require several nearby kana, allowing kanji between them, or a sustained
# Han/Cyrillic passage. Short isolated names alone provide little evidence.
_SCRIPT_RUNS = {
    "ru": (is_cyrillic, re.compile(r"x+(?: +x+)+|x{14,}"), 8, "Cyrillic"),
    "ja": (is_kana, re.compile(r"x(?:[h ]{0,6}x){3,}"), 4, "Japanese"),
    "zh": (is_han, re.compile(r"x(?: *x){5,}"), 6, "Chinese"),
}


def _script_leak(source: str, target: str, approved: list[re.Pattern[str]], language: str):
    predicate, pattern, minimum, label = _SCRIPT_RUNS[language]

    def mask_original(match: re.Match[str]) -> str:
        aside = _ASIDE_LABEL.sub("", match[0])
        letters = [c for c in aside if c.isalpha()]
        limit = {"ru": 40, "ja": 18, "zh": 12}[language]
        if (len(letters) <= limit and len(aside.split()) <= 5 and not re.search(r"[。！？!?;；]", aside)
                and all(predicate(c) or (language == "ja" and is_han(c)) for c in letters)):
            return _MASK
        return match[0]

    visible = _FOREIGN_BRACKET_ASIDE.sub(mask_original, _NOTE_REF.sub(_MASK, _LINK.sub(_MASK, target)))
    for term in approved:
        visible = term.sub(_MASK, visible)
    script = "".join(
        "x" if predicate(c) else "h" if language == "ja" and is_han(c) else " " if c.isspace() else "|"
        for c in visible
    )
    for match in pattern.finditer(script):
        if match[0].count("x") < minimum:
            continue
        size = len(re.sub(r"[\s\0]", "", visible))
        high = source.strip() == target.strip() or script.count("x") * 100 >= 45 * size
        return (AuditSeverity.HIGH if high else AuditSeverity.MEDIUM,
                f"{label} text in translation ({visible[match.start():match.end()][:80]})")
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
    source_language: str,
    target_language: str,
    ocr: bool,
    approved: list[re.Pattern[str]],
    glossary: list[tuple[re.Pattern[str], str, str]],
) -> Iterator[tuple[AuditSeverity, str, str]]:
    leak = None
    if target_language.startswith("zh") and source_language in {"ru", "ja"}:
        leak = _script_leak(source, target, approved, source_language)
    elif target_language == "en" and source_language.startswith("zh"):
        leak = _script_leak(source, target, approved, "zh")
    elif target_language.startswith(("zh", "ja", "ko")) and not source_language.startswith("zh"):
        leak = _latin_leak(source, target, approved, source_language)
    if leak:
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
