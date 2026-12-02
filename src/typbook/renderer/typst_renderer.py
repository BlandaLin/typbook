"""Publish an IR book in the requested output format."""

import os
from collections.abc import Collection, Sequence
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from tempfile import NamedTemporaryFile

from typbook.domain.errors import RenderError
from typbook.renderer.base import (
    BookRenderer,
    CoverStyle,
    RenderFormat,
    RenderMode,
    RenderResult,
    RenderTheme,
)
from typbook.renderer.book_elements import asset_filename
from typbook.renderer.cover import DEFAULT_COVER, Cover
from typbook.renderer.epub_renderer import write_epub
from typbook.renderer.manuscript import Manuscript, read_manuscript
from typbook.renderer.markdown_renderer import build_markdown
from typbook.renderer.typst_builder import TEMPLATE_NAME, build_typst
from typbook.renderer.typst_compiler import compile_pdf, find_compiler, resolve_font_paths
from typbook.storage.repository import BookRepository


def _write(path: Path, data: bytes) -> None:
    # Close before replace so the same operation works on Windows.
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _validate_paths(paths: list[Path], database: Path | None, original: str) -> None:
    protected = set()
    if original:
        protected.add(Path(original).resolve())
    if database:
        protected.update(Path(str(database) + suffix).resolve()
                         for suffix in ("", "-wal", "-shm", "-journal"))
    resolved = [path.resolve() for path in paths]
    if len(set(resolved)) != len(paths):
        raise RenderError("The PDF, Typst manuscript and template need distinct output paths.")
    for path in resolved:
        if path in protected:
            raise RenderError(f"Output would overwrite a book input: {path}. Choose another --output.")
        if path.is_dir():
            raise RenderError(f"Expected an output file, found a directory: {path}")


def _template_path(source: Path, output: Path, bundled: bytes) -> Path:
    """Keep a customized sibling template when exporting into an existing project."""
    primary = source.parent / TEMPLATE_NAME
    alternate = primary.with_stem(f"{primary.stem}-{sha256(bundled).hexdigest()[:12]}")
    reserved = {source.resolve(), output.resolve()}
    for path in (primary, alternate):
        if path.resolve() in reserved:
            continue
        if not path.exists() or (path.is_file() and path.read_bytes() == bundled):
            return path
    raise RenderError(f"Both template paths in {source.parent} are occupied.")


def _asset_outputs(
    manuscript: Manuscript, parent: Path, cover_input: Path | None, cover: Cover = DEFAULT_COVER,
) -> dict[Path, bytes]:
    directory = parent / "assets"
    assets = {directory / asset_filename(asset): asset.data for asset in manuscript.assets}
    if cover.image:
        assets[directory / cover.image_name] = cover.image.data
    root = parent.resolve()
    for path, data in assets.items():
        destination = path.resolve()
        if not destination.is_relative_to(root):
            raise RenderError("Exported images must stay inside the output directory.")
        if destination == cover_input and destination.read_bytes() != data:
            raise RenderError("Exported image would overwrite the input cover.")
    return assets


def _write_assets(assets: dict[Path, bytes]) -> None:
    for path, data in assets.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_bytes() != data:
            _write(path, data)


class TypstRenderer(BookRenderer):
    def render(
        self, repository: BookRepository, book_id: str, output: Path, *,
        format: RenderFormat | str = RenderFormat.PDF,
        mode: RenderMode | str = RenderMode.MONOLINGUAL,
        theme: RenderTheme | str = RenderTheme.ACADEMIC_A5,
        allow_partial: bool = False, typst: str | Path | None = None,
        font_paths: Sequence[str | Path] = (), strict_fonts: bool = True,
        chapter_seq_indices: Collection[int] | None = None,
        show_toc: bool = False, latin_font: str | None = None,
        recto: bool = False, colophon: bool = False, colophon_date: str | None = None,
        cover_style: CoverStyle | str = CoverStyle.CLASSIC, subtitle: str = "",
        translator: str = "", series_name: str = "", cover_image: str | Path | None = None,
    ) -> RenderResult:
        format, mode, theme = RenderFormat(format), RenderMode(mode), RenderTheme(theme)
        if mode == RenderMode.SOURCE and format != RenderFormat.MARKDOWN:
            raise RenderError("--mode source requires --format markdown.")
        output = Path(output).absolute()
        manuscript = read_manuscript(
            repository, book_id, allow_partial=allow_partial,
            chapter_seq_indices=chapter_seq_indices, source_only=mode == RenderMode.SOURCE,
        )
        if not manuscript.chapters:
            raise RenderError("The selected chapters have no unskipped paragraphs to export.")
        pdf = format == RenderFormat.PDF
        compiler = find_compiler(typst) if pdf else None
        fonts = resolve_font_paths(font_paths) if pdf else ()
        source = None
        version = None
        warnings: tuple[str, ...] = ()
        database = repository.database_path
        original = manuscript.book.source_path
        cover = Cover.from_options(cover_style, subtitle, translator, series_name, cover_image, book_id)
        cover_input = Path(cover_image).resolve() if cover_image is not None else None
        if cover_input is not None:
            reserved = [output, output.with_suffix(".typ")] if pdf else [output]
            if cover_input in {path.resolve() for path in reserved}:
                raise RenderError("Output would overwrite the cover image.")

        if format == RenderFormat.EPUB:
            _validate_paths([output], database, original)
            write_epub(
                manuscript, output, mode=mode, theme=theme, cover=cover,
                colophon=colophon, colophon_date=colophon_date,
            )
        elif format == RenderFormat.MARKDOWN:
            assets = _asset_outputs(manuscript, output.parent, cover_input)
            _validate_paths([output, *assets], database, original)
            content = build_markdown(manuscript, mode=mode)
            output.parent.mkdir(parents=True, exist_ok=True)
            _write_assets(assets)
            _write(output, content.encode("utf-8"))
        else:
            source = output.with_suffix(".typ") if pdf else output
            bundled = files("typbook.renderer").joinpath("assets", TEMPLATE_NAME).read_bytes()
            template = _template_path(source, output, bundled)
            assets = _asset_outputs(manuscript, source.parent, cover_input, cover)
            _validate_paths([source, template, *assets] + ([output] if pdf else []), database, original)
            content = build_typst(
                manuscript, mode=mode, theme=theme, template_name=template.name,
                show_toc=show_toc, latin_font=latin_font, cover=cover,
                recto=recto, colophon=colophon, colophon_date=colophon_date,
            )
            output.parent.mkdir(parents=True, exist_ok=True)
            _write_assets(assets)
            if not template.exists():
                _write(template, bundled)
            _write(source, content.encode("utf-8"))
            if compiler is not None:
                result = compile_pdf(source, output, root=source.parent, compiler=compiler,
                                     font_paths=fonts, strict_fonts=strict_fonts)
                version, warnings = result.version, result.warnings
        return RenderResult(
            output_path=output, source_path=source, chapter_count=len(manuscript.chapters),
            translated_count=manuscript.translated_count, fallback_count=manuscript.fallback_count,
            compiler_version=version, diagnostics=warnings,
        )
