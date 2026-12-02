"""Check the complete resource and link graph of each native EPUB 3 edition offline."""

import json
import posixpath
import re
from base64 import b64decode
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET
from zipfile import ZIP_STORED, ZipFile

import pytest

from typbook.domain.images import raster_asset
from typbook.domain.models import BookRecord, ChapterRecord, ParagraphRecord
from typbook.renderer.typst_renderer import TypstRenderer

NS = {
    "c": "urn:oasis:names:tc:opendocument:xmlns:container",
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
    "x": "http://www.w3.org/1999/xhtml",
    "epub": "http://www.idpf.org/2007/ops",
}
XHTML = "application/xhtml+xml"
TITLES = {"zh-Hans": "地图与河流", "zh-Hant": "地圖與河流", "en": "Maps & rivers"}
GIF = b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")
CODE = 'if level < 2:\n    print("A & B")'


def _create_book(repo, language):
    title = TITLES[language]
    book = repo.create_book(BookRecord(
        title="Cartes et rivières", approved_title=title,
        source_language="fr", target_language=language,
    ))
    chapter = ChapterRecord(book_id=book.id, position=1, title="Atlas", title_tgt=title)
    notes = ChapterRecord(book_id=book.id, position=2, title="Notes")
    repo.add_chapters([chapter, notes])
    image = raster_asset(GIF, book.id)
    repo.upsert_asset(image)
    grid = {"headers": ["N", "S"], "rows": [["1", "<2"]], "caption": title}
    rows = [
        ("heading_2", "Rives", title, {}),
        ("body", "Mesure.[^1]", f"{title}.[^1]", {}),
        ("figure", "Carte", title, {"asset_sha256": image.sha256}),
        ("table", "N | S", "N | S", {"meta_json": json.dumps(grid)}),
        ("verse", "Eau\nTerre", f"{title}\n~", {}),
        ("verbatim", CODE, "", {}),
        ("callout", "Voir la carte.", title, {}),
        ("blockquote", "Extrait.[^*]", f"{title}.[^*]", {}),
        ("footnote", "* Extrait.", f"* {title}", {}),
    ]
    repo.add_paragraphs([
        ParagraphRecord(chapter_id=chapter.id, position=index, role=role,
                        source_text=source, text_final=target, **extra)
        for index, (role, source, target, extra) in enumerate(rows, 1)
    ])
    repo.add_paragraphs([
        ParagraphRecord(chapter_id=notes.id, position=1, role="heading_2",
                        source_text="Atlas", text_final=title),
        ParagraphRecord(chapter_id=notes.id, position=2, role="endnote",
                        source_text="1. Relevé.", text_final=f"1. {title}"),
    ])
    return book


def _resolve(source, href):
    """Resolve a package-local URI using ZIP member paths on every platform."""
    assert href, f"Empty reference in {source}"
    uri = urlsplit(href)
    path = unquote(uri.path)
    assert not (uri.scheme or uri.netloc or path.startswith("/") or "\\" in path), (source, href)
    target = posixpath.normpath(posixpath.join(posixpath.dirname(source), path)) if path else source
    assert target != ".." and not target.startswith("../"), (source, href)
    return target, unquote(uri.fragment)


def _read_xml(archive, path):
    try:
        return ET.fromstring(archive.read(path))
    except ET.ParseError as exc:
        pytest.fail(f"{path} is invalid XML: {exc}")


def _check_package(archive, language):
    members = archive.namelist()
    assert len(members) == len(set(members))
    assert members[0] == "mimetype"
    mime = archive.getinfo("mimetype")
    assert mime.header_offset == 0 and mime.compress_type == ZIP_STORED and mime.extra == b""
    assert archive.read("mimetype") == b"application/epub+zip"
    assert archive.testzip() is None

    container = _read_xml(archive, "META-INF/container.xml")
    assert container.tag == f"{{{NS['c']}}}container"
    rootfile, = container.findall("./c:rootfiles/c:rootfile", NS)
    assert rootfile.get("media-type") == "application/oebps-package+xml"
    opf = rootfile.attrib["full-path"]
    package = _read_xml(archive, opf)
    assert package.tag == f"{{{NS['opf']}}}package" and package.get("version") == "3.0"
    metadata = package.find("opf:metadata", NS)
    uid = package.attrib["unique-identifier"]
    identifier, = [el for el in metadata.findall("dc:identifier", NS) if el.get("id") == uid]
    assert (identifier.text or "").strip()
    assert metadata.findtext("dc:title", namespaces=NS) == TITLES[language]
    assert metadata.findtext("dc:language", namespaces=NS) == language
    modified, = metadata.findall('opf:meta[@property="dcterms:modified"]', NS)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", modified.text or "")

    paths, media, nav_paths = {}, {}, []
    for item in package.findall("opf:manifest/opf:item", NS):
        item_id = item.attrib["id"]
        target, fragment = _resolve(opf, item.attrib["href"])
        assert item_id and item_id not in paths, item_id
        assert not fragment and target in members and target not in media, target
        paths[item_id] = target
        media[target] = item.attrib["media-type"]
        if "nav" in item.get("properties", "").split():
            nav_paths.append(target)
    nav, = nav_paths
    assert media[nav] == XHTML
    spine = [paths[item.attrib["idref"]] for item in package.findall("opf:spine/opf:itemref", NS)]
    assert spine and all(media[path] == XHTML for path in spine)

    documents = {}
    for path in members:
        if path in {opf, "META-INF/container.xml"}:
            continue
        if (path.endswith((".xml", ".opf", ".xhtml", ".svg", ".ncx"))
                or media.get(path, "").endswith("+xml")):
            documents[path] = _read_xml(archive, path)
    return media, documents, nav, spine


def _check_links(media, documents, nav, spine, language, theme):
    ids = {}
    for path, doc in documents.items():
        anchors = [el.attrib["id"] for el in doc.iter() if "id" in el.attrib]
        assert all(anchors) and len(anchors) == len(set(anchors)), path
        ids[path] = set(anchors)

    pages = {path: root for path, root in documents.items() if media.get(path) == XHTML}
    assert all(path in pages for path in documents if path.endswith(".xhtml"))
    for path, root in pages.items():
        assert root.tag == f"{{{NS['x']}}}html"
        assert root.get("{http://www.w3.org/XML/1998/namespace}lang") == language
        assert f"theme-{theme}" in root.find("x:body", NS).get("class", "").split()
        for tag, attr in (("a", "href"), ("img", "src"), ("link", "href")):
            for node in root.findall(f".//x:{tag}", NS):
                if tag == "a":
                    href = node.get("href")
                    if href is None:
                        continue
                    uri = urlsplit(href)
                    if uri.scheme or uri.netloc:
                        continue
                target, fragment = _resolve(path, node.attrib[attr])
                assert target in media, (path, node.attrib[attr])
                if fragment:
                    assert fragment in ids.get(target, set()), (path, node.attrib[attr])
                if tag == "img":
                    assert media[target].startswith("image/"), (path, target)

    toc, = pages[nav].findall('.//x:nav[@epub:type="toc"]', NS)
    destinations = [_resolve(nav, link.attrib["href"]) for link in toc.findall(".//x:a[@href]", NS)]
    assert all(target in pages for target, _ in destinations)
    assert set(spine) <= {target for target, _ in destinations}
    assert any(fragment for _, fragment in destinations), "Missing subsection navigation"
    return pages


def _check_elements(pages, spine, style, title):
    cover, colophon, chapter, notes = (pages[path] for path in spine)
    section = cover.find('.//x:section[@epub:type="cover"]', NS)
    assert f"cover-{style}" in section.attrib["class"].split()
    assert (section.find(".//x:img", NS) is not None) == (style == "illustrated")
    imprint = colophon.find('.//x:section[@epub:type="colophon"]', NS)
    assert title in "".join(imprint.itertext())

    assert chapter.find(".//x:figure/x:img", NS) is not None
    assert chapter.findtext(".//x:figure/x:figcaption", namespaces=NS) == title
    assert chapter.findtext(".//x:table/x:caption", namespaces=NS) == title
    assert [el.text for el in chapter.findall(".//x:table/x:tbody/x:tr/x:td", NS)] == ["1", "<2"]
    verse = chapter.find('.//x:div[@class="verse-block"]', NS)
    assert verse.text == title and verse.find("x:br", NS).tail == "~"
    assert chapter.findtext(".//x:pre/x:code", namespaces=NS) == CODE
    assert chapter.findtext('.//x:aside[@class="callout-block"]', namespaces=NS) == title
    assert title in "".join(chapter.find(".//x:blockquote", NS).itertext())

    # A valid but unrelated anchor is also a broken note round trip.
    for note_type, note_page, note_path in (
        ("endnote", notes, spine[3]), ("footnote", chapter, spine[2]),
    ):
        note, = note_page.findall(f'.//*[@epub:type="{note_type}"]', NS)
        references = {
            (spine[2], ref.attrib["id"])
            for ref in chapter.findall('.//x:a[@epub:type="noteref"]', NS)
            if _resolve(spine[2], ref.attrib["href"]) == (note_path, note.attrib["id"])
        }
        returns = {
            _resolve(note_path, link.attrib["href"]) for link in note.findall(".//x:a", NS)
            if link.get("class") in {"backref", "note-backref"}
        }
        assert references and references == returns, note_type


@pytest.mark.parametrize("theme", ["academic-a5", "editorial-b5", "bilingual-spread"])
@pytest.mark.parametrize("style", ["classic", "swiss", "illustrated"])
@pytest.mark.parametrize("language", ["zh-Hans", "zh-Hant", "en"])
def test_epub_publication_graph(repo, tmp_path, theme, style, language):
    book = _create_book(repo, language)
    artwork = None
    if style == "illustrated":
        artwork = tmp_path / "cover.gif"
        artwork.write_bytes(GIF)
    output = tmp_path / "edition.epub"
    TypstRenderer().render(
        repo, book.id, output, format="epub", mode="bilingual", theme=theme,
        cover_style=style, cover_image=artwork, colophon=True,
    )
    with ZipFile(output) as archive:
        media, documents, nav, spine = _check_package(archive, language)
    pages = _check_links(media, documents, nav, spine, language, theme)
    _check_elements(pages, spine, style, TITLES[language])
