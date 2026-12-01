import json
import struct
import zlib
from hashlib import sha256
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.errors import TypbookError
from typbook.parser.epub_parser import EpubBookParser
from typbook.renderer.typst_renderer import TypstRenderer
from typbook.storage.db import connect, init_db
from typbook.storage.repository import BookRepository

XHTML = "http://www.w3.org/1999/xhtml"
OPS = "http://www.idpf.org/2007/ops"
CONTAINER = """<container version="1.0"
  xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>
  <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles></container>"""


def _png(width, height):
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    pixels = zlib.compress(b"\0" * ((width + 1) * height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


def _html(content, head=""):
    return f'<html xmlns="{XHTML}" xmlns:epub="{OPS}"><head>{head}</head><body>{content}</body></html>'


def _opf(version, manifest, spine, metadata=""):
    return f"""<package xmlns="http://www.idpf.org/2007/opf" version="{version}"
     xmlns:dc="http://purl.org/dc/elements/1.1/" unique-identifier="bookid">
     <metadata><dc:identifier id="bookid">urn:example:book</dc:identifier>{metadata}</metadata>
     <manifest>{manifest}</manifest>{spine}</package>"""


def _epub(path, package, files, *, container=CONTAINER):
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=ZIP_STORED)
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", package)
        for name, value in files.items():
            archive.writestr(name, value)
    return path


def _graphic(name, alt=""):
    return f'<img src="../images/{name}.png" alt="{alt}"/>'


@pytest.fixture
def epub3(tmp_path):
    manifest = """
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="story" href="text/a%20story.xhtml" media-type="application/xhtml+xml"/>
    <item id="blank" href="text/blank.xhtml" media-type="application/xhtml+xml"/>
    <item id="notes" href="text/notes.xhtml" media-type="application/xhtml+xml"/>
    <item id="refs" href="text/refs.xhtml" media-type="application/xhtml+xml"/>
    <item id="plate" href="images/river%20map.png" media-type="image/png"/>
    <item id="logo" href="images/logo.png" media-type="image/png"/>
    <item id="tiny" href="images/tiny.png" media-type="image/png"/>
    """
    spine = """<spine><itemref idref="nav"/><itemref idref="story"/><itemref idref="blank"/>
    <itemref idref="notes" linear="no"/><itemref idref="refs"/></spine>"""
    metadata = """<dc:title>Rivers &amp; Roads</dc:title><dc:creator>Jane Example</dc:creator>
    <dc:language>fr</dc:language><meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>"""
    nav = _html("""
    <nav epub:type="toc" hidden="hidden"><ol>
    <li><a href="text/a%20story.xhtml#up">Upstream</a><ol>
    <li><a href="text/a%20story.xhtml#spring">Spring</a></li></ol></li>
    <li><a href="text/a%20story.xhtml#the%20sea">Estuary</a></li>
    <li><a href="text/notes.xhtml">Notes</a></li>
    <li><a href="text/refs.xhtml">Bibliography</a></li></ol></nav>
    <nav epub:type="landmarks"><a href="text/a%20story.xhtml">Ignore landmarks</a></nav>
    """)
    story = _html(f"""
    <section id="up"><h1>Upstream</h1>
    <p>A ﬁne <em> swift </em>river has <strong>two</strong> banks, 10³ drops per km²
      and 5<sup>2</sup> samples.<a epub:type="noteref" href="#n1">[1]</a>
      <a class="noteref" href="#star">*</a></p>
    <h2>Source waters</h2><h3 id="spring">Spring</h3><h4>Observation</h4>
    <span hidden="hidden"><p>Hidden prose</p></span>
    <div style="color: red; DISPLAY : none !important"><p>Hidden CSS</p></div>
    <script>Hidden script</script><style>Hidden style</style><noscript>Hidden noscript</noscript>
    <div>Direct <i>container</i> prose</div><ul><li>Listed prose</li></ul>
    <aside epub:type="footnote" id="n1"><p>First note.</p></aside>
    <aside class="footnote" id="star"><p>Publisher's note.</p></aside>
    <blockquote><p>The river remembers.</p></blockquote>
    <table><caption>Measurements</caption><thead><tr><th>Bank</th><th>Depth</th></tr></thead>
      <tbody><tr><td rowspan="2">West</td><td>5</td></tr><tr><td>6</td></tr>
      <tr><td colspan="2">Average 5.5</td></tr></tbody></table>
    <figure>{_graphic("river%20map", "Unselected alt")}<figcaption>Map &amp; key</figcaption></figure>
    <pre><code>if flow:
  record()</code></pre>
    <p>First line<br/>Second line</p>
    <div class="poetry"><p>One<br/>Two<br/>Three</p></div>
    <aside epub:type="sidebar"><p>Field observations</p></aside>
    <hr/>{_graphic("logo")}{_graphic("tiny")}
    </section><section id="the sea"><h1>Estuary</h1>
    {_graphic("logo")}<p>The sea receives it.</p><p>***</p></section>
    """, head="<title>Hidden title</title>")
    files = {
        "OEBPS/nav.xhtml": nav,
        "OEBPS/text/a story.xhtml": story,
        "OEBPS/text/blank.xhtml": _html('<p> </p><div hidden="hidden">Placeholder</div>'),
        "OEBPS/text/notes.xhtml": _html(
            '<h1>Notes</h1><ol epub:type="endnotes"><li value="2">A supplemental note.</li></ol>',
        ),
        "OEBPS/text/refs.xhtml": _html(f'<h1>Bibliography</h1><p>Example, J. River.</p>{_graphic("logo")}'),
        "OEBPS/images/river map.png": _png(180, 120),
        "OEBPS/images/logo.png": _png(48, 48),
        "OEBPS/images/tiny.png": _png(8, 64),
    }
    return _epub(tmp_path / "river.epub", _opf("3.0", manifest, spine, metadata), files)


def test_epub3_roles_chapters_and_assets(epub3, tmp_path):
    result = EpubBookParser().parse(epub3)
    assert result.book.source_type == "epub"
    assert (result.book.title, result.book.author, result.book.source_language) == (
        "Rivers & Roads", "Jane Example", "fr",
    )
    assert result.book.source_sha256 == sha256(epub3.read_bytes()).hexdigest()
    db = tmp_path / "river.db"
    init_db(db)
    with connect(db) as conn:
        BookRepository(conn).save_parsed_book(result)
    with connect(db, read_only=True) as conn:
        repo = BookRepository(conn)
        chapters = repo.chapters(result.book.id)
        rows = {ch.title: repo.paragraphs(ch.id) for ch in chapters}
        assets = repo.list_book_assets(result.book.id)
        logs = conn.execute("SELECT rule, before_text FROM clean_audit_logs ORDER BY rowid").fetchall()

    assert list(rows) == ["Upstream", "Estuary", "Notes", "Bibliography"]
    assert [ch.position for ch in chapters] == [1, 2, 3, 4]
    upstream = rows["Upstream"]
    assert upstream[0].source_text == (
        "A fine *swift* river has **two** banks, 10³ drops per km² and 5² samples.[^1] [^*]"
    )
    assert {"heading_2", "heading_3", "heading_4", "blockquote", "table", "figure", "verbatim",
            "verse", "callout", "divider", "footnote"} <= {item.role for item in upstream}
    assert not any("Hidden" in p.source_text or p.source_text == "Upstream" for p in upstream)
    assert any(p.source_text == "Direct *container* prose" for p in upstream)
    assert any(p.source_text == "Listed prose" for p in upstream)
    assert any(p.source_text == "First line\nSecond line" for p in upstream)
    assert [p.source_text for p in upstream if p.role == "footnote"] == [
        "1 First note.", "* Publisher's note.",
    ]
    assert next(p.source_text for p in upstream if p.role == "verbatim") == "if flow:\n  record()"
    assert next(p.source_text for p in upstream if p.role == "verse") == "One\nTwo\nThree"
    assert [p.role for p in rows["Estuary"]] == ["body", "divider"]
    assert [p.role for p in rows["Notes"]] == ["endnote"]
    assert rows["Notes"][0].source_text == "2 A supplemental note."
    assert [p.role for p in rows["Bibliography"]] == ["reference"]
    table = next(p for p in upstream if p.role == "table")
    assert "| Bank | Depth |\n| --- | --- |" in table.source_text
    assert json.loads(table.meta_json) == {
        "headers": ["Bank", "Depth"], "rows": [["West", "5"], ["", "6"], ["Average 5.5", ""]],
        "caption": "Measurements",
    }
    figure, = (p for p in upstream if p.role == "figure")
    asset, = assets
    assert figure.asset_sha256 == asset.sha256 and figure.source_text == "Map & key"
    assert (asset.mime_type, asset.width, asset.height, asset.data) == (
        "image/png", 180, 120, _png(180, 120),
    )
    assert sorted(map(tuple, logs)) == [
        ("epub_repeated_logo", "OEBPS/images/logo.png"),
        ("epub_repeated_logo", "OEBPS/images/logo.png"),
        ("epub_repeated_logo", "OEBPS/images/logo.png"),
        ("epub_tiny_image", "OEBPS/images/tiny.png"),
    ]


def _epub2(path, *, image_href="../pics/inline.png", extra=None):
    manifest = """
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="story" href="text/legacy.html" media-type="text/html"/>
    <item id="image" href="pics/inline.png" media-type="image/png"/>
    <item id="font1" href="fonts/idpf.otf" media-type="application/vnd.ms-opentype"/>
    <item id="font2" href="fonts/adobe.otf" media-type="application/vnd.ms-opentype"/>
    """
    ncx = """<?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" "http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">
    <ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>
    <navPoint id="start"><navLabel><text>Original chapter</text></navLabel>
    <content src="text/legacy.html#start"/></navPoint></navMap></ncx>"""
    html = f"""<html><body><a name="start"></a><h1>Original chapter</h1>
    <p>Text<sup><a href="#n1">[1]</a></sup><p>Other text.<sup class="endnote">[2]</sup>
    <div class="footnote" id="n1">Note body.</div>
    <svg xmlns:xlink="http://www.w3.org/1999/xlink"><image xlink:href="{image_href}"/></svg>
    </body></html>"""
    return _epub(
        path, _opf("2.0", manifest, '<spine toc="ncx"><itemref idref="story"/></spine>'),
        {
            "OEBPS/toc.ncx": ncx, "OEBPS/text/legacy.html": html,
            "OEBPS/pics/inline.png": _png(100, 70), "OEBPS/fonts/idpf.otf": b"obfuscated",
            "OEBPS/fonts/adobe.otf": b"obfuscated", **(extra or {}),
        },
    )


def _encryption(*entries):
    return """<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
     xmlns:e="http://www.w3.org/2001/04/xmlenc#">""" + "".join(
        f'<e:EncryptedData><e:EncryptionMethod Algorithm="{algorithm}"/>'
        f'<e:CipherData><e:CipherReference URI="{path}"/></e:CipherData></e:EncryptedData>'
        for path, algorithm in entries
    ) + "</encryption>"


def test_epub2_ncx_malformed_html_and_font_obfuscation(tmp_path):
    source = _epub2(tmp_path / "legacy.epub", extra={"META-INF/encryption.xml": _encryption(
        ("OEBPS/fonts/idpf.otf", "http://www.idpf.org/2008/embedding"),
        ("OEBPS/fonts/adobe.otf", "http://ns.adobe.com/pdf/enc#RC"),
    )})
    parsed = EpubBookParser().parse(source)
    assert (parsed.book.title, parsed.book.author, parsed.book.source_language) == ("legacy", "", "en")
    assert [chapter.title for chapter in parsed.chapters] == ["Original chapter"]
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == [
        ("body", "Text[^1]"), ("body", "Other text.[^2]"), ("footnote", "1 Note body."),
        ("figure", ""),
    ]
    assert parsed.paragraphs[-1].translation_exempt
    assert parsed.assets[0].data == _png(100, 70)


@pytest.mark.parametrize("href", ["../../../outside.png", "%2E%2e/%2E%2e/%2E%2e/x.png", "/x.png",
                                 "%2Fx.png", "file:///x.png", "..%5cx.png"])
def test_epub_rejects_unsafe_resource_href(tmp_path, href):
    source = _epub2(tmp_path / "unsafe.epub", image_href=href)
    with pytest.raises(TypbookError, match="Unsafe EPUB path"):
        EpubBookParser().parse(source)


def test_epub_rejects_zip_slip_and_drm(tmp_path):
    parser = EpubBookParser()
    unsafe = _epub2(tmp_path / "unsafe.epub", extra={"../outside": b""})
    with pytest.raises(TypbookError, match="Unsafe EPUB ZIP member"):
        parser.parse(unsafe)
    drm = _epub2(tmp_path / "drm.epub", extra={"META-INF/encryption.xml": _encryption(
        ("OEBPS/text/legacy.html", "http://www.w3.org/2001/04/xmlenc#aes128-cbc"),
    )})
    with pytest.raises(TypbookError, match="DRM-encrypted EPUB content"):
        parser.parse(drm)


def test_epub_rejects_oversized_xml(tmp_path):
    source = _epub(tmp_path / "oversized.epub", "", {}, container=" " * (4 * 1024 * 1024 + 1))
    with pytest.raises(TypbookError, match="size limit"):
        EpubBookParser().parse(source)


def test_cli_epub_to_typst_and_epub3(epub3, tmp_path):
    db = tmp_path / "edition.db"
    runner = CliRunner()
    help_result = runner.invoke(app, ["parse", "--help"])
    assert help_result.exit_code == 0
    assert all(label in help_result.output for label in ("PDF", "EPUB", "Markdown"))
    result = runner.invoke(app, ["parse", str(epub3), str(db)])
    assert result.exit_code == 0, result.output
    assert all(label in result.output for label in ("Chapters", "Image assets", "Elapsed", "footnote"))
    typst = tmp_path / "edition.typ"
    epub = tmp_path / "edition.epub"
    with connect(db, read_only=True) as conn:
        repo = BookRepository(conn)
        book, = repo.list_books()
        assert book.source_type == "epub" and book.source_language == "fr"
        renderer = TypstRenderer()
        renderer.render(repo, book.id, typst, format="typst", allow_partial=True)
        renderer.render(repo, book.id, epub, format="epub", allow_partial=True)
    figure, = (tmp_path / "assets").glob("*.png")
    manuscript = typst.read_text(encoding="utf-8")
    assert f'#book-figure("assets/{figure.name}"' in manuscript
    assert "First line#linebreak();\nSecond line" in manuscript
    assert figure.read_bytes() == _png(180, 120)
    with ZipFile(epub) as archive:
        assert archive.namelist()[0] == "mimetype"
        assert archive.getinfo("mimetype").compress_type == ZIP_STORED
        assert archive.read("mimetype") == b"application/epub+zip"
        assert archive.testzip() is None
        assert archive.read(f"OEBPS/images/{figure.name}") == figure.read_bytes()
        documents = {
            name: ET.fromstring(archive.read(name))
            for name in archive.namelist() if name.endswith((".xml", ".opf", ".xhtml"))
        }
    assert documents["OEBPS/content.opf"].get("version") == "3.0"
    upstream = documents["OEBPS/text/ch001.xhtml"]
    assert upstream.find(f".//{{{XHTML}}}a[@{{{OPS}}}type='noteref']") is not None
    assert upstream.findtext(f".//{{{XHTML}}}figcaption") == "Map & key"
    assert any(node.tail == "Second line" for node in upstream.iter(f"{{{XHTML}}}br"))
    reparsed = EpubBookParser().parse(epub)
    assert [chapter.title for chapter in reparsed.chapters][1:] == [
        "Upstream", "Estuary", "Notes", "Bibliography",
    ]
    assert {asset.sha256 for asset in reparsed.assets} == {figure.stem}
