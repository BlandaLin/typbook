"""Compile a chapter sample locally and serve its rasterized pages for the session."""

import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pymupdf as fitz
from fastapi import APIRouter, HTTPException, Request, Response

from typbook.domain.errors import RenderError
from typbook.domain.models import ParagraphStatus
from typbook.renderer.base import RenderFormat
from typbook.renderer.typst_renderer import TypstRenderer
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.web.book_catalog import find_book
from typbook.web.book_export import LayoutOptions

router = APIRouter()
_CACHE_LIMIT = 6
_TYPST_UNAVAILABLE = {
    "status": "unavailable",
    "reason": "typst_not_found",
    "message": "未探测到本机 Typst 编译器，可先使用右侧模拟版面或直接导出 EPUB 3 / Markdown。",
}


class PreviewOptions(LayoutOptions):
    allow_partial: bool = True
    max_pages: int = 3
    dpi: int = 130


def _local_path(path: str) -> bool:
    return not path.replace("\\", "/").startswith("//")


def _preview_compiler(*configured_paths: str | None) -> Path | None:
    for value in configured_paths:
        if not value or not _local_path(value):
            continue
        try:
            path = Path(value).expanduser()
            executable = os.name != "nt" or path.suffix.casefold() in {".exe", ".com"}
            if executable and _local_path(str(path)) and path.is_file() and os.access(path, os.X_OK):
                return path.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
    found = shutil.which("typst")
    return Path(found) if found and _local_path(found) else None


def _sample_chapter(repo, book_id, requested):
    chapters = repo.selected_chapters(book_id, requested)
    numbers = range(1, len(chapters) + 1) if requested is None else sorted(set(requested))
    for number, chapter in zip(numbers, chapters, strict=True):
        available = repo.db.execute(
            "SELECT 1 FROM paragraphs WHERE chapter_id=? AND status<>? LIMIT 1",
            (chapter.id, ParagraphStatus.SKIPPED),
        ).fetchone()
        if available:
            return number
    raise RenderError("The preview selection has no unskipped paragraphs.")


def _rasterize(pdf, directory, preview_id, max_pages, dpi):
    pages = []
    directory.mkdir()
    with fitz.open(pdf) as document:
        total_pages = document.page_count
        if not total_pages:
            raise RenderError("The sample contains no pages.")
        for page_index in range(min(total_pages, max_pages)):
            image = document[page_index].get_pixmap(dpi=dpi, alpha=False)
            page = page_index + 1
            image.save(directory / f"{page}.png")
            pages.append({
                "page": page, "url": f"/api/previews/{preview_id}/{page}",
                "width": image.width, "height": image.height,
            })
    return total_pages, pages


def _publish(state, preview_id, directory, page_count):
    if len(state.preview_pages) >= _CACHE_LIMIT:
        oldest = next(iter(state.preview_pages))
        old_folder = state.work_dir / f"preview-{oldest}"
        for page in range(1, state.preview_pages[oldest] + 1):
            (old_folder / f"{page}.png").unlink(missing_ok=True)
        old_folder.rmdir()
        del state.preview_pages[oldest]
    directory.replace(state.work_dir / f"preview-{preview_id}")
    state.preview_pages[preview_id] = page_count


@router.post("/api/books/{book_id}/preview")
def preview(request: Request, book_id: str, options: PreviewOptions | None = None):
    options = options or PreviewOptions()
    state = request.app.state.workbench
    database, book = find_book(state, book_id)
    prefs = state.config.preferences(discover_typst=False)
    compiler = _preview_compiler(options.typst_path, prefs["typst_path"])
    if compiler is None:
        return _TYPST_UNAVAILABLE

    max_pages = max(1, min(options.max_pages, 6))
    dpi = max(72, min(options.dpi, 220))
    preview_id = uuid4().hex
    settings = options.render_settings(prefs, state.workspace)
    try:
        with TemporaryDirectory(dir=state.work_dir) as scratch:
            scratch = Path(scratch)
            with connect(database, read_only=True) as connection:
                repo = BookRepository(connection)
                chapter = _sample_chapter(repo, book.id, options.chapters)
                result = TypstRenderer().render(
                    repo, book.id, scratch / "sample.pdf", format=RenderFormat.PDF,
                    chapter_seq_indices=[chapter], typst=compiler, strict_fonts=False, **settings,
                )
            directory = scratch / "pages"
            with state.preview_lock:
                total_pages, pages = _rasterize(result.output_path, directory, preview_id, max_pages, dpi)
                _publish(state, preview_id, directory, len(pages))
    except (RenderError, OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(422, "无法编译 PDF 样张，请检查 Typst、字体及所选章节。") from exc

    return {
        "status": "ok", "preview_id": preview_id, "theme": settings["theme"],
        "mode": options.mode, "total_pages": total_pages, "pages": pages,
        "diagnostics": list(result.diagnostics),
    }


@router.get("/api/previews/{preview_id}/{page_num}")
def preview_page(request: Request, preview_id: str, page_num: int):
    state = request.app.state.workbench
    with state.preview_lock:
        if not 1 <= page_num <= state.preview_pages.get(preview_id, 0):
            raise HTTPException(404, "Preview page not found")
        path = state.work_dir / f"preview-{preview_id}" / f"{page_num}.png"
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise HTTPException(404, "Preview page not found") from exc
    return Response(data, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})
