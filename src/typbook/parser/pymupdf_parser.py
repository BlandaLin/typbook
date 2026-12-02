from collections import Counter
from dataclasses import replace
from hashlib import file_digest
from pathlib import Path

import pymupdf

from typbook.domain.errors import TypbookError
from typbook.domain.languages import normalize_source_language, normalize_target_language
from typbook.domain.models import BookRecord, SourceType
from typbook.parser.base import BookParser, ParseResult
from typbook.parser.geometry import (
    describe_page,
    extract_page,
    page_numbers,
)
from typbook.parser.native_cleanup import strip_marginals
from typbook.parser.native_profile import build_profile
from typbook.parser.structure import assemble, check_text
from typbook.parser.text import normalize_glyphs
from typbook.parser.visuals import collect_bitmaps, detect_visuals


class PyMuPDFBookParser(BookParser):
    def parse(
        self, source: Path, *, pages: tuple[int, int] | None = None,
        title: str | None = None, author: str | None = None,
        source_lang: str = "en", target_lang: str = "zh-Hans", allow_low_text: bool = False,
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
                covers = {n for _, name, n in outline
                          if name.strip().casefold() in {"cover", "front cover", "封面"}}
                # Running furniture and modal typography need evidence from the entire book,
                # including when the requested output is a single physical page.
                image_pages, repeated = collect_bitmaps(doc)
                geometry = []
                for native, images in zip(doc, image_pages, strict=True):
                    number = native.number + 1
                    drawings = native.get_drawings()
                    visuals = detect_visuals(native, images.candidates, repeated, drawings, digest,
                                             render=number in numbers and number not in covers)
                    geometry.append(extract_page(native, images, len(drawings), visuals))
                    if number in numbers:
                        visuals.record_masks(digest, number)
        except (RuntimeError, pymupdf.FileDataError) as exc:
            raise TypbookError(f"Cannot read PDF {source.name}: {exc}") from exc

        book = BookRecord(id=digest, source_sha256=digest, source_path=str(source),
                          source_type=SourceType.NATIVE_PDF,
                          title=title or meta.get("title") or source.stem,
                          author=author if author is not None else (meta.get("author") or ""),
                          source_language=normalize_source_language(source_lang),
                          target_language=normalize_target_language(target_lang))
        removed, intentional_blanks = strip_marginals(geometry, book.id, outline)
        logs = [log for log in removed if log.page in numbers]
        profile = build_profile([p for p in geometry if p.number not in covers])
        selected = [geometry[n - 1] for n in numbers]
        logs.extend(log for page in selected for log in page.visuals.logs)
        details = [describe_page(p, p.number in covers) for p in selected]
        pua = Counter()
        for page in selected:
            pua.update(page.pua)
        codes = tuple((f"U+{ord(c):04X}", count) for c, count in pua.most_common())
        diagnostics = check_text(details, total, allow_low_text, codes)
        excluded = {p.page for p in details if p.kind in {"cover", "image", "blank"}}
        preceding = [page for page in geometry[:numbers.start - 1] if page.number not in covers]
        chapters, paragraphs, merges, shells = assemble(
            selected, profile, outline, book.id, excluded, preceding=preceding,
            transparent=intentional_blanks - covers,
        )
        logs.extend(shells)
        assets = {}
        for page in selected:
            for region in page.visuals.regions:
                if region.asset:
                    assets.setdefault(region.asset.sha256, region.asset)
        return ParseResult(book, chapters, paragraphs, replace(diagnostics, cross_page_merges=merges),
                           tuple(logs), assets=list(assets.values()))
