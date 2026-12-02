"""Read a local WordprocessingML package into the shared book IR."""

import json
from hashlib import file_digest
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from typbook.domain.errors import TypbookError
from typbook.domain.headings import is_reference_heading
from typbook.domain.languages import normalize_source_language, normalize_target_language
from typbook.domain.models import (
    AssetRecord,
    BookRecord,
    ChapterRecord,
    ParagraphRecord,
    SourceType,
)
from typbook.domain.models import ParagraphRole as Role
from typbook.parser.base import BookParser, ParseDiagnostics, ParseResult
from typbook.parser.docx_elements import (
    HEADINGS,
    NS,
    Block,
    NoteLabels,
    Styles,
    W,
    inline_text,
    note_labels,
    table_block,
)
from typbook.parser.epub_images import read_asset
from typbook.parser.epub_package import (
    MAX_ENTRY_BYTES,
    MAX_READ_BYTES,
    MAX_XML_BYTES,
    Archive,
    resolve_href,
)

DOCUMENT = "word/document.xml"
STRICT_NAMESPACES = {
    "{http://purl.oclc.org/ooxml/wordprocessingml/main}": W,
    "{http://purl.oclc.org/ooxml/drawingml/main}": "{" + NS["a"] + "}",
    "{http://purl.oclc.org/ooxml/officeDocument/relationships}": "{" + NS["r"] + "}",
}


def _transitional(name: str) -> str:
    namespace, separator, local = name.partition("}")
    return STRICT_NAMESPACES.get(namespace + separator, namespace + separator) + local


def _part(archive: Archive, path: str) -> ET.Element:
    if path != DOCUMENT and path not in archive.entries:
        return ET.Element("absent")
    root = archive.xml(path, MAX_ENTRY_BYTES if path == DOCUMENT else MAX_XML_BYTES)
    if root.tag.startswith(tuple(STRICT_NAMESPACES)):
        for node in root.iter():
            node.tag = _transitional(node.tag)
            if node.attrib:
                node.attrib = {_transitional(key): value for key, value in node.attrib.items()}
    return root


def _image_paths(archive: Archive) -> dict[str, str]:
    paths = {}
    relations = _part(archive, "word/_rels/document.xml.rels")
    for rel in relations.findall("{*}Relationship"):
        external = rel.get("TargetMode", "").casefold() == "external"
        if external or not rel.get("Type", "").endswith("/image"):
            continue
        target = rel.get("Target", "")
        # OPC allows both part-relative and package-absolute internal targets.
        absolute = target.startswith("/") and not target.startswith("//")
        base, target = ("", target[1:]) if absolute else (DOCUMENT, target)
        resolved = resolve_href(base, target, "DOCX")
        if not resolved or not resolved[0].startswith("word/media/") or resolved[1]:
            raise TypbookError(f"Unsafe DOCX image relationship: {target!r}")
        paths[rel.get("Id", "")] = resolved[0]
    return paths


def _notes(archive: Archive, labels: NoteLabels) -> dict[str, Block]:
    notes = {}
    for role in (Role.FOOTNOTE, Role.ENDNOTE):
        root = _part(archive, f"word/{role}s.xml")
        for note in root.findall(W + role):
            label = labels.get((role, note.get(W + "id", "")))
            if label is None or note.get(W + "type", "normal") != "normal":
                continue
            text = "\n".join(inline_text(p, labels).strip() for p in note.iter(W + "p")).strip()
            if text:
                notes[label] = Block(role, f"[^{label}]: {text}")
    return notes


def _body_elements(body: ET.Element):
    # Content controls, insertions and custom XML may wrap normal body blocks.
    stack = [iter(body)]
    wrappers = {W + tag for tag in ("sdt", "sdtContent", "customXml", "ins", "moveTo")}
    while stack:
        element = next(stack[-1], None)
        if element is None:
            stack.pop()
        elif element.tag in {W + "p", W + "tbl"}:
            yield element
        elif element.tag in wrappers:
            stack.append(iter(element))


def _paragraph(element: ET.Element, labels: NoteLabels, styles: Styles) -> Block | None:
    role = styles.paragraph(element)
    anchors = []
    text = inline_text(element, labels, formatting=role != Role.VERBATIM, anchors=anchors)
    if not text.strip():
        return None
    title = inline_text(element, {}, formatting=False).strip() if role in HEADINGS else ""
    if role != Role.VERBATIM:
        leading = len(text) - len(text.lstrip())
        for anchor in anchors:
            anchor["offset"] -= leading
        text = text.strip()
    return Block(role, text, tuple(anchor["label"] for anchor in anchors), title=title,
                 note_refs_json=json.dumps(anchors))


def _blocks(archive: Archive, body: ET.Element, labels: NoteLabels, book_id: str):
    paths = _image_paths(archive)
    styles = Styles(_part(archive, "word/styles.xml"))
    images: dict[str, AssetRecord | None] = {}
    assets: dict[str, AssetRecord] = {}
    blocks = []
    for element in _body_elements(body):
        if element.tag == W + "tbl":
            block = table_block(element, labels)
        else:
            block = _paragraph(element, labels, styles)
        if block:
            blocks.append(block)
        for drawing in element.iter(W + "drawing"):
            alt = next((node.get("descr", "") for node in drawing.iterfind(".//{*}docPr")), "")
            for blip in drawing.findall(".//a:blip", NS):
                path = paths.get(blip.get("{" + NS["r"] + "}embed", ""))
                if not path:
                    continue
                if path not in images:
                    images[path] = read_asset(archive, path, book_id)
                if asset := images[path]:
                    assets.setdefault(asset.sha256, asset)
                    blocks.append(Block(Role.FIGURE, alt, asset_sha256=asset.sha256))
    # Prefer the conventional caption below the picture, then try the one above it.
    bound = set()
    for index, block in enumerate(blocks):
        if block.role != Role.FIGURE:
            continue
        for adjacent in (index + 1, index - 1):
            if not 0 <= adjacent < len(blocks) or adjacent in bound:
                continue
            caption = blocks[adjacent]
            if caption.role == Role.CAPTION:
                block.text, block.notes = caption.text, caption.notes
                block.note_refs_json = caption.note_refs_json
                bound.add(adjacent)
                break
    return [b for i, b in enumerate(blocks) if i not in bound], list(assets.values())


def _assemble(archive: Archive, book: BookRecord) -> ParseResult:
    body = _part(archive, DOCUMENT).find("w:body", NS)
    if body is None:
        raise TypbookError("DOCX document has no WordprocessingML body")
    labels = note_labels(body)
    notes = _notes(archive, labels)
    blocks, assets = _blocks(archive, body, labels, book.id)
    if not blocks:
        raise TypbookError("DOCX document has no readable paragraphs, tables or images")
    roles = {block.role for block in blocks}
    top = next((role for role in HEADINGS if role in roles), None)
    sections: list[list[Block]] = []
    for block in blocks:
        if not sections or block.role == top:
            sections.append([])
        sections[-1].append(block)

    chapters = []
    paragraphs = []
    for number, section in enumerate(sections, 1):
        title = section[0].title or book.title
        chapter = ChapterRecord(
            id=f"{book.id}:c{number}", book_id=book.id, position=number, title=title,
        )
        chapters.append(chapter)
        reference = is_reference_heading(title)
        entries = []
        cited = set()
        endnotes = []
        for block in section:
            if reference and block.role == Role.BODY:
                block.role = Role.REFERENCE
            entries.append(block)
            for label in block.notes:
                if label not in cited and (note := notes.get(label)):
                    target = endnotes if note.role == Role.ENDNOTE else entries
                    target.append(note)
                    cited.add(label)
        for position, entry in enumerate((*entries, *endnotes), 1):
            paragraphs.append(ParagraphRecord(
                id=f"{book.id}:p{len(paragraphs) + 1}", chapter_id=chapter.id, position=position,
                role=entry.role, source_text=entry.text, meta_json=entry.meta_json,
                asset_sha256=entry.asset_sha256, note_refs_json=entry.note_refs_json,
            ))
    characters = sum(sum(ch.isalnum() for ch in row.source_text) for row in paragraphs)
    return ParseResult(book, tuple(chapters), tuple(paragraphs), ParseDiagnostics(characters, (), False),
                       assets=assets)


class DocxBookParser(BookParser):
    def parse(
        self, source: Path, *, pages: tuple[int, int] | None = None,
        title: str | None = None, author: str | None = None,
        source_lang: str | None = None, target_lang: str = "zh-Hans", allow_low_text: bool = False,
    ) -> ParseResult:
        if pages is not None:
            raise TypbookError("DOCX input has no fixed page range; omit --pages.")
        source = Path(source).resolve()
        try:
            with source.open("rb") as stream:
                if stream.seek(0, 2) > MAX_READ_BYTES:
                    raise TypbookError("DOCX container exceeds the total size limit")
                stream.seek(0)
                digest = file_digest(stream, "sha256").hexdigest()
                with ZipFile(stream) as container:
                    members = container.infolist()
                    if len(members) > 16_384 or sum(m.file_size for m in members) > MAX_READ_BYTES:
                        raise TypbookError("DOCX package exceeds the total size limit")
                    if any(m.file_size > MAX_ENTRY_BYTES for m in members):
                        raise TypbookError("DOCX ZIP member exceeds the size limit")
                    archive = Archive(container, "DOCX")
                    core = _part(archive, "docProps/core.xml")
                    language = source_lang or core.findtext("{*}language") or "en"
                    book = BookRecord(
                        id=digest, source_sha256=digest, source_path=str(source),
                        source_type=SourceType.DOCX,
                        title=title or core.findtext("{*}title", "").strip() or source.stem,
                        author=core.findtext("{*}creator", "").strip() if author is None else author,
                        source_language=normalize_source_language(language),
                        target_language=normalize_target_language(target_lang),
                    )
                    return _assemble(archive, book)
        except (BadZipFile, OSError) as exc:
            raise TypbookError(f"Cannot open DOCX container: {source.name!r}") from exc
