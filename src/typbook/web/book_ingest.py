"""Import sources into managed databases using the shared native parsers."""

import re
from hashlib import file_digest
from pathlib import Path, PureWindowsPath
from shutil import copyfileobj
from tempfile import mkdtemp

import pymupdf
from fastapi import HTTPException
from pydantic import AliasChoices, Field

from typbook.domain.errors import ScanOnlyPdfError, TypbookError
from typbook.domain.languages import language_key
from typbook.domain.models import BookRecord, SourceType
from typbook.parser.docx_parser import DocxBookParser
from typbook.parser.epub_parser import EpubBookParser
from typbook.parser.markdown_parser import MarkdownBookParser
from typbook.parser.pymupdf_parser import PyMuPDFBookParser
from typbook.storage.db import connect, init_db
from typbook.storage.repository import BookRepository
from typbook.web.book_catalog import auto_skipped_chapters, workspace_path
from typbook.web.import_languages import ImportLanguages

SOURCE_SUFFIXES = {".pdf", ".epub", ".docx", ".md", ".markdown"}


class IngestOptions(ImportLanguages):
    path: str | None = Field(default=None, validation_alias=AliasChoices("path", "local_path"))
    title: str | None = None
    author: str | None = None
    allow_low_text: bool = False


def _source_suffix(source):
    suffix = source.suffix.lower()
    if suffix not in SOURCE_SUFFIXES:
        raise HTTPException(400, "Select a PDF, EPUB, DOCX or UTF-8 Markdown file")
    return suffix


def _stage(state, upload):
    name = PureWindowsPath(upload.filename or "").name
    suffix = _source_suffix(Path(name))
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(name).stem).rstrip(". ")
    if not stem or re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\..*)?", stem):
        stem = "source"
    directory = workspace_path(state.workspace, Path(".typbook/sources"))
    directory.mkdir(parents=True, exist_ok=True)
    path = Path(mkdtemp(dir=directory)) / (stem[:120] + suffix)
    try:
        with path.open("xb") as file:
            copyfileobj(upload.file, file)
    except OSError:
        _discard_upload(path)
        raise
    return path


def _discard_upload(path):
    path.unlink(missing_ok=True)
    path.parent.rmdir()


def _pdf_metadata(source):
    # An invalid PDF opened by filename can retain a MuPDF file handle on Windows.
    # Open the preflight from bytes so a failed upload can be removed immediately.
    try:
        with pymupdf.open(stream=source.read_bytes(), filetype="pdf") as document:
            metadata = document.metadata or {}
            if document.needs_pass or document.is_encrypted or metadata.get("encryption"):
                raise TypbookError("Encrypted PDFs are unsupported")
            if not document.is_pdf or not len(document):
                raise TypbookError("The source must be a PDF with at least one page")
            return metadata
    except (RuntimeError, ValueError) as exc:
        raise TypbookError("The source is not a readable PDF") from exc


def _parse(source, options, asset_root):
    suffix = source.suffix.lower()
    args = {
        "title": options.title, "author": options.author,
        "target_lang": options.target_language,
        "allow_low_text": options.allow_low_text,
    }
    if suffix in {".epub", ".docx"}:
        parser = EpubBookParser() if suffix == ".epub" else DocxBookParser()
        parsed = parser.parse(source, source_lang=options.source_language, **args)
        return parsed.book, parsed, None
    source_lang = options.source_language or "en"
    if suffix != ".pdf":
        parsed = MarkdownBookParser().parse(source, source_lang=source_lang, asset_root=asset_root, **args)
        return parsed.book, parsed, None
    meta = _pdf_metadata(source)
    try:
        parsed = PyMuPDFBookParser().parse(source, source_lang=source_lang, **args)
        return parsed.book, parsed, None
    except ScanOnlyPdfError as exc:
        with source.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        book = BookRecord(
            id=digest, source_sha256=digest, source_path=str(source), source_type=SourceType.OCR,
            title=options.title or meta.get("title") or source.stem,
            author=options.author if options.author is not None else meta.get("author") or "",
            source_language=source_lang, target_language=options.target_language,
        )
        return book, None, exc.diagnostics


def _save_at(state, database, candidate, parsed):
    excluded = []
    with state.jobs.writer(database):
        database.parent.mkdir(parents=True, exist_ok=True)
        if not database.exists():
            init_db(database)
        with connect(database) as connection:
            repo = BookRepository(connection)
            book = repo.find_book_by_source_sha256(candidate.source_sha256)
            if book is None:
                if parsed is None:
                    repo.create_book(candidate)
                else:
                    excluded = auto_skipped_chapters(parsed)
                    with repo.atomic():
                        repo.save_parsed_book(parsed)
                        repo.set_chapter_skipped(candidate.id, excluded)
                book = candidate
            elif (language_key(book.source_language), language_key(book.target_language, target=True)) != (
                candidate.source_language, candidate.target_language,
            ):
                return None
        state.catalog.invalidate(database)
    return database, book, len(excluded)


def _save(state, candidate, parsed):
    directory = Path(".typbook/books")
    # Retain the original digest-based database and give other editions their own IR.
    stem = candidate.id
    for name in (stem, f"{stem}_{candidate.source_language}_{candidate.target_language}"):
        database = workspace_path(state.workspace, directory / f"{name}.db")
        saved = _save_at(state, database, candidate, parsed)
        if saved is not None:
            return saved
    raise HTTPException(409, "A book with different language settings already occupies this edition path")


def ingest(state, options, upload=None):
    if (upload is None) == (options.path is None):
        raise HTTPException(400, "Provide either an uploaded file or a local workspace path")
    defaults = state.config.preferences(discover_typst=False)
    options = options.model_copy(update={
        key: defaults[key] for key in ImportLanguages.model_fields if key not in options.model_fields_set
    })
    source = _stage(state, upload) if upload else workspace_path(state.workspace, Path(options.path))
    keep_source = upload is None
    try:
        _source_suffix(source)
        if not source.is_file():
            raise HTTPException(404, "Source file not found")
        candidate, parsed, scan = _parse(source, options, source.parent if upload else state.workspace)
        if parsed is not None and not parsed.paragraphs:
            raise TypbookError("No paragraphs or preserved elements found in the source")
        database, book, auto_skipped_count = _save(state, candidate, parsed)
        keep_source = keep_source or book.source_path == str(source)
    finally:
        if not keep_source:
            _discard_upload(source)
    summary = state.catalog.register(database, book.id)
    result = {
        "book": summary, "book_id": summary["id"], "source_type": summary["source_type"],
        "auto_skipped_count": auto_skipped_count,
    }
    if scan is not None and summary["source_type"] == "scanned_pdf":
        prefs = state.config.preferences()
        result["ocr_suggestion"] = {
            "page_count": scan.total_pages, "pages": [1, scan.total_pages], "dpi": 150,
            "concurrency": prefs.get("concurrency", 3), "purpose": prefs.get("ocr_purpose"),
            "ocr_api_style": prefs.get("ocr_api_style"), "ocr_model": prefs.get("ocr_model"),
        }
    return result
