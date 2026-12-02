"""Read container metadata and resolve URLs within an EPUB archive."""

import posixpath
import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as DeflateError

from typbook.domain.errors import TypbookError
from typbook.parser.epub_html_tree import parse_html, walk_nodes
from typbook.parser.text import normalize_glyphs

MAX_ENTRY_BYTES = 32 * 1024 * 1024
MAX_XML_BYTES = 4 * 1024 * 1024
MAX_READ_BYTES = 512 * 1024 * 1024
HTML_MEDIA = {"application/xhtml+xml", "text/html"}
NCX_MEDIA = "application/x-dtbncx+xml"
FONT_OBFUSCATION = {
    "http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC",
}
HTML_EXTENSIONS = {".xhtml", ".html", ".htm"}
CHARSET = re.compile(
    rb"""(?:encoding\s*=\s*["']|charset\s*=\s*["']?)([a-zA-Z0-9_.-]+)""", re.IGNORECASE,
)


def _unsafe(path: str) -> bool:
    return (
        path.startswith("/") or "\\" in path or bool(re.match(r"^[A-Za-z]:", path))
        or any(ord(char) < 32 for char in path)
    )


def resolve_href(base: str, href: str, kind: str = "EPUB") -> tuple[str, str] | None:
    """Resolve relative URL paths, including parent links that stay inside the archive."""
    try:
        if _unsafe(href):
            raise ValueError
        parts = urlsplit(href)
        if parts.scheme.casefold() == "file":
            raise ValueError
        if parts.scheme or parts.netloc:
            return None
        path = unquote(parts.path)
        if _unsafe(path):
            raise ValueError
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(base), path)) if path else base
        if resolved in {"", ".", ".."} or resolved.startswith("../") or _unsafe(resolved):
            raise ValueError
    except ValueError as exc:
        raise TypbookError(f"Unsafe {kind} path: {href!r}") from exc
    return resolved, unquote(parts.fragment)


class Archive:
    def __init__(self, archive: ZipFile, kind: str = "EPUB"):
        self.archive = archive
        self.kind = kind
        self.entries = {}
        self.bytes_read = 0
        for entry in archive.infolist():
            name = entry.orig_filename
            if _unsafe(name) or ".." in name.split("/"):
                raise TypbookError(f"Unsafe {kind} ZIP member: {name!r}")
            if not entry.is_dir():
                path = posixpath.normpath(name)
                if path in self.entries:
                    raise TypbookError(f"Duplicate {kind} ZIP member: {path!r}")
                self.entries[path] = entry

    def read(self, path: str, limit: int = MAX_ENTRY_BYTES) -> bytes:
        entry = self.entries.get(path)
        if entry is None:
            raise TypbookError(f"Missing {self.kind} resource: {path!r}")
        if entry.file_size > limit:
            raise TypbookError(f"{self.kind} resource exceeds the size limit: {path!r}")
        if self.bytes_read + entry.file_size > MAX_READ_BYTES:
            raise TypbookError(f"{self.kind} resources exceed the total size limit")
        if entry.flag_bits & 1:
            raise TypbookError(f"Encrypted {self.kind} ZIP resource is unsupported: {path!r}")
        if entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
            raise TypbookError(f"Unsupported {self.kind} ZIP compression: {path!r}")
        try:
            with self.archive.open(entry) as stream:
                data = stream.read(min(limit, entry.file_size) + 1)
        except (BadZipFile, DeflateError, OSError, RuntimeError, NotImplementedError) as exc:
            raise TypbookError(f"Cannot read {self.kind} resource: {path!r}") from exc
        if len(data) != entry.file_size:
            raise TypbookError(f"Invalid {self.kind} resource size: {path!r}")
        self.bytes_read += len(data)
        return data

    def xml(self, path: str, limit: int = MAX_XML_BYTES) -> ET.Element:
        data = self.read(path, limit)
        # EPUB 2 NCX can name an external DTD; ElementTree does not fetch it.
        if b"<!ENTITY" in data.replace(b"\x00", b"").upper():
            raise TypbookError(f"XML entity declarations are unsupported in {self.kind}: {path!r}")
        try:
            return ET.fromstring(data)
        except (ET.ParseError, LookupError, ValueError) as exc:
            raise TypbookError(f"Invalid {self.kind} XML: {path!r}") from exc

    def html(self, path: str) -> str:
        data = self.read(path)
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            return data.decode("utf-16", errors="replace")
        if data.startswith(b"<\x00"):
            return data.decode("utf-16-le", errors="replace")
        if data.startswith(b"\x00<"):
            return data.decode("utf-16-be", errors="replace")
        if match := CHARSET.search(data[:4096]):
            try:
                return data.decode(match[1].decode("ascii"), errors="replace").removeprefix("\ufeff")
            except (LookupError, UnicodeError):
                pass
        return data.decode("utf-8-sig", errors="replace")


@dataclass(frozen=True)
class ManifestItem:
    path: str | None
    media: str
    properties: frozenset[str]


@dataclass(frozen=True)
class TocEntry:
    title: str
    subsection: bool


@dataclass(frozen=True)
class Package:
    title: str
    author: str
    language: str
    spine: tuple[str, ...]
    toc: dict[str, dict[str, TocEntry]]
    encrypted: set[str]


def _xml_name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str):
    return (child for child in element if _xml_name(child) == name)


def _child(element: ET.Element, name: str) -> ET.Element:
    return next(_children(element, name), ET.Element(name))


def _label(text: str) -> str:
    return " ".join(normalize_glyphs(text).split())


def _text(element: ET.Element) -> str:
    return _label("".join(element.itertext()))


def _nav_label(children) -> str:
    return "".join(
        child if isinstance(child, str) else " " if child.tag == "br" else _nav_label(child.children)
        for child in children
    )


def _html_links(children, parents=()):
    for node in children:
        if isinstance(node, str):
            continue
        if node.tag == "a":
            yield node.attrs.get("href", ""), _label(_nav_label(node.children)), parents
            continue
        if node.tag == "li":
            link = next((child for child in node.children
                         if not isinstance(child, str) and child.tag == "a"), None)
            if link is not None and (href := link.attrs.get("href")):
                yield href, _label(_nav_label(link.children)), parents
                yield from _html_links(
                    (child for child in node.children if child is not link), (*parents, href),
                )
                continue
        yield from _html_links(node.children, parents)


def _navigation(archive: Archive, item: ManifestItem):
    if item.path is None:
        return
    if item.media != NCX_MEDIA:
        tree = parse_html(archive.html(item.path), include_hidden_nav=True)
        for node in walk_nodes(tree.children):
            if node.tag == "nav" and ("toc" in node.tokens("epub:type") or "doc-toc" in node.tokens("role")):
                yield from _html_links(node.children)
        return
    nav_map = _child(archive.xml(item.path), "navMap")
    stack = [(nav_map, ())]
    while stack:
        point, parents = stack.pop()
        if len(parents) > 96:
            raise TypbookError("EPUB NCX exceeds the supported navigation depth")
        if href := _child(point, "content").get("src"):
            yield href, _text(_child(point, "navLabel")), parents
            parents = (*parents, href)
        stack.extend((child, parents) for child in reversed(list(_children(point, "navPoint"))))


def _encrypted_paths(archive: Archive, manifest: dict[str, ManifestItem]) -> set[str]:
    path = "META-INF/encryption.xml"
    if path not in archive.entries:
        return set()
    html_paths = {
        item.path for item in manifest.values() if item.media in HTML_MEDIA or "nav" in item.properties
    }
    encrypted: set[str] = set()
    for element in archive.xml(path).iter():
        if _xml_name(element) != "EncryptedData":
            continue
        algorithm = _child(element, "EncryptionMethod").get("Algorithm")
        for ref in element.iter():
            if _xml_name(ref) != "CipherReference" or not ref.get("URI"):
                continue
            resolved = resolve_href("", ref.get("URI", ""))
            if resolved is None:
                continue
            resource, _ = resolved
            if resource in html_paths or posixpath.splitext(resource)[1].lower() in HTML_EXTENSIONS:
                raise TypbookError(f"DRM-encrypted EPUB content is unsupported: {resource!r}")
            if algorithm not in FONT_OBFUSCATION:
                encrypted.add(resource)
    return encrypted


def read_package(archive: Archive) -> Package:
    container = archive.xml("META-INF/container.xml")
    rootfiles = [element for element in container.iter() if _xml_name(element) == "rootfile"]
    rootfile = next(
        (entry for entry in rootfiles if entry.get("media-type") == "application/oebps-package+xml"),
        rootfiles[0] if rootfiles else None,
    )
    href = rootfile.get("full-path") if rootfile is not None else None
    if not href or not (root := resolve_href("", href)) or root[1]:
        raise TypbookError("EPUB container.xml has no local OPF rootfile")
    opf, _ = root
    package = archive.xml(opf)
    if _xml_name(package) != "package":
        raise TypbookError("EPUB rootfile is not an OPF package")
    metadata = _child(package, "metadata")
    manifest = {}
    for item in _children(_child(package, "manifest"), "item"):
        if not (identifier := item.get("id")) or not (href := item.get("href")):
            continue
        resolved = resolve_href(opf, href)
        manifest[identifier] = ManifestItem(
            resolved[0] if resolved else None, item.get("media-type", "").lower(),
            frozenset(item.get("properties", "").split()),
        )
    encrypted = _encrypted_paths(archive, manifest)
    spine = _child(package, "spine")
    ordered = []
    for ref in _children(spine, "itemref"):
        item = manifest.get(ref.get("idref"))
        if item and item.path and item.media in HTML_MEDIA and "nav" not in item.properties:
            # Keep supplemental XHTML in its explicit spine position if it has content.
            ordered.append(item.path)
    if not ordered:
        raise TypbookError("EPUB package has no local XHTML or HTML spine documents")
    nav = [item for item in manifest.values() if "nav" in item.properties]
    ncx = manifest.get(spine.get("toc"))
    if ncx is None or ncx.media != NCX_MEDIA:
        ncx = next((item for item in manifest.values() if item.media == NCX_MEDIA), None)
    if ncx:
        nav.append(ncx)
    toc: dict[str, dict[str, TocEntry]] = {}
    for item in nav:
        if item.path is None or item.path in encrypted:
            continue
        for href, label, parents in _navigation(archive, item):
            if href and label and (link := resolve_href(item.path, href)):
                path, fragment = link
                subsection = bool(fragment) and any(
                    (target := resolve_href(item.path, parent)) and target[0] == path
                    for parent in parents
                )
                toc.setdefault(path, {}).setdefault(fragment, TocEntry(label, subsection))
    return Package(
        _text(_child(metadata, "title")), _text(_child(metadata, "creator")),
        _text(_child(metadata, "language")), tuple(ordered), toc, encrypted,
    )
