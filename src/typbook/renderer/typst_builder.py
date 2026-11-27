"""Turn an ordered manuscript into editable, escaped Typst markup."""

import re
from itertools import groupby

from typbook.domain.models import ParagraphRole
from typbook.domain.tables import TableGrid
from typbook.renderer.book_elements import asset_filename, verbatim_content
from typbook.renderer.manuscript import (
    Manuscript,
    Note,
    Passage,
    Reference,
    TextPair,
)
from typbook.renderer.typst_escape import escape_typst, inline_typst, typst_string

TEMPLATE_NAME = "zh-book-v1.typ"


def _noteref(match: re.Match[str]) -> str:
    # Keep adjacent punctuation from becoming a Typst field access or call.
    suffix = ";" if match.string[match.end():match.end() + 1] in {".", "("} else ""
    return f"#noteref[{escape_typst(match[1])}]{suffix}"


def _text(text: str) -> str:
    return inline_typst(text, _noteref)


def _pair(text: TextPair, mode: str) -> str:
    target = _text(text.target)
    if mode == "bilingual" and text.source != text.target:
        return f"#bilingual-pair[{_text(text.source)}][{target}]"
    return target


def _footnote(note: Note, mode: str) -> str:
    function = "trnote" if note.translator else "fn"
    return f"#{function}[{_pair(note.text, mode)}]"


def _label(ref: Reference) -> str:
    # The literal text after an IR anchor may begin with ".field" or "(".
    # Terminate the expression before Typst can parse either as code.
    return f"#noteref[{escape_typst(ref.label)}];"


def _body(passage: Passage, mode: str) -> str:
    if not passage.references:
        return _pair(passage.text, mode)

    def marker(ref: Reference) -> str:
        return _footnote(ref.note, mode) + ";" if ref.note else _label(ref)

    if passage.text.source == passage.text.target:
        return passage.marked_source(_text, marker)
    # Translations can reorder clauses. Only the source has valid IR offsets.
    target = _text(passage.text.target) + "".join(map(marker, passage.references))
    if mode == "bilingual":
        return f"#bilingual-pair[{passage.marked_source(_text, _label)}][{target}]"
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


def _role(passage: Passage, mode: str) -> str:
    if passage.role == ParagraphRole.DIVIDER:
        return "#scene-divider()"
    if passage.role == ParagraphRole.FOOTNOTE:
        text = passage.detached_note.labeled_text if passage.detached_note else passage.text
        return f"#note-block[{_pair(text, mode)}]"
    if passage.role == ParagraphRole.REFERENCE:
        target = _body(passage, "monolingual")
        if mode == "bilingual" and passage.text.source != passage.text.target:
            source = passage.marked_source(_text, _label)
            return f"#bib-entry(source: [{source}])[{target}]"
        return f"#bib-entry[{target}]"
    if passage.role == ParagraphRole.VERBATIM:
        return f"#verbatim-block[#raw({typst_string(verbatim_content(passage.text.source))}, block: true)]"
    if passage.role == ParagraphRole.TABLE and passage.target_table is not None:
        target = _table(passage.target_table)
        if mode == "bilingual" and passage.source_table and passage.source_table != passage.target_table:
            return _table(passage.source_table) + "\n\n" + target
        return target
    body = _body(passage, mode)
    if passage.role == ParagraphRole.FIGURE:
        if passage.asset:
            path = typst_string("assets/" + asset_filename(passage.asset))
            caption = f", caption: [{body}]" if passage.text.target.strip() else ""
            return f"#book-figure({path}{caption})"
        return f"#caption[{body}]" if body.strip() else ""
    if passage.role == ParagraphRole.VERSE:
        return f"#verse-block[{_hard_lines(body)}]"
    if passage.role == ParagraphRole.CALLOUT:
        return f"#callout-block[{body}]"
    if passage.role.startswith("heading_"):
        return f"#heading(level: {passage.role[-1]})[{body}]"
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


def build_typst(
    manuscript: Manuscript, *, mode: str = "monolingual", template_name: str = TEMPLATE_NAME,
    show_toc: bool = False, latin_font: str | None = None,
) -> str:
    title = typst_string(manuscript.title)
    original_title = (
        f"  original-title: {typst_string(manuscript.book.title)},\n"
        if manuscript.title != manuscript.book.title else ""
    )
    toc = "  show-toc: true,\n" if show_toc else ""
    font = f"  latin-font: {typst_string(latin_font)},\n" if latin_font is not None else ""
    preamble = (
        f"#import {typst_string(template_name)}: *\n"
        f"#show: book.with(\n  title: {title},\n"
        f"  author: {typst_string(manuscript.book.author)},\n"
        f"  running-title: {title},\n{original_title}  mode: {typst_string(mode)},\n{toc}{font})"
    )
    blocks = [preamble]
    for chapter in manuscript.chapters:
        heading = _body(chapter.title, mode)
        short = _text(chapter.title.text.target)
        if heading == short:
            blocks.append(f"#chapter[{heading}]")
        else:
            blocks.append(f"#chapter([{heading}], short-title: [{short}])")
        for function, passages in groupby(chapter.paragraphs, _group):
            group = [_role(passage, mode) for passage in passages]
            if function == "notes-group" or (function == "heading-group" and len(group) > 1):
                blocks.append(f"#{function}[\n" + "\n".join(group) + "\n]")
            else:
                blocks.extend(group)
        if chapter.endnotes:
            items = "\n".join(
                f"  (n: [{escape_typst(note.label)}], body: [{_pair(note.text, mode)}]),"
                for note in chapter.endnotes
            )
            blocks.append(f"#endnotes((\n{items}\n))")
    return "\n\n".join(blocks) + "\n"
