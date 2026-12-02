from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from typbook.domain.models import (
    AssetRecord,
    BookRecord,
    ChapterRecord,
    CleanAuditRecord,
    ParagraphRecord,
)


@dataclass(frozen=True)
class PageDiagnostics:
    page: int
    width: float
    height: float
    rotation: int
    kind: str
    effective_characters: int
    pua: int
    replacements: int
    images: int
    largest_image_ratio: float
    drawings: int
    fonts: tuple[str, ...]
    raw_characters: int

    @property
    def background(self) -> bool:
        return self.largest_image_ratio >= 0.90


@dataclass(frozen=True)
class ParseDiagnostics:
    effective_characters: int
    suspected_scan_pages: tuple[int, ...]
    rejected: bool
    pages: tuple[PageDiagnostics, ...] = ()
    total_pages: int = 0
    cross_page_merges: int = 0
    pua_codepoints: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class ParseResult:
    book: BookRecord
    chapters: tuple[ChapterRecord, ...]
    paragraphs: tuple[ParagraphRecord, ...]
    diagnostics: ParseDiagnostics
    clean_logs: tuple[CleanAuditRecord, ...] = ()
    assets: list[AssetRecord] = field(default_factory=list)


class BookParser(Protocol):
    def parse(
        self, source: Path, *, pages: tuple[int, int] | None = None,
        title: str | None = None, author: str | None = None,
        source_lang: str = "en", target_lang: str = "zh-Hans", allow_low_text: bool = False,
    ) -> ParseResult: ...
