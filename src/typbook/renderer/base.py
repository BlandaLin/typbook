from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from typbook.storage.repository import BookRepository


class RenderFormat(StrEnum):
    PDF = "pdf"
    TYPST = "typst"
    MARKDOWN = "markdown"
    EPUB = "epub"

    @property
    def suffix(self) -> str:
        return {self.PDF: ".pdf", self.TYPST: ".typ", self.MARKDOWN: ".md", self.EPUB: ".epub"}[self]


class RenderMode(StrEnum):
    MONOLINGUAL = "monolingual"
    BILINGUAL = "bilingual"
    SOURCE = "source"


class RenderTheme(StrEnum):
    ACADEMIC_A5 = "academic-a5"
    EDITORIAL_B5 = "editorial-b5"
    BILINGUAL_SPREAD = "bilingual-spread"


class CoverStyle(StrEnum):
    CLASSIC = "classic"
    SWISS = "swiss"
    ILLUSTRATED = "illustrated"


@dataclass(frozen=True)
class RenderResult:
    output_path: Path
    diagnostics: tuple[str, ...]
    source_path: Path | None = None
    chapter_count: int = 0
    translated_count: int = 0
    fallback_count: int = 0
    compiler_version: str | None = None


class BookRenderer(Protocol):
    def render(
        self, repository: BookRepository, book_id: str, output: Path, *,
        format: RenderFormat | str = RenderFormat.PDF,
        mode: RenderMode | str = RenderMode.MONOLINGUAL,
        theme: RenderTheme | str = RenderTheme.ACADEMIC_A5,
        allow_partial: bool = False,
        chapter_seq_indices: Collection[int] | None = None,
        show_toc: bool = False, latin_font: str | None = None,
        recto: bool = False, colophon: bool = False, colophon_date: str | None = None,
        cover_style: CoverStyle | str = CoverStyle.CLASSIC, subtitle: str = "",
        translator: str = "", series_name: str = "", cover_image: str | Path | None = None,
    ) -> RenderResult:
        """Export the selected book in chapter order and report render diagnostics."""
        ...
