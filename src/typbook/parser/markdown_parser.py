"""Deterministically import Markdown while retaining physical-page provenance."""

import json
import re
from hashlib import sha256
from pathlib import Path

from typbook.domain.errors import TypbookError
from typbook.domain.headings import is_reference_heading
from typbook.domain.languages import normalize_source_language, normalize_target_language
from typbook.domain.models import (
    BookRecord,
    ChapterRecord,
    CleanAuditRecord,
    ParagraphRecord,
    SourceType,
)
from typbook.domain.models import ParagraphRole as Role
from typbook.parser.base import BookParser, PageDiagnostics, ParseDiagnostics, ParseResult
from typbook.parser.markdown_blocks import (
    HEADING,
    HEADINGS,
    LIST,
    Block,
    _blocks,
    _fence_after,
    _kind,
)
from typbook.parser.markdown_elements import ASSET_URI, local_asset
from typbook.parser.text import cjk, join_text, normalize_glyphs, wrapped_word

ANCHOR = re.compile(r"^[ \t]*<!--[ \t]*typbook:page[ \t]+([1-9][0-9]*)[ \t]*-->[ \t]*$")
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
CLOSERS = "\"'”’»）)」』】]》〉"
STOP = re.compile(rf"[.!?。！？:：…][{re.escape(CLOSERS)}]*(?:\[\^[^\]]+\])*$")
CONTINUATION = re.compile(r"[a-z—…]|--|\.{3}")
UNFINISHED_CLAUSE = re.compile(
    r"(?:[,;—]|--|(?<![\w'’-])(?:a|an|the|of|in|on|at|to|for|from|by|with|into|"
    r"and|or|but|as|that|which|who|whose))$",
    re.IGNORECASE,
)
def _grounded_lines(text: str):
    """Clean physical glyphs and strip grounding metadata outside fences."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    fence = ""
    cursor = 0
    while cursor <= len(text):
        newline = text.find("\n", cursor)
        end = len(text) if newline == -1 else newline
        line = text[cursor:end]
        if fence or _kind(line) == "verbatim":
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
                    yield normalize_glyphs("".join(parts)), label, False
                    parts.clear()
                label = match["label"].strip().casefold()
        line = "".join(parts)
        protected = _kind(line) == "verbatim"
        fence = _fence_after(line, "")
        yield line if protected else normalize_glyphs(line), label, protected


def close_page_fence(markdown: str) -> str:
    fence = ""
    for line, _, fenced in _grounded_lines(markdown):
        fence = _fence_after(line, fence) if fenced else ""
    separator = "" if markdown.endswith(("\n", "\r")) else "\n"
    return f"{markdown}{separator}{fence}" if fence else markdown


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
    page, lines, fence = None, [], ""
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
            elif reference_level is not None and block.role == Role.VERSE:
                block = Block(block.text, Role.REFERENCE)
            blocks.append(block)
        yield page, blocks


def _continuation(left: str, right: str) -> str | None:
    if STOP.search(left):
        return None
    if cjk(left.rstrip(CLOSERS + "—-")[-1:]) and cjk(right.lstrip("—-….")[:1]):
        return left + right
    if wrapped_word(left, right) or CONTINUATION.match(right) or (
        right[:1].isupper() and (
            left.count("“") > left.count("”")
            or left.count("「") > left.count("」")
            or (UNFINISHED_CLAUSE.search(left) and len(re.findall(r"\b\w+(?:['’-]\w+)*\b", left)) >= 6)
        )
    ):
        return join_text(left, [], right, [])[0]
    return None


def _assemble(batches, book, top_heading, asset_root):
    chapters, paragraphs = [], []
    assets = {}
    image_cache = {}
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
            asset_sha256, metadata = None, block.meta_json
            if block.asset_ref:
                if match := ASSET_URI.fullmatch(block.asset_ref):
                    asset_sha256 = match[1].lower()
                elif book.source_type == SourceType.MARKDOWN:
                    if block.asset_ref not in image_cache:
                        image_cache[block.asset_ref] = local_asset(
                            block.asset_ref, Path(book.source_path), book.id, page, root=asset_root,
                        )
                    if asset := image_cache[block.asset_ref]:
                        assets.setdefault(asset.sha256, asset)
                        asset_sha256 = asset.sha256
                if asset_sha256 is None:
                    metadata = json.dumps({"image_ref": block.asset_ref}, ensure_ascii=False)
            paragraphs.append(ParagraphRecord(
                id=f"{book.id}:p{len(paragraphs) + 1}", chapter_id=chapters[-1].id,
                position=position, source_text=block.text, role=block.role,
                page_start=page, page_end=page,
                asset_sha256=asset_sha256, meta_json=metadata,
            ))
            # Keep the main paragraph's index across trailing notes on this page.
            if block.prose:
                tail = len(paragraphs) - 1
            elif block.role != Role.FOOTNOTE:
                tail = None
    if not chapters:
        chapters.append(ChapterRecord(id=f"{book.id}:c1", book_id=book.id, position=1, title="Body"))
    return tuple(chapters), tuple(paragraphs), merges, list(assets.values())


class MarkdownBookParser(BookParser):
    def parse(
        self, source: Path, *, pages: tuple[int, int] | None = None,
        title: str | None = None, author: str | None = None,
        source_lang: str = "en", target_lang: str = "zh-Hans", allow_low_text: bool = False,
        asset_root: Path | None = None,
    ) -> ParseResult:
        source = Path(source).resolve()
        raw = source.read_bytes()
        digest = sha256(raw).hexdigest()
        book = BookRecord(
            id=digest, source_sha256=digest, source_path=str(source), title=title or source.stem,
            source_type=SourceType.MARKDOWN,
            author=author or "", source_language=normalize_source_language(source_lang),
            target_language=normalize_target_language(target_lang),
        )
        return self.parse_text(raw.decode("utf-8-sig"), book=book, pages=pages, asset_root=asset_root)

    def parse_text(
        self, markdown: str, *, book: BookRecord, pages: tuple[int, int] | None = None,
        asset_root: Path | None = None,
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
        chapters, paragraphs, merges, assets = _assemble(
            batches, book, top_heading, asset_root.resolve() if asset_root is not None else None,
        )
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
        return ParseResult(book, chapters, paragraphs, diagnostics, scoped_logs, assets)
