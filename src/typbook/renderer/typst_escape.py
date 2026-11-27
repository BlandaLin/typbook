"""Quote plain book text for Typst's markup and string contexts separately."""

import re
from collections.abc import Callable

from typbook.renderer.inline import format_inline

# Includes heading/list markers, symbol shorthands, and the '/' of both comment forms.
_MARKUP = re.compile(
    r"""[\\#*_$<>@\[\]`/=+~"']|-(?=[\s?-]|$)|(?<=-)-"""
    r"|\.(?=\.)|(?<=\.)\.|(?<=\d)\.(?=\s|$)"
)
_STRING = str.maketrans({"\\": r"\\", '"': r'\"', "\n": r"\n", "\r": r"\r", "\t": r"\t"})
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _unicode_escape(match: re.Match) -> str:
    return rf"\u{{{ord(match[0]):x}}}"


def escape_typst(text: str) -> str:
    """Return literal markup, suitable for paragraphs and nested content blocks."""
    return _CONTROL.sub(_unicode_escape, _MARKUP.sub(lambda m: "\\" + m[0], text))


def _emphasis(body: str, strong: bool) -> str:
    name = "strong" if strong else "emph"
    return f"#{name}[{body}];"


def inline_typst(text: str, marker: Callable[[re.Match[str]], str]) -> str:
    return format_inline(text, escape_typst, _emphasis, marker)


def typst_string(text: str) -> str:
    """Return a complete string literal for document metadata."""
    return '"' + _CONTROL.sub(_unicode_escape, text.translate(_STRING)) + '"'
