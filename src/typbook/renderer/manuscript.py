"""Select one ordered, format-independent reading of the SQLite book IR."""

import json
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass

from typbook.domain.errors import RenderError
from typbook.domain.models import BookRecord, ParagraphRecord, ParagraphRole, ParagraphStatus
from typbook.storage.repository import BookRepository


@dataclass(frozen=True)
class TextPair:
    source: str
    target: str


@dataclass(frozen=True)
class Note:
    text: TextPair
    label: str
    ordinal: int
    translator: bool


@dataclass(frozen=True)
class Reference:
    offset: int  # Unicode code points in the source. The IR has no translated offsets.
    label: str
    note: Note | None


@dataclass(frozen=True)
class Passage:
    role: ParagraphRole
    text: TextPair
    references: tuple[Reference, ...] = ()
    detached_note: Note | None = None

    def marked_source(self, escape: Callable[[str], str], marker: Callable[[Reference], str]) -> str:
        parts = []
        start = 0
        for ref in self.references:
            parts.extend((escape(self.text.source[start:ref.offset]), marker(ref)))
            start = ref.offset
        parts.append(escape(self.text.source[start:]))
        return "".join(parts)


@dataclass(frozen=True)
class Chapter:
    title: Passage
    paragraphs: tuple[Passage, ...]
    endnotes: tuple[Note, ...]


@dataclass(frozen=True)
class Manuscript:
    book: BookRecord
    chapters: tuple[Chapter, ...]
    translated_count: int
    fallback_count: int

    @property
    def title(self) -> str:
        return self.book.approved_title.strip() or self.book.title


# Both bracketed and unbracketed markers occur in the text layer; the translated
# paragraph can retain the marker, change its punctuation, or omit it entirely.
_NOTE_PREFIX = re.compile(
    r"^\s*(?:[\[【(（](\d+|[*†‡§])[\]】)）]|(\d+|[*†‡§])(?:[.)）、．:：]|\s))\s*"
)
_TRANSLATOR_NOTE = re.compile(
    r"^(?:[【\[(（]?译(?:者)?注|translator[’']?s?\s+note\b)", re.IGNORECASE
)


def _split_note(text: str) -> tuple[str, str]:
    if match := _NOTE_PREFIX.match(text):
        return match[1] or match[2], text[match.end():]
    return "", text


def _note(text: TextPair, ordinal: int) -> Note:
    source_label, source = _split_note(text.source)
    target_label, target = _split_note(text.target)
    translator = bool(_TRANSLATOR_NOTE.match(source) or _TRANSLATOR_NOTE.match(target))
    return Note(TextPair(source, target), source_label or target_label, ordinal, translator)


def _reference_keys(row: ParagraphRecord):
    refs = json.loads(row.note_refs_json)
    if not isinstance(refs, list):
        return
    for ref in refs:
        if not isinstance(ref, dict) or not ref.get("resolved", True):
            continue
        label, offset = ref.get("label"), ref.get("offset")
        page = ref.get("page", row.page_start)
        if not label or not isinstance(label, str) or (page is not None and not isinstance(page, int)):
            continue
        if isinstance(offset, int) and 0 <= offset <= len(row.source_text):
            yield (page, label), offset


def _assemble_chapter(name: str, index: int, rows: list[tuple[ParagraphRecord, TextPair]]) -> Chapter:
    # Match a page note only to an unambiguous source anchor on its original page.
    # Otherwise keep the note at its IR position and retain any original markers.
    notes_by_key = defaultdict(list)
    refs_by_key = defaultdict(list)
    references = defaultdict(list)
    footnotes = {}
    endnotes = []
    for row, text in rows:
        if row.role == ParagraphRole.FOOTNOTE:
            note = _note(text, len(footnotes) + 1)
            footnotes[row.id] = note
            notes_by_key[row.page_start, note.label].append(row.id)
        elif row.role == ParagraphRole.ENDNOTE:
            endnotes.append(_note(text, len(endnotes) + 1))
        else:
            for key, offset in _reference_keys(row):
                refs_by_key[key].append((row.id, offset))

    for key, positions in refs_by_key.items():
        candidates = notes_by_key[key]
        note = None
        if len(candidates) == len(positions) == 1:
            note = footnotes.pop(candidates[0])
        for host_id, offset in positions:
            references[host_id].append(Reference(offset, key[1], note))

    paragraphs = []
    for row, text in rows:
        if row.role == ParagraphRole.ENDNOTE:
            continue
        if row.role == ParagraphRole.FOOTNOTE and row.id not in footnotes:
            continue
        refs = tuple(sorted(references[row.id], key=lambda r: r.offset))
        paragraphs.append(Passage(row.role, text, refs, footnotes.get(row.id)))

    # Native PDF outlines commonly repeat the first printed heading as chapter metadata.
    display_name = name or f"第 {index} 章"
    title = Passage(ParagraphRole.HEADING_1, TextPair(display_name, display_name))
    if paragraphs and paragraphs[0].role == ParagraphRole.HEADING_1:
        first = paragraphs[0].text.source
        if not name or first.casefold().split() == name.casefold().split():
            title = paragraphs.pop(0)
    return Chapter(title, tuple(paragraphs), tuple(endnotes))


def read_manuscript(repository: BookRepository, book_id: str, *, allow_partial=False) -> Manuscript:
    book = repository.get_book(book_id)
    chapters = []
    translated = fallback = 0
    first_missing = None
    for index, chapter in enumerate(repository.chapters(book_id), 1):
        rows = []
        for row in repository.paragraphs(chapter.id):
            if row.status == ParagraphStatus.SKIPPED:
                continue
            versions = (row.text_final, row.text_polished, row.text_draft)
            target = next((v for v in versions if v.strip()), "")
            if target:
                translated += 1
            else:
                fallback += 1
                first_missing = first_missing or row.id
            rows.append((row, TextPair(row.source_text, target or row.source_text)))
        if rows:
            chapters.append(_assemble_chapter(chapter.title.strip(), index, rows))
    if fallback and not allow_partial:
        raise RenderError(
            f"{fallback} untranslated paragraph(s) (first: {first_missing}). "
            "Finish translation or use --allow-partial to include source text."
        )
    return Manuscript(book, tuple(chapters), translated, fallback)
