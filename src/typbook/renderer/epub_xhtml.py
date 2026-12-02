"""Render chapter passages, footnotes and endnotes as EPUB XHTML."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from html import escape
from unicodedata import decimal, normalize

from typbook.domain.languages import publication_labels
from typbook.domain.models import ParagraphRole
from typbook.renderer.base import RenderTheme
from typbook.renderer.book_elements import PARALLEL_TEXT_ROLES, verbatim_content
from typbook.renderer.cover import Cover
from typbook.renderer.endnote_links import EndnoteLinks, chapter_flow, has_sectioned_endnotes
from typbook.renderer.epub_elements import figure, table
from typbook.renderer.inline import format_inline
from typbook.renderer.manuscript import Chapter, Manuscript, Note, Passage, strip_title_notes

XML_DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>\n'
STYLESHEET_PATH = "styles/book.css"
_XHTML = "http://www.w3.org/1999/xhtml"
_EPUB = "http://www.idpf.org/2007/ops"
_INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_SYMBOL_KEYS = {"*": "star", "†": "dagger", "‡": "double-dagger", "§": "section"}


def xml(text: str) -> str:
    return escape(_INVALID_XML.sub("\ufffd", text))


def _emphasis(body: str, strong: bool) -> str:
    tag = "strong" if strong else "em"
    return f"<{tag}>{body}</{tag}>"


def _table_text(text: str) -> str:
    return format_inline(text, xml, _emphasis).replace("\n", "<br/>")


def _chapter_filename(index: int) -> str:
    return f"ch{index:03}.xhtml"


def chapter_path(index: int) -> str:
    return "text/" + _chapter_filename(index)


def chapter_headings(chapter: Chapter) -> Iterator[tuple[str, Passage]]:
    for index, passage in enumerate(chapter.paragraphs, 1):
        if passage.role.startswith("heading_"):
            yield f"heading-{index}", passage


def xhtml(
    title: str, body: str, lang: str, *, stylesheet: str = "../" + STYLESHEET_PATH,
    theme: RenderTheme = RenderTheme.ACADEMIC_A5,
) -> str:
    return (
        XML_DECLARATION + f'<html xmlns="{_XHTML}" xmlns:epub="{_EPUB}" xml:lang="{lang}" lang="{lang}">\n'
        f'<head><title>{xml(title)}</title><link rel="stylesheet" href="{stylesheet}"/></head>\n'
        f'<body class="theme-{theme}">\n{body}\n</body>\n</html>\n'
    )


def cover_page(
    manuscript: Manuscript, cover: Cover, lang: str, source_lang: str, bilingual: bool, theme: RenderTheme,
) -> str:
    title, book = manuscript.title, manuscript.book
    body = [f'<section epub:type="cover" class="cover cover-{cover.style}">']
    if cover.series_name:
        body.append(f'<p class="cover-series">{xml(cover.series_name)}</p>')
    body.append(f'<h1>{xml(title)}</h1>')
    if cover.subtitle:
        body.append(f'<p class="cover-subtitle">{xml(cover.subtitle)}</p>')
    if cover.image:
        body.append(f'<div class="cover-plate"><img src="../images/{cover.image_name}" alt=""/></div>')
    body.append('<footer>')
    if book.author:
        body.append(f'<p class="cover-author">{xml(book.author)}</p>')
    if cover.translator:
        name = xml(cover.translator)
        credit = f"Translated by {name}" if lang == "en" else f"{name}　{'譯' if lang == 'zh-Hant' else '译'}"
        body.append(f'<p class="cover-translator">{credit}</p>')
    if bilingual and title != book.title:
        body.append(
            f'<p class="bilingual-src" xml:lang="{source_lang}" lang="{source_lang}">{xml(book.title)}</p>'
        )
    body.append(f'<p class="cover-imprint">{xml(publication_labels(lang).imprint)}</p></footer></section>')
    return xhtml(title, "\n".join(body), lang, theme=theme)


def _label_key(label: str) -> str:
    label = normalize("NFKC", label)
    if label.isdecimal():
        digits = "".join(str(decimal(char)) for char in label)
        return digits.lstrip("0") or "0"
    return _SYMBOL_KEYS.get(label, "")


def _footnote_items(chapter: Chapter) -> Iterator[Note]:
    for passage in (chapter.title, *chapter.paragraphs):
        if passage.detached_note is not None:
            yield passage.detached_note
        yield from (ref.note for ref in passage.references if ref.note is not None)


class ChapterXhtml:
    def __init__(
        self, chapter: Chapter, index: int, bilingual: bool, source_lang: str,
        endnote_links: EndnoteLinks, *, preserve_lines: bool = False,
        theme: RenderTheme = RenderTheme.ACADEMIC_A5,
    ):
        self.chapter = chapter
        self.bilingual = bilingual
        self.source_lang = source_lang
        self.theme = theme
        self.preserve_lines = preserve_lines
        self.sectioned_endnotes = has_sectioned_endnotes(chapter)
        self.endnote_links = endnote_links
        self.endnote_references: set[str] = set()
        self.heading_ids = {id(passage): anchor for anchor, passage in chapter_headings(chapter)}
        self.notes: dict[str, Note] = {}
        self.note_ids: dict[int, str] = {}
        self.note_by_label: dict[str, str] = {}
        self.backrefs: dict[str, list[str]] = defaultdict(list)
        occurrences: Counter[str] = Counter()
        notes = list(_footnote_items(chapter))
        if not self.sectioned_endnotes:
            notes.extend(chapter.endnotes)
        for note in notes:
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

    def _marker(
        self, passage: Passage, label: str, note: Note | None = None, *, canonical: bool = True,
    ) -> str:
        escaped_label = xml(label)
        superscript = f'<sup class="noteref">{escaped_label}</sup>'
        if note is None and (link := self.endnote_links.reference(passage, label)):
            if not canonical or link.key in self.endnote_references:
                return superscript
            self.endnote_references.add(link.key)
            href = f"{_chapter_filename(link.note_chapter)}#note-{link.key}"
            return (
                f'<a class="noteref" epub:type="noteref" href="{href}" id="ref-{link.key}">'
                f"<sup>{escaped_label}</sup></a>"
            )
        note_id = self.note_ids[id(note)] if note else self.note_by_label.get(_label_key(label))
        if note_id is None:
            return superscript
        links = self.backrefs[note_id]
        suffix = f"-r{len(links) + 1}" if links else ""
        ref_id = f"ref-{note_id[3:]}{suffix}"
        links.append(ref_id)
        return (
            f'<a class="noteref" epub:type="noteref" href="#{note_id}" id="{ref_id}">'
            f"<sup>{escaped_label}</sup></a>"
        )

    def _source(self, passage: Passage, *, canonical: bool) -> str:
        def text_with_notes(text: str) -> str:
            return format_inline(
                text, xml, _emphasis,
                lambda match: self._marker(passage, match[1], canonical=canonical),
            )

        return passage.marked_source(
            text_with_notes, lambda ref: self._marker(passage, ref.label, ref.note, canonical=canonical),
        )

    def _target(self, passage: Passage) -> str:
        unplaced = list(passage.references)

        def marker(match: re.Match[str]) -> str:
            key = _label_key(match[1])
            for index, ref in enumerate(unplaced):
                if key and key == _label_key(ref.label):
                    return self._marker(passage, match[1], unplaced.pop(index).note)
            return self._marker(passage, match[1])

        text = format_inline(passage.text.target, xml, _emphasis, marker)
        # Older manuscripts can carry anchor offsets only in the source IR.
        return text + "".join(self._marker(passage, ref.label, ref.note) for ref in unplaced)

    def _source_paragraph(self, text: str, style: str = "") -> str:
        lang = self.source_lang
        return f'<p class="bilingual-src{style}" xml:lang="{lang}" lang="{lang}">{text}</p>'

    def _passage(self, passage: Passage) -> str:
        role = passage.role
        if role == ParagraphRole.DIVIDER:
            return '<p class="scene-divider" aria-hidden="true">* * *</p>'
        if role == ParagraphRole.VERBATIM:
            code = xml(verbatim_content(passage.text.source))
            return f'<pre class="verbatim-block"><code>{code}</code></pre>'
        if role == ParagraphRole.TABLE and passage.target_table is not None:
            body = table(passage.target_table, _table_text)
            if self.bilingual and passage.source_table and passage.source_table != passage.target_table:
                body += table(passage.source_table, _table_text)
            return body
        same_text = passage.text.source == passage.text.target
        text = self._source(passage, canonical=True) if same_text else self._target(passage)
        source = self._source(passage, canonical=False) if self.bilingual and not same_text else ""
        if self.preserve_lines or role == ParagraphRole.VERSE:
            text, source = text.replace("\n", "<br/>"), source.replace("\n", "<br/>")
        if role == ParagraphRole.FIGURE and passage.asset:
            if source:
                text += self._source_paragraph(source)
            return figure(passage.asset, text, xml(passage.text.target.strip()))
        if role == ParagraphRole.VERSE:
            if source:
                text += self._source_paragraph(source)
            return f'<div class="verse-block">{text}</div>'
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
        heading_id = self.heading_ids.get(id(passage))
        id_attr = f' id="{heading_id}"' if heading_id else ""
        if source and tag.startswith("h"):
            lang = self.source_lang
            text += f'<span class="bilingual-src heading-source" xml:lang="{lang}" lang="{lang}">{source}</span>'
            source = ""
        body = f"<{tag}{id_attr}{class_attr}>{text}</{tag}>"
        if source:
            original = self._source_paragraph(source, f" {style}" if style else "")
            if self.theme == RenderTheme.BILINGUAL_SPREAD and role in PARALLEL_TEXT_ROLES:
                body = f'<div class="bilingual-pair">{original}{body}</div>'
            else:
                body += original
        return f"<blockquote>{body}</blockquote>" if role == ParagraphRole.BLOCKQUOTE else body

    def _note_text(self, text: str) -> str:
        body = format_inline(text, xml, _emphasis)
        return body.replace("\n", "<br/>") if self.preserve_lines else body

    def _footnotes(self, heading: str) -> str:
        if not self.notes:
            return ""
        parts = [f'<section class="footnotes"><h2>{xml(heading)}</h2>']
        for note_id, note in self.notes.items():
            label = f"{xml(note.label)} " if note.label else ""
            links = "".join(f' <a class="backref" href="#{ref}">↩</a>' for ref in self.backrefs[note_id])
            text = self._note_text(note.text.target)
            parts.append(
                f'<aside id="{note_id}" epub:type="footnote">'
                f"<p>{label}{text}{links}</p>"
            )
            if self.bilingual and note.text.source != note.text.target:
                parts.append(self._source_paragraph(
                    label + self._note_text(note.text.source)
                ))
            parts.append("</aside>")
        parts.append("</section>")
        return "\n".join(parts)

    def _endnotes(self, notes: tuple[Note, ...]) -> str:
        parts = ['<ol class="endnotes" epub:type="endnotes">']
        for note in notes:
            attributes, label = ' class="unlabeled-endnote"', ""
            key = _label_key(note.label)
            if key == note.label and key.isdecimal():
                attributes = f' value="{key}"'
            elif note.label:
                label = xml(note.label) + " "
            backlink = ""
            if link := self.endnote_links.note(note):
                attributes += f' id="note-{link.key}"'
                href = f"{_chapter_filename(link.source_chapter)}#ref-{link.key}"
                backlink = f' <a class="note-backref" href="{href}">↩</a>'
            text = self._note_text(note.text.target)
            parts.append(f'<li epub:type="endnote"{attributes}>{label}{text}{backlink}')
            if self.bilingual and note.text.source != note.text.target:
                parts.append(self._source_paragraph(self._note_text(note.text.source)))
            parts.append("</li>")
        parts.append("</ol>")
        return "\n".join(parts)

    def render(self, lang: str, notes_heading: str) -> str:
        body = [self._passage(self.chapter.title)]
        flow = chapter_flow(self.chapter) if self.sectioned_endnotes else self.chapter.paragraphs
        for block in flow:
            if isinstance(block, tuple):
                body.append(self._endnotes(block))
            elif block.detached_note is None:
                body.append(self._passage(block))
        body.append(self._footnotes(notes_heading))
        return xhtml(
            strip_title_notes(self.chapter.title.text.target), "\n".join(body), lang, theme=self.theme,
        )
