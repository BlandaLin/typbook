"""Turn an ordered manuscript into editable, escaped Typst markup."""

from typbook.domain.models import ParagraphRole
from typbook.renderer.manuscript import Manuscript, Note, Passage, Reference, TextPair
from typbook.renderer.typst_escape import escape_typst, typst_string

TEMPLATE_NAME = "zh-book-v1.typ"


def _pair(text: TextPair, mode: str) -> str:
    target = escape_typst(text.target)
    if mode == "bilingual" and text.source != text.target:
        return f"#bilingual-pair[{escape_typst(text.source)}][{target}]"
    return target


def _footnote(note: Note, mode: str) -> str:
    function = "trnote" if note.translator else "fn"
    return f"#{function}[{_pair(note.text, mode)}]"


def _label(ref: Reference) -> str:
    # The literal text after an IR anchor may begin with ".field" or "(".
    # Terminate the expression before Typst can parse either as code.
    return f"#super[{escape_typst(ref.label)}];"


def _body(passage: Passage, mode: str) -> str:
    if not passage.references:
        return _pair(passage.text, mode)

    def marker(ref: Reference) -> str:
        return _footnote(ref.note, mode) + ";" if ref.note else _label(ref)

    if passage.text.source == passage.text.target:
        return passage.marked_source(escape_typst, marker)
    # Translations can reorder clauses. Only the source has valid IR offsets.
    target = escape_typst(passage.text.target) + "".join(map(marker, passage.references))
    if mode == "bilingual":
        return f"#bilingual-pair[{passage.marked_source(escape_typst, _label)}][{target}]"
    return target


def _role(passage: Passage, mode: str) -> str:
    if passage.role == ParagraphRole.FOOTNOTE:
        text = passage.detached_note.labeled_text if passage.detached_note else passage.text
        return f"#note-block[{_pair(text, mode)}]"
    body = _body(passage, mode)
    if passage.role.startswith("heading_"):
        return f"#heading(level: {passage.role[-1]})[{body}]"
    if passage.role == ParagraphRole.BLOCKQUOTE:
        return f"#quote(block: true)[{body}]"
    if passage.role == ParagraphRole.CAPTION:
        return f"#caption[{body}]"
    return body


def build_typst(
    manuscript: Manuscript, *, mode: str = "monolingual", template_name: str = TEMPLATE_NAME
) -> str:
    title = typst_string(manuscript.title)
    preamble = (
        f"#import {typst_string(template_name)}: *\n"
        f"#show: book.with(\n  title: {title},\n"
        f"  author: {typst_string(manuscript.book.author)},\n"
        f"  running-title: {title},\n  mode: {typst_string(mode)},\n)"
    )
    blocks = [preamble]
    for chapter in manuscript.chapters:
        heading = _body(chapter.title, mode)
        short = escape_typst(chapter.title.text.target)
        if heading == short:
            blocks.append(f"#chapter[{heading}]")
        else:
            blocks.append(f"#chapter([{heading}], short-title: [{short}])")
        for passage in chapter.paragraphs:
            blocks.append(_role(passage, mode))
        if chapter.endnotes:
            items = "\n".join(
                f"  (n: [{escape_typst(note.label)}], body: [{_pair(note.text, mode)}]),"
                for note in chapter.endnotes
            )
            blocks.append(f"#endnotes((\n{items}\n))")
    return "\n\n".join(blocks) + "\n"
