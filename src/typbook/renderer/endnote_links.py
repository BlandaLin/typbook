"""Keep notes in reading order and identify unambiguous cross-chapter links."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import groupby
from unicodedata import decimal, normalize

from typbook.domain.models import ParagraphRole
from typbook.renderer.inline import format_inline
from typbook.renderer.manuscript import Chapter, Manuscript, Note, Passage, strip_title_notes

_NOTES_TITLES = {
    "notes", "endnotes", "notesandendnotes", "notestothechapters", "notestochapters",
    "注释", "注釋", "註釋", "尾注", "尾註", "篇末注", "书末注", "書末註",
}
_CHAPTER = re.compile(r"^chapter\s+(\d+|[ivxlcdm]+)\b")
_APPENDIX = re.compile(r"^(?:appendix\s+|附录\s*|附錄\s*)([a-z]|\d+)(?![a-z0-9])")
_ZH_CHAPTER = re.compile(r"^第\s*([0-9零〇一二两兩三四五六七八九十百]+)\s*章")
_ROMAN = re.compile(r"m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})")
_ROMAN_DIGITS = dict(zip("ivxlcdm", (1, 5, 10, 50, 100, 500, 1000), strict=True))
_ZH_DIGITS = dict(zip("零一二三四五六七八九", range(10), strict=True)) | {"〇": 0, "两": 2, "兩": 2}
_NON_ANCHOR_ROLES = {
    ParagraphRole.DIVIDER, ParagraphRole.FOOTNOTE, ParagraphRole.TABLE, ParagraphRole.VERBATIM,
}


@dataclass(frozen=True)
class EndnoteLink:
    source_chapter: int
    note_chapter: int
    key: str


@dataclass(frozen=True)
class EndnoteLinks:
    references: dict[tuple[int, int], EndnoteLink]
    destinations: dict[int, EndnoteLink]

    def reference(self, passage: Passage, label: str) -> EndnoteLink | None:
        return self.references.get((id(passage), decimal_note_label(label)))

    def note(self, note: Note) -> EndnoteLink | None:
        return self.destinations.get(id(note))


def _name(text: str) -> str:
    return normalize("NFKC", strip_title_notes(text)).casefold()


def _letters(text: str) -> str:
    return "".join(char for char in text if char.isalnum())


def is_notes_chapter(chapter: Chapter) -> bool:
    return bool(chapter.endnotes) and any(
        _letters(_name(title)) in _NOTES_TITLES
        for title in (chapter.title.text.source, chapter.title.text.target)
    )


def chapter_flow(chapter: Chapter) -> Iterator[Passage | tuple[Note, ...]]:
    """Yield each passage and consecutive notes at their original positions."""
    start = 0
    positions = chapter.endnote_positions or (len(chapter.paragraphs),) * len(chapter.endnotes)
    for position, group in groupby(zip(positions, chapter.endnotes, strict=True), key=lambda pair: pair[0]):
        yield from chapter.paragraphs[start:position]
        yield tuple(note for _, note in group)
        start = position
    yield from chapter.paragraphs[start:]


def decimal_note_label(label: str) -> int:
    label = normalize("NFKC", label)
    if not (label.isdecimal() and len(label) <= 4):
        return 0
    return int("".join(str(decimal(char)) for char in label))


def _chapter_number(raw: str) -> int:
    if number := decimal_note_label(raw):
        return number
    if _ROMAN.fullmatch(raw):
        values = [_ROMAN_DIGITS[char] for char in raw] + [0]
        return sum(-value if value < values[i + 1] else value for i, value in enumerate(values[:-1]))
    number, digit = 0, 0
    for char in raw:
        if char in _ZH_DIGITS:
            digit = _ZH_DIGITS[char]
        elif char in {"十", "百"}:
            number += (digit or 1) * (10 if char == "十" else 100)
            digit = 0
    return number + digit


def _title_keys(passage: Passage) -> set[tuple[str, str | int]]:
    keys = set()
    for text in (passage.text.source, passage.text.target):
        name = _name(text)
        if letters := _letters(name):
            keys.add(("title", letters))
        match = _CHAPTER.match(name) or _ZH_CHAPTER.match(name)
        if match and (number := _chapter_number(match[1])):
            keys.add(("chapter", number))
        if match := _APPENDIX.match(name):
            keys.add(("appendix", match[1]))
    return keys


def _sections(chapter: Chapter) -> Iterator[tuple[Passage, tuple[Note, ...]]]:
    heading = None
    notes = []
    for item in chapter_flow(chapter):
        if isinstance(item, tuple):
            notes.extend(item)
        elif item.role.startswith("heading_"):
            if heading is not None and notes:
                yield heading, tuple(notes)
            heading, notes = item, []
    if heading is not None and notes:
        yield heading, tuple(notes)


def has_sectioned_endnotes(chapter: Chapter) -> bool:
    if not chapter.endnotes:
        return False
    sections = _sections(chapter)
    return is_notes_chapter(chapter) or (next(sections, None) is not None and next(sections, None) is not None)


def _inline_counts(text: str) -> Counter[int]:
    counts: Counter[int] = Counter()

    def marker(match: re.Match[str]) -> str:
        if number := decimal_note_label(match[1]):
            counts[number] += 1
        return ""

    format_inline(text, lambda _: "", lambda _body, _strong: "", marker)
    return counts


def _reference_passages(chapter: Chapter) -> dict[int, Passage]:
    source: Counter[int] = Counter()
    target: Counter[int] = Counter()
    passages = {}
    local_labels = {decimal_note_label(note.label) for note in chapter.endnotes}
    for passage in (chapter.title, *chapter.paragraphs):
        if passage.detached_note:
            local_labels.add(decimal_note_label(passage.detached_note.label))
        if passage.role in _NON_ANCHOR_ROLES:
            continue
        positions = Counter(decimal_note_label(ref.label) for ref in passage.references)
        local_labels.update(decimal_note_label(ref.label) for ref in passage.references if ref.note)
        source_counts = _inline_counts(passage.text.source) + positions
        target_counts = (
            source_counts if passage.text.source == passage.text.target
            else _inline_counts(passage.text.target) | positions
        )
        source.update(source_counts)
        target.update(target_counts)
        passages.update(dict.fromkeys(target_counts, passage))
    return {
        number: passage for number, passage in passages.items()
        if number and number not in local_labels and source[number] == target[number] == 1
    }


def build_endnote_links(manuscript: Manuscript) -> EndnoteLinks:
    chapters = enumerate(manuscript.chapters, 1)
    sections = []
    by_key = defaultdict(set)
    for index, chapter in chapters:
        if is_notes_chapter(chapter):
            sections.extend((index, heading, notes) for heading, notes in _sections(chapter))
        else:
            for key in _title_keys(chapter.title):
                by_key[key].add(index)
    candidates = [set().union(*(by_key[key] for key in _title_keys(heading))) for _, heading, _ in sections]
    counts = Counter(chapter for matches in candidates for chapter in matches)
    references, destinations = {}, {}
    for (note_chapter, _, notes), matches in zip(sections, candidates, strict=True):
        if len(matches) != 1:
            continue
        source_chapter, = matches
        if counts[source_chapter] != 1 or any(
            decimal_note_label(note.label) != number for number, note in enumerate(notes, 1)
        ):
            continue
        passages = _reference_passages(manuscript.chapters[source_chapter - 1])
        for number, note in enumerate(notes, 1):
            if passage := passages.get(number):
                key = f"c{source_chapter}-c{note_chapter}-n{note.ordinal}"
                link = EndnoteLink(source_chapter, note_chapter, key)
                references[id(passage), number] = destinations[id(note)] = link
    return EndnoteLinks(references, destinations)
