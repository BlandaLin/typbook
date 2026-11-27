from collections import Counter
from dataclasses import replace
from hashlib import file_digest
from pathlib import Path

import pymupdf

from typbook.domain.errors import TypbookError
from typbook.domain.models import BookRecord, SourceType
from typbook.parser.base import BookParser, ParseResult
from typbook.parser.geometry import (
    build_profile,
    describe_page,
    extract_page,
    page_numbers,
    strip_marginals,
)
from typbook.parser.structure import assemble, check_text
from typbook.parser.text import normalize_glyphs


class PyMuPDFBookParser(BookParser):
    def parse(
        self, source: Path, *, pages: tuple[int, int] | None = None,
        title: str | None = None, author: str | None = None,
        source_lang: str = "en", target_lang: str = "zh-CN", allow_low_text: bool = False,
    ) -> ParseResult:
        source = Path(source).resolve()
        with source.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        try:
            with pymupdf.open(str(source)) as doc:
                numbers = page_numbers(doc, pages)
                total = len(doc)
                meta = doc.metadata
                outline = [(level, normalize_glyphs(name), number)
                           for level, name, number in doc.get_toc() if any(c.isalnum() for c in name)]
                # Running furniture and modal typography need evidence from the entire book,
                # including when the requested output is a single physical page.
                geometry = [extract_page(page) for page in doc]
        except (RuntimeError, pymupdf.FileDataError) as exc:
            raise TypbookError(f"Cannot read PDF {source.name}: {exc}") from exc

        book = BookRecord(id=digest, source_sha256=digest, source_path=str(source),
                          source_type=SourceType.NATIVE_PDF,
                          title=title or meta.get("title") or source.stem,
                          author=author if author is not None else (meta.get("author") or ""),
                          source_language=source_lang, target_language=target_lang)
        logs = [log for log in strip_marginals(geometry, book.id) if log.page in numbers]
        covers = {n for _, name, n in outline if name.strip().casefold() in {"cover", "front cover", "封面"}}
        profile = build_profile([p for p in geometry if p.number not in covers])
        selected = [geometry[n - 1] for n in numbers]
        details = [describe_page(p, p.number in covers) for p in selected]
        pua = Counter()
        for page in selected:
            pua.update(page.pua)
        codes = tuple((f"U+{ord(c):04X}", count) for c, count in pua.most_common())
        diagnostics = check_text(details, total, allow_low_text, codes)
        excluded = {p.page for p in details if p.kind in {"cover", "image", "blank"}}
        preceding = [page for page in geometry[:numbers.start - 1] if page.number not in covers]
        chapters, paragraphs, merges = assemble(selected, profile, outline, book.id, excluded,
                                                preceding=preceding)
        return ParseResult(book, chapters, paragraphs, replace(diagnostics, cross_page_merges=merges),
                           tuple(logs))
