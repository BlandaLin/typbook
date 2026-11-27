"""Markdown block boundaries and source-text normalization."""

import json
import re
from dataclasses import dataclass
from html import unescape
from string import punctuation

from typbook.domain.models import ParagraphRole as Role
from typbook.parser.markdown_elements import (
    BREAK,
    CALLOUT,
    CAPTION,
    HTML_TABLE,
    HTML_TABLE_END,
    IMAGE,
    TABLE_RULE,
    grid_metadata,
    html_grid,
    image_reference,
    pipe_grid,
    starts_table,
)
from typbook.parser.text import DIVIDER, WRAPPED_WORD_HYPHEN, join_text

FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^[ \t]*(#{1,6})(?:[ \t]+|$)(.*)$")
QUOTE = re.compile(r"^[ \t]*>[ \t]?")
FOOTNOTE = re.compile(r"^\s*(?:\\\*+|†|‡|\[\^[^\]]+\]:)\s+")
LIST = re.compile(r"^[ \t]*(?:[-+*]|\d{1,9}[.)])[ \t]+")
INLINE_MARKDOWN = re.compile(
    rf"\\([{re.escape(punctuation)}])|(`+)(?!`).*?(?<!`)\2(?!`)|`+", re.DOTALL,
)
SUPERSCRIPT_DIGITS = "⁰¹²³⁴⁵⁶⁷⁸⁹"
NOTE_DIGITS = str.maketrans(SUPERSCRIPT_DIGITS, "0123456789")
NOTE_PUNCTUATION = ".,;:?!”’\"')]。，；：？！"
SUPERSCRIPT_CONTEXT = re.compile(
    r"(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)|\$[^$\n]+\$|\\\(.+?\\\)"
    rf"|(?P<base>(?<!\w)\w+?|[{re.escape(NOTE_PUNCTUATION)}])"
    rf"(?P<digits>[{SUPERSCRIPT_DIGITS}]+)"
)
EXPONENT_BASES = {
    "mm", "cm", "dm", "km", "um", "nm", "pm", "fm", "ft", "yd", "in", "mi", "au", "pc", "ly",
    "ha", "ml", "cl", "dl", "gal", "qt", "pt", "ms", "us", "ns", "ps", "sec", "min", "hr",
    "mol", "kg", "mg", "ug", "ng", "lb", "oz", "pa", "kpa", "mpa", "gpa", "hz", "khz", "mhz",
    "ghz", "kw", "mw", "gw", "kwh", "kv", "mv", "ma", "ev", "kev", "mev", "gev", "rad", "sr",
    "ohm", "mc", "sin", "cos", "tan", "cot", "csc", "sinh", "cosh", "tanh", "ln", "log", "exp",
}
YEAR = re.compile(r"(?:1[7-9]|20)[0-9]{2}")
LATIN_WORD = re.compile(r"[A-Za-z]{2,}")
MATH_OPERATOR = re.compile(r"[=+*/^×÷−±]\s*$")
MATH_GROUP = re.compile(
    r"[=+*/^×÷−±]|\b[a-z0-9]\s*-\s*[a-z0-9]\b|^\s*(?:[A-Za-z]|\d[\d.,]*)\s*$"
)
HEADINGS = (Role.HEADING_1, Role.HEADING_2, Role.HEADING_3, Role.HEADING_4)


def _is_math(line: str) -> bool:
    return line.lstrip().startswith("$$") or line.strip() == r"\["


def _code_fence(line: str) -> re.Match[str] | None:
    match = FENCE.fullmatch(line)
    if match and (match[1][0] != "`" or "`" not in match[2]):
        return match
    return None


def _fence_after(line: str, fence: str) -> str:
    if fence in {"$$", r"\]"}:
        return "" if fence in line else fence
    if match := _code_fence(line):
        marks, suffix = match.groups()
        if not fence:
            return marks
        if marks.startswith(fence) and not suffix.strip():
            return ""
    if not fence and _is_math(line):
        stripped = line.lstrip()
        if stripped.startswith("$$"):
            return "" if "$$" in stripped[2:] else "$$"
        return r"\]"
    return fence


@dataclass(frozen=True)
class Block:
    text: str
    role: Role = Role.BODY
    prose: bool = False
    asset_ref: str = ""
    meta_json: str | None = None


def _superscript_note(match: re.Match[str]) -> str:
    base, digits = match["base"], match["digits"]
    if base is None or len(digits) > 3:
        return match[0]
    before = match.string[:match.start()]
    # Asterisks bracketing the word or year are Markdown delimiters.
    prefix = before.rstrip("*")
    width = len(before) - len(prefix)
    if (
        width in (1, 2) and (not prefix or not prefix[-1].isalnum())
        and match.string.startswith("*" * width, match.end())
    ):
        before = prefix
    if YEAR.fullmatch(base):
        if re.search(r"\d[.,]$", before) or MATH_OPERATOR.search(before):
            return match[0]
    elif LATIN_WORD.fullmatch(base):
        if base.lower() in EXPONENT_BASES or MATH_OPERATOR.search(before):
            return match[0]
    elif base not in NOTE_PUNCTUATION:
        return match[0]
    elif base in {")", "]"}:
        group = before.rsplit("(" if base == ")" else "[", 1)
        if len(group) == 2 and MATH_GROUP.search(group[1]):
            return match[0]
    return f"{base}[^{digits.translate(NOTE_DIGITS)}]"


def _text_block(
    text: str, role: Role = Role.BODY, *, prose: bool = False, normalize_notes: bool = True,
) -> Block:
    if prose:
        text = WRAPPED_WORD_HYPHEN.sub("", text)
    if normalize_notes:
        text = SUPERSCRIPT_CONTEXT.sub(_superscript_note, text)
    text = INLINE_MARKDOWN.sub(lambda match: match[1] or match[0], text)
    return Block(text, role, prose)


def _kind(line: str) -> str:
    stripped = line.lstrip()
    if _code_fence(line) or _is_math(line):
        return "verbatim"
    if HTML_TABLE.match(line):
        return "html-table"
    for pattern, kind in (
        (HEADING, "heading"), (QUOTE, "quote"), (FOOTNOTE, "note"),
        (DIVIDER, "divider"), (LIST, "list"), (IMAGE, "image"), (CAPTION, "caption"),
    ):
        if pattern.match(stripped):
            return kind
    if stripped.startswith("<!--"):
        return "comment"
    if stripped.startswith("|") or ("|" in stripped and TABLE_RULE.fullmatch(stripped)):
        return "table"
    return "prose"


def _nearby_line(lines: list[str], i: int) -> int:
    return i + 1 if i < len(lines) and not lines[i].strip() else i


def _caption_after(lines: list[str], i: int, *, table: bool, image_alt=None) -> tuple[str, int]:
    following = _nearby_line(lines, i)
    if following >= len(lines):
        return "", i
    candidate = lines[following].strip()
    match = CAPTION.match(candidate)
    if match and bool(match["table"]) == table:
        return _caption_text(candidate), following + 1
    implicit = image_alt in {"image", "figure", "diagram"} or (image_alt == "" and following == i)
    if (
        implicit and 0 < len(candidate) <= 120 and _kind(candidate) == "prose"
        and not starts_table(lines, following) and not verse_at(lines, following)
        and (following + 1 == len(lines) or not lines[following + 1].strip())
    ):
        return _caption_text(candidate), following + 1
    return "", i


def verse_at(lines: list[str], start: int) -> tuple[Block, int] | None:
    if not BREAK.search(lines[start]):
        return None
    fragments = []
    i = start
    while i < len(lines) and lines[i].strip() and _kind(lines[i]) == "prose":
        line = lines[i]
        pieces = [piece.strip() for piece in BREAK.split(line) if piece.strip()]
        if not pieces or max(map(len, pieces)) > 110:
            break
        fragments.extend(pieces)
        i += 1
        if not re.search(r"(?:<br\s*/?>[ \t]*| {2,}|\\)$", line, flags=re.IGNORECASE):
            break
    if len(fragments) >= 3:
        return _text_block("\n".join(fragments), Role.VERSE), i
    return None


def _visual(lines: list[str], start: int, kind: str, caption: str) -> tuple[Block, int]:
    i = start + 1
    if kind == "image":
        match = IMAGE.fullmatch(lines[start])
        alt, reference = image_reference(match)
        if not caption:
            caption, i = _caption_after(lines, i, table=False, image_alt=alt.casefold())
        return Block(caption or alt, Role.FIGURE, asset_ref=reference), i
    if kind == "html-table":
        end = next((j + 1 for j in range(start, len(lines)) if HTML_TABLE_END.search(lines[j])), None)
        if end is None:
            return _text_block(lines[start], normalize_notes=False), i
        i = end
    else:
        i += 1  # pipe divider
        while i < len(lines) and "|" in lines[i] and _kind(lines[i]) in {"table", "prose"}:
            i += 1
    text = "\n".join(lines[start:i])
    bound, end = _caption_after(lines, i, table=True) if not caption else ("", i)
    if kind == "html-table":
        grid = html_grid(text, caption or bound)
    else:
        grid = pipe_grid(lines, start, i, caption or bound)
    if grid is None:
        return _text_block(text, normalize_notes=False), i
    return Block(grid.to_markdown(), Role.TABLE, meta_json=grid_metadata(grid)), end


def _caption_text(text: str) -> str:
    return unescape(_text_block(text, Role.CAPTION).text)


def _blocks(lines: list[str]):
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip():
            continue
        kind = _kind(line)
        caption = ""
        start = i - 1
        if kind == "caption" and (following := _nearby_line(lines, i)) < len(lines):
            visual_kind = _kind(lines[following])
            for_table = CAPTION.match(line.strip())["table"]
            if (for_table and (visual_kind == "html-table" or starts_table(lines, following))) or (
                not for_table and visual_kind == "image"
            ):
                caption, start, kind = _caption_text(line.strip()), following, visual_kind
        if kind in {"image", "html-table"} or starts_table(lines, start):
            block, i = _visual(lines, start, kind, caption)
            if caption and block.role == Role.BODY:
                yield Block(caption, Role.CAPTION)
            yield block
        elif kind == "heading":
            marks, title = HEADING.fullmatch(line).groups()
            title = re.sub(r"[ \t]+#+[ \t]*$", "", title).strip()
            if title and len(marks) <= 4:
                yield _text_block(title, HEADINGS[len(marks) - 1])
            else:
                yield _text_block(line)
        elif kind == "verbatim":
            fence = _fence_after(line, "")
            while i < len(lines) and fence:
                fence = _fence_after(lines[i], fence)
                i += 1
            yield Block("\n".join(lines[start:i]), Role.VERBATIM)
        elif kind == "comment":
            while i < len(lines) and "-->" not in lines[i - 1]:
                i += 1
            yield _text_block("\n".join(lines[start:i]), normalize_notes=False)
        elif kind == "quote":
            quote = [QUOTE.sub("", line, count=1)]
            while i < len(lines) and QUOTE.match(lines[i]):
                quote.append(QUOTE.sub("", lines[i], count=1))
                i += 1
            if callout := CALLOUT.match(quote[0]):
                quote[0] = quote[0][callout.end():]
                text = "\n".join(quote).strip() or callout[1].title()
                yield Block(text, Role.CALLOUT, meta_json=json.dumps({"kind": callout[1].lower()}))
            elif text := "\n".join(quote).strip():
                yield _text_block(text, Role.BLOCKQUOTE, prose=True)
        elif kind in {"note", "list"}:
            start = i - 1
            while i < len(lines) and (
                (kind == "list" and LIST.match(lines[i]))
                or (lines[i].startswith(("  ", "\t")) and lines[i].strip()
                    and _kind(lines[i]) == "prose")
            ):
                i += 1
            yield _text_block("\n".join(lines[start:i]), Role.FOOTNOTE if kind == "note" else Role.BODY)
        elif kind == "table":
            while i < len(lines) and "|" in lines[i] and _kind(lines[i]) in {"table", "prose"}:
                i += 1
            yield _text_block("\n".join(lines[start:i]))
        elif kind == "divider":
            yield _text_block(line, Role.DIVIDER)
        elif kind == "prose" and (verse := verse_at(lines, start)):
            block, i = verse
            yield block
        else:
            role = Role.CAPTION if kind == "caption" else Role.BODY
            text = line.strip()
            while i < len(lines) and lines[i].strip() and _kind(lines[i]) == "prose":
                if starts_table(lines, i) or verse_at(lines, i):
                    break
                text, _ = join_text(text, [], lines[i].strip(), [])
                i += 1
            yield _text_block(text, role, prose=role == Role.BODY)


