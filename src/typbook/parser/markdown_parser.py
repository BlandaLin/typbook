"""Deterministically import Markdown while retaining physical-page provenance."""

import json
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from string import punctuation

from typbook.domain.errors import TypbookError
from typbook.domain.headings import is_reference_heading
from typbook.domain.models import (
    BookRecord,
    ChapterRecord,
    CleanAuditRecord,
    ParagraphRecord,
    SourceType,
)
from typbook.domain.models import ParagraphRole as Role
from typbook.parser.base import BookParser, PageDiagnostics, ParseDiagnostics, ParseResult
from typbook.parser.text import DIVIDER, WRAPPED_WORD_HYPHEN, cjk, join_text, normalize_glyphs

ANCHOR = re.compile(r"^[ \t]*<!--[ \t]*typbook:page[ \t]+([1-9][0-9]*)[ \t]*-->[ \t]*$")
FENCE = re.compile(r"^[ \t]*(`{3,})([^`]*)$")
TOKEN = re.compile(
    r"<[|｜]ref[|｜]>(?P<label>[^<]*)<[|｜]/ref[|｜]>"
    r"|<[|｜](?P<location>det|box)[|｜]>[^<]*<[|｜]/(?P=location)[|｜]>"
    r"|(?P<end>\n|\Z)"
)
FURNITURE = {
    "header": "running_header", "footer": "running_footer", "page_number": "page_number",
    "stamp": "stamp",
}
GROUNDED_HEADINGS = {"title": "# ", "sub_title": "## "}
HEADING = re.compile(r"^[ \t]*(#{1,6})(?:[ \t]+|$)(.*)$")
QUOTE = re.compile(r"^[ \t]*>[ \t]?")
FOOTNOTE = re.compile(r"^\s*(?:\\\*+|†|‡|\[\^[^\]]+\]:)\s+")
CAPTION = re.compile(
    r"^(?:fig\.?|figure|table|图|表)\s*(?:\d|[IVXLCDM]+\b|[:：])", re.IGNORECASE,
)
LIST = re.compile(r"^[ \t]*(?:[-+*]|\d{1,9}[.)])[ \t]+")
IMAGE = re.compile(r"^[ \t]*!\[[^\]]*\](?:\(.*\)|\[[^\]]*\])[ \t]*$")
TABLE_RULE = re.compile(r"^[ \t]*\|?[ \t]*:?-+:?(?:[ \t]*\|[ \t]*:?-+:?)+[ \t]*\|?[ \t]*$")
CLOSERS = "\"'”’»）)」』】]》〉"
STOP = re.compile(rf"[.!?。！？:：…][{re.escape(CLOSERS)}]*(?:\[\^[^\]]+\])*$")
CONTINUATION = re.compile(r"[a-z—…]|--|\.{3}")
UNFINISHED_CLAUSE = re.compile(
    r"(?:[,;—]|--|(?<![\w'’-])(?:a|an|the|of|in|on|at|to|for|from|by|with|into|"
    r"and|or|but|as|that|which|who|whose))$",
    re.IGNORECASE,
)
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


def _fence_after(line: str, fence: int) -> int:
    match = FENCE.fullmatch(line)
    if match is None:
        return fence
    marks, suffix = match.groups()
    if not fence:
        return len(marks)
    return 0 if len(marks) >= fence and not suffix.strip() else fence


def _grounded_lines(text: str):
    """Clean physical glyphs and strip grounding metadata outside fences."""
    text = normalize_glyphs(text).replace("\r\n", "\n").replace("\r", "\n")
    fence = 0
    cursor = 0
    while cursor <= len(text):
        if fence:
            newline = text.find("\n", cursor)
            end = len(text) if newline == -1 else newline
            line = text[cursor:end]
            fence = _fence_after(line, fence)
            yield line, "", True
            cursor = end + 1
            continue
        parts = []
        label = ""
        for match in TOKEN.finditer(text, cursor):
            parts.append(text[cursor:match.start()])
            cursor = match.end()
            if match["end"] is not None:
                cursor = match.start() + 1
                break
            if match["label"] is not None:
                if any(part.strip() for part in parts):
                    yield "".join(parts), label, False
                    parts.clear()
                label = match["label"].strip().casefold()
        line = "".join(parts)
        fence = _fence_after(line, 0)
        yield line, label, bool(fence)


def close_page_fence(markdown: str) -> str:
    fence = 0
    for line, _, fenced in _grounded_lines(markdown):
        fence = _fence_after(line, fence) if fenced else 0
    separator = "" if markdown.endswith(("\n", "\r")) else "\n"
    return f"{markdown}{separator}{'`' * fence}" if fence else markdown


def clean_grounding(
    markdown: str, *, book: BookRecord, page: int | None = None,
) -> tuple[str, tuple[CleanAuditRecord, ...]]:
    """Remove grounding tags and explicitly labelled furniture, recording every removal."""
    output, logs, removed = [], [], []
    kind = ""

    def finish_block():
        if removed:
            logs.append(CleanAuditRecord(
                id=f"{book.id}:md:clean:{page or 0}:{len(logs) + 1}", book_id=book.id,
                rule=FURNITURE[kind], before_text="\n".join(removed), after_text="",
                page=page, evidence_json=json.dumps({"grounding_label": kind}),
            ))
            removed.clear()

    for line, label, fenced in _grounded_lines(markdown):
        anchor = None if fenced else ANCHOR.fullmatch(line)
        end_furniture = removed and (not line.strip() or "|" in line or _kind(line) != "prose")
        if label or anchor or fenced or end_furniture:
            finish_block()
            kind = label
        if anchor:
            page = int(anchor[1])
        if kind in FURNITURE:
            if line.strip():
                removed.append(line)
            continue
        if (
            (label == "text" or label in GROUNDED_HEADINGS)
            and line.strip() and output and output[-1].strip()
        ):
            output.append("")
        if kind in GROUNDED_HEADINGS and line.strip():
            if not fenced and not HEADING.match(line):
                title = line.strip()
                existing = re.match(r"^(#{1,6})(?=[^#\s])", title)
                line = (
                    f"{existing[1]} {title[existing.end():]}" if existing
                    else GROUNDED_HEADINGS[kind] + title
                )
            kind = ""
        output.append(line)
    finish_block()
    return "\n".join(output), tuple(logs)


def _pages(markdown: str):
    page, lines, fence = None, [], 0
    for line in markdown.split("\n"):
        anchor = None if fence else ANCHOR.fullmatch(line)
        if anchor:
            if page is not None or any(value.strip() for value in lines):
                yield page, lines
            page, lines = int(anchor[1]), []
        else:
            lines.append(line)
            fence = _fence_after(line, fence)
    yield page, lines


@dataclass(frozen=True)
class Block:
    text: str
    role: Role = Role.BODY
    prose: bool = False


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
    for pattern, kind in (
        (FENCE, "code"), (HEADING, "heading"), (QUOTE, "quote"), (FOOTNOTE, "note"),
        (DIVIDER, "divider"), (LIST, "list"), (IMAGE, "image"), (CAPTION, "caption"),
    ):
        if pattern.match(stripped):
            return kind
    if stripped.rstrip() == r"\[" or stripped.startswith(("$$", "<!--", "<table")):
        return "delimiter"
    if stripped.startswith("|") or TABLE_RULE.fullmatch(stripped):
        return "table"
    return "prose"


def _blocks(lines: list[str]):
    i = 0
    after_image = False
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip():
            # Across one blank line, treat only a short standalone line as an image caption.
            after_image = (
                after_image and i < len(lines) and 0 < len(lines[i].strip()) <= 120
                and (i + 1 == len(lines) or not lines[i + 1].strip() or _kind(lines[i + 1]) != "prose")
            )
            continue
        kind = _kind(line)
        if kind == "heading":
            marks, title = HEADING.fullmatch(line).groups()
            title = re.sub(r"[ \t]+#+[ \t]*$", "", title).strip()
            if title and len(marks) <= 4:
                yield _text_block(title, HEADINGS[len(marks) - 1])
            else:
                yield _text_block(line)
        elif kind == "code":
            start, fence = i - 1, _fence_after(line, 0)
            while i < len(lines) and fence:
                fence = _fence_after(lines[i], fence)
                i += 1
            yield Block("\n".join(lines[start:i]))
        elif kind == "delimiter":
            start = i - 1
            pairs = {"$$": "$$", r"\[": r"\]", "<!--": "-->", "<table": "</table>"}
            opening, closing = next(
                (opening, closing) for opening, closing in pairs.items()
                if line.lstrip().startswith(opening)
            )
            if closing not in line.lstrip()[len(opening):]:
                while i < len(lines):
                    i += 1
                    if closing in lines[i - 1]:
                        break
            yield _text_block("\n".join(lines[start:i]), normalize_notes=False)
        elif kind == "quote":
            quote = [QUOTE.sub("", line, count=1)]
            while i < len(lines) and QUOTE.match(lines[i]):
                quote.append(QUOTE.sub("", lines[i], count=1))
                i += 1
            if text := "\n".join(quote).strip():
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
        elif kind == "table" or _starts_table(lines, i - 1):
            start = i - 1
            while i < len(lines) and "|" in lines[i] and _kind(lines[i]) in {"table", "prose"}:
                i += 1
            yield _text_block("\n".join(lines[start:i]))
        elif kind in {"image", "divider"}:
            yield _text_block(line, Role.DIVIDER if kind == "divider" else Role.BODY)
        else:
            role = Role.CAPTION if kind == "caption" or after_image else Role.BODY
            text = line.strip()
            while i < len(lines) and lines[i].strip() and _kind(lines[i]) == "prose":
                if _starts_table(lines, i):
                    break
                text, _ = join_text(text, [], lines[i].strip(), [])
                i += 1
            yield _text_block(text, role, prose=role == Role.BODY)
        after_image = kind == "image"


def _starts_table(lines: list[str], i: int) -> bool:
    return "|" in lines[i] and i + 1 < len(lines) and TABLE_RULE.fullmatch(lines[i + 1]) is not None


def _reference_entries(text: str):
    entry = ""
    for line in text.splitlines():
        if LIST.match(line):
            if entry:
                yield Block(entry, Role.REFERENCE)
            entry = line.strip()
        else:
            entry, _ = join_text(entry, (), line.strip(), ())
    if entry:
        yield Block(entry, Role.REFERENCE)


def _batches(pages):
    reference_level = None
    for page, lines in pages:
        blocks = []
        for block in _blocks(lines):
            if block.role in HEADINGS:
                level = 1 + HEADINGS.index(block.role)
                name = " ".join(block.text.casefold().split())
                if is_reference_heading(name):
                    reference_level = level
                elif reference_level is not None and (
                    level <= max(reference_level, 2) or name in {"index", "notes", "endnotes", "end notes"}
                ):
                    reference_level = None
            elif reference_level is not None and block.role == Role.BODY:
                if block.prose:
                    block = Block(block.text, Role.REFERENCE)
                elif LIST.match(block.text):
                    blocks.extend(_reference_entries(block.text))
                    continue
            blocks.append(block)
        yield page, blocks


def _continuation(left: str, right: str) -> str | None:
    if STOP.search(left):
        return None
    if cjk(left.rstrip(CLOSERS + "—-")[-1:]) and cjk(right.lstrip("—-….")[:1]):
        return left + right
    if CONTINUATION.match(right) or (
        right[:1].isupper() and (
            left.count("“") > left.count("”")
            or left.count("「") > left.count("」")
            or (UNFINISHED_CLAUSE.search(left) and len(re.findall(r"\b\w+(?:['’-]\w+)*\b", left)) >= 6)
        )
    ):
        return join_text(left, [], right, [])[0]
    return None


def _assemble(batches, book, top_heading):
    chapters, paragraphs = [], []
    position = merges = 0
    tail = None
    for page, blocks in batches:
        previous_tail, tail = tail, None
        for block in blocks:
            if previous_tail is not None and block.role != Role.FOOTNOTE:
                previous = paragraphs[previous_tail]
                tail_index, previous_tail = previous_tail, None
                if (
                    block.prose and page is not None and previous.page_end == page - 1
                    and (text := _continuation(previous.source_text, block.text))
                ):
                    paragraphs[tail_index] = previous.model_copy(update={
                        "source_text": text, "page_end": page, "continues_from_prev": True,
                    })
                    tail = tail_index
                    merges += 1
                    continue
            if not chapters or block.role == top_heading:
                position = 0
                chapter_index = len(chapters) + 1
                chapters.append(ChapterRecord(
                    id=f"{book.id}:c{chapter_index}", book_id=book.id, position=chapter_index,
                    title=block.text if block.role == top_heading else "Body",
                ))
            position += 1
            paragraphs.append(ParagraphRecord(
                id=f"{book.id}:p{len(paragraphs) + 1}", chapter_id=chapters[-1].id,
                position=position, source_text=block.text, role=block.role,
                page_start=page, page_end=page,
            ))
            # Keep the main paragraph's index across trailing notes on this page.
            if block.prose:
                tail = len(paragraphs) - 1
            elif block.role != Role.FOOTNOTE:
                tail = None
    if not chapters:
        chapters.append(ChapterRecord(id=f"{book.id}:c1", book_id=book.id, position=1, title="Body"))
    return tuple(chapters), tuple(paragraphs), merges


class MarkdownBookParser(BookParser):
    def parse(
        self, source: Path, *, pages: tuple[int, int] | None = None,
        title: str | None = None, author: str | None = None,
        source_lang: str = "en", target_lang: str = "zh-CN", allow_low_text: bool = False,
    ) -> ParseResult:
        source = Path(source).resolve()
        raw = source.read_bytes()
        digest = sha256(raw).hexdigest()
        book = BookRecord(
            id=digest, source_sha256=digest, source_path=str(source), title=title or source.stem,
            source_type=SourceType.MARKDOWN,
            author=author or "", source_language=source_lang, target_language=target_lang,
        )
        return self.parse_text(raw.decode("utf-8-sig"), book=book, pages=pages)

    def parse_text(
        self, markdown: str, *, book: BookRecord, pages: tuple[int, int] | None = None,
    ) -> ParseResult:
        cleaned, logs = clean_grounding(markdown, book=book)
        all_pages = list(_pages(cleaned))
        total = max(page or 1 for page, _ in all_pages)
        lo, hi = pages or (1, total)
        if not 1 <= lo <= hi <= total:
            raise TypbookError(f"Invalid page range {lo}-{hi}; Markdown reaches page {total}.")
        batches = [(page, blocks) for page, blocks in _batches(all_pages) if lo <= (page or 1) <= hi]
        roles = {block.role for _, blocks in batches for block in blocks}
        top_heading = next((role for role in HEADINGS if role in roles), None)
        chapters, paragraphs, merges = _assemble(batches, book, top_heading)
        details = []
        for page, blocks in batches:
            text = "\n".join(block.text for block in blocks)
            details.append(PageDiagnostics(
                page or 1, 0, 0, 0, "body" if blocks else "blank",
                sum(char.isalnum() for char in text), 0, 0, 0, 0, 0, (), len(text),
            ))
        diagnostics = ParseDiagnostics(
            sum(page.effective_characters for page in details), (), False, tuple(details), total,
            cross_page_merges=merges,
        )
        scoped_logs = tuple(log for log in logs if lo <= (log.page or 1) <= hi)
        return ParseResult(book, chapters, paragraphs, diagnostics, scoped_logs)
