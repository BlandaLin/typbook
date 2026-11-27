"""Write a native EPUB 3 publication from the shared book manuscript."""

import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from unicodedata import decimal, normalize
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from typbook.domain.errors import RenderError
from typbook.domain.models import ParagraphRole
from typbook.renderer.base import RenderMode
from typbook.renderer.book_elements import asset_filename, verbatim_content
from typbook.renderer.epub_elements import ELEMENT_STYLES, figure, table
from typbook.renderer.inline import format_inline
from typbook.renderer.manuscript import (
    Chapter,
    Manuscript,
    Note,
    Passage,
    Reference,
)

_XML = '<?xml version="1.0" encoding="UTF-8"?>\n'
_XHTML = "http://www.w3.org/1999/xhtml"
_EPUB = "http://www.idpf.org/2007/ops"
_XHTML_TYPE = "application/xhtml+xml"
_TITLE_PAGE = "text/titlepage.xhtml"
_CSS = "styles/book.css"
_CONTAINER = _XML + """\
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
p { margin: .5em 0; text-indent: 2em; }
h1, h2, h3, h4 { line-height: 1.35; break-after: avoid; }
h1 { font-size: 1.65em; margin: 0 0 1em; }
h2 { font-size: 1.3em; margin: 1.4em 0 .6em; }
h3 { font-size: 1.15em; margin: 1.2em 0 .5em; }
h4 { font-size: 1em; margin: 1em 0 .5em; }
blockquote { margin: 1em 0 1em 1em; padding-left: 1em; border-left: 1px solid #999; }
.caption { font-size: .9em; text-align: center; text-indent: 0; }
.scene-divider { margin: .9em 0; text-align: center; text-indent: 0; color: #787878; }
.bilingual-src { color: #646464; font-size: .92em; }
.bib-entry { padding-left: 2em; text-indent: -2em; }
.titlepage { margin: 20% 0 0; text-align: center; }
.titlepage p { text-indent: 0; }
.noteref { text-decoration: none; }
.footnotes { margin-top: 2em; padding-top: .65em; border-top: 1px solid #bbb; font-size: .85em; }
.footnotes p { text-indent: 0; }
.backref { padding-left: .35em; text-decoration: none; }
"""
_INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_SYMBOL_KEYS = {"*": "star", "†": "dagger", "‡": "double-dagger", "§": "section"}


def _xml(text: str) -> str:
    return escape(_INVALID_XML.sub("\ufffd", text))


def _emphasis(body: str, strong: bool) -> str:
    tag = "strong" if strong else "em"
    return f"<{tag}>{body}</{tag}>"


def _table_text(text: str) -> str:
    return format_inline(text, _xml, _emphasis).replace("\n", "<br/>")


def _chapter_path(index: int) -> str:
    return f"text/ch{index:03}.xhtml"


def _xhtml(title: str, body: str, lang: str, *, stylesheet: str = "../" + _CSS) -> str:
    return (
        _XML + f'<html xmlns="{_XHTML}" xmlns:epub="{_EPUB}" xml:lang="{lang}" lang="{lang}">\n'
        f'<head><title>{_xml(title)}</title><link rel="stylesheet" href="{stylesheet}"/></head>\n'
        f"<body>\n{body}\n</body>\n</html>\n"
    )


def _label_key(label: str) -> str:
    label = normalize("NFKC", label)
    if label.isdecimal():
        digits = "".join(str(decimal(char)) for char in label)
        return digits.lstrip("0") or "0"
    return _SYMBOL_KEYS.get(label, "")


def _notes(chapter: Chapter) -> Iterator[Note]:
    for passage in (chapter.title, *chapter.paragraphs):
        if passage.detached_note is not None:
            yield passage.detached_note
        yield from (ref.note for ref in passage.references if ref.note is not None)
    yield from chapter.endnotes


class _ChapterXhtml:
    def __init__(self, chapter: Chapter, index: int, bilingual: bool, source_lang: str):
        self.chapter = chapter
        self.bilingual = bilingual
        self.source_lang = source_lang
        self.notes: dict[str, Note] = {}
        self.note_ids: dict[int, str] = {}
        self.note_by_label: dict[str, str] = {}
        self.backrefs: dict[str, list[str]] = defaultdict(list)
        occurrences: Counter[str] = Counter()
        for note in _notes(chapter):
            if id(note) in self.note_ids:
                continue
            key = _label_key(note.label)
            slug = key or f"unlabeled-{len(self.notes) + 1}"
            occurrences[slug] += 1
            suffix = f"-{occurrences[slug]}" if occurrences[slug] > 1 else ""
            note_id = f"fn-c{index}-{slug}{suffix}"
            self.notes[note_id] = note
            self.note_ids[id(note)] = note_id
            if key:
                self.note_by_label.setdefault(key, note_id)

    def _marker(self, label: str, note: Note | None = None) -> str:
        note_id = self.note_ids[id(note)] if note else self.note_by_label.get(_label_key(label))
        label = _xml(label)
        if note_id is None:
            return f'<sup class="noteref">{label}</sup>'
        links = self.backrefs[note_id]
        suffix = f"-r{len(links) + 1}" if links else ""
        ref_id = f"ref-{note_id[3:]}{suffix}"
        links.append(ref_id)
        return (
            f'<a class="noteref" epub:type="noteref" href="#{note_id}" id="{ref_id}">'
            f"<sup>{label}</sup></a>"
        )

    def _reference(self, ref: Reference) -> str:
        return self._marker(ref.label, ref.note)

    def _source(self, passage: Passage) -> str:
        def text_with_notes(text: str) -> str:
            return format_inline(text, _xml, _emphasis, lambda match: self._marker(match[1]))

        return passage.marked_source(text_with_notes, self._reference)

    def _target(self, passage: Passage) -> str:
        unplaced = list(passage.references)

        def marker(match: re.Match[str]) -> str:
            key = _label_key(match[1])
            for index, ref in enumerate(unplaced):
                if key and key == _label_key(ref.label):
                    return self._marker(match[1], unplaced.pop(index).note)
            return self._marker(match[1])

        text = format_inline(passage.text.target, _xml, _emphasis, marker)
        # Older manuscripts can carry anchor offsets only in the source IR.
        return text + "".join(map(self._reference, unplaced))

    def _source_paragraph(self, text: str, style: str = "") -> str:
        lang = self.source_lang
        return f'<p class="bilingual-src{style}" xml:lang="{lang}" lang="{lang}">{text}</p>'

    def _passage(self, passage: Passage) -> str:
        role = passage.role
        if role == ParagraphRole.DIVIDER:
            return '<p class="scene-divider" aria-hidden="true">* * *</p>'
        if role == ParagraphRole.VERBATIM:
            code = _xml(verbatim_content(passage.text.source))
            return f'<pre class="verbatim-block"><code>{code}</code></pre>'
        if role == ParagraphRole.TABLE and passage.target_table is not None:
            body = table(passage.target_table, _table_text)
            if self.bilingual and passage.source_table and passage.source_table != passage.target_table:
                body += table(passage.source_table, _table_text)
            return body
        same_text = passage.text.source == passage.text.target
        text = self._source(passage) if same_text else self._target(passage)
        source = self._source(passage) if self.bilingual and not same_text else ""
        if role == ParagraphRole.FIGURE and passage.asset:
            if source:
                text += self._source_paragraph(source)
            return figure(passage.asset, text, _xml(passage.text.target.strip()))
        if role == ParagraphRole.VERSE:
            if source:
                text += self._source_paragraph(source.replace("\n", "<br/>"))
            return '<div class="verse-block">' + text.replace("\n", "<br/>") + '</div>'
        if role == ParagraphRole.CALLOUT:
            if source:
                text += self._source_paragraph(source)
            return f'<aside class="callout-block">{text}</aside>'
        style = {
            ParagraphRole.REFERENCE: "bib-entry", ParagraphRole.CAPTION: "caption",
            ParagraphRole.FIGURE: "caption",
        }.get(role, "")
        tag = f"h{role[-1]}" if role.startswith("heading_") else "p"
        class_attr = f' class="{style}"' if style else ""
        body = f"<{tag}{class_attr}>{text}</{tag}>"
        if source:
            body += self._source_paragraph(source, f" {style}" if style else "")
        return f"<blockquote>{body}</blockquote>" if role == ParagraphRole.BLOCKQUOTE else body

    def _footnotes(self, heading: str) -> str:
        if not self.notes:
            return ""
        parts = [f'<section class="footnotes"><h2>{heading}</h2>']
        for note_id, note in self.notes.items():
            label = f"{_xml(note.label)} " if note.label else ""
            links = "".join(f' <a class="backref" href="#{ref}">↩</a>' for ref in self.backrefs[note_id])
            text = format_inline(note.text.target, _xml, _emphasis)
            parts.append(
                f'<aside id="{note_id}" epub:type="footnote">'
                f"<p>{label}{text}{links}</p>"
            )
            if self.bilingual and note.text.source != note.text.target:
                parts.append(self._source_paragraph(
                    label + format_inline(note.text.source, _xml, _emphasis)
                ))
            parts.append("</aside>")
        parts.append("</section>")
        return "\n".join(parts)

    def render(self, lang: str, notes_heading: str) -> str:
        body = [self._passage(self.chapter.title)]
        body.extend(self._passage(p) for p in self.chapter.paragraphs if p.detached_note is None)
        body.append(self._footnotes(notes_heading))
        return _xhtml(self.chapter.title.text.target, "\n".join(body), lang)


def _title_page(manuscript: Manuscript, lang: str, source_lang: str, bilingual: bool) -> str:
    title, book = manuscript.title, manuscript.book
    body = [f'<section class="titlepage" epub:type="titlepage"><h1>{_xml(title)}</h1>']
    if bilingual and book.title != title:
        body.append(
            f'<p class="bilingual-src" xml:lang="{source_lang}" lang="{source_lang}">'
            f"{_xml(book.title)}</p>"
        )
    if book.author:
        body.append(f"<p>{_xml(book.author)}</p>")
    body.append("</section>")
    return _xhtml(title, "\n".join(body), lang)


def _package(manuscript: Manuscript, lang: str) -> str:
    items = [
        f'<item id="nav" href="nav.xhtml" media-type="{_XHTML_TYPE}" properties="nav"/>',
        f'<item id="style" href="{_CSS}" media-type="text/css"/>',
        f'<item id="cover" href="{_TITLE_PAGE}" media-type="{_XHTML_TYPE}"/>',
    ]
    spine = ['<itemref idref="cover"/>']
    for index in range(1, len(manuscript.chapters) + 1):
        items.append(
            f'<item id="ch{index}" href="{_chapter_path(index)}" media-type="{_XHTML_TYPE}"/>'
        )
        spine.append(f'<itemref idref="ch{index}"/>')
    for index, asset in enumerate(manuscript.assets, 1):
        items.append(
            f'<item id="image{index}" href="images/{asset_filename(asset)}" media-type="{asset.mime_type}"/>'
        )
    modified = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    creator = _xml(manuscript.book.author.strip() or "Unknown")
    return _XML + f"""\
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="pub-id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="pub-id">urn:uuid:{uuid4()}</dc:identifier>
    <dc:title>{_xml(manuscript.title)}</dc:title>
    <dc:creator>{creator}</dc:creator>
    <dc:language>{lang}</dc:language>
    <meta property="dcterms:modified">{modified}</meta>
  </metadata>
  <manifest>{"".join(items)}</manifest>
  <spine>{"".join(spine)}</spine>
</package>
"""


def _write_contents(archive: ZipFile, manuscript: Manuscript, bilingual: bool) -> None:
    book = manuscript.book
    lang, source_lang = _xml(book.target_language), _xml(book.source_language)
    contents, cover, notes = (
        ("目录", "封面", "注释") if book.target_language.lower().startswith("zh")
        else ("Contents", "Cover", "Notes")
    )
    toc = [f'<li><a href="{_TITLE_PAGE}">{cover}</a></li>']
    for index, chapter in enumerate(manuscript.chapters, 1):
        toc.append(f'<li><a href="{_chapter_path(index)}">{_xml(chapter.title.text.target)}</a></li>')
    nav = f'<nav epub:type="toc" id="toc"><h1>{contents}</h1><ol>{"".join(toc)}</ol></nav>'

    archive.writestr("mimetype", b"application/epub+zip", compress_type=ZIP_STORED)
    archive.writestr("META-INF/container.xml", _CONTAINER)
    archive.writestr("OEBPS/content.opf", _package(manuscript, lang))
    archive.writestr("OEBPS/nav.xhtml", _xhtml(contents, nav, lang, stylesheet=_CSS))
    archive.writestr(f"OEBPS/{_CSS}", _STYLES + ELEMENT_STYLES)
    archive.writestr(f"OEBPS/{_TITLE_PAGE}", _title_page(manuscript, lang, source_lang, bilingual))
    for asset in manuscript.assets:
        archive.writestr(f"OEBPS/images/{asset_filename(asset)}", asset.data)
    for index, chapter in enumerate(manuscript.chapters, 1):
        renderer = _ChapterXhtml(chapter, index, bilingual, source_lang)
        archive.writestr(f"OEBPS/{_chapter_path(index)}", renderer.render(lang, notes))


def write_epub(manuscript: Manuscript, output: Path, *, mode: RenderMode) -> None:
    """Write the entire archive beside its destination before publishing it."""
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            dir=output.parent, prefix=".typbook-", suffix=".tmp.epub", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
                _write_contents(archive, manuscript, mode == RenderMode.BILINGUAL)
        if temporary.stat().st_size == 0:
            raise RenderError("EPUB export produced an empty archive.")
        os.replace(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
