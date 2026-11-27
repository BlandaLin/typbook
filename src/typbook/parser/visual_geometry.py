"""Conservative evidence for native grids, illustrations and text frames."""

from collections import defaultdict
from inspect import signature
from itertools import pairwise

import pymupdf

from typbook.domain.tables import TableGrid
from typbook.parser.text import cjk


def covers(rect, box, *, threshold=0.85):
    area = box.get_area()
    return area > 0 and (rect & box).get_area() >= threshold * area


def prose_lines(lines, rect):
    return [
        box for box, text in lines if covers(rect, box)
        and (len(text.split()) >= 4 and sum(c.isalpha() for c in text) >= 19
             or sum(cjk(c) and c.isalpha() for c in text) >= 10)
    ]


def drawing_edges(drawings):
    for path in drawings:
        for item in path["items"]:
            if item[0] == "re":
                rect = item[1]
                yield rect.tl, rect.tr
                yield rect.bl, rect.br
                yield rect.tl, rect.bl
                yield rect.tr, rect.br
            elif item[0] == "l":
                yield item[1], item[2]


def grid_axes(edges, rect):
    horizontal, vertical = defaultdict(list), defaultdict(list)
    for first, last in edges:
        if abs(first.y - last.y) <= 0.7 and rect.y0 - 3 <= first.y <= rect.y1 + 3:
            start, end = sorted((first.x, last.x))
            horizontal[round(first.y / 2)].append((max(rect.x0, start), min(rect.x1, end)))
        elif abs(first.x - last.x) <= 0.7 and rect.x0 - 3 <= first.x <= rect.x1 + 3:
            start, end = sorted((first.y, last.y))
            vertical[round(first.x / 2)].append((max(rect.y0, start), min(rect.y1, end)))

    def count(groups, required):
        supported = 0
        for intervals in groups.values():
            right = span = 0
            for start, end in sorted(intervals):
                if end > max(start, right):
                    span += end - max(start, right)
                    right = end
            supported += span >= required
        return supported

    return count(horizontal, 0.35 * rect.width) >= 3 and count(vertical, 0.35 * rect.height) >= 3


def regular_grid(table, values):
    if not (2 <= table.col_count <= 8 and len(values) == table.row_count):
        return None
    if any(len(row) != table.col_count or None in row for row in values):
        return None
    if any(len(row.cells) != table.col_count or None in row.cells for row in table.rows):
        return None
    for row in table.rows[1:]:
        if any(abs(first[0] - cell[0]) > 3 or abs(first[2] - cell[2]) > 3
               for first, cell in zip(table.rows[0].cells, row.cells, strict=True)):
            return None
    trimmed = [[value.strip() for value in row] for row in values]
    populated = [value for row in trimmed for value in row if value]
    if (len(populated) < 0.55 * (table.row_count * table.col_count)
            or sum("\ufffd" in value or value.count("\n") > 6 for value in populated)
            > 0.15 * len(populated)):
        return None
    return TableGrid.from_mapping({"headers": trimmed[0], "rows": trimmed[1:], "caption": ""})


def table_regions(page, drawings):
    edges = list(drawing_edges(drawings))
    if not grid_axes(edges, page.rect):
        # A small table need not span one third of the physical page.
        axes = [
            len({round(p[i] / 2) for p, q in edges
                 if abs(p[i] - q[i]) <= 0.7 and abs(p[1-i] - q[1-i]) >= 12})
            for i in (0, 1)
        ]
        if min(axes) < 3:
            return []
    parameters = signature(pymupdf.table.find_tables).parameters
    options = {"paths": drawings} if "paths" in parameters else {}
    if "use_layout" in parameters:
        options["use_layout"] = False
    regions = []
    for table in page.find_tables(**options).tables:
        rect = pymupdf.Rect(table.bbox) & page.rect
        if (table.row_count < 2 or table.col_count < 2 or min(rect.width, rect.height) < 14
                or not grid_axes(edges, rect)):
            continue
        values = table.extract()
        cells_per_row = [sum(bool(cell and cell.strip()) for cell in row) for row in values]
        if sum(cells_per_row) < 4 or sum(count > 0 for count in cells_per_row) < 2:
            continue
        regions.append((rect, regular_grid(table, values)))
    return regions


def drawing_clusters(page, drawings):
    if cluster := getattr(page, "cluster_drawings", None):
        return cluster(drawings=drawings)
    regions = []
    for path in drawings:
        rect = pymupdf.Rect(path["rect"])
        for previous in regions[:]:
            if (rect + (-3, -3, 3, 3)).intersects(previous + (-0.1, -0.1, 0.1, 0.1)):
                rect |= previous
                regions.remove(previous)
        regions.append(rect)
    return regions


def visual_path_features(paths, rect):
    diagonals = curves = colored_shapes = frames = 0
    for path in paths:
        bounds = path["rect"]
        pale_fill = path["fill"] and min(path["fill"]) >= 0.72
        if path["fill"] and not pale_fill and not covers(bounds, rect):
            colored_shapes += int(bounds.get_area() >= 20)
        for item in path["items"]:
            if item[0] in {"c", "qu"}:
                curves += 1
            elif item[0] == "l":
                first, last = item[1:]
                diagonals += abs(first.x - last.x) >= 2 and abs(first.y - last.y) >= 2
            elif item[0] == "re" and covers(item[1], rect, threshold=0.85):
                frames += int(bool(pale_fill or path["type"] == "s"))
    return diagonals, curves, colored_shapes, frames


def aligned_bar_series(paths, rect):
    """A monochrome series needs narrow, separated rectangles on a common baseline."""
    rectangles = {tuple(item[1]) for path in paths for item in path["items"] if item[0] == "re"}
    for vertical in (True, False):
        buckets = defaultdict(list)
        cross = rect.width if vertical else rect.height
        length = rect.height if vertical else rect.width
        for x0, y0, x1, y1 in rectangles:
            start, end, low, high = (x0, x1, y0, y1) if vertical else (y0, y1, x0, x1)
            if 4 <= end - start <= 0.30 * cross and 8 <= high - low <= length:
                for baseline in (low, high):
                    buckets[round(baseline / 3)].append((start, end, high - low))
        for bars in buckets.values():
            if len(bars) < 3:
                continue
            bars.sort()
            lengths = [bar[2] for bar in bars]
            if (all(a[1] <= b[0] + 1 for a, b in pairwise(bars))
                    and max(lengths) - min(lengths) >= max(10, 0.12 * length)):
                return True
    return False


def drawing_regions(page, drawings, text, exclusions):
    vectors, callouts = [], []
    for cluster in drawing_clusters(page, drawings):
        rect = cluster & page.rect
        ratio = rect.get_area() / page.rect.get_area()
        if (not 0.01 <= ratio < 0.85 or min(rect.width, rect.height) < 14
                or max(rect.width, rect.height) > 12 * min(rect.width, rect.height)
                or any(covers(exclusion, rect, threshold=0.60)
                       or covers(rect, exclusion, threshold=0.60) for exclusion in exclusions)):
            continue
        padded = rect + (-1, -1, 1, 1)
        paths = [path for path in drawings if padded.contains(path["rect"])]
        diagonal, curves, colored, frames = visual_path_features(paths, rect)
        prose = prose_lines(text, rect)
        outer_edges = set()
        for first, last in drawing_edges(paths):
            if abs(first.y-last.y) < 0.7 and abs(first.x-last.x) >= 0.95 * rect.width:
                outer_edges.update(("top",) if abs(first.y-rect.y0) < 1 else
                                   ("bottom",) if abs(first.y-rect.y1) < 1 else ())
            elif abs(first.x-last.x) < 0.7 and abs(first.y-last.y) >= 0.95 * rect.height:
                outer_edges.update(("left",) if abs(first.x-rect.x0) < 1 else
                                   ("right",) if abs(first.x-rect.x1) < 1 else ())
        if len(prose) >= 2 and diagonal + curves < 2 and colored < 2 and (
            frames or len(outer_edges) == 4
        ) and sum(box.width for box in prose) >= 0.8 * rect.width:
            callouts.append(rect)
        elif (ratio >= 0.02 and len(prose) < 2
              and (diagonal >= 3 or curves >= 2 or colored >= 3
                   or len(outer_edges) >= 2 and (
                       diagonal >= 2 or aligned_bar_series(paths, rect)
                   ))):
            vectors.append(padded & page.rect)
    return vectors, callouts
