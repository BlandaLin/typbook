"""Convert EPUB spine documents into the shared book IR."""

import json
import posixpath
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from hashlib import file_digest
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from typbook.domain.errors import TypbookError
from typbook.domain.headings import is_reference_heading
from typbook.domain.languages import normalize_source_language, normalize_target_language
from typbook.domain.models import (
    AssetRecord,
    BookRecord,
    ChapterRecord,
    CleanAuditRecord,
    ParagraphRecord,
    SourceType,
)
from typbook.domain.models import (
    ParagraphRole as Role,
)
from typbook.parser.base import BookParser, ParseDiagnostics, ParseResult
from typbook.parser.epub_html import EpubBlock, extract_html
from typbook.parser.epub_images import DECORATIVE_MIN, LOGO_CHAPTERS, LOGO_MAX, read_asset
from typbook.parser.epub_package import Archive, Package, TocEntry, read_package, resolve_href

HEADINGS = (Role.HEADING_1, Role.HEADING_2, Role.HEADING_3, Role.HEADING_4)
OPENING_ELEMENTS = {Role.FIGURE, Role.CAPTION, Role.DIVIDER}
NOTES = re.compile(r"(?:notes|end[ -]?notes)\s*[:：]?", re.IGNORECASE)
EMPHASIS = re.compile(r"(?<!\*)(\*{1,2})(?=\S)(.+?)(?<=\S)\1(?!\*)")


@dataclass
class _Section:
    document: str
    title: str
    blocks: list[EpubBlock]
    opening_heading: EpubBlock | None = None


def _plain_title(text: str) -> str:
    return " ".join(EMPHASIS.sub(r"\2", text).split())


def _same_title(first: str, second: str) -> bool:
    return _plain_title(first).casefold() == _plain_title(second).casefold()


def _sections(document: str, blocks: list[EpubBlock], toc: dict[str, TocEntry]):
    fallback = posixpath.splitext(posixpath.basename(document))[0]
    top = next((heading for heading in HEADINGS if any(b.role == heading for b in blocks)), None)
    targets = {
        anchor for block in blocks for anchor in block.anchors
        if anchor in toc and (not toc[anchor].subsection or block.role == Role.HEADING_1)
    }
    section = _Section(document, toc[""].title if "" in toc else "", [])
    leading = True
    for block in blocks:
        anchor_title = next((toc[anchor].title for anchor in block.anchors if anchor in targets), "")
        starts_anchor = anchor_title and (
            not leading or section.title and not _same_title(anchor_title, section.title)
        )
        starts_heading = (
            block.role == top and not leading and not targets and (not toc or top == Role.HEADING_1)
        )
        if section.blocks and (starts_anchor or starts_heading):
            yield section
            section = _Section(document, "", [])
            leading = True
        if anchor_title:
            section.title = anchor_title
        if leading and block.role in HEADINGS:
            if not section.title:
                section.title = _plain_title(block.text)
            if _same_title(section.title, block.text):
                section.opening_heading = block
        if not section.title and leading and block.role not in OPENING_ELEMENTS:
            section.title = fallback
        section.blocks.append(block)
        leading = leading and block.role in OPENING_ELEMENTS
    if section.blocks:
        section.title = section.title or fallback
        yield section


def _candidate_images(archive: Archive, package: Package, sections: list[_Section], book_id: str):
    resources: dict[str, AssetRecord | None] = {}
    links: dict[tuple[str, str], tuple[str, AssetRecord | None]] = {}
    chapters: dict[str, set[int]] = defaultdict(set)
    for index, section in enumerate(sections):
        for block in section.blocks:
            if not block.asset_ref:
                continue
            key = (section.document, block.asset_ref)
            if key not in links:
                resolved = resolve_href(*key)
                path = resolved[0] if resolved else ""
                if path and path not in package.encrypted and path not in resources:
                    resources[path] = read_asset(archive, path, book_id)
                links[key] = path, resources.get(path)
            _, asset = links[key]
            if asset and max(asset.width, asset.height) <= LOGO_MAX:
                chapters[asset.sha256].add(index)
    repeated = {digest for digest, indices in chapters.items() if len(indices) >= LOGO_CHAPTERS}
    return links, repeated


def _chapter_role(title: str) -> Role:
    title = _plain_title(title)
    if is_reference_heading(title):
        return Role.REFERENCE
    if NOTES.fullmatch(title):
        return Role.ENDNOTE
    return Role.BODY


def _decoration(asset: AssetRecord, repeated: set[str]) -> str | None:
    if min(asset.width, asset.height) < DECORATIVE_MIN:
        return "epub_tiny_image"
    if asset.sha256 in repeated:
        return "epub_repeated_logo"
    return None


def _assemble(archive: Archive, package: Package, book: BookRecord) -> ParseResult:
    sections = [
        section
        for path in package.spine
        for section in _sections(path, extract_html(archive.html(path)), package.toc.get(path, {}))
    ]
    links, repeated = _candidate_images(archive, package, sections, book.id)
    assets: dict[str, AssetRecord] = {}
    chapters: list[ChapterRecord] = []
    paragraphs: list[ParagraphRecord] = []
    logs: list[CleanAuditRecord] = []
    for section in sections:
        rows: list[tuple[EpubBlock, str | None]] = []
        for block in section.blocks:
            path, asset = links.get((section.document, block.asset_ref), ("", None))
            if asset and (reason := _decoration(asset, repeated)):
                logs.append(CleanAuditRecord(
                    book_id=book.id, rule=reason, before_text=path, after_text="",
                    evidence_json=json.dumps({
                        "document": section.document, "sha256": asset.sha256,
                        "width": asset.width, "height": asset.height,
                    }, ensure_ascii=False),
                ))
                continue
            if asset:
                assets.setdefault(asset.sha256, asset)
            elif block.role == Role.FIGURE:
                if not block.text:
                    continue
                block = replace(block, role=Role.CAPTION)
            rows.append((block, asset.sha256 if asset else None))
        if not rows:
            continue
        position = len(chapters) + 1
        chapter = ChapterRecord(
            id=f"{book.id}:c{position}", book_id=book.id, position=position, title=section.title,
        )
        chapters.append(chapter)
        role = _chapter_role(chapter.title)
        if len(rows) > 1:
            rows = [row for row in rows if row[0] is not section.opening_heading]
        for index, (block, digest) in enumerate(rows, 1):
            paragraphs.append(ParagraphRecord(
                id=f"{book.id}:p{len(paragraphs) + 1}", chapter_id=chapter.id, position=index,
                source_text=block.text, role=role if block.role == Role.BODY else block.role,
                asset_sha256=digest, meta_json=block.meta_json,
            ))
    characters = sum(sum(char.isalnum() for char in paragraph.source_text) for paragraph in paragraphs)
    return ParseResult(
        book, tuple(chapters), tuple(paragraphs), ParseDiagnostics(characters, (), False),
        tuple(logs), list(assets.values()),
    )


class EpubBookParser(BookParser):
    def parse(
        self, source: Path, *, pages: tuple[int, int] | None = None,
        title: str | None = None, author: str | None = None,
        source_lang: str | None = None, target_lang: str = "zh-Hans", allow_low_text: bool = False,
    ) -> ParseResult:
        if pages is not None:
            raise TypbookError("EPUB input has no fixed page range; omit --pages.")
        source = Path(source).resolve()
        try:
            with source.open("rb") as stream:
                digest = file_digest(stream, "sha256").hexdigest()
                with ZipFile(stream) as container:
                    archive = Archive(container)
                    package = read_package(archive)
                    book = BookRecord(
                        id=digest, source_sha256=digest, source_path=str(source),
                        source_type=SourceType.EPUB, title=title or package.title or source.stem,
                        author=package.author if author is None else author,
                        source_language=normalize_source_language(source_lang or package.language or "en"),
                        target_language=normalize_target_language(target_lang),
                    )
                    return _assemble(archive, package, book)
        except (BadZipFile, OSError) as exc:
            raise TypbookError(f"Cannot open EPUB container: {source.name!r}") from exc
