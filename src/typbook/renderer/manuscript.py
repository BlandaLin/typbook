"""Select one ordered, format-independent reading of the SQLite book IR."""

import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from unicodedata import normalize

from typbook.domain.errors import RenderError
from typbook.domain.languages import language_key
from typbook.domain.models import (
    AssetRecord,
    BookRecord,
    ParagraphRecord,
    ParagraphRole,
    ParagraphStatus,
)
from typbook.domain.tables import TableGrid, load_table_meta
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
    printed_prefix: str = ""

    @property
    def labeled_text(self) -> TextPair:
        prefix = self.printed_prefix or self.label
        if not prefix:
            return self.text
        return TextPair(f"{prefix} {self.text.source}", f"{prefix} {self.text.target}")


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
    asset: AssetRecord | None = None
    source_table: TableGrid | None = None
    target_table: TableGrid | None = None
    callout_kind: str = "note"

    def marked_source(self, escape: Callable[[str], str], marker: Callable[[Reference], str]) -> str:
        parts = []
        start = 0
        for ref in self.references:
            parts.extend((escape(self.text.source[start:ref.offset]), marker(ref)))
            inline = INLINE_NOTE.match(self.text.source, ref.offset)
            start = inline.end() if inline and inline[1] == ref.label else ref.offset
        parts.append(escape(self.text.source[start:]))
        return "".join(parts)


@dataclass(frozen=True)
class Chapter:
    title: Passage
    paragraphs: tuple[Passage, ...]
    endnotes: tuple[Note, ...]
    endnote_positions: tuple[int, ...] = ()  # Count of preceding retained passages.


@dataclass(frozen=True)
class Manuscript:
    book: BookRecord
    chapters: tuple[Chapter, ...]
    translated_count: int
    fallback_count: int
    assets: tuple[AssetRecord, ...] = ()

    @property
    def title(self) -> str:
        return self.book.approved_title.strip() or self.book.title


# Both bracketed and unbracketed markers occur in the text layer; the translated
# paragraph can retain the marker, change its punctuation, or omit it entirely.
_NOTE_PREFIX = re.compile(
    r"^\s*(?:\[\^([0-9]{1,10}|[*†‡§])\]:|[\[【(（](\d+|[*†‡§])[\]】)）]"
    r"|(\d+|[*†‡§])(?:[.)）、．:：]|\s))\s*"
)
_TRANSLATOR_NOTE = re.compile(
    r"^(?:[【\[(（]?[译譯](?:者)?[注註]|translator[’']?s?\s+note\b)", re.IGNORECASE
)
INLINE_NOTE = re.compile(r"\[\^([0-9]{1,10}|[*†‡§])\]")
_CHAPTER_NUMBER = re.compile(
    r"^\W*(?:chapter\s+([0-9]+|[ivxlcdm]+)\b|第\s*([0-9零〇一二两三四五六七八九十百千]+)\s*章)"
)


def strip_title_notes(text: str) -> str:
    return INLINE_NOTE.sub("", text).strip()


def _preserve_heading_notes(text: TextPair) -> TextPair:
    if text.source == text.target:
        return text
    found = Counter(INLINE_NOTE.findall(text.target))
    missing = []
    for match in INLINE_NOTE.finditer(text.source):
        if found[match[1]]:
            found[match[1]] -= 1
        else:
            missing.append(match[0])
    return TextPair(text.source, text.target + "".join(missing))


def _split_note(text: str) -> tuple[str, str, str]:
    if match := _NOTE_PREFIX.match(text):
        return next(group for group in match.groups() if group), text[match.end():], match[0].strip()
    return "", text, ""


def _note(text: TextPair, ordinal: int) -> Note:
    source_label, source, source_prefix = _split_note(text.source)
    target_label, target, target_prefix = _split_note(text.target)
    translator = bool(_TRANSLATOR_NOTE.match(source) or _TRANSLATOR_NOTE.match(target))
    return Note(
        TextPair(source, target), source_label or target_label, ordinal, translator,
        source_prefix or target_prefix,
    )


def _reference_keys(row: ParagraphRecord, *, preserve_inline: bool = False):
    refs = json.loads(row.note_refs_json)
    if not isinstance(refs, list):
        refs = []
    indexed = set()
    for ref in refs:
        if not isinstance(ref, dict) or not ref.get("resolved", True):
            continue
        label, offset = ref.get("label"), ref.get("offset")
        page = ref.get("page", row.page_start)
        if not label or not isinstance(label, str) or (page is not None and not isinstance(page, int)):
            continue
        if isinstance(offset, int) and 0 <= offset <= len(row.source_text):
            # Legacy printed markers keep their detached notes. Explicit inline anchors are replaced.
            marker = INLINE_NOTE.match(row.source_text, offset)
            if marker and marker[1] == label and not (preserve_inline or ref.get("inline")):
                continue
            if preserve_inline:
                indexed.add((label, offset))
            yield (page, label), offset
    if preserve_inline:
        for marker in INLINE_NOTE.finditer(row.source_text):
            if (marker[1], marker.start()) not in indexed:
                yield (row.page_start, marker[1]), marker.start()


def _title_key(text: str) -> tuple[str, str]:
    text = normalize("NFKC", INLINE_NOTE.sub("", text)).casefold().strip()
    number = ""
    if match := _CHAPTER_NUMBER.match(text):
        number = match[1] or match[2]
        text = text[match.end():]
    return number, "".join(char for char in text if char.isalnum())


def _opening_duplicates(title: str, rows: list[ParagraphRecord]) -> set[str]:
    number, key = _title_key(title)
    duplicates, number_rows = set(), []
    for row in rows:
        row_number, row_key = _title_key(row.source_text)
        if row_number and not row_key:
            if number == row_number:
                duplicates.add(row.id)
            elif not number:
                number_rows.append(row.id)
            else:
                break
            continue
        if (not key or not row_key or not row.role.startswith("heading_")
                or (number and row_number and number != row_number)):
            break
        # Lower-level headings often introduce distinct subsections at chapter openings.
        overlap = row_key in key and (
            row.role in {ParagraphRole.HEADING_1, ParagraphRole.HEADING_2}
            or len(row_key) >= 0.75 * len(key)
        )
        if not overlap and (min(len(key), len(row_key)) < 6
                            or SequenceMatcher(None, row_key, key).ratio() < 0.86):
            break
        duplicates.add(row.id)
    if duplicates:
        duplicates.update(number_rows)
    return duplicates


def _assemble_chapter(
    title_src: str, title_tgt: str, fallback_title: str, rows: list[tuple[ParagraphRecord, TextPair]],
    duplicates: set[str], assets: dict[str, AssetRecord | None], source_only: bool,
) -> Chapter:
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
        elif row.role not in {ParagraphRole.DIVIDER, ParagraphRole.VERBATIM, ParagraphRole.TABLE}:
            for key, offset in _reference_keys(row, preserve_inline=row.id in duplicates):
                refs_by_key[key].append((row.id, offset))

    for key, positions in refs_by_key.items():
        candidates = notes_by_key[key]
        note = None
        # A note inside the chapter heading would be repeated in Typst's table of contents.
        if len(candidates) == len(positions) == 1 and positions[0][0] not in duplicates:
            note = footnotes.pop(candidates[0])
        for host_id, offset in positions:
            references[host_id].append(Reference(offset, key[1], note))

    paragraphs, opening_refs, endnote_positions = [], [], []
    for row, text in rows:
        if row.role == ParagraphRole.ENDNOTE:
            endnote_positions.append(len(paragraphs))
            continue
        if row.role == ParagraphRole.FOOTNOTE and row.id not in footnotes:
            continue
        refs = tuple(sorted(references[row.id], key=lambda r: r.offset))
        if row.id in duplicates:
            opening_refs.extend(refs)
            continue
        meta = load_table_meta(row.meta_json)
        source_grid = TableGrid.from_mapping(meta) if row.role == ParagraphRole.TABLE else None
        target_grid = (
            TableGrid.from_mapping(meta.get("translated"))
            if source_grid and not source_only and row.text_final.strip() else None
        )
        if not target_grid or not source_grid.same_shape(target_grid):
            target_grid = source_grid
        if row.role.startswith("heading_"):
            text = _preserve_heading_notes(text)
        paragraphs.append(Passage(
            row.role, text, refs, footnotes.get(row.id),
            asset=assets.get(row.asset_sha256 or ""), source_table=source_grid,
            target_table=target_grid, callout_kind=str(meta.get("kind", "note")),
        ))

    # Native PDF outlines commonly repeat the first printed heading as chapter metadata.
    display_name = title_src or fallback_title
    if opening_refs:
        # A bookmark need not carry the printed title's note anchors or its exact punctuation.
        labels = {ref.label for ref in opening_refs}

        def remove_preserved(match: re.Match[str]) -> str:
            return "" if match[1] in labels else match[0]

        display_name = INLINE_NOTE.sub(remove_preserved, display_name)
        title_tgt = INLINE_NOTE.sub(remove_preserved, title_tgt)
    title = Passage(
        ParagraphRole.HEADING_1, TextPair(display_name, title_tgt or display_name),
        tuple(replace(ref, offset=len(display_name)) for ref in opening_refs),
    )
    if not title_src and paragraphs and paragraphs[0].role == ParagraphRole.HEADING_1:
        heading = paragraphs.pop(0)
        title = replace(heading, text=TextPair(heading.text.source, title_tgt or heading.text.target))
        endnote_positions = [max(position - 1, 0) for position in endnote_positions]
    title = replace(title, text=_preserve_heading_notes(title.text))
    return Chapter(title, tuple(paragraphs), tuple(endnotes), tuple(endnote_positions))


def read_manuscript(
    repository: BookRepository, book_id: str, *, allow_partial: bool = False,
    chapter_seq_indices: Collection[int] | None = None, source_only: bool = False,
) -> Manuscript:
    book = repository.get_book(book_id)
    english = language_key(book.target_language, target=True) == "en"
    chapters = []
    assets: dict[str, AssetRecord | None] = {}
    translated = fallback = 0
    first_missing = None
    for index, chapter in enumerate(repository.chapters(book_id), 1):
        if chapter_seq_indices is not None and index not in chapter_seq_indices:
            continue
        selected_rows = [
            row for row in repository.paragraphs(chapter.id)
            if row.status != ParagraphStatus.SKIPPED
        ]
        duplicates = _opening_duplicates(chapter.title, selected_rows)
        rows = []
        for row in selected_rows:
            if row.role == ParagraphRole.FIGURE and row.asset_sha256 and row.asset_sha256 not in assets:
                assets[row.asset_sha256] = repository.get_asset(book_id, row.asset_sha256)
            if row.translation_exempt:
                # A captionless image can receive a caption during manual proofreading.
                added_caption = row.text_final if row.role == ParagraphRole.FIGURE and not source_only else ""
                rows.append((row, TextPair(row.source_text, added_caption or row.source_text)))
                translated += bool(added_caption.strip())
                continue
            target = ""
            if not source_only:
                versions = (row.text_final, row.text_polished, row.text_draft)
                target = next((v for v in versions if v.strip()), "")
                if target:
                    translated += 1
            if (not source_only and not target and row.role != ParagraphRole.REFERENCE
                    and row.id not in duplicates):
                fallback += 1
                first_missing = first_missing or row.id
            rows.append((row, TextPair(row.source_text, target or row.source_text)))
        if selected_rows:
            title_tgt = "" if source_only else chapter.title_tgt.strip()
            fallback_title = f"Chapter {index}" if english else f"第 {index} 章"
            chapters.append(_assemble_chapter(
                chapter.title.strip(), title_tgt, fallback_title, rows, duplicates, assets, source_only,
            ))
    if fallback and not allow_partial:
        raise RenderError(
            f"{fallback} untranslated paragraph(s) (first: {first_missing}). "
            "Finish translation or use --allow-partial to include source text."
        )
    return Manuscript(book, tuple(chapters), translated, fallback, tuple(a for a in assets.values() if a))
