import json
from hashlib import sha256
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pymupdf
import pytest

from typbook.domain.models import AssetRecord, BookRecord, ChapterRecord, ParagraphRecord
from typbook.domain.tables import TableGrid
from typbook.parser.markdown_parser import MarkdownBookParser
from typbook.renderer.typst_renderer import TypstRenderer

CODE = 'value = "<x> & [y]"\n  print(value)'
XHTML = {"x": "http://www.w3.org/1999/xhtml"}
OPF = {"o": "http://www.idpf.org/2007/opf"}


def _asset(book_id, kind):
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 160, 100), False)
    pixmap.clear_with(235)
    data = pixmap.tobytes(kind)
    return AssetRecord(
        sha256=sha256(data).hexdigest(), book_id=book_id, mime_type=f"image/{kind}",
        width=pixmap.width, height=pixmap.height, data=data, source_page=1,
    )


@pytest.fixture
def protected_book(repo):
    book = BookRecord(title="Protected elements")
    first = ChapterRecord(book_id=book.id, position=0, title="First chapter")
    second = ChapterRecord(book_id=book.id, position=1, title="Second chapter")
    repo.create_book(book)
    repo.add_chapters([first, second])
    png, jpeg = _asset(book.id, "png"), _asset(book.id, "jpeg")
    repo.upsert_asset(png)
    repo.upsert_asset(jpeg)
    source = TableGrid(("Name", "Value"), (("North | East", "10"), ("West", "20")), "Table 1")
    target = TableGrid(("名称", "数值"), (("东北 | 北方", "10"), ("西方 <x> & 值", "20")), "表 1")
    rows = (
        {"role": "figure", "asset_sha256": png.sha256, "source_text": "Figure 1. A river.",
         "text_final": "图 1. 河流 <上游> & 下游"},
        {"role": "figure", "asset_sha256": png.sha256, "source_text": ""},
        {"role": "table", "source_text": source.to_markdown(), "text_final": target.to_markdown(),
         "meta_json": json.dumps({**source.to_dict(), "translated": target.to_dict()})},
        {"role": "verse", "source_text": "First line\nSecond line\nThird line", "text_final": "甲\n乙\n丙"},
        {"role": "verbatim", "source_text": f"```python\n{CODE}\n```", "text_final": "Ignore stale copy"},
        {"role": "verbatim", "source_text": "$$\na^2 + b^2\n$$"},
        {"role": "callout", "source_text": "Keep the original.", "text_final": "保留 <原文>。",
         "meta_json": '{"kind":"tip"}'},
    )
    repo.add_paragraphs([
        *(ParagraphRecord(chapter_id=first.id, position=position, **row)
          for position, row in enumerate(rows)),
        ParagraphRecord(chapter_id=second.id, position=0, role="figure", source_text="",
                        asset_sha256=jpeg.sha256),
    ])
    return book.id, png, jpeg


def test_typst_and_markdown_preserve_protected_blocks_and_selected_assets(repo, protected_book, tmp_path):
    book_id, png, jpeg = protected_book
    asset_name = f"{png.sha256}.png"
    typst = tmp_path / "typst" / "book.typ"
    renderer = TypstRenderer()
    result = renderer.render(repo, book_id, typst, format="typst", chapter_seq_indices={1})
    assert result.fallback_count == 0 and result.translated_count == 4
    output = typst.read_text(encoding="utf-8")
    assert output.count(f'#book-figure("assets/{asset_name}"') == 2
    assert '#book-table(2, caption: [表 1], headers: ([名称], [数值]' in output
    assert "#verse-block[甲#linebreak();\n乙#linebreak();\n丙]" in output
    assert output.count("#verbatim-block[#raw(") == 2
    assert "Ignore stale copy" not in output and "a^2 + b^2" in output
    assert "#callout-block[保留" in output
    assert (typst.parent / "assets" / asset_name).read_bytes() == png.data
    assert not (typst.parent / "assets" / f"{jpeg.sha256}.jpg").exists()

    markdown = tmp_path / "markdown" / "book.md"
    renderer.render(repo, book_id, markdown, format="markdown", chapter_seq_indices={1})
    md = markdown.read_text(encoding="utf-8")
    assert md.count(f"](assets/{asset_name})") == 2
    assert "表 1\n\n| 名称 | 数值 |\n| --- | --- |\n| 东北 \\| 北方 | 10 |" in md
    assert "甲  \n乙  \n丙" in md
    assert f"```python\n{CODE}\n```" in md and "$$\na^2 + b^2\n$$" in md
    assert "> [!TIP]\n> 保留 &lt;原文&gt;。" in md
    assert "西方 &lt;x&gt; &amp; 值" in md
    assert (markdown.parent / "assets" / asset_name).read_bytes() == png.data
    reimported = MarkdownBookParser().parse(markdown)
    assert [asset.sha256 for asset in reimported.assets] == [png.sha256]
    captions = [p.source_text for p in reimported.paragraphs if p.role == "figure"]
    assert captions == ["图 1. 河流 <上游> & 下游", ""]
    table, = [json.loads(p.meta_json) for p in reimported.paragraphs if p.role == "table"]
    assert table["rows"] == [["东北 | 北方", "10"], ["西方 <x> & 值", "20"]]

    renderer.render(repo, book_id, markdown, format="markdown", mode="source", chapter_seq_indices={1})
    md = markdown.read_text(encoding="utf-8")
    assert "Table 1\n\n| Name | Value |" in md and "| 名称 | 数值 |" not in md
    assert f"![Figure 1. A river.](assets/{asset_name})" in md


def test_epub_protected_elements_have_strict_xhtml_and_registered_assets(repo, protected_book, tmp_path):
    book_id, png, jpeg = protected_book
    output = tmp_path / "book.epub"
    result = TypstRenderer().render(repo, book_id, output, format="epub", chapter_seq_indices={1})
    assert result.fallback_count == 0
    asset_href = f"images/{png.sha256}.png"
    with ZipFile(output) as archive:
        assert archive.testzip() is None
        docs = {name: ET.fromstring(archive.read(name)) for name in archive.namelist()
                if name.endswith((".xhtml", ".xml", ".opf"))}
        assert archive.namelist().count(f"OEBPS/{asset_href}") == 1
        assert archive.read(f"OEBPS/{asset_href}") == png.data
        assert not any(jpeg.sha256 in name for name in archive.namelist())
        styles = archive.read("OEBPS/styles/book.css").decode()
    manifest = docs["OEBPS/content.opf"].find("o:manifest", OPF)
    assert manifest.find(f'o:item[@href="{asset_href}"]', OPF).attrib["media-type"] == "image/png"
    chapter = docs["OEBPS/text/ch001.xhtml"]
    figures = chapter.findall('.//x:figure[@class="book-figure"]', XHTML)
    assert len(figures) == 2
    assert figures[0].find("x:img", XHTML).get("src") == f"../{asset_href}"
    assert figures[0].findtext("x:figcaption", namespaces=XHTML) == "图 1. 河流 <上游> & 下游"
    assert figures[1].find("x:figcaption", XHTML) is None
    table = chapter.find('.//x:div[@class="table-wrap"]/x:table[@class="book-table"]', XHTML)
    assert table.findtext("x:caption", namespaces=XHTML) == "表 1"
    assert [cell.text for cell in table.findall("x:thead/x:tr/x:th", XHTML)] == ["名称", "数值"]
    assert [[cell.text for cell in row] for row in table.findall("x:tbody/x:tr", XHTML)] == [
        ["东北 | 北方", "10"], ["西方 <x> & 值", "20"],
    ]
    verse = chapter.find('.//x:div[@class="verse-block"]', XHTML)
    assert verse.text == "甲" and [br.tail for br in verse.findall("x:br", XHTML)] == ["乙", "丙"]
    code = chapter.findall('.//x:pre[@class="verbatim-block"]/x:code', XHTML)
    assert [block.text for block in code] == [CODE, "$$\na^2 + b^2\n$$"]
    assert chapter.findtext('.//x:aside[@class="callout-block"]', namespaces=XHTML) == "保留 <原文>。"
    assert ".table-wrap { max-width: 100%; overflow-x: auto;" in styles
    assert "border-bottom: .5pt solid" in styles
