"""Exercise the complete native EPUB export without any external tools."""

import json
import posixpath
import re
import xml.etree.ElementTree as ET
from zipfile import ZIP_STORED, ZipFile

import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.models import BookRecord, ChapterRecord, ParagraphRecord
from typbook.renderer import epub_renderer
from typbook.renderer.typst_renderer import TypstRenderer

XHTML = "http://www.w3.org/1999/xhtml"
EPUB_TYPE = "{http://www.idpf.org/2007/ops}type"
NS = {
    "x": XHTML,
    "container": "urn:oasis:names:tc:opendocument:xmlns:container",
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
}
SPECIAL = '& < > "'


@pytest.fixture
def epub_book(repo):
    book = repo.create_book(BookRecord(
        title="The River", approved_title=f"河流 {SPECIAL}", author=f"林泉 {SPECIAL}",
    ))
    first = ChapterRecord(book_id=book.id, position=1, title="Upstream", title_tgt=f"江源 {SPECIAL}")
    second = ChapterRecord(book_id=book.id, position=2, title="Estuary", title_tgt="河口")
    repo.add_chapters([first, second])
    rows = [
        ("heading_2", "A bend", "拐弯处"),
        ("body", "The river rose.[^01] As before.[^1] Lost mark.[^9]",
         f"河水上涨{SPECIAL}。[^01]如往常。[^1]遗失的注。[^9]"),
        ("blockquote", "A witness said so.[^*][^2]", "证人如是说。[^*][^2]"),
        ("footnote", f"1. A printed note {SPECIAL}", f"第一注 {SPECIAL}"),
        ("footnote", "01 Duplicate label", "另一条同号注"),
        ("footnote", "* Publisher's note", "出版附注"),
        ("endnote", "2 An endnote", "章末注"),
        ("body", "Legacy positional anchor.", "仅源文有旧式锚点。"),
        ("footnote", "3 Legacy note", "旧式注释"),
        ("reference", f"Lin, Q. The River {SPECIAL}.", ""),
    ]
    repo.add_paragraphs([
        ParagraphRecord(
            chapter_id=first.id, position=index, source_text=source, text_final=target,
            role=role, status="drafted" if target else "pending", page_start=1,
            note_refs_json=json.dumps([{"label": "3", "offset": 7}]) if index == 8 else "[]",
        )
        for index, (role, source, target) in enumerate(rows, 1)
    ])
    repo.add_paragraphs([ParagraphRecord(
        chapter_id=second.id, position=1, source_text="Source fallback only.[^1]\x01",
    )])
    return book.id


def test_epub_container_package_and_navigation(repo, epub_book, tmp_path):
    output = tmp_path / "edition.epub"
    result = TypstRenderer().render(repo, epub_book, output, format="epub", allow_partial=True)
    assert result.output_path == output and result.source_path is None
    assert result.chapter_count == 2 and result.fallback_count == 1
    with ZipFile(output) as archive:
        assert archive.namelist()[0] == "mimetype"
        mimetype = archive.getinfo("mimetype")
        assert mimetype.compress_type == ZIP_STORED and mimetype.header_offset == 0
        assert mimetype.extra == b""
        assert archive.read("mimetype") == b"application/epub+zip"
        assert archive.testzip() is None
        docs = {
            path: ET.fromstring(archive.read(path))
            for path in archive.namelist() if path.endswith((".xml", ".opf", ".xhtml"))
        }
        assets = set(archive.namelist())

    rootfile = docs["META-INF/container.xml"].find(".//container:rootfile", NS)
    assert rootfile.attrib == {
        "full-path": "OEBPS/content.opf", "media-type": "application/oebps-package+xml",
    }
    package = docs[rootfile.get("full-path")]
    assert package.get("version") == "3.0"
    identifier, = package.findall("./opf:metadata/dc:identifier", NS)
    assert identifier.get("id") == package.get("unique-identifier")
    assert identifier.text.startswith("urn:uuid:")
    assert package.findtext("./opf:metadata/dc:title", namespaces=NS) == f"河流 {SPECIAL}"
    assert package.findtext("./opf:metadata/dc:creator", namespaces=NS) == f"林泉 {SPECIAL}"
    assert package.findtext("./opf:metadata/dc:language", namespaces=NS) == "zh-Hans"
    modified = package.findtext('.//opf:meta[@property="dcterms:modified"]', namespaces=NS)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", modified)

    manifest = {item.get("id"): item for item in package.findall("./opf:manifest/opf:item", NS)}
    assert {f'OEBPS/{item.get("href")}' for item in manifest.values()} == assets - {
        "mimetype", "META-INF/container.xml", "OEBPS/content.opf",
    }
    nav = docs["OEBPS/nav.xhtml"].find(".//x:nav", NS)
    assert manifest["nav"].get("properties") == "nav"
    assert nav.attrib == {EPUB_TYPE: "toc", "id": "toc"}
    spine = [item.get("idref") for item in package.findall("./opf:spine/opf:itemref", NS)]
    links = [link.get("href") for link in nav.findall("./x:ol/x:li/x:a", NS)]
    assert links == [manifest[item].get("href") for item in spine]
    assert links == ["text/titlepage.xhtml", "text/ch001.xhtml", "text/ch002.xhtml"]
    for name, doc in docs.items():
        if name.endswith(".xhtml"):
            assert doc.tag == f"{{{XHTML}}}html"
            css_href = doc.find("./x:head/x:link", NS).get("href")
            assert css_href == ("styles/book.css" if name.endswith("nav.xhtml") else "../styles/book.css")


def test_epub_scene_divider_is_valid_xhtml_and_needs_no_translation(repo, epub_book, tmp_path):
    first, _ = repo.chapters(epub_book)
    repo.add_paragraphs([ParagraphRecord(
        chapter_id=first.id, position=11, role="divider", source_text="— — —",
    )])
    output = tmp_path / "scene.epub"
    result = TypstRenderer().render(
        repo, epub_book, output, format="epub", mode="bilingual", chapter_seq_indices={1},
    )
    assert result.fallback_count == 0
    with ZipFile(output) as archive:
        root = ET.fromstring(archive.read("OEBPS/text/ch001.xhtml"))
        css = archive.read("OEBPS/styles/book.css").decode()
    divider, = root.findall('x:body/x:p[@class="scene-divider"]', NS)
    assert divider.attrib == {"class": "scene-divider", "aria-hidden": "true"}
    assert divider.text == "* * *" and "— — —" not in "".join(root.itertext())
    style = re.search(r"\.scene-divider\s*\{([^}]+)\}", css)
    assert style and all(rule in style[1] for rule in ("margin: .9em 0", "text-align: center", "text-indent: 0"))


def test_epub_renders_emphasis_in_strict_xhtml_and_preserves_literal_stars(repo, book, tmp_path):
    target = (
        "* 本章扩展版本\n1909–1911*；2 * 3；2*3*4；https://example.invalid/a*b*c?x=1&y=2\n"
        "*什拉赫塔*、*szlachta*、**核心结论**。*文字[^3]*. [^*] **<文本>** * open *"
    )
    repo.update_translation("p1", target, "drafted")
    output = tmp_path / "emphasis.epub"
    TypstRenderer().render(repo, book.id, output, format="epub", allow_partial=True)

    with ZipFile(output) as archive:
        chapters = {
            name: ET.fromstring(archive.read(name))
            for name in archive.namelist() if name.endswith(".xhtml")
        }
    node = chapters["OEBPS/text/ch001.xhtml"].find("./x:body/x:p", NS)
    assert [em.text for em in node.findall("x:em", NS)] == ["什拉赫塔", "szlachta", "文字"]
    assert [strong.text for strong in node.findall("x:strong", NS)] == ["核心结论", "<文本>"]
    assert node.findtext('x:em/x:sup[@class="noteref"]', namespaces=NS) == "3"
    assert node.findtext('x:sup[@class="noteref"]', namespaces=NS) == "*"
    visible = "".join(node.itertext())
    for literal in (
        "* 本章扩展版本", "1909–1911*", "2 * 3", "2*3*4", "* open *",
        "https://example.invalid/a*b*c?x=1&y=2",
    ):
        assert literal in visible
    assert all(f"*{word}" not in visible for word in ("什拉赫塔", "szlachta", "核心结论"))


@pytest.mark.parametrize("mode", ["monolingual", "bilingual"])
def test_epub_native_footnotes_and_bibliography(repo, epub_book, tmp_path, mode):
    output = tmp_path / "edition.epub"
    TypstRenderer().render(repo, epub_book, output, format="epub", mode=mode, allow_partial=True)
    with ZipFile(output) as archive:
        chapter = ET.fromstring(archive.read("OEBPS/text/ch001.xhtml"))
        second = ET.fromstring(archive.read("OEBPS/text/ch002.xhtml"))
        css = archive.read("OEBPS/styles/book.css").decode()
    ids = [node.get("id") for node in chapter.iter() if node.get("id")]
    assert len(ids) == len(set(ids))
    notes = chapter.findall('.//x:section[@class="footnotes"]/x:aside', NS)
    footnotes = {node.get("id"): node for node in notes}
    assert footnotes.keys() == {"fn-c1-1", "fn-c1-1-2", "fn-c1-star", "fn-c1-2", "fn-c1-3"}
    assert all(node.get(EPUB_TYPE) == "footnote" for node in notes)
    assert f"第一注 {SPECIAL}" in "".join(footnotes["fn-c1-1"].itertext())
    assert "另一条同号注" in "".join(footnotes["fn-c1-1-2"].itertext())

    refs = chapter.findall('.//x:a[@class="noteref"]', NS)
    assert len(refs) == (10 if mode == "bilingual" else 5)
    assert refs[0].get("id") == "ref-c1-1"
    assert refs[0].findtext("x:sup", namespaces=NS) == "01"
    assert all(ref.get(EPUB_TYPE) == "noteref" for ref in refs)
    assert all(ref.get("href").removeprefix("#") in footnotes for ref in refs)
    for note_id, note in footnotes.items():
        assert {link.get("href") for link in note.findall('.//x:a[@class="backref"]', NS)} == {
            f'#{ref.get("id")}' for ref in refs if ref.get("href") == f"#{note_id}"
        }
    assert chapter.findtext('.//x:sup[@class="noteref"]', namespaces=NS) == "9"
    assert second.findtext('.//x:sup[@class="noteref"]', namespaces=NS) == "1"
    assert second.findall(".//x:a", NS) == []
    assert "Source fallback only." in "".join(second.itertext())
    assert "\ufffd" in "".join(second.itertext())
    assert {ref.get("href") for ref in chapter.findall(".//x:blockquote/x:p/x:a", NS)} == {
        "#fn-c1-star", "#fn-c1-2",
    }
    assert f"河水上涨{SPECIAL}。" in "".join(chapter.itertext())
    assert bool(chapter.findall('.//x:p[@class="bilingual-src"]', NS)) == (mode == "bilingual")
    assert ("The river rose." in "".join(chapter.itertext())) == (mode == "bilingual")
    assert chapter.findtext('.//x:p[@class="bib-entry"]', namespaces=NS) == (
        f"Lin, Q. The River {SPECIAL}."
    )
    assert re.search(r"\.bib-entry\s*\{\s*padding-left: 2em;\s*text-indent: -2em;", css)


def test_cli_epub_selection_and_partial_output(db_path, epub_book, monkeypatch, tmp_path):
    def must_not_use_typst(*args, **kwargs):
        pytest.fail("Native EPUB export must not look for Typst")

    monkeypatch.setattr("typbook.renderer.typst_renderer.find_compiler", must_not_use_typst)
    runner = CliRunner()
    command = ["render", str(db_path), "--format", "epub", "--mode", "bilingual", "--chapters", "2"]
    denied = runner.invoke(app, command)
    assert denied.exit_code != 0 and "untranslated" in denied.output
    assert not db_path.with_suffix(".epub").exists()

    output = tmp_path / "版本" / "阅读.epub"
    result = runner.invoke(app, [*command, "--allow-partial", "--output", str(output)])
    assert result.exit_code == 0, result.output
    with ZipFile(output) as archive:
        assert "OEBPS/text/ch002.xhtml" not in archive.namelist()
        chapter = ET.fromstring(archive.read("OEBPS/text/ch001.xhtml"))
        assert chapter.findtext("x:body/x:h1", namespaces=NS) == "河口"
    result = runner.invoke(app, [*command, "--allow-partial"])
    assert result.exit_code == 0 and db_path.with_suffix(".epub").is_file()


def test_epub_creator_metadata_for_book_without_author(repo, book, tmp_path):
    output = tmp_path / "anonymous.epub"
    TypstRenderer().render(repo, book.id, output, format="epub", allow_partial=True)
    with ZipFile(output) as archive:
        package = ET.fromstring(archive.read("OEBPS/content.opf"))
    assert package.findtext("./opf:metadata/dc:creator", namespaces=NS) == "Unknown"


def test_epub_atomic_replace_failure(repo, epub_book, monkeypatch, tmp_path):
    output = tmp_path / "edition.epub"
    output.write_bytes(b"existing edition")

    def fail_replace(temporary, destination):
        assert temporary.parent == destination.parent == output.parent
        assert temporary.name.endswith(".tmp.epub")
        with ZipFile(temporary) as archive:
            assert archive.testzip() is None
        raise OSError("destination locked")

    monkeypatch.setattr(epub_renderer.os, "replace", fail_replace)
    with pytest.raises(OSError, match="destination locked"):
        TypstRenderer().render(repo, epub_book, output, format="epub", allow_partial=True)
    assert output.read_bytes() == b"existing edition"
    assert list(tmp_path.iterdir()).count(output) == 1
    assert not list(tmp_path.glob("*.tmp.epub"))


LONG_URL = "https://example.invalid/resources/" + "archive-collection_" * 14 + "?item=1&rev=2"


def _numbered_notes_book(repo, case):
    book = repo.create_book(BookRecord(
        title="Collected Studies", approved_title="论集", author="何青",
    ))
    chapters = [
        ChapterRecord(
            book_id=book.id, position=1, title="Chapter 1: Origins[^1]", title_tgt="第一章 起源[^1]",
        ),
        ChapterRecord(
            book_id=book.id, position=2, title="Chapter 2: Change", title_tgt="第二章 变迁",
        ),
        ChapterRecord(
            book_id=book.id, position=3,
            title="Textual apparatus" if case == "unnamed-notes" else "Notes",
            title_tgt="文献说明" if case == "unnamed-notes" else "注释",
        ),
    ]
    repo.add_chapters(chapters)
    repeated = " Repeated.[^1]" if case == "repeat-ref" else ""
    first_notes = [("endnote", f"1. Origin report. {LONG_URL}", f"1. 起源报告。{LONG_URL}")]
    if case == "repeat-note":
        first_notes.append(("endnote", "1. Another report.", "1. 另一篇报告。"))
    if case == "gap":
        first_notes.append(("endnote", "3. Another report.", "3. 另一篇报告。"))
    rows = [
        [
            ("heading_2", "Records[^*]", "史料[^*]"),
            ("heading_3", "First period", "第一时期"),
            ("body", f"Lenin’s records.{repeated}", f"Lenin’s 记录。{repeated}"),
            ("reference", f"Archive. {LONG_URL}", ""),
        ],
        [("body", "The claim.[^1]", "主张。[^1]")],
        [
            ("heading_2", "Prior editions", "以往版本") if case == "unnamed-notes"
            else ("heading_2", "Chapter 1", "第一章"),
            *first_notes,
            ("heading_2", "Further reading", "延伸阅读") if case == "unnamed-notes"
            else ("heading_2", "Chapter 2", "第二章"),
            ("endnote", "1. Change report.", "1. 变迁报告。"),
            ("heading_3", "Editorial remarks", "编校说明"),
            ("endnote", "1. Editorial report.", "1. 编校报告。"),
        ],
    ]
    for chapter, paragraphs in zip(chapters, rows, strict=True):
        repo.add_paragraphs([
            ParagraphRecord(
                chapter_id=chapter.id, position=index, role=role, source_text=source,
                text_final=target, status="drafted" if target else "pending",
            )
            for index, (role, source, target) in enumerate(paragraphs, 1)
        ])
    return book.id


def _read_epub_xml(archive):
    return {
        name: ET.fromstring(archive.read(name))
        for name in archive.namelist() if name.endswith((".xml", ".opf", ".xhtml"))
    }


def _assert_local_links_resolve(documents):
    for filename, document in documents.items():
        ids = [item.get("id") for item in document.iter() if item.get("id")]
        assert len(ids) == len(set(ids))
        for anchor in document.findall(".//x:a", NS):
            path, _, fragment = anchor.get("href").partition("#")
            target = posixpath.normpath(posixpath.join(posixpath.dirname(filename), path)) if path else filename
            assert target in documents
            if fragment:
                assert sum(item.get("id") == fragment for item in documents[target].iter()) == 1


@pytest.mark.parametrize("case", ["unique", "repeat-ref", "repeat-note", "gap", "unnamed-notes"])
def test_epub_numbered_endnote_sections_and_links(repo, tmp_path, case):
    book_id = _numbered_notes_book(repo, case)
    output = tmp_path / "notes.epub"
    TypstRenderer().render(repo, book_id, output, format="epub", mode="bilingual")
    with ZipFile(output) as archive:
        documents = _read_epub_xml(archive)
        css = archive.read("OEBPS/styles/book.css").decode()

    _assert_local_links_resolve(documents)
    first = documents["OEBPS/text/ch001.xhtml"]
    second = documents["OEBPS/text/ch002.xhtml"]
    notes = documents["OEBPS/text/ch003.xhtml"]
    note_children = list(notes.find("x:body", NS))
    assert [child.tag.removeprefix(f"{{{XHTML}}}") for child in note_children] == [
        "h1", "h2", "ol", "h2", "ol", "h3", "ol",
    ]
    lists = notes.findall('.//x:ol[@class="endnotes"]', NS)
    assert all(group.get(EPUB_TYPE) == "endnotes" for group in lists)
    assert "起源报告。" in "".join(lists[0].itertext())
    assert "变迁报告。" in "".join(lists[1].itertext())
    assert "编校报告。" in "".join(lists[2].itertext())
    assert not lists[2].findall(".//x:a", NS)

    for chapter, group in zip((first, second), lists[:2], strict=True):
        refs = chapter.findall('.//x:a[@class="noteref"]', NS)
        backrefs = group.findall('.//x:a[@class="note-backref"]', NS)
        if case == "unique" or (chapter is second and case != "unnamed-notes"):
            ref, = refs
            backlink, = backrefs
            target, = [li for li in group if li.get("id")]
            chapter_file = "ch001.xhtml" if chapter is first else "ch002.xhtml"
            assert ref.get(EPUB_TYPE) == "noteref"
            assert ref.get("href") == f'ch003.xhtml#{target.get("id")}'
            assert backlink.get("href") == f'{chapter_file}#{ref.get("id")}'
            assert backlink.text == "↩"
        else:
            assert not refs and not backrefs
            assert chapter.findtext('.//x:sup[@class="noteref"]', namespaces=NS) == "1"

    nav = documents["OEBPS/nav.xhtml"]
    links = [link.text for link in nav.findall(".//x:nav//x:a", NS)]
    assert "第一章 起源" in links and "史料" in links and "第一时期" in links
    assert all("[^" not in text for text in links)
    assert first.findtext(".//x:h1//x:sup", namespaces=NS) == "1"
    assert first.findtext(".//x:h2/x:sup", namespaces=NS) == "*"
    assert "Lenin’s 记录。" in "".join(first.itertext())
    assert LONG_URL in "".join(first.itertext()) and LONG_URL in "".join(notes.itertext())
    assert re.search(r"\.bib-entry, \.endnotes, \.footnotes\s*\{[^}]*overflow-wrap: anywhere;"
                     r"[^}]*word-break: break-word;", css)


@pytest.mark.parametrize("full_metadata", [True, False])
def test_epub_colophon_metadata_copy_and_reading_order(repo, book, tmp_path, full_metadata):
    book_id = _numbered_notes_book(repo, "unique") if full_metadata else book.id
    output = tmp_path / "colophon.epub"
    TypstRenderer().render(
        repo, book_id, output, format="epub", allow_partial=True, colophon=True,
        colophon_date="2026 年 3 月",
    )
    with ZipFile(output) as archive:
        documents = _read_epub_xml(archive)
    _assert_local_links_resolve(documents)
    package = documents["OEBPS/content.opf"]
    item = package.find('.//opf:item[@id="colophon"]', NS)
    assert item.get("href") == "text/colophon.xhtml"
    identifiers = [node.get("idref") for node in package.findall("./opf:spine/opf:itemref", NS)]
    assert identifiers[:3] == ["cover", "colophon", "ch1"]

    colophon = documents["OEBPS/text/colophon.xhtml"]
    section = colophon.find(".//x:section", NS)
    assert section.get(EPUB_TYPE) == "colophon"
    assert section.findtext("x:h1", namespaces=NS) == "译本说明与版权信息"
    assert section.findtext("x:footer", namespaces=NS) == "本电子书由 Typbook 学术排版管线制作"
    assert [item.text for item in section.findall("x:ol/x:li", NS)] == [
        "本版系依据原著文本自动解析、机器辅助翻译并经结构化排版生成之中文阅读校样，仅供个人学习、学术查考与内部审校使用。",
        "原著之章节层级、引文、脚注、尾注、文献著录及图表编号均力求依原版体例保留；正文与注释间的上标编号与原著一一对应。",
        "专有名词、历史人名、机构与核心学术概念以全书统一术语表为准；首次出现或存在译名分歧处，得于括注中保留原文以备核查。",
        "译文虽经分阶段审校与规则质检，仍难免存在疏漏或未尽之处；引用原著观点、史料与数据，请以原版文献为准。",
    ]
    keys = (item.text for item in section.findall("x:dl/x:dt", NS))
    values = (item.text for item in section.findall("x:dl/x:dd", NS))
    expected = {"中文书名": "论集" if full_metadata else book.title, "制本日期": "2026 年 3 月"}
    if full_metadata:
        expected.update({"原著书名": "Collected Studies", "著者": "何青"})
    assert dict(zip(keys, values, strict=True)) == expected
