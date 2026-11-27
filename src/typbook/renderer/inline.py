"""Render inline emphasis and note markers without interpreting other Markdown."""

import re
from collections.abc import Callable
from unicodedata import category

from typbook.renderer.manuscript import INLINE_NOTE

_TOKEN = re.compile(
    rf"{INLINE_NOTE.pattern}|\\[\\*]|(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)"
    r"|(?P<url>(?:(?:[a-z][a-z0-9+.-]*://|www\.)|(?<![\w@])(?:[a-z0-9-]+\.)+[a-z]{2,}/)"
    r"(?:(?!\[\^)[^\s<>\"'“”‘’])+)"
    r"|(?P<stars>\*+)|(?P<newline>[\r\n])",
    re.IGNORECASE,
)


def _punctuation(char: str) -> bool:
    return category(char)[0] in "PS"


def format_inline_notes(text: str, escape: Callable[[str], str]) -> str:
    parts = []
    start = 0
    for match in INLINE_NOTE.finditer(text):
        parts.extend((escape(text[start:match.start()]), match[0]))
        start = match.end()
    parts.append(escape(text[start:]))
    return "".join(parts)


def format_inline(
    text: str,
    escape: Callable[[str], str],
    emphasis: Callable[[str, bool], str],
    marker: Callable[[re.Match[str]], str] | None = None,
    *, url: Callable[[str], str] | None = None,
) -> str:
    parts = []
    start = 0
    opening = None
    for token in _TOKEN.finditer(text):
        parts.append(escape(text[start:token.start()]))
        start = token.end()
        stars = token["stars"]
        if token["newline"] or (stars and len(stars) > 2):
            opening = None
        if stars and len(stars) <= 2:
            before = text[token.start() - 1] if token.start() else " "
            after = text[start:start + 1] or " "
            can_close = not before.isspace() and (
                not _punctuation(before) or after.isspace() or _punctuation(after)
            )
            can_open = not (before.isdigit() and after.isdigit()) and not after.isspace() and (
                not _punctuation(after) or before.isspace() or _punctuation(before)
            )
            if can_close and opening is not None and opening[1] == stars:
                index, _ = opening
                parts[index:] = [emphasis("".join(parts[index + 1:]), len(stars) == 2)]
                opening = None
                continue
            if can_open:
                opening = (len(parts), stars)
        if url is not None and token["url"]:
            parts.append(url(token[0]))
        else:
            parts.append(marker(token) if marker is not None and token[1] else escape(token[0]))
    parts.append(escape(text[start:]))
    return "".join(parts)
