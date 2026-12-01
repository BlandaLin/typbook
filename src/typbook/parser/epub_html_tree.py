"""Bounded HTML tree for tolerant parsing of EPUB content documents."""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser

from typbook.domain.errors import TypbookError

HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
BLOCKS = HEADINGS | {
    "address", "article", "aside", "blockquote", "caption", "dd", "details", "div",
    "dl", "dt", "figcaption", "figure", "footer", "header", "hgroup", "hr", "li",
    "main", "nav", "ol", "p", "pre", "section", "summary", "table", "tbody", "td",
    "tfoot", "th", "thead", "tr", "ul",
}
_VOID = {
    "area", "base", "br", "col", "embed", "hr", "img", "image", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
_EXCLUDED = {"head", "script", "style", "noscript"}
_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*display\s*:\s*none\s*(?:!\s*important\s*)?(?:;|$)", re.IGNORECASE,
)
_STYLE_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_MAX_DEPTH = 96
_MAX_NODES = 150_000


@dataclass(slots=True)
class HtmlNode:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list["HtmlNode | str"] = field(default_factory=list)
    paired: bool = False
    hidden: bool = False

    def tokens(self, attr: str) -> set[str]:
        return set(self.attrs.get(attr, "").casefold().split())


_IMPLIED_END = {
    "li": ({"li"}, {"ul", "ol"}),
    "dd": ({"dd", "dt"}, {"dl"}),
    "dt": ({"dd", "dt"}, {"dl"}),
    "td": ({"td", "th"}, {"tr", "table"}),
    "th": ({"td", "th"}, {"tr", "table"}),
    "tr": ({"tr", "caption"}, {"table", "thead", "tbody", "tfoot"}),
    "thead": ({"thead", "tbody", "tfoot", "tr", "caption"}, {"table"}),
    "tbody": ({"thead", "tbody", "tfoot", "tr", "caption"}, {"table"}),
    "tfoot": ({"thead", "tbody", "tfoot", "tr", "caption"}, {"table"}),
    "a": ({"a"}, set()),
    **dict.fromkeys(HEADINGS, (HEADINGS, BLOCKS - HEADINGS)),
}


class _TreeParser(HTMLParser):
    def __init__(self, *, include_hidden_nav: bool):
        super().__init__(convert_charrefs=True)
        self.include_hidden_nav = include_hidden_nav
        self.root = HtmlNode("")
        self.stack = [self.root]
        self.count = 0

    def _close_nearest(self, names, limits, *, paired: bool = False):
        for index in range(len(self.stack) - 1, 0, -1):
            node = self.stack[index]
            if node.tag in names:
                node.paired = paired
                del self.stack[index:]
                return
            if node.tag in limits:
                return

    def _start(self, tag, attrs, *, self_closing=False):
        tag = tag.rsplit(":", 1)[-1]
        if tag in BLOCKS or tag == "body":
            self._close_nearest({"p"}, {"aside", "div", "section", "table"})
            self._close_nearest({"head"}, {"html", "body"} | (_EXCLUDED - {"head"}))
        if tag in _IMPLIED_END:
            self._close_nearest(*_IMPLIED_END[tag])
        self.count += 1
        if self.count > _MAX_NODES or len(self.stack) > _MAX_DEPTH:
            raise TypbookError("EPUB HTML exceeds the supported structure limits.")
        values = {name: value or "" for name, value in attrs}
        node = HtmlNode(tag, values)
        toc = tag == "nav" and (
            "toc" in node.tokens("epub:type") or "doc-toc" in node.tokens("role")
        )
        inline_hidden = "hidden" in values or bool(
            _HIDDEN_STYLE.search(_STYLE_COMMENT.sub("", values.get("style", "")))
        )
        node.hidden = self.stack[-1].hidden or tag in _EXCLUDED or (
            inline_hidden and not (self.include_hidden_nav and toc)
        )
        if not node.hidden:
            self.stack[-1].children.append(node)
        if tag not in _VOID and not self_closing:
            self.stack.append(node)

    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, attrs, self_closing=True)

    def handle_endtag(self, tag):
        tag = tag.rsplit(":", 1)[-1]
        if tag not in _VOID:
            self._close_nearest({tag}, set(), paired=True)

    def handle_data(self, data):
        if not self.stack[-1].hidden:
            self.stack[-1].children.append(data)


def parse_html(source: str, *, include_hidden_nav: bool = False) -> HtmlNode:
    parser = _TreeParser(include_hidden_nav=include_hidden_nav)
    try:
        parser.feed(source)
        parser.close()
    except AssertionError as exc:
        raise TypbookError("EPUB HTML contains an invalid markup declaration") from exc
    return parser.root


def walk_nodes(children: Iterable[HtmlNode | str]) -> Iterator[HtmlNode]:
    for child in children:
        if isinstance(child, HtmlNode):
            yield child
            yield from walk_nodes(child.children)
