"""Render a whole book in Markdown with portable headings and footnote definitions."""

import re
from functools import partial
from html import escape

from typbook.domain.models import ParagraphRole
from typbook.renderer.manuscript import Manuscript, Note, Passage, Reference, TextPair

_INLINE = str.maketrans({ch: "\\" + ch for ch in r"\`*_[]$|~"})
_SOURCE_INLINE = _INLINE | str.maketrans({ch: "\\" + ch for ch in "<>&"})
_BLOCK_START = re.compile(r"^(\s*)([#>+=-]|\d+([.)])(?=\s))", re.MULTILINE)
_NOTE_DEFINITION = re.compile(r"^\[\^[^\]\n]+\]:[ \t]*")


def _plain(text: str, *, source_only: bool = False) -> str:
    # Escape at the text boundary. All structural Markdown is generated below.
    # Track B restores backslash escapes when the source edition is imported.
    text = (
        text.translate(_SOURCE_INLINE) if source_only
        else escape(text, quote=False).translate(_INLINE)
    )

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


class _ChapterMarkdown:
    def __init__(self, chapter_index: int, mode: str):
        self.index = chapter_index
        self.mode = mode
        self.source_only = mode == "source"
        self.plain = partial(_plain, source_only=self.source_only)
        self.definitions = []

    def _note_marker(self, note: Note, kind: str = "fn") -> str:
        return f"[^c{self.index}-{kind}{note.ordinal}]"

    def source_note(self, note: Note, text: str, kind: str = "fn") -> str:
        text = _NOTE_DEFINITION.sub("", text)
        return _definition(self._note_marker(note, kind), self.plain(text))

    def footnote(self, note: Note) -> str:
        marker = self._note_marker(note)
        text = (
            self.plain(note.labeled_text.source) if self.source_only
            else _note_copy(note.text, self.mode)
        )
        self.definitions.append(_definition(marker, text))
        return marker

    def _marker(self, ref: Reference) -> str:
        if ref.note:
            return self.footnote(ref.note)
        return self.plain(f"[{ref.label}]") if self.source_only else _mark(ref.label)

    def paragraph(self, passage: Passage) -> str:
        if passage.detached_note:
            if self.source_only:
                return self.source_note(passage.detached_note, passage.text.source)
            return self.footnote(passage.detached_note)
        source = ""
        if self.source_only or passage.text.source == passage.text.target:
            target = passage.marked_source(self.plain, self._marker)
        else:
            target = _plain(passage.text.target) + "".join(map(self._marker, passage.references))
            if self.mode == "bilingual":
                source = passage.marked_source(_plain, lambda ref: _mark(ref.label))

        if passage.role.startswith("heading_"):
            # Track B uses the highest heading to start each chapter.
            level = int(passage.role[-1]) + (0 if self.source_only else 1)
            heading = f"{'#' * level} {' '.join(target.splitlines())}"
            return heading + "\n\n" + _quote(source) if source else heading
        if passage.role == ParagraphRole.BLOCKQUOTE:
            target = _quote(target)
        elif passage.role == ParagraphRole.CAPTION and not self.source_only:
            target = f"*{target}*"
        if source:
            return _quote(source) + "\n\n" + target
        return target


def build_markdown(manuscript: Manuscript, *, mode: str = "monolingual") -> str:
    blocks = []
    if mode != "source":
        blocks.append("# " + _plain(" ".join(manuscript.title.splitlines())))
        if mode == "bilingual" and manuscript.book.title != manuscript.title:
            blocks.append(_quote(_plain(manuscript.book.title)))
        if manuscript.book.author:
            blocks.append(_plain(manuscript.book.author))
    for index, chapter in enumerate(manuscript.chapters, 1):
        renderer = _ChapterMarkdown(index, mode)
        blocks.append(renderer.paragraph(chapter.title))
        for passage in chapter.paragraphs:
            blocks.append(renderer.paragraph(passage))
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
