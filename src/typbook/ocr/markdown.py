"""OCR Markdown exports and transactional handoff to the book IR."""

from collections.abc import Callable
from typing import Any

from typbook.domain.models import BookRecord
from typbook.storage.repository import BookRepository


def export_ocr_markdown(
    repo: BookRepository, book_id: str, *, raw: bool = False,
    prepare_page: Callable[[str], str] | None = None,
) -> str:
    """Join completed pages in physical order, using cleaned Markdown by default."""
    return _join_pages(repo, book_id, raw=raw, prepare_page=prepare_page)


def _join_pages(repo, book_id, *, raw, prepare_page, for_ingest=False):
    blocks = []
    for page in repo.done_ocr_pages(book_id):
        text = page.raw_markdown if raw else page.cleaned_markdown
        if for_ingest and page.asset_markdown is not None:
            text = page.asset_markdown
        if prepare_page is not None:
            text = prepare_page(text)
        blocks.append(f"<!-- typbook:page {page.page_num} -->\n\n" + text.rstrip("\n"))
    return "\n\n".join(blocks) + "\n" if blocks else ""


def ingest_ocr_to_ir(
    repo: BookRepository,
    book_id: str,
    *,
    parse_markdown: Callable[[str, BookRecord], Any],
    prepare_page: Callable[[str], str] | None = None,
) -> bool:
    """Keep asset markers and unremoved running furniture available to the IR parser."""
    with repo.atomic():
        markdown = _join_pages(repo, book_id, raw=True, prepare_page=prepare_page, for_ingest=True)
        if not markdown:
            return False
        parsed = parse_markdown(markdown, repo.get_book(book_id))
        if not parsed.paragraphs and not parsed.clean_logs:
            return False
        return repo.save_ocr_parse(parsed)
