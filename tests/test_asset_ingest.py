import json
import sqlite3
from dataclasses import replace
from hashlib import sha256
from importlib.resources import files
from threading import get_ident

import pymupdf
import pytest

from typbook.domain.errors import StorageError
from typbook.domain.models import AssetRecord, BookRecord, ChapterRecord, ParagraphRecord
from typbook.ocr.client import OCRPageResult
from typbook.ocr.runner import export_ocr_markdown, ingest_ocr_to_ir, run_ocr
from typbook.parser.markdown_parser import MarkdownBookParser, clean_grounding
from typbook.storage.db import connect, init_db
from typbook.storage.repository import BookRepository


def _tiny_image():
    return b"P6\n4 4\n255\n" + bytes((30, 140, 20)) * 16


def test_markdown_import_preserves_protected_blocks_and_local_assets(tmp_path):
    data = pymupdf.Pixmap(_tiny_image()).tobytes("png")
    (tmp_path / "cover image.png").write_bytes(data)
    path = tmp_path / "book.md"
    digest = sha256(data).hexdigest()
    path.write_text(
        "Figure 1. Landscape\n\n![Alt](<cover image.png> \"title\")\n\n"
        f"![figure](typbook-asset://{digest})\n\n"
        "Table 1. Measurements\n\n| Name | Value |\n| :--- | ---: |\n"
        "| A \\| B | 42 |\n\n"
        "<table><caption>HTML caption</caption><tr><th>Title</th><th>Count</th></tr>\n"
        "<tr><td>A &amp; B</td><td>2</td></tr></table>\n\n"
        "```text\n  ﬁ := [1,2]\n```\n\n"
        "$$\nx = \\sqrt{y}\n$$\n\n"
        "> [!NOTE] Side note\n> Second line.\n\n"
        "First line  \nSecond line  \nThird line\n\n"
        "Dawn<br/>Rain<br>Light\n\nAn ordinary paragraph.\n",
        encoding="utf-8",
    )
    parsed = MarkdownBookParser().parse(path)
    assert [p.role for p in parsed.paragraphs] == [
        "figure", "figure", "table", "table", "verbatim", "verbatim",
        "callout", "verse", "verse", "body",
    ]
    first, second, pipe, html, code, formula, callout, verse, html_verse, _ = parsed.paragraphs
    assert first.asset_sha256 == second.asset_sha256 == digest
    assert first.source_text == "Figure 1. Landscape" and second.source_text == ""
    asset, = parsed.assets
    assert (asset.data, asset.width, asset.height) == (data, 4, 4)
    assert json.loads(pipe.meta_json) == {
        "caption": "Table 1. Measurements", "headers": ["Name", "Value"], "rows": [["A | B", "42"]],
    }
    assert json.loads(html.meta_json) == {
        "caption": "HTML caption", "headers": ["Title", "Count"], "rows": [["A & B", "2"]],
    }
    assert code.source_text == "```text\n  ﬁ := [1,2]\n```"
    assert formula.source_text == "$$\nx = \\sqrt{y}\n$$"
    assert json.loads(callout.meta_json) == {"kind": "note"}
    assert callout.source_text == "Side note\nSecond line."
    assert verse.source_text == "First line\nSecond line\nThird line"
    assert html_verse.source_text == "Dawn\nRain\nLight"

    db_path = tmp_path / "volumes.db"
    init_db(db_path)
    with connect(db_path) as db:
        repo = BookRepository(db)
        invalid = first.model_copy(update={"meta_json": "broken-json"})
        with pytest.raises(StorageError, match="CHECK constraint failed"):
            repo.save_parsed_book(replace(parsed, paragraphs=(invalid,)))
        assert repo.list_books() == [] and repo.list_book_assets(parsed.book.id) == []
        repo.save_parsed_book(parsed)
        repo.upsert_asset(asset)
        assert repo.list_book_assets(parsed.book.id) == [asset]
        assert repo.get_asset(parsed.book.id, digest) == asset
        assert repo.status_counts(parsed.book.id)["skipped"] == 3
        assert repo.list_chapter_stats(parsed.book.id)[0].skipped == 3


def test_ocr_coordinate_crops_stay_on_document_thread_and_are_imported(tmp_path, monkeypatch):
    path, db_path = tmp_path / "scan.pdf", tmp_path / "scan.db"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=600)
        page.insert_image(page.rect, stream=_tiny_image(), keep_proportion=False)
        document.save(path)

    raw = (
        "<|ref|>header<|/ref|><|det|>[[0,0,50,8]]<|/det|> Running title\n\n"
        "<｜ref｜>image<｜/ref｜><｜box｜>[[100,100,600,450]]<｜/box｜>\n"
        "Figure 1. Grounded photo\n\n"
        "<|ref|>image<|/ref|><|det|>[[-80,650,350,1050]]<|/det|>\n\n"
        "<|ref|>image<|/ref|><|det|>[[0,0,1000,1000]]<|/det|>\n"
        "<|ref|>image<|/ref|><|det|>[[5,5,8,8]]<|/det|>\n\n"
        "Body text on the scan.\n\n"
        "```txt\n<|ref|>image<|/ref|><|det|>[[150,150,700,700]]<|/det|>\n```"
    )
    owner = get_ident()
    clips = []
    pixmap = pymupdf.Page.get_pixmap

    def tracked(page, *args, **kwargs):
        assert get_ident() == owner
        if kwargs.get("dpi") == 220:
            clips.append(tuple(kwargs["clip"]))
        return pixmap(page, *args, **kwargs)

    class OCR:
        def recognize(self, image):
            assert get_ident() != owner and image.startswith(b"\xff\xd8")
            return OCRPageResult(raw, "synthetic", 10, 12)

    def clean(text, page, book):
        return clean_grounding(text, book=book, page=page)[0]

    parser = MarkdownBookParser()
    monkeypatch.setattr(pymupdf.Page, "get_pixmap", tracked)
    report = run_ocr(path, db_path, client=OCR(), clean_markdown=clean)
    assert report.succeeded_pages == 1
    assert clips == [(40, 60, 240, 270), (0, 390, 140, 600)]
    with connect(db_path) as db:
        repo = BookRepository(db)
        book_id = report.book.id
        page, = repo.done_ocr_pages(book_id)
        assert page.raw_markdown == raw
        assert export_ocr_markdown(repo, book_id).count("typbook-asset://") == 2
        assert ingest_ocr_to_ir(repo, book_id, parse_markdown=lambda text, book: parser.parse_text(text, book=book))
        chapter, = repo.chapters(book_id)
        first, second, body, code = repo.paragraphs(chapter.id)
        assert (first.role, first.source_text) == ("figure", "Figure 1. Grounded photo")
        assert (second.role, second.source_text) == ("figure", "")
        assert (body.role, body.source_text) == ("body", "Body text on the scan.")
        assert code.role == "verbatim" and "[[150,150,700,700]]" in code.source_text
        assert {a.sha256 for a in repo.list_book_assets(book_id)} == {first.asset_sha256, second.asset_sha256}
        a = repo.get_asset(book_id, first.asset_sha256)
        assert (a.source_page, a.mime_type, a.width, a.height) == (1, "image/png", 612, 642)
        assert sha256(a.data).hexdigest() == a.sha256
        assert [log.rule for log in repo.cleaning_logs(book_id)] == ["running_header"]


def test_v051_database_migrates_assets_and_visual_roles(tmp_path):
    path = tmp_path / "old.db"
    schema = files("typbook.storage").joinpath("schema.sql").read_text(encoding="utf-8")
    start, end = schema.index("CREATE TABLE IF NOT EXISTS assets"), schema.index("CREATE TABLE IF NOT EXISTS chapters")
    before = (schema[:start] + schema[end:]).replace(
        ",\n        'figure','table','verse','verbatim','callout'", "",
    )
    old_columns = ("    asset_sha256 TEXT,\n", "    meta_json TEXT CHECK (meta_json IS NULL OR json_valid(meta_json)),\n", "    asset_markdown TEXT,\n")
    for column in old_columns:
        before = before.replace(column, "")
    with connect(path, create=True) as db:
        db.executescript(before)
        repo = BookRepository(db)
        repo.create_book(BookRecord(id="b", title="Legacy"))
        repo.add_chapters([ChapterRecord(id="c", book_id="b", position=1)])
        db.execute(
            """INSERT INTO paragraphs(id,chapter_id,position,source_text,role,translation,status,
                                      preset,text_draft,text_final)
               VALUES('p','c',1,'An example.','body','范例。','drafted','eco','范例。','范例。')"""
        )
        db.commit()

    with connect(path, read_only=True) as db:
        repo = BookRepository(db)
        old, = repo.paragraphs("c")
        assert not repo.list_book_assets("b") and old.text_final == "范例。"
    png = pymupdf.Pixmap(_tiny_image()).tobytes("png")
    asset = AssetRecord(book_id="b", sha256=sha256(png).hexdigest(), mime_type="image/png",
                        width=4, height=4, data=png)
    with connect(path) as db:
        repo = BookRepository(db)
        assert repo.paragraphs("c") == [old]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        repo.upsert_asset(asset)
        repo.add_paragraphs([ParagraphRecord(
            chapter_id="c", position=2, source_text="", role="figure",
            asset_sha256=asset.sha256, meta_json='{"caption":""}',
        )])
        assert repo.get_asset("b", asset.sha256) == asset
        assert db.execute("SELECT typeof(data) FROM assets").fetchone()[0] == "blob"
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("UPDATE paragraphs SET role='unknown'")
        repo.delete_book("b")
        assert not repo.list_book_assets("b")
