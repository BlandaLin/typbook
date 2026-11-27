"""Render and stream complete book exports from session-owned files."""

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, PositiveInt

from typbook.domain.errors import RenderError
from typbook.renderer.base import RenderFormat, RenderMode
from typbook.renderer.typst_renderer import TypstRenderer
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.web.book_catalog import find_book

router = APIRouter()
MEDIA_TYPES = {
    RenderFormat.PDF: "application/pdf",
    RenderFormat.EPUB: "application/epub+zip",
    RenderFormat.MARKDOWN: "text/markdown",
}


class RenderOptions(BaseModel):
    format: RenderFormat = RenderFormat.PDF
    mode: RenderMode = RenderMode.MONOLINGUAL
    chapters: list[PositiveInt] | None = None
    toc: bool | None = None
    latin_font: str | None = None
    recto: bool = False
    colophon: bool = False
    allow_partial: bool | None = None
    typst_path: str | None = None
    font_paths: list[str] | None = None


@dataclass(frozen=True)
class Export:
    path: Path
    filename: str
    media_type: str


def _downloadable(output, format):
    directory = output.parent
    if format != RenderFormat.TYPST and not (
        format == RenderFormat.MARKDOWN and (directory / "assets").is_dir()
    ):
        return output, MEDIA_TYPES[format]
    entries = [path for path in sorted(directory.rglob("*")) if path.is_file()]
    bundle = directory / f"book.{format.value}.zip"
    with ZipFile(bundle, "w", compression=ZIP_DEFLATED) as archive:
        for path in entries:
            archive.write(path, arcname=path.relative_to(directory).as_posix())
    return bundle, "application/zip"


@router.post("/api/books/{book_id}/render")
def render(request: Request, book_id: str, options: RenderOptions | None = None):
    options = options or RenderOptions()
    state = request.app.state.workbench
    database, book = find_book(state, book_id)
    prefs = state.config.preferences()
    export_id = uuid4().hex
    try:
        with TemporaryDirectory(dir=state.work_dir) as directory:
            target = Path(directory) / ("book" + options.format.suffix)
            with connect(database, read_only=True) as connection:
                repo = BookRepository(connection)
                repo.selected_chapters(book.id, options.chapters)
                result = TypstRenderer().render(
                    repo, book.id, target, format=options.format, mode=options.mode,
                    chapter_seq_indices=options.chapters,
                    allow_partial=prefs["allow_partial"] if options.allow_partial is None
                    else options.allow_partial,
                    typst=(options.typst_path if options.typst_path is not None
                           else prefs["typst_path"]) or None,
                    font_paths=options.font_paths if options.font_paths is not None
                    else prefs["font_paths"],
                    show_toc=prefs["toc"] if options.toc is None else options.toc,
                    latin_font=(options.latin_font if options.latin_font is not None
                                else prefs["latin_font"]) or None,
                    recto=options.recto, colophon=options.colophon,
                )
            output, media_type = _downloadable(result.output_path, options.format)
            export = Export(state.work_dir / export_id, output.name, media_type)
            output.replace(export.path)
    except RenderError as exc:
        if options.format == RenderFormat.PDF:
            detail = "PDF export failed. Check Typst, fonts, and translation completeness."
        elif options.mode == RenderMode.SOURCE and options.format != RenderFormat.MARKDOWN:
            detail = "Source-only export requires Markdown."
        else:
            detail = "Could not export the selection. Check for skipped or untranslated text."
        raise HTTPException(422, detail) from exc
    except OSError as exc:
        raise HTTPException(422, "Could not write the export") from exc

    state.exports[export_id] = export
    return {
        "export_id": export_id, "download_url": f"/api/exports/{export_id}",
        "filename": export.filename, "format": options.format, "mode": options.mode,
        "chapter_count": result.chapter_count, "translated_count": result.translated_count,
        "fallback_count": result.fallback_count, "size_bytes": export.path.stat().st_size,
    }


@router.get("/api/exports/{export_id}")
def download(request: Request, export_id: str):
    export = request.app.state.workbench.exports.get(export_id)
    if export is None or not export.path.is_file():
        raise HTTPException(404, "Export not found")
    return FileResponse(export.path, filename=export.filename, media_type=export.media_type)
