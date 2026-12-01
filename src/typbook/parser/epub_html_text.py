"""Inline EPUB text, note labels and protected line boundaries."""

import re
from collections.abc import Iterable
from urllib.parse import unquote

from typbook.parser.epub_html_tree import BLOCKS, HtmlNode, walk_nodes
from typbook.parser.text import normalize_glyphs as clean_text

_SPACE = re.compile(r"[ \t\r\n\f]+")
_LINE_SPACE = re.compile(r"[ \t\f]*\n[ \t\f]*")
_BLOCK_BREAK = "\0"
_BREAK_RUN = re.compile(r" *\0[ \0]*")
_NOTE_PATTERN = r"[0-9]{1,3}|[*†‡§]"
_NOTE_LABEL = re.compile(rf"(?:\[\^?({_NOTE_PATTERN})\]|({_NOTE_PATTERN}))[.):]?")
_NOTE_PREFIX = re.compile(
    rf"^\s*(?:\[\^(?:{_NOTE_PATTERN})\]:|[\[(](?:{_NOTE_PATTERN})[\])]"
    rf"|(?:{_NOTE_PATTERN})(?:[.)：:]|\s))\s*"
)
_SUP_NOTE_PREFIX = re.compile(r"^(?:\[\^([0-9]{1,3}|[*†‡§])\]|([⁰¹²³⁴⁵⁶⁷⁸⁹]{1,3}))\s*")
_NOTE_ID = re.compile(
    r"(?:^|[-_:])(?:note|footnote|endnote|rearnote|fn|en|nt|n)[-_:]?([0-9]{1,3}|[*†‡§])$",
    re.IGNORECASE,
)
_SUPERSCRIPTS = str.maketrans("0123456789+-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾")
_PLAIN_DIGITS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
_EMPHASIS = {"em": "*", "i": "*", "strong": "**", "b": "**"}
_NOTE_CLASSES = {"noteref", "footnote-ref", "endnote-ref", "footnote-reference", "endnote-reference"}
_BACKLINKS = {"backlink", "backref", "footnote-backref", "endnote-backref", "note-backref", "reversefootnote"}


def _backlink(node: HtmlNode) -> bool:
    return (
        node.tag == "a" and (
            "backlink" in node.tokens("epub:type") or "doc-backlink" in node.tokens("role")
            or bool(node.tokens("class") & _BACKLINKS)
        )
    )


def _reference_links(node: HtmlNode):
    classes = node.tokens("class")
    explicit = "noteref" in node.tokens("epub:type") or "doc-noteref" in node.tokens("role")
    if node.tag == "a" and (explicit or classes & _NOTE_CLASSES):
        return (node,)
    if node.tag != "sup":
        return None
    links = tuple(link for link in walk_nodes(node.children) if link.tag == "a" and not _backlink(link))
    if explicit or classes & (_NOTE_CLASSES | {"footnote", "endnote"}):
        return links or (node,)
    links = tuple(link for link in links if "#" in link.attrs.get("href", ""))
    return links or None


def _label(text: str) -> str:
    match = _NOTE_LABEL.fullmatch(text.strip().translate(_PLAIN_DIGITS))
    return (match[1] or match[2]) if match else ""


def _label_from_id(anchor: str) -> str:
    if match := _NOTE_ID.search(anchor):
        return match[1]
    return _label(anchor)


def _reference_label(node: HtmlNode, links) -> str:
    if label := _label(inline_text(node.children, markup=False)):
        return label
    for link in links:
        reference = link.attrs.get("href", "").partition("#")[2]
        if reference and (label := _label_from_id(unquote(reference))):
            return label
    return ""


def note_labels(root: HtmlNode) -> dict[str, str]:
    labels = {}
    for node in walk_nodes(root.children):
        if links := _reference_links(node):
            label = _reference_label(node, links)
            for link in links:
                href = link.attrs.get("href", "")
                if href.startswith("#") and label:
                    labels.setdefault(unquote(href[1:]), label)
    return labels


def note_text(text: str, node: HtmlNode, labels: dict[str, str]) -> str:
    if not text or _NOTE_PREFIX.match(text):
        return text
    if match := _SUP_NOTE_PREFIX.match(text):
        label = (match[1] or match[2]).translate(_PLAIN_DIGITS)
        return f"{label} {text[match.end():]}"
    if node.tag == "li" and (label := _label(node.attrs.get("value", ""))):
        return f"{label} {text}"
    children = tuple(walk_nodes(node.children))
    anchors = [child.attrs.get("id", "") for child in (node, *children)]
    if label := next((labels[anchor] for anchor in anchors if anchor in labels), ""):
        return f"{label} {text}"
    for child in children:
        if _backlink(child) and (label := _label(inline_text(child.children, markup=False))):
            return f"{label} {text}"
    if label := next((label for anchor in anchors if (label := _label_from_id(anchor))), ""):
        return f"{label} {text}"
    return text


def _mark(text: str, marker: str) -> str:
    def line(value):
        trimmed = value.strip()
        if not trimmed:
            return value
        start = len(value) - len(value.lstrip())
        return value[:start] + marker + trimmed + marker + value[start + len(trimmed):]

    return "\n".join(line(value) for value in text.split("\n"))


def _render(
    children: Iterable[HtmlNode | str], *, verbatim: bool, group: bool,
    markup: bool, active_emphasis: bool = False,
) -> str:
    values = []
    for child in children:
        if isinstance(child, str):
            text = clean_text(child.replace("\r\n", "\n").replace("\r", "\n"))
            values.append(text if verbatim else _SPACE.sub(" ", text))
            continue
        if child.tag == "br":
            values.append("\n")
            continue
        if markup and not verbatim:
            if _backlink(child):
                continue
            if (links := _reference_links(child)) and (label := _reference_label(child, links)):
                values.append(f"[^{label}]")
                continue
        marker = _EMPHASIS.get(child.tag, "") if markup and child.paired and not active_emphasis else ""
        text = _render(
            child.children, verbatim=verbatim, group=group, markup=markup,
            active_emphasis=active_emphasis or bool(marker),
        )
        if not verbatim:
            if child.tag == "sup" and re.fullmatch(r"[0-9+\-=()]+", text.strip()):
                text = text.translate(_SUPERSCRIPTS)
            if marker:
                text = _mark(text, marker)
            if group and child.tag in BLOCKS and text.strip():
                text = _BLOCK_BREAK + text + _BLOCK_BREAK
        values.append(text)
    return "".join(values)


def inline_text(
    children: Iterable[HtmlNode | str], *, verbatim: bool = False,
    group: bool = False, markup: bool = True,
) -> str:
    text = _render(children, verbatim=verbatim, group=group, markup=markup)
    if verbatim:
        return text.strip("\n")
    text = _BREAK_RUN.sub("\n", text) if group else text
    return _LINE_SPACE.sub("\n", re.sub(" +", " ", text)).strip()
