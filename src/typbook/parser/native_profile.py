"""Summarize native typography after precleaning."""

from collections import Counter, defaultdict
from dataclasses import dataclass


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
