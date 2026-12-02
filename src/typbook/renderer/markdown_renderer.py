"""Render a whole book in Markdown with portable headings and footnote definitions."""

import re
from functools import partial
from html import escape

from typbook.domain.headings import is_reference_heading
from typbook.domain.models import ParagraphRole
from typbook.domain.tables import TableGrid
from typbook.renderer.book_elements import asset_filename, markdown_verbatim
from typbook.renderer.inline import format_inline_notes
from typbook.renderer.manuscript import (
    INLINE_NOTE,
    Manuscript,
    Note,
    Passage,
    Reference,
    TextPair,
)

_INLINE = str.maketrans({ch: "\\" + ch for ch in r"\`*_[]$|~"})
_SOURCE_INLINE = _INLINE | str.maketrans({ch: "\\" + ch for ch in "<>&"})
_BLOCK_START = re.compile(r"^(\s*)([#>+=-]|\d+([.)])(?=\s))", re.MULTILINE)
_NOTE_DEFINITION = re.compile(r"^\[\^[^\]\n]+\]:[ \t]*")
_CALLOUT_KINDS = {"note", "tip", "important", "warning", "caution"}


def _plain(text: str, *, source_only: bool = False) -> str:
    # Escape at the text boundary. All structural Markdown is generated below.
    # Track B restores backslash escapes when the source edition is imported.
    def escape_text(value: str) -> str:
        if source_only:
            return value.translate(_SOURCE_INLINE)
        return escape(value, quote=False).translate(_INLINE)

    text = format_inline_notes(text, escape_text)

    def prefix(match: re.Match) -> str:
        group = match[2]
        return match[1] + group[:-1] + "\\" + group[-1]

    return _BLOCK_START.sub(prefix, text)


def _quote(text: str) -> str:
    return "\n".join("> " + line if line else ">" for line in text.split("\n"))


def _note_copy(text: TextPair, mode: str) -> str:
    if mode == "bilingual" and text.source != text.target:
        return _quote(_plain(text.source)) + "\n\n" + _plain(text.target)
    return _plain(text.target)


def _mark(label: str) -> str:
    return f"<sup>{escape(label)}</sup>"


def _definition(marker: str, text: str) -> str:
    return f"{marker}: " + text.replace("\n", "\n    ")


def _table(grid: TableGrid) -> str:
    cells = {pos: escape(value, quote=False) for pos, value in grid.cells()}
    return grid.replace_cells(cells).to_markdown()


def _image_alt(text: str) -> str:
    lines = " ".join(text.splitlines())
    return escape(re.sub(r"([\\\[\]])", r"\\\1", lines), quote=False)


class _ChapterMarkdown:
    def __init__(self, chapter_index: int, mode: str, endnotes: tuple[Note, ...]):
        self.index = chapter_index
        self.mode = mode
        self.source_only = mode == "source"
        self.plain = partial(_plain, source_only=self.source_only)
        self.definitions = []
        self.endnotes = {note.label: note for note in endnotes if note.label}

    def _note_marker(self, note: Note, kind: str = "fn") -> str:
        return f"[^c{self.index}-{kind}{note.ordinal}]"

    def source_note(self, note: Note, text: str, kind: str = "fn") -> str:
        text = _NOTE_DEFINITION.sub("", text)
        return _definition(self._note_marker(note, kind), self.plain(text))

    def footnote(self, note: Note) -> str:
        marker = self._note_marker(note)
        if self.source_only and _NOTE_DEFINITION.fullmatch(note.printed_prefix):
            marker = note.printed_prefix.removesuffix(":")
            text = self.plain(note.text.source)
        else:
            text = self.plain(note.labeled_text.source) if self.source_only else _note_copy(note.text, self.mode)
        self.definitions.append(_definition(marker, text))
        return marker

    def _marker(self, ref: Reference) -> str:
        if ref.note:
            return self.footnote(ref.note)
        if self.source_only and (endnote := self.endnotes.get(ref.label)):
            return self._note_marker(endnote, "en")
        return self.plain(f"[{ref.label}]") if self.source_only else _mark(ref.label)

    def _translated(self, passage: Passage) -> str:
        unplaced = list(passage.references)

        def marker(match: re.Match) -> str:
            for index, ref in enumerate(unplaced):
                if ref.label == match[1]:
                    return self._marker(unplaced.pop(index))
            return match[0]

        text = INLINE_NOTE.sub(marker, _plain(passage.text.target))
        return text + "".join(map(self._marker, unplaced))

    def paragraph(self, passage: Passage) -> str:
        if passage.role == ParagraphRole.DIVIDER:
            return "---"
        if passage.role == ParagraphRole.VERBATIM:
            return markdown_verbatim(passage.text.source)
        if passage.role == ParagraphRole.TABLE and passage.target_table is not None:
            target = _table(passage.target_table)
            if self.mode == "bilingual" and passage.source_table and passage.source_table != passage.target_table:
                return _table(passage.source_table) + "\n\n" + target
            return target
        if passage.detached_note:
            note = passage.detached_note
            if _NOTE_DEFINITION.fullmatch(note.printed_prefix) and (
                marker := INLINE_NOTE.match(note.printed_prefix)
            ):
                text = (
                    self.plain(note.text.source) if self.source_only else _note_copy(note.text, self.mode)
                )
                self.definitions.append(_definition(marker[0], text))
                return ""
            if self.source_only:
                return self.source_note(note, passage.text.source)
            return self.footnote(note)
        source = ""
        if self.source_only or passage.text.source == passage.text.target:
            target = passage.marked_source(self.plain, self._marker)
        else:
            target = self._translated(passage)
            if self.mode == "bilingual":
                source = passage.marked_source(_plain, lambda ref: _mark(ref.label))

        if passage.role.startswith("heading_"):
            # Track B uses the highest heading to start each chapter.
            level = int(passage.role[-1]) + (0 if self.source_only else 1)
            heading = f"{'#' * level} {' '.join(target.splitlines())}"
            return heading + "\n\n" + _quote(source) if source else heading
        if passage.role == ParagraphRole.FIGURE and passage.asset:
            alt = _image_alt(passage.text.target)
            target = f"![{alt}](assets/{asset_filename(passage.asset)})"
        elif passage.role == ParagraphRole.CALLOUT:
            kind = passage.callout_kind if passage.callout_kind in _CALLOUT_KINDS else "note"
            target = f"> [!{kind.upper()}]\n" + _quote(target)
        elif passage.role == ParagraphRole.VERSE:
            source = source.replace("\n", "  \n")
            target = target.replace("\n", "  \n")
        elif passage.role == ParagraphRole.BLOCKQUOTE:
            target = _quote(target)
        elif passage.role == ParagraphRole.CAPTION and not self.source_only:
            target = f"*{target}*"
        if source:
            return _quote(source) + "\n\n" + target
        return target


def _bibliography_heading(passage: Passage) -> bool:
    return passage.role.startswith("heading_") and is_reference_heading(passage.text.source)


def build_markdown(manuscript: Manuscript, *, mode: str = "monolingual") -> str:
    blocks = []
    if mode != "source":
        blocks.append("# " + _plain(" ".join(manuscript.title.splitlines())))
        if mode == "bilingual" and manuscript.book.title != manuscript.title:
            blocks.append(_quote(_plain(manuscript.book.title)))
        if manuscript.book.author:
            blocks.append(_plain(manuscript.book.author))
    for index, chapter in enumerate(manuscript.chapters, 1):
        renderer = _ChapterMarkdown(index, mode, chapter.endnotes)
        blocks.append(renderer.paragraph(chapter.title))
        bibliography = _bibliography_heading(chapter.title)
        for passage in chapter.paragraphs:
            if passage.role == ParagraphRole.REFERENCE and not bibliography and mode == "source":
                blocks.append("## References")
                bibliography = True
            elif passage.role.startswith("heading_"):
                bibliography = _bibliography_heading(passage)
            if paragraph := renderer.paragraph(passage):
                blocks.append(paragraph)
        if mode == "source":
            blocks.extend(
                renderer.source_note(note, note.labeled_text.source, "en")
                for note in chapter.endnotes
            )
        elif chapter.endnotes:
            blocks.append("### 章末注")
            for note in chapter.endnotes:
                label = f"**{_plain(note.label)}.** " if note.label else ""
                blocks.append(label + _plain(note.text.target))
                if mode == "bilingual" and note.text.source != note.text.target:
                    blocks.append(_quote(_plain(note.text.source)))
        blocks.extend(renderer.definitions)
    return "\n\n".join(blocks) + "\n"
