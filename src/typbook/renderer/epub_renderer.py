"""Write a native EPUB 3 publication from the shared book manuscript."""

import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from typbook.domain.errors import RenderError
from typbook.domain.languages import (
    normalize_source_language,
    normalize_target_language,
    publication_labels,
)
from typbook.domain.models import SourceType
from typbook.renderer.base import RenderMode, RenderTheme
from typbook.renderer.book_elements import asset_filename
from typbook.renderer.colophon import edition_colophon
from typbook.renderer.endnote_links import build_endnote_links
from typbook.renderer.epub_elements import ELEMENT_STYLES, THEME_STYLES
from typbook.renderer.epub_xhtml import (
    STYLESHEET_PATH,
    XML_DECLARATION,
    ChapterXhtml,
    chapter_headings,
    chapter_path,
    xhtml,
    xml,
)
from typbook.renderer.manuscript import Chapter, Manuscript, strip_title_notes

_XHTML_TYPE = "application/xhtml+xml"
_TITLE_PAGE = "text/titlepage.xhtml"
_COLOPHON_PAGE = "text/colophon.xhtml"
_CONTAINER = XML_DECLARATION + """\
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""
_STYLES = """\
body {
  font-family: "Source Serif 4", "Noto Serif CJK SC", "Songti SC", SimSun, serif;
  line-height: 1.75;
}
p { margin: .5em 0; text-indent: 2em; text-indent: var(--body-indent, 2em); }
html[lang="zh-Hant"] body { font-family: "Source Han Serif TC", "Noto Serif CJK TC", "Songti TC", serif; }
html[lang="en"] body { font-family: "Source Serif 4", Georgia, serif; hyphens: auto; --body-indent: 1.5em; }
h1, h2, h3, h4 { line-height: 1.35; break-after: avoid; }
h1 { font-size: 1.65em; margin: 0 0 1em; }
h2 { font-size: 1.3em; margin: 1.4em 0 .6em; }
h3 { font-size: 1.15em; margin: 1.2em 0 .7em; }
h4 { font-size: 1em; margin: 1em 0 .5em; }
blockquote { margin: 1em 0 1em 1em; padding-left: 1em; border-left: 1px solid #999; }
.caption { font-size: .9em; text-align: center; text-indent: 0; }
.scene-divider { margin: .9em 0; text-align: center; text-indent: 0; color: #787878; }
.bilingual-src { color: #646464; font-size: .92em; }
.heading-source { display: block; margin-top: .2em; }
.bib-entry { padding-left: 2em; text-indent: -2em; }
.titlepage { margin: 20% 0 0; text-align: center; }
.titlepage p { text-indent: 0; }
.noteref { text-decoration: none; }
.footnotes { margin-top: 2em; padding-top: .65em; border-top: 1px solid #bbb; font-size: .85em; }
.endnotes { margin: .4em 0 1.4em; padding-left: 2em; }
.endnotes li { margin: .35em 0; }
.unlabeled-endnote { list-style: none; }
.bib-entry, .endnotes, .footnotes { overflow-wrap: anywhere; word-break: break-word; }
.footnotes p, .endnotes p { text-indent: 0; }
.backref, .note-backref { padding-left: .35em; text-decoration: none; }
.colophon dt { font-weight: bold; }
.colophon dd { margin: 0 0 .5em; }
.colophon footer { margin-top: 2em; font-size: .9em; }
"""


def _title_page(
    manuscript: Manuscript, lang: str, source_lang: str, bilingual: bool, theme: RenderTheme,
) -> str:
    title, book = manuscript.title, manuscript.book
    body = [f'<section class="titlepage" epub:type="titlepage"><h1>{xml(title)}</h1>']
    if bilingual and book.title != title:
        body.append(
            f'<p class="bilingual-src" xml:lang="{source_lang}" lang="{source_lang}">'
            f"{xml(book.title)}</p>"
        )
    if book.author:
        body.append(f"<p>{xml(book.author)}</p>")
    body.append("</section>")
    return xhtml(title, "\n".join(body), lang, theme=theme)


def _colophon_page(manuscript: Manuscript, date: str | None, theme: RenderTheme, lang: str) -> str:
    info = edition_colophon(manuscript.book, manuscript.title, date)
    details = "".join(f"<dt>{xml(label)}</dt><dd>{xml(value)}</dd>" for label, value in info.metadata)
    rules = "".join(f"<li>{xml(rule)}</li>" for rule in info.rules)
    body = (
        f'<section class="colophon" epub:type="colophon"><h1>{xml(info.title)}</h1>'
        f"<dl>{details}</dl><ol>{rules}</ol><footer>{xml(info.footer)}</footer></section>"
    )
    return xhtml(info.title, body, lang, theme=theme)


def _package(manuscript: Manuscript, lang: str, *, colophon: bool) -> str:
    items = [
        f'<item id="nav" href="nav.xhtml" media-type="{_XHTML_TYPE}" properties="nav"/>',
        f'<item id="style" href="{STYLESHEET_PATH}" media-type="text/css"/>',
        f'<item id="cover" href="{_TITLE_PAGE}" media-type="{_XHTML_TYPE}"/>',
    ]
    spine = ['<itemref idref="cover"/>']
    if colophon:
        items.append(f'<item id="colophon" href="{_COLOPHON_PAGE}" media-type="{_XHTML_TYPE}"/>')
        spine.append('<itemref idref="colophon"/>')
    for index in range(1, len(manuscript.chapters) + 1):
        items.append(
            f'<item id="ch{index}" href="{chapter_path(index)}" media-type="{_XHTML_TYPE}"/>'
        )
        spine.append(f'<itemref idref="ch{index}"/>')
    for index, asset in enumerate(manuscript.assets, 1):
        items.append(
            f'<item id="image{index}" href="images/{asset_filename(asset)}" media-type="{asset.mime_type}"/>'
        )
    modified = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    creator = xml(manuscript.book.author.strip() or "Unknown")
    return XML_DECLARATION + f"""\
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="pub-id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="pub-id">urn:uuid:{uuid4()}</dc:identifier>
    <dc:title>{xml(manuscript.title)}</dc:title>
    <dc:creator>{creator}</dc:creator>
    <dc:language>{lang}</dc:language>
    <meta property="dcterms:modified">{modified}</meta>
  </metadata>
  <manifest>{"".join(items)}</manifest>
  <spine>{"".join(spine)}</spine>
</package>
"""


@dataclass
class _NavItem:
    href: str
    title: str
    children: list["_NavItem"] = field(default_factory=list)

    def render(self) -> str:
        children = "<ol>" + "".join(item.render() for item in self.children) + "</ol>" if self.children else ""
        return f'<li><a href="{self.href}">{xml(self.title)}</a>{children}</li>'


def _chapter_nav(chapter: Chapter, index: int) -> _NavItem:
    path = chapter_path(index)
    title = strip_title_notes(chapter.title.text.target) or strip_title_notes(chapter.title.text.source)
    root = _NavItem(path, title or str(index))
    parents = [(0, root)]
    for anchor, passage in chapter_headings(chapter):
        heading = strip_title_notes(passage.text.target)
        if not heading:
            continue
        depth = int(passage.role[-1])
        while parents[-1][0] >= depth:
            parents.pop()
        item = _NavItem(f"{path}#{anchor}", heading)
        parents[-1][1].children.append(item)
        parents.append((depth, item))
    return root


def _write_contents(
    archive: ZipFile, manuscript: Manuscript, bilingual: bool, *,
    theme: RenderTheme, colophon: bool, colophon_date: str | None,
) -> None:
    book = manuscript.book
    lang = normalize_target_language(book.target_language)
    source_lang = normalize_source_language(book.source_language)
    labels = publication_labels(lang)
    entries = [_NavItem(_TITLE_PAGE, labels.cover_title)]
    if colophon:
        entries.append(_NavItem(_COLOPHON_PAGE, labels.colophon_title))
    entries.extend(_chapter_nav(chapter, index) for index, chapter in enumerate(manuscript.chapters, 1))
    toc = [entry.render() for entry in entries]
    contents = labels.toc_title
    nav = f'<nav epub:type="toc" id="toc"><h1>{xml(contents)}</h1><ol>{"".join(toc)}</ol></nav>'

    archive.writestr("mimetype", b"application/epub+zip", compress_type=ZIP_STORED)
    archive.writestr("META-INF/container.xml", _CONTAINER)
    archive.writestr("OEBPS/content.opf", _package(manuscript, lang, colophon=colophon))
    archive.writestr("OEBPS/nav.xhtml", xhtml(contents, nav, lang, stylesheet=STYLESHEET_PATH, theme=theme))
    archive.writestr(f"OEBPS/{STYLESHEET_PATH}", _STYLES + ELEMENT_STYLES + THEME_STYLES)
    archive.writestr(f"OEBPS/{_TITLE_PAGE}", _title_page(manuscript, lang, source_lang, bilingual, theme))
    if colophon:
        archive.writestr(f"OEBPS/{_COLOPHON_PAGE}", _colophon_page(manuscript, colophon_date, theme, lang))
    for asset in manuscript.assets:
        archive.writestr(f"OEBPS/images/{asset_filename(asset)}", asset.data)
    endnote_links = build_endnote_links(manuscript)
    for index, chapter in enumerate(manuscript.chapters, 1):
        renderer = ChapterXhtml(
            chapter, index, bilingual, source_lang, endnote_links,
            preserve_lines=book.source_type == SourceType.EPUB, theme=theme,
        )
        archive.writestr(f"OEBPS/{chapter_path(index)}", renderer.render(lang, labels.notes_title))


def write_epub(
    manuscript: Manuscript, output: Path, *, mode: RenderMode,
    theme: RenderTheme | str = RenderTheme.ACADEMIC_A5,
    colophon: bool = False, colophon_date: str | None = None,
) -> None:
    """Write the entire archive beside its destination before publishing it."""
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            dir=output.parent, prefix=".typbook-", suffix=".tmp.epub", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
                _write_contents(
                    archive, manuscript, mode == RenderMode.BILINGUAL,
                    theme=RenderTheme(theme), colophon=colophon, colophon_date=colophon_date,
                )
        if temporary.stat().st_size == 0:
            raise RenderError("EPUB export produced an empty archive.")
        os.replace(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
