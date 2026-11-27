"""Identify line-sensitive native content using layout and typography together."""

import re
from itertools import chain, islice, pairwise
from statistics import median

from typbook.domain.models import ParagraphRole
from typbook.parser.passage import Passage
from typbook.parser.text import DIVIDER, NOTE, cjk, join_text
from typbook.parser.visual_geometry import covers

LIST_ITEM = re.compile(r"^\s*(?:[•◦▪*†‡§]|[a-zA-Z]\)|\d+[.)])\s+")
REFERENCE = re.compile(
    r"\b(?:1[5-9]\d\d|20\d\d|ISBN|DOI)\b|https?://|\.{3,}|"
    r"^[^,.]{1,25},\s*[A-Z]\.|\s\d+(?:\s*[,–-]\s*\d+)*$"
)
MATH = re.compile(r"[=≠≈≤≥+±×÷∑∫√∏∂]")
MATH_FONT = re.compile(r"math|symbol|stix|cmmi|cmsy|cmex", re.IGNORECASE)


def enclosing_callout(lines, page):
    return next((rect for rect in page.visuals.callout_rects
                 if all(covers(rect, line.box) for line in lines)), None)


def left_and_width(page, profile):
    left = profile.left if 0 < profile.left < page.width * 0.25 else page.width * 0.10
    if profile.right - left < 0.40 * page.width:
        left = min(left, 0.12 * page.width)
    margin = max(0.08 * page.width, left)
    measured = profile.right - left
    width = measured if measured >= page.width * 0.55 else page.width - margin - left
    return left, width


def verse_shape(lines, page, profile):
    left, width = left_and_width(page, profile)
    size = lines[0].size
    shifts = [line.box.x0 for line in lines]
    centers = [(line.box.x0 + line.box.x1) / 2 for line in lines]
    widths = [line.box.width for line in lines]
    centered = (abs(median(centers) - (left + width / 2)) <= 0.10 * width
                and max(centers) - min(centers) <= 0.6 * size)
    indented = (min(shifts) >= left + 1.5 * size and max(shifts) - min(shifts) <= 0.65 * size
                and max(widths) - min(widths) >= 0.85 * size)
    return (centered or indented) and max(widths) <= 0.72 * width and median(widths) <= 0.56 * width


def verse(lines, page, profile):
    if not 3 <= len(lines) <= 16 or not verse_shape(lines, page, profile):
        return False
    texts = [line.text.visible for line in lines]
    if any(not text or NOTE.match(text) or LIST_ITEM.match(text) or REFERENCE.search(text)
           or DIVIDER.fullmatch(text) or len(text) > 72 or not any(c.isalpha() for c in text)
           or line.zone != "body" or line.inset or line.text.refs
           or line.box.y0 >= 0.77 * page.height and line.size < 0.95 * profile.size
           for text, line in zip(texts, lines, strict=True)):
        return False
    steps = [b.baseline - a.baseline for a, b in pairwise(lines)]
    if max(steps) - min(steps) > 0.30 * lines[0].size:
        return False
    small = sum(len(text.split()) <= 9 and sum(cjk(c) for c in text) <= 22 for text in texts)
    line_starts = sum(text[0].isupper() or cjk(text[0]) for text in texts)
    return (small >= len(lines) - 1 and line_starts >= 2
            and any(not text.endswith((".", "。", "！", "!", "?", "？")) for text in texts)
            and any(any(c.islower() or cjk(c) for c in text) for text in texts))


def formula(lines, page, profile):
    if not 1 <= len(lines) <= 4:
        return False
    left, width = left_and_width(page, profile)
    for line in lines:
        text = line.text.raw
        tokens = re.findall(r"[^\W\d_]+", text)
        symbol_font = any(MATH_FONT.search(font) for _, font in line.styles)
        if (line.zone != "body" or line.inset or not MATH.search(text)
                or line.box.x0 < left + line.size or line.box.width > 0.65 * width
                or len(tokens) > 12 or sum(len(token) > 3 for token in tokens) > int(symbol_font)):
            return False
    return True


def in_sequence(lines, next_lines, *, code):
    first = lines[0]
    max_step = 2.8 if code else 1.9
    for previous, current in zip((lines[-1], *next_lines), next_lines):
        step = current.baseline - previous.baseline
        if (not 0.65 * first.size <= step <= max_step * first.size
                or abs(first.size - current.size) > 0.65 or current.zone != "body"
                or not (current.monospace if code else current.family == first.family)
                or abs(first.box.x0 - current.box.x0) > (5 if code else 3) * first.size):
            return False
    return True


def line_sensitive(lines, pending, page, profile):
    """Keep the longest supported span, leaving unrelated groups in their original order."""
    first = lines[0]
    code = all(line.monospace and line.zone == "body" for line in lines)
    if first.zone != "body" or first.inset or (
        not code and first.box.width > 0.72 * left_and_width(page, profile)[1]
    ):
        return None, lines
    candidate, chosen = list(lines), None
    consume = 0
    for n, following in enumerate(chain((None,), islice(pending, 15))):
        if following:
            if not in_sequence(candidate, following, code=code):
                break
            candidate.extend(following)
        if code and len(candidate) >= 2:
            chosen = ParagraphRole.VERBATIM, list(candidate)
            consume = n
        elif verse(candidate, page, profile):
            chosen = ParagraphRole.VERSE, list(candidate)
            consume = n
    if chosen:
        for _ in range(consume):
            pending.popleft()
        return chosen
    return (ParagraphRole.VERBATIM if formula(lines, page, profile) else None), lines


def line_locked(role, lines):
    if role == ParagraphRole.VERBATIM:
        left = min(line.box.x0 for line in lines)
        steps = [b.baseline - a.baseline for a, b in pairwise(lines)]
        normal = [step for step in steps if 0 < step <= 1.75 * lines[0].size]
        leading = median(normal) if normal else 1.25 * lines[0].size
        values = []
        for i, line in enumerate(lines):
            value = line.literal or line.text.raw
            inset = round((line.box.x0 - left) / (0.6 * line.size)) if line.monospace else 0
            if i and line.monospace and steps[i-1] > 1.75 * leading:
                values.append("")
            values.append(" " * inset + value)
        return Passage(role, lines, "\n".join(values), [])
    text, refs = "", []
    for line in lines:
        text, refs = join_text(text, refs, line.text.visible, line.text.refs,
                               separator="\n" if text else "")
    return Passage(role, lines, text, refs)
