"""Extract ordered, role-aware IR candidates from EPUB XHTML or HTML."""

import json
import posixpath
import re
from dataclasses import dataclass
from urllib.parse import unquote

from typbook.domain.models import ParagraphRole as Role
from typbook.parser.epub_html_table import table_grid
from typbook.parser.epub_html_text import clean_text, inline_text, note_labels, note_text
from typbook.parser.epub_html_tree import BLOCKS, HtmlNode, parse_html, walk_nodes
from typbook.parser.text import DIVIDER

_HEADINGS = {
    "h1": Role.HEADING_1, "h2": Role.HEADING_2, "h3": Role.HEADING_3, "h4": Role.HEADING_4,
}
_VERSE = {"verse", "poem", "stanza", "epigraph", "poetry"}
_CALLOUT = {"callout", "sidebar", "box", "note-box"}
_ENDNOTE = {"rearnote", "endnote", "doc-endnote"}
_FOOTNOTE = {"footnote", "doc-footnote"}
_VISUAL = {"figure", "img", "image", "svg", "table"}
_DELIMITERS = BLOCKS | _VISUAL | {"html", "body"}
_IMAGE_SUFFIX = re.compile(r"\.(?:jpe?g|png|gif|webp|svg|bmp|tiff?|avif)$", re.IGNORECASE)
_GENERIC_ALT = re.compile(
    r"(?:image|img|figure|illustration|photo|picture|cover|chart|diagram|logo|icon|map|plate)"
    r"[-_. ]*[0-9]*", re.IGNORECASE,
)


@dataclass(frozen=True)
class EpubBlock:
    text: str
    role: Role
    anchors: tuple[str, ...] = ()
    asset_ref: str = ""
    meta_json: str | None = None


def _kind(node: HtmlNode) -> Role | None:
    classes = node.tokens("class")
    semantic = node.tokens("epub:type") | node.tokens("role")
    tokens = semantic | classes | {part for name in classes for part in re.split("[-_]", name)}
    if tokens & _ENDNOTE:
        return Role.ENDNOTE
    if tokens & _FOOTNOTE:
        return Role.FOOTNOTE
    if node.tag == "pre":
        return Role.VERBATIM
    if tokens & _VERSE:
        return Role.VERSE
    if node.tag == "aside" or tokens & _CALLOUT:
        return Role.CALLOUT
    if node.tag == "blockquote":
        return Role.BLOCKQUOTE
    return None


def _block_role(node: HtmlNode, default: Role) -> Role | None:
    return _kind(node) or (default if default == Role.ENDNOTE and node.tag == "li" else None)


def _section_role(node: HtmlNode, fallback: Role) -> Role:
    semantic = node.tokens("epub:type") | node.tokens("role")
    if semantic & {"bibliography", "doc-bibliography", "biblioentry", "doc-biblioentry"}:
        return Role.REFERENCE
    if semantic & {"endnotes", "rearnotes", "doc-endnotes"}:
        return Role.ENDNOTE
    return fallback


def _image_href(node: HtmlNode) -> str:
    if node.tag == "image":
        return node.attrs.get("href") or node.attrs.get("xlink:href", "")
    return node.attrs.get("src", "") if node.tag == "img" else ""


def _image_alt(node: HtmlNode, href: str) -> str:
    alt = " ".join(clean_text(node.attrs.get("alt") or node.attrs.get("aria-label", "")).split())
    basename = unquote(posixpath.basename(href.partition("#")[0].partition("?")[0]))
    if (
        not alt or alt.casefold() in {basename.casefold(), posixpath.splitext(basename)[0].casefold()}
        or _IMAGE_SUFFIX.search(alt) or _GENERIC_ALT.fullmatch(alt) or not any(c.isalpha() for c in alt)
    ):
        return ""
    return alt


class _Blocks:
    def __init__(self, root: HtmlNode):
        self.blocks: list[EpubBlock] = []
        self.anchors: dict[str, None] = {}
        self.labels = note_labels(root)
        self.flow(root.children)

    def _anchor(self, node: HtmlNode):
        for name in ("id", "name") if node.tag == "a" else ("id",):
            if value := node.attrs.get(name):
                self.anchors[value] = None

    def _descendant_anchors(self, node: HtmlNode):
        for child in walk_nodes(node.children):
            self._anchor(child)

    def _emit(self, text: str, role: Role, *, asset_ref: str = "", meta_json: str | None = None):
        if text.strip() or asset_ref:
            self.blocks.append(EpubBlock(text, role, tuple(self.anchors), asset_ref, meta_json))
            self.anchors.clear()

    def _prose(self, items, role: Role, node: HtmlNode | None):
        text = inline_text(items)
        if role == Role.BODY:
            if DIVIDER.fullmatch(text):
                role = Role.DIVIDER
            elif text.count("\n") >= 2 and all(len(line) <= 100 for line in text.split("\n")):
                role = Role.VERSE
        elif role in {Role.FOOTNOTE, Role.ENDNOTE} and node is not None:
            text = note_text(text, node, self.labels)
        self._emit(text, role)

    def _figure(self, node: HtmlNode, role: Role):
        images = [(child, href) for child in (node, *walk_nodes(node.children))
                  if (href := _image_href(child).strip())]
        if not images:
            if node.tag == "figure":
                self.flow(node.children, role, node)
            return
        self._descendant_anchors(node)
        caption = next((
            text for child in walk_nodes(node.children) if child.tag == "figcaption"
            and (text := inline_text(child.children, group=True))
        ), "")
        if not caption and node.tag == "svg":
            caption = next((
                text for child in walk_nodes(node.children)
                if child.tag == "title" and (text := inline_text(child.children))
            ), "")
        for image, href in images:
            self._emit(caption or _image_alt(image, href), Role.FIGURE, asset_ref=href)
            caption = ""

    def _table(self, node: HtmlNode):
        self._descendant_anchors(node)
        if grid := table_grid(node):
            self._emit(
                grid.to_markdown(), Role.TABLE, meta_json=json.dumps(grid.to_dict(), ensure_ascii=False),
            )
        else:
            self._emit(inline_text(node.children, group=True), Role.CAPTION)

    def _block(self, node: HtmlNode, default: Role):
        self._anchor(node)
        if node.tag in _HEADINGS:
            self._descendant_anchors(node)
            self._emit(inline_text(node.children), _HEADINGS[node.tag])
        elif node.tag == "table":
            self._table(node)
        elif node.tag in _VISUAL:
            self._figure(node, default)
        elif node.tag == "hr":
            self._emit("* * *", Role.DIVIDER)
        elif node.tag == "figcaption":
            self._descendant_anchors(node)
            self._emit(inline_text(node.children, group=True), Role.CAPTION)
        elif (role := _block_role(node, default)) and (
            role == Role.VERBATIM or not any(child.tag in _VISUAL for child in walk_nodes(node.children))
        ):
            self._descendant_anchors(node)
            text = inline_text(node.children, verbatim=role == Role.VERBATIM, group=True)
            if role in {Role.FOOTNOTE, Role.ENDNOTE}:
                text = note_text(text, node, self.labels)
            self._emit(text, role)
        else:
            self.flow(node.children, role or _section_role(node, default), node)

    def flow(self, children, role: Role = Role.BODY, parent: HtmlNode | None = None):
        items = []
        meaningful = [child for child in children if isinstance(child, HtmlNode) or child.strip()]
        code = meaningful[0] if len(meaningful) == 1 else None
        if isinstance(code, HtmlNode) and code.tag == "code":
            self._anchor(code)
            self._descendant_anchors(code)
            self._emit(inline_text(code.children, verbatim=True), Role.VERBATIM)
            return
        for child in children:
            if isinstance(child, str):
                items.append(child)
            elif child.tag in _DELIMITERS:
                self._prose(items, role, parent)
                items.clear()
                self._block(child, role)
            elif any(node.tag in _DELIMITERS for node in walk_nodes(child.children)):
                self._prose(items, role, parent)
                items.clear()
                self._anchor(child)
                self.flow(child.children, role, child)
            else:
                self._anchor(child)
                self._descendant_anchors(child)
                items.append(child)
        self._prose(items, role, parent)


def extract_html(text: str) -> list[EpubBlock]:
    return _Blocks(parse_html(text)).blocks
