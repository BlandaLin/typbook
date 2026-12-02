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
from typbook.renderer.base import CoverStyle, RenderFormat, RenderMode, RenderTheme
from typbook.renderer.typst_renderer import TypstRenderer
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.web.book_catalog import find_book, workspace_path

router = APIRouter()
MEDIA_TYPES = {
    RenderFormat.PDF: "application/pdf",
    RenderFormat.EPUB: "application/epub+zip",
    RenderFormat.MARKDOWN: "text/markdown",
}


class LayoutOptions(BaseModel):
    mode: RenderMode = RenderMode.MONOLINGUAL
    theme: RenderTheme | None = None
    chapters: list[PositiveInt] | None = None
    toc: bool | None = None
    latin_font: str | None = None
    recto: bool = False
    colophon: bool = False
    allow_partial: bool | None = None
    typst_path: str | None = None
    font_paths: list[str] | None = None
    cover_style: CoverStyle = CoverStyle.CLASSIC
    subtitle: str = ""
    translator: str = ""
    series_name: str = ""
    cover_image: str | None = None

    def render_settings(self, prefs, workspace):
        return {
            "mode": self.mode, "theme": self.theme or prefs["theme"],
            "cover_style": self.cover_style, "subtitle": self.subtitle, "translator": self.translator,
            "series_name": self.series_name,
            "cover_image": workspace_path(workspace, Path(self.cover_image)) if self.cover_image else None,
            "allow_partial": prefs["allow_partial"] if self.allow_partial is None
            else self.allow_partial,
            "font_paths": prefs["font_paths"] if self.font_paths is None else self.font_paths,
            "show_toc": prefs["toc"] if self.toc is None else self.toc,
            "latin_font": (prefs["latin_font"] if self.latin_font is None else self.latin_font)
            or None,
            "recto": self.recto, "colophon": self.colophon,
        }


class RenderOptions(LayoutOptions):
    format: RenderFormat = RenderFormat.PDF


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
                    repo, book.id, target, format=options.format,
                    chapter_seq_indices=options.chapters,
                    typst=(options.typst_path if options.typst_path is not None
                           else prefs["typst_path"]) or None,
                    **options.render_settings(prefs, state.workspace),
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
