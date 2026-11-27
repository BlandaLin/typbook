"""Summarize native typography and remove repeated page furniture."""

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from typbook.domain.models import CleanAuditRecord
from typbook.parser.geometry import (
    NOTE_ZONE_START,
    ROMAN,
    bottom_note_labels,
    horizontal_heading_pair,
    page_start_marks,
    section_number,
)

DOI = re.compile(r"\b(?:doi:\s*10\.|doi\.org/10\.)", re.IGNORECASE)
YEAR = re.compile(r"\b[0-9]{4}\b")


@dataclass
class Profile:
    size: float
    left: int
    right: int
    leading: dict
    heading_sizes: list[float]


def dominant_size(lines):
    sizes = Counter()
    for line in lines:
        for (size, _), weight in line.styles.items():
            sizes[size] += weight
    return sizes.most_common(1)[0][0] if sizes else 11


def strip_marginals(pages, book_id):
    occurrences = defaultdict(set)

    def key(line):
        return line.zone, re.sub(r"\d+", "#", line.text.raw.casefold())

    for page in pages:
        for line in page.lines:
            if line.zone != "body":
                occurrences[key(line)].add(page.number)

    body_size = dominant_size(line for page in pages for line in page.lines
                              if line.zone == "body" and not line.inset
                              and line.box.y0 < NOTE_ZONE_START * page.height)
    logs = []
    for page in pages:
        block_sizes = Counter(line.block for line in page.lines)
        rules = {}
        for line in page.lines:
            label = line.text.raw
            if (line.box.y0 > 0.88 * page.height and block_sizes[line.block] == 1
                    and (DOI.search(label) or "©" in label and YEAR.search(label))):
                rules[line.atom] = "publisher_copyright"
            elif line.zone != "body":
                if re.fullmatch(r"[0-9]{1,8}", label) or ROMAN.fullmatch(label):
                    rules[line.atom] = "page_number"
                elif len(occurrences[key(line)]) >= 2:
                    rules[line.atom] = "running_header" if line.zone == "top" else "running_footer"
        # A detached note number near the edge can meet the page-number rule too.
        near_notes = [line for line in page.lines if rules.get(line.atom) in {None, "page_number"}]
        for marker in bottom_note_labels(page, near_notes, body_size).values():
            if rules.get(marker.atom) == "page_number":
                rules.pop(marker.atom)
        for marker in page_start_marks(near_notes, body_size)[1]:
            if rules.get(marker.atom) == "page_number":
                rules.pop(marker.atom)
        # A hanging section number can touch the top band on a page-opening heading.
        for label in page.lines:
            if label.zone != "top" or label.atom not in rules or not section_number(label.text.visible):
                continue
            if any(title.atom not in rules and len(title.text.visible) <= 160
                   and horizontal_heading_pair(label, title, body_size) for title in page.lines):
                rules.pop(label.atom)
        keep = []
        for line in page.lines:
            rule = rules.get(line.atom)
            if rule is None:
                keep.append(line)
                continue
            hits = {page.number} if rule == "publisher_copyright" else occurrences[key(line)]
            evidence = {"atom": line.atom, "bbox": list(line.box), "pages": sorted(hits), "zone": line.zone}
            logs.append(CleanAuditRecord(id=f"{book_id}:margin:{line.atom}", book_id=book_id,
                                         rule=rule, page=page.number, before_text=line.text.raw, after_text="",
                                         evidence_json=json.dumps(evidence)))
        page.lines = keep
    return logs


def build_profile(pages):
    lines = [line for page in pages for line in page.lines]
    samples = [line for line in lines if line.zone == "body" and not line.inset] or lines
    size = dominant_size(samples)
    left, right = Counter(), Counter()
    for line in samples:
        if abs(line.size - size) <= 0.6:
            weight = len(line.text.visible.strip())
            left[round(line.box.x0)] += weight
            right[round(line.box.x1)] += weight
    distances = defaultdict(Counter)
    observations = defaultdict(Counter)
    for page in pages:
        prev = None
        for line in sorted(page.lines, key=lambda x: (x.box.y0, x.box.x0)):
            if prev and prev.family == line.family and abs(prev.size - line.size) <= 0.6:
                step = line.baseline - prev.baseline
                if (min(prev.box.x1, line.box.x1) > max(prev.box.x0, line.box.x0)
                        and 0.9 * line.size <= step <= 2.2 * line.size):
                    distances[line.family, line.size][round(step)] += len(line.text.visible)
                    observations[line.family, line.size][round(step)] += 1
            prev = line
    leading = {}
    for style, hist in distances.items():
        for step, _ in hist.most_common():
            if observations[style][step] >= 3:
                leading[style] = step
                break
    headings = sorted({line.size for line in lines if line.size >= 1.18 * size
                       and not line.inset and len(line.text.raw) <= 160
                       and any(char.isalnum() for char in line.text.raw)}, reverse=True)
    return Profile(size, left.most_common(1)[0][0] if left else 0,
                   right.most_common(1)[0][0] if right else 0, leading, headings)
