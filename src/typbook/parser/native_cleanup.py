"""Remove PDF furniture using book-wide and page-local evidence before grouping."""

import json
import re
from collections import Counter, defaultdict
from dataclasses import replace
from ipaddress import ip_address

from typbook.domain.models import CleanAuditRecord
from typbook.parser.geometry import (
    NOTE_ZONE_START,
    ROMAN,
    bottom_note_labels,
    horizontal_heading_pair,
    page_start_marks,
    section_number,
)
from typbook.parser.native_headings import chapter_label, outline_key, spaced_section
from typbook.parser.native_profile import dominant_size
from typbook.parser.passage import STOP

DOI = re.compile(r"\b(?:doi:\s*10\.|doi\.org/10\.)", re.IGNORECASE)
YEAR = re.compile(r"\b[0-9]{4}\b")
URL = re.compile(r"(?:https?://|www\.)([\w.-]+)(?::\d+)?(?:[/?#][^\s<>\u201d]+)?", re.IGNORECASE)
TIMESTAMP = re.compile(
    r"\b(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})"
    r"(?:[T ]\d{1,2}:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|\s*[+-]\d{2}:?\d{2})?)?"
    r"|\b\d{1,2}:\d\d(?::\d\d(?:\.\d+)?)?(?:\s*[AP]M\b)?", re.IGNORECASE,
)
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
IPV6 = re.compile(r"(?<![\w:])(?:[\da-f]{0,4}:){2,}[\da-f:.]*(?:%\w+)?(?![\w:])", re.IGNORECASE)
BLANK = re.compile(r"This page (?:is |was )?intentionally left blank\.?", re.IGNORECASE)
DRM = re.compile(
    r"^(?:copyright(?:ed)? material from|(?:this (?:content|material|document|file|item|"
    r"article|chapter|book|copy|pdf) (?:was )?)?downloaded from|all rights reserved|all use subject to)\b",
    re.IGNORECASE,
)
ACCESS = re.compile(r"\b(?:licensed to|download(?:ed)? (?:by|at|on|for|from)|access (?:provided|granted) by)\b",
                    re.IGNORECASE)
INSTITUTION = re.compile(r"\b(?:library|archives?|university|institute|institution)\b", re.IGNORECASE)
METADATA_START = re.compile(r"^(?:https?://|www\.|licensed to\b|access (?:provided|granted) by\b|"
                            r"all use subject to\b|downloaded (?:by|at|on|for|from)\b|\[?[\da-f.:]{7,})",
                            re.IGNORECASE)


def normalize_address(match):
    try:
        ip_address(match[0])
    except ValueError:
        return match[0]
    return "<ip>"


def fingerprint(text):
    text = URL.sub(lambda match: f"<url:{match[1]}>", text.casefold())
    text = IPV4.sub(normalize_address, text)
    text = TIMESTAMP.sub("<time>", text)
    text = IPV6.sub(normalize_address, text)
    return " ".join(re.sub(r"\d+", "#", text).split())


def vertical_hits(observations):
    """Keep only repeats across three distinct sheets within one vertical band."""
    matches = {}
    for group in observations.values():
        if len(group) < 3:
            continue
        rows = sorted(group, key=lambda row: row[0])
        left = right = 0
        counts = Counter()
        for y, line in rows:
            while right < len(rows) and rows[right][0] <= y + 0.01:
                counts[rows[right][1].page] += 1
                right += 1
            while rows[left][0] < y - 0.01:
                page = rows[left][1].page
                counts[page] -= 1
                if not counts[page]:
                    del counts[page]
                left += 1
            if len(counts) >= 3:
                matches[line.atom] = sorted(counts)
    return matches


def notice_rule(text):
    if BLANK.fullmatch(text):
        return "intentional_blank"
    match = DRM.match(text)
    if match is None or len(text) > 600:
        return None
    details = text[match.end():]
    if (URL.search(details) or TIMESTAMP.search(details) or IPV4.search(details)
            or IPV6.search(details) or ACCESS.search(details)):
        return "drm_notice"
    return None


def isolated_in_block(lines, start, end):
    neighbors = ((lines[start], lines[start - 1]) if start else None,
                 (lines[end - 1], lines[end]) if end < len(lines) else None)
    for pair in neighbors:
        if not pair:
            continue
        line, other = pair
        if (abs(line.baseline - other.baseline) <= 1.8 * max(line.size, other.size)
                and min(line.box.x1, other.box.x1) > max(line.box.x0, other.box.x0)
                and not notice_rule(other.text.raw)):
            return False
    return True


def notice_lines(page):
    blocks = defaultdict(list)
    for line in page.lines:
        blocks[line.block].append(line)
    rules = {}
    for lines in blocks.values():
        for i, line in enumerate(lines):
            text = line.text.raw
            if rule := notice_rule(text):
                if rule != "intentional_blank" or isolated_in_block(lines, i, i + 1):
                    rules[line.atom] = rule
            elif (len(lines) == 1 and line.zone != "body" and DRM.match(text)
                  and INSTITUTION.search(text)):
                rules[line.atom] = "drm_notice"
            if not DRM.match(text) and not text.casefold().startswith("this page "):
                continue
            for end in range(i + 2, min(i + 4, len(lines) + 1)):
                following = lines[end - 1]
                if DRM.match(text) and not METADATA_START.match(following.text.raw):
                    break
                combined = " ".join(row.text.raw for row in lines[i:end])
                if (rule := notice_rule(combined)) and (
                    rule != "intentional_blank" or isolated_in_block(lines, i, end)
                ):
                    rules.update((row.atom, rule) for row in lines[i:end])
    return rules


def audit(book_id, line, rule, hits, after=""):
    evidence = {"atom": line.atom, "bbox": list(line.box), "pages": sorted(hits), "zone": line.zone}
    return CleanAuditRecord(id=f"{book_id}:margin:{line.atom}", book_id=book_id, rule=rule,
                            page=line.page, before_text=line.text.raw, after_text=after,
                            evidence_json=json.dumps(evidence))


def in_title(line, titles):
    text = line.text.visible
    if outline_key(text) in titles:
        return True
    if span := spaced_section(text, whole=True):
        return chapter_label(span[0]) in titles.values()
    return False


def remove_labels(page, book_id, titles, body_size):
    logs, keep = [], []
    for line in page.lines:
        text = line.text.visible
        span = spaced_section(text)
        if not span or in_title(line, titles):
            keep.append(line)
            continue
        start, end = span.span()
        head = start == 0
        tail = end == len(text)
        near_top = line.box.y0 < 0.18 * page.height
        near_bottom = line.box.y1 > 0.82 * page.height
        at_edge = near_top and head or near_bottom and tail
        if head and tail:
            opening_title = near_top and any(
                line.box.y1 < other.box.y0 <= line.box.y1 + 4 * body_size
                and other.size >= 1.18 * body_size for other in page.lines
            )
            if line.zone == "body" or opening_title or line.text.refs:
                keep.append(line)
            else:
                logs.append(audit(book_id, line, "spaced_running_label", {page.number}))
            continue
        prefix = text[:start].rstrip()
        suffix = text[end:].lstrip()
        remaining = prefix if tail else suffix
        if (not at_edge or line.size > body_size + 0.6 or not STOP.search(remaining)
                or len(remaining.split()) < 3 or any(start < ref.offset < end for ref in line.text.refs)):
            keep.append(line)
            continue
        offset = 0 if tail else len(text) - len(suffix)
        refs = tuple(replace(ref, offset=ref.offset - offset) for ref in line.text.refs
                     if offset <= ref.offset <= offset + len(remaining))
        value = replace(line.text, raw=remaining, visible=remaining, refs=refs,
                        right_edges=line.text.right_edges[offset:offset + len(remaining)])
        logs.append(audit(book_id, line, "spaced_running_label", {page.number}, remaining))
        keep.append(replace(line, text=value, literal=""))
    page.lines = keep
    return logs


def strip_marginals(pages, book_id, outline):
    occurrences, observations, titles = defaultdict(set), defaultdict(list), defaultdict(dict)
    dynamic = set()
    for _, title, number in outline:
        titles[number][outline_key(title)] = chapter_label(title)

    def key(line):
        return line.zone, re.sub(r"\d+", "#", line.text.raw.casefold())

    body_size = dominant_size(line for page in pages for line in page.lines
                              if line.zone == "body" and not line.inset
                              and line.box.y0 < NOTE_ZONE_START * page.height)
    for page in pages:
        for line in page.lines:
            if line.zone != "body" and not in_title(line, titles[page.number]):
                occurrences[key(line)].add(page.number)
                if not line.text.refs and line.size <= body_size + 0.6:
                    normalized = line.zone, fingerprint(line.text.raw)
                    observations[normalized].append((line.baseline / page.height, line))
                    if any(token in normalized[1] for token in ("<url:", "<ip>", "<time>")):
                        dynamic.add(line.atom)
    repeated = vertical_hits(observations)
    logs, blank = [], set()
    for page in pages:
        original = page.lines
        rules = notice_lines(page)
        block_sizes = Counter(line.block for line in page.lines)
        for line in page.lines:
            label = line.text.raw
            if line.atom in rules or in_title(line, titles[page.number]):
                continue
            if (line.box.y0 > 0.88 * page.height and block_sizes[line.block] == 1
                    and (DOI.search(label) or "©" in label and YEAR.search(label))):
                rules[line.atom] = "publisher_copyright"
            elif line.zone != "body":
                if re.fullmatch(r"[0-9]{1,8}", label) or ROMAN.fullmatch(label):
                    rules[line.atom] = "page_number"
                elif line.atom in dynamic:
                    if line.atom in repeated:
                        rules[line.atom] = "watermark_fingerprint"
                elif line.atom in repeated or len(occurrences[key(line)]) >= 2:
                    rules[line.atom] = "running_header" if line.zone == "top" else "running_footer"
        # A detached note label or a hanging section number can touch a margin.
        near_notes = [line for line in page.lines if rules.get(line.atom) in {None, "page_number"}]
        for marker in (*bottom_note_labels(page, near_notes, body_size).values(),
                       *page_start_marks(near_notes, body_size)[1]):
            if rules.get(marker.atom) == "page_number":
                rules.pop(marker.atom)
        for label in page.lines:
            if label.zone != "top" or label.atom not in rules or not section_number(label.text.visible):
                continue
            if any(title.atom not in rules and len(title.text.visible) <= 160
                   and horizontal_heading_pair(label, title, body_size) for title in page.lines):
                rules.pop(label.atom)
        page.lines = [line for line in page.lines if line.atom not in rules]
        for line in original:
            if rule := rules.get(line.atom):
                hits = repeated.get(line.atom, occurrences[key(line)]) if rule in {
                    "running_header", "running_footer", "page_number", "watermark_fingerprint",
                } else {page.number}
                logs.append(audit(book_id, line, rule, hits))
        logs.extend(remove_labels(page, book_id, titles[page.number], body_size))
        page.cleaned_empty = bool(original and not page.lines)
        if page.cleaned_empty and "intentional_blank" in rules.values() and not (page.images or page.drawings):
            blank.add(page.number)
    return logs, blank
