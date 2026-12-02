"""Turn an ordered manuscript into editable, escaped Typst markup."""

import re
from collections.abc import Iterator
from itertools import groupby

from typbook.domain.languages import normalize_source_language, normalize_target_language
from typbook.domain.models import ParagraphRole, SourceType
from typbook.domain.tables import TableGrid
from typbook.renderer.base import RenderTheme
from typbook.renderer.book_elements import PARALLEL_TEXT_ROLES, asset_filename, verbatim_content
from typbook.renderer.colophon import edition_colophon
from typbook.renderer.cover import DEFAULT_COVER, Cover
from typbook.renderer.endnote_links import (
    EndnoteLink,
    EndnoteLinks,
    build_endnote_links,
    chapter_flow,
    decimal_note_label,
    has_sectioned_endnotes,
)
from typbook.renderer.manuscript import (
    Chapter,
    Manuscript,
    Note,
    Passage,
    Reference,
    TextPair,
    strip_title_notes,
)
from typbook.renderer.typst_escape import escape_typst, inline_typst, typst_string

TEMPLATE_NAME = "zh-book-v1.typ"


def _noteref(match: re.Match[str]) -> str:
    # Keep adjacent punctuation from becoming a Typst field access or call.
    suffix = ";" if match.string[match.end():match.end() + 1] in {".", "("} else ""
    return f"#noteref[{escape_typst(match[1])}]{suffix}"


def _text(text: str, *, break_urls: bool = False) -> str:
    return inline_typst(text, _noteref, break_urls=break_urls)


def _full_width_pair(theme: RenderTheme) -> str:
    return "stacked-pair" if theme == RenderTheme.BILINGUAL_SPREAD else "bilingual-pair"


def _pair(text: TextPair, mode: str, theme: RenderTheme, *, break_urls: bool = False) -> str:
    target = _text(text.target, break_urls=break_urls)
    if mode == "bilingual" and text.source != text.target:
        return f"#{_full_width_pair(theme)}[{_text(text.source, break_urls=break_urls)}][{target}]"
    return target


def _footnote(note: Note, mode: str, theme: RenderTheme) -> str:
    function = "trnote" if note.translator else "fn"
    return f"#{function}[{_pair(note.text, mode, theme)}]"


def _label(ref: Reference) -> str:
    # The literal text after an IR anchor may begin with ".field" or "(".
    # Terminate the expression before Typst can parse either as code.
    return f"#noteref[{escape_typst(ref.label)}];"


def _linked_noteref(label: str, link: EndnoteLink) -> str:
    return f'#link(label("endnote-{link.key}"))[#noteref[{escape_typst(label)}]]<noteref-{link.key}>'


def _body(
    passage: Passage, mode: str, links: EndnoteLinks, theme: RenderTheme, *,
    break_urls: bool = False,
) -> str:
    unplaced = list(passage.references) if passage.text.source != passage.text.target else []

    def marked_reference(ref: Reference) -> str:
        if ref.note:
            return _footnote(ref.note, mode, theme) + ";"
        if link := links.reference(passage, ref.label):
            return _linked_noteref(ref.label, link)
        return _label(ref)

    def inline_marker(match: re.Match[str]) -> str:
        number = decimal_note_label(match[1])
        for index, ref in enumerate(unplaced):
            if ref.label == match[1] or (number and number == decimal_note_label(ref.label)):
                return marked_reference(unplaced.pop(index))
        if link := links.reference(passage, match[1]):
            return _linked_noteref(match[1], link)
        return _noteref(match)

    def rendered(text: str) -> str:
        return inline_typst(text, inline_marker, break_urls=break_urls)

    if passage.text.source == passage.text.target:
        return passage.marked_source(rendered, marked_reference)
    # Only source offsets are known. Preserve translated markers at their printed positions.
    target = rendered(passage.text.target) + "".join(map(marked_reference, unplaced))
    if mode == "bilingual":
        source = passage.marked_source(lambda text: _text(text, break_urls=break_urls), _label)
        function = "bilingual-pair" if passage.role in PARALLEL_TEXT_ROLES else _full_width_pair(theme)
        return f"#{function}[{source}][{target}]"
    return target


def _table_tuple(cells: tuple[str, ...]) -> str:
    return "(" + "".join(f"[{_hard_lines(_text(cell))}], " for cell in cells) + ")"


def _hard_lines(text: str) -> str:
    return text.replace("\n", "#linebreak();\n")


def _table(grid: TableGrid) -> str:
    caption = f"caption: [{_text(grid.caption)}], " if grid.caption else ""
    rows = "".join(f"  {_table_tuple(row)},\n" for row in grid.rows)
    return (
        f"#book-table({grid.columns}, {caption}headers: {_table_tuple(grid.headers)}, "
        f"rows: (\n{rows}))"
    )


def _role(
    passage: Passage, mode: str, links: EndnoteLinks, preserve_lines: bool, theme: RenderTheme,
) -> str:
    if passage.role == ParagraphRole.DIVIDER:
        return "#scene-divider()"
    if passage.role == ParagraphRole.FOOTNOTE:
        text = passage.detached_note.labeled_text if passage.detached_note else passage.text
        body = _pair(text, mode, theme)
        return f"#note-block[{_hard_lines(body) if preserve_lines else body}]"
    if passage.role == ParagraphRole.REFERENCE:
        target = _body(passage, "monolingual", links, theme, break_urls=True)
        if preserve_lines:
            target = _hard_lines(target)
        if mode == "bilingual" and passage.text.source != passage.text.target:
            source = passage.marked_source(lambda text: _text(text, break_urls=True), _label)
            if preserve_lines:
                source = _hard_lines(source)
            return f"#bib-entry(source: [{source}])[{target}]"
        return f"#bib-entry[{target}]"
    if passage.role == ParagraphRole.VERBATIM:
        return f"#verbatim-block[#raw({typst_string(verbatim_content(passage.text.source))}, block: true)]"
    if passage.role == ParagraphRole.TABLE and passage.target_table is not None:
        target = _table(passage.target_table)
        if mode == "bilingual" and passage.source_table and passage.source_table != passage.target_table:
            return _table(passage.source_table) + "\n\n" + target
        return target
    body = _body(passage, mode, links, theme)
    if preserve_lines or passage.role == ParagraphRole.VERSE:
        body = _hard_lines(body)
    if passage.role == ParagraphRole.FIGURE:
        if passage.asset:
            path = typst_string("assets/" + asset_filename(passage.asset))
            caption = f", caption: [{body}]" if passage.text.target.strip() else ""
            return f"#book-figure({path}{caption})"
        return f"#caption[{body}]" if body.strip() else ""
    if passage.role == ParagraphRole.VERSE:
        return f"#verse-block[{body}]"
    if passage.role == ParagraphRole.CALLOUT:
        return f"#callout-block[{body}]"
    if passage.role.startswith("heading_"):
        short = _text(strip_title_notes(passage.text.target))
        level = passage.role[-1]
        if body == short:
            return f"#heading(level: {level})[{body}]"
        return f"#book-heading({level}, [{short}], [{body}])"
    if passage.role == ParagraphRole.BLOCKQUOTE:
        return f"#quote(block: true)[{body}]"
    if passage.role == ParagraphRole.CAPTION:
        return f"#caption[{body}]"
    return body


def _group(passage: Passage) -> str:
    if passage.role == ParagraphRole.FOOTNOTE:
        return "notes-group"
    if passage.role.startswith("heading_"):
        return "heading-group"
    return ""


def _endnotes(
    notes: tuple[Note, ...], mode: str, links: EndnoteLinks, theme: RenderTheme, *,
    titled: bool, preserve_lines: bool,
) -> str:
    items = []
    for note in notes:
        label = escape_typst(note.label)
        if link := links.note(note):
            label = f'#link(label("noteref-{link.key}"))[{label}]<endnote-{link.key}>'
        body = _pair(note.text, mode, theme, break_urls=True)
        items.append(f"  (n: [{label}], body: [{_hard_lines(body) if preserve_lines else body}]),\n")
    suffix = "" if titled else ", titled: false"
    return f"#endnotes((\n{''.join(items)}){suffix})"


def _chapter_content(
    chapter: Chapter, mode: str, links: EndnoteLinks, preserve_lines: bool, theme: RenderTheme,
) -> Iterator[str]:
    if has_sectioned_endnotes(chapter):
        for item in chapter_flow(chapter):
            if isinstance(item, Passage):
                yield _role(item, mode, links, preserve_lines, theme)
            else:
                yield _endnotes(item, mode, links, theme, titled=False, preserve_lines=preserve_lines)
        return
    for function, passages in groupby(chapter.paragraphs, _group):
        group = [_role(passage, mode, links, preserve_lines, theme) for passage in passages]
        if function == "notes-group" or (function == "heading-group" and len(group) > 1):
            yield f"#{function}[\n" + "\n".join(group) + "\n]"
        else:
            yield from group
    if chapter.endnotes:
        yield _endnotes(chapter.endnotes, mode, links, theme, titled=True, preserve_lines=preserve_lines)


def _colophon_option(manuscript: Manuscript, date: str | None) -> str:
    info = edition_colophon(manuscript.book, manuscript.title, date)
    rows = "".join(f"    ({typst_string(label)}, {typst_string(value)}),\n" for label, value in info.metadata)
    rules = "".join(f"    {typst_string(rule)},\n" for rule in info.rules)
    return (
        f"  colophon: (title: {typst_string(info.title)},\n"
        f"  metadata: (\n{rows}  ), rules: (\n{rules}  ),\n"
        f"  footer: {typst_string(info.footer)}),\n"
    )


def build_typst(
    manuscript: Manuscript, *, mode: str = "monolingual", template_name: str = TEMPLATE_NAME,
    theme: RenderTheme | str = RenderTheme.ACADEMIC_A5,
    show_toc: bool = False, latin_font: str | None = None,
    recto: bool = False, colophon: bool = False, colophon_date: str | None = None,
    cover: Cover = DEFAULT_COVER,
) -> str:
    theme = RenderTheme(theme)
    title = typst_string(manuscript.title)
    source_lang = normalize_source_language(manuscript.book.source_language)
    target_lang = normalize_target_language(manuscript.book.target_language)
    original_title = (
        f"  original-title: {typst_string(manuscript.book.title)},\n"
        if manuscript.title != manuscript.book.title else ""
    )
    toc = "  show-toc: true,\n" if show_toc else ""
    font = f"  latin-font: {typst_string(latin_font)},\n" if latin_font is not None else ""
    recto_setting = "  recto: true,\n" if recto else ""
    imprint = _colophon_option(manuscript, colophon_date) if colophon else ""
    cover_settings = {
        "cover-style": cover.style, "subtitle": cover.subtitle, "translator": cover.translator,
        "series-name": cover.series_name, "cover-image": "assets/" + cover.image_name if cover.image else "",
    }
    cover_options = "".join(
        f"  {name}: {typst_string(value)},\n" for name, value in cover_settings.items() if value
    )
    preamble = (
        f"#import {typst_string(template_name)}: *\n"
        f"#show: book.with(\n  title: {title},\n"
        f"  author: {typst_string(manuscript.book.author)},\n"
        f"  running-title: {typst_string(strip_title_notes(manuscript.title))},\n"
        f"  target-lang: {typst_string(target_lang)}, source-lang: {typst_string(source_lang)},\n"
        f"{original_title}  mode: {typst_string(mode)},\n  theme: {typst_string(theme)},\n"
        f"{cover_options}{toc}{font}{recto_setting}{imprint})"
    )
    blocks = [preamble]
    links = build_endnote_links(manuscript)
    preserve_lines = manuscript.book.source_type == SourceType.EPUB
    for chapter in manuscript.chapters:
        heading = _body(chapter.title, mode, links, theme)
        short = _text(strip_title_notes(chapter.title.text.target))
        options = f", short-title: [{short}]" if heading != short else ""
        if recto:
            options += ", recto: true"
        blocks.append(f"#chapter([{heading}]{options})" if options else f"#chapter[{heading}]")
        blocks.extend(_chapter_content(chapter, mode, links, preserve_lines, theme))
    return "\n\n".join(blocks) + "\n"
