"""Text signals and Markdown-safe literal editing for terminology consistency."""

import re
from collections import Counter
from collections.abc import Collection
from itertools import combinations

from typbook.translator.terms import normalize_term

_HAN = "\u3400-\u4dbf\u4e00-\u9fff"
_HAN_RUN = re.compile(rf"[{_HAN}]+")
_BINDING = re.compile(
    rf"(?P<target>[{_HAN}·]{{2,24}})(?:\*{{1,3}}|_{{1,3}})?[ \t]*"
    r"(?:（([^（）\r\n]+)）|\(([^()\r\n]+)\)|［([^［］\r\n]+)］|\[([^\[\]\r\n]+)\])"
)
_BOUNDARY = re.compile(
    r"(?:例如|比如|所谓|包括|引用|称为|提到|提及|会见|见到|遇到|反对|支持|加入|以及|就是)[的了]?"
)
_PARTICLES = "的了着过也都很又仍就才在与和及将把被由对向跟给让使并而但或是为则之于"
_COMMON = frozenset({
    "一个", "一些", "一种", "什么", "他们", "我们", "其中", "其实", "但是", "以及", "可以", "可能",
    "因此", "如果", "已经", "当时", "或者", "所以", "没有", "然后", "现在", "因为", "这些", "那些",
    "这个", "那个", "之后", "之前", "这样", "那样", "自己", "认为", "表示", "开始", "进行",
})
_MARKUP = re.compile(
    r"^[ \t]{0,3}(?P<fence>\x60{3,}|~{3,})[^\r\n]*\r?\n"
    r"(?s:.*?)(?:^[ \t]{0,3}(?P=fence)[\x60~]*[ \t]*(?=\r?$)|\Z)"
    r"|(?P<ticks>\x60+)(?!\x60)[^\r\n]*?(?<!\x60)(?P=ticks)(?!\x60)"
    r"|\[\^[^\[\]\r\n]+\]|\]\((?:\\.|[^()\r\n]|\([^()\r\n]*\))*\)"
    r"|\]\[[^\]\r\n]*\]|^[ \t]{0,3}\[[^\]\r\n]+\]:[^\r\n]*"
    r"|(?P<shortcut>\[[^\[\]\r\n]+\](?:\[\]|(?![\[(])))"
    r"|<!--(?s:.*?)-->|</?[A-Za-z][^>\r\n]*>|(?:[A-Za-z][A-Za-z0-9+.-]*://|www\.)[^\s<>\]\)]+"
    r"|^[ \t]{0,3}(?:(?P<rule>[-*_])(?:[ \t]*(?P=rule)){2,}|=+|-+)[ \t]*(?=\r?$)"
    r"|\\[^\r\n]|[*_~|\[\]<>\x60]|!(?=\[)|^[ \t]{0,3}(?:#{1,6}|>|[-+]|[0-9]{1,9}[.)])(?=[ \t])",
    re.MULTILINE,
)


def visible_text(text: str) -> str:
    """Omit Markdown metadata, keeping ordinary emphasis and binding delimiters."""
    return _MARKUP.sub(
        lambda match: match[0] if match["shortcut"] or match[0] in {"*", "_", "[", "]"} else " ", text,
    )


def bindings(text: str) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for match in _BINDING.finditer(text):
        target = _BOUNDARY.split(match["target"])[-1]
        source = next(value for value in match.groups()[1:] if value is not None).strip()
        if len(target) >= 2 and target not in _COMMON and any(char.isalpha() for char in source):
            result.setdefault(normalize_term(source), set()).add(target)
    return result


def term_pattern(term: str) -> re.Pattern[str]:
    """Match normalized source terms or literal target variants at Latin word boundaries."""
    if not term:
        return re.compile(r"(?!)")
    word = r"[A-Za-z0-9_\u00c0-\u024f]"
    left = rf"(?<!{word})" if re.fullmatch(word, term[0]) else ""
    right = rf"(?!{word})" if re.fullmatch(word, term[-1]) else ""
    return re.compile(left + re.escape(term) + right)


def distinct(left: str, right: str) -> bool:
    """Avoid treating nested labels or small changes to their surrounding context as a split."""
    if len(left) > len(right):
        left, right = right, left
    if left in right:
        return False
    shared = max(2, (3 * len(left) + 4) // 5)
    return not any(left[i:i + shared] in right for i in range(len(left) - shared + 1))


def _ngrams(text: str) -> set[str]:
    return {
        label for run in _HAN_RUN.findall(text)
        for start in range(len(run)) for size in range(2, min(8, len(run) - start) + 1)
        if (label := run[start:start + size]).strip(_PARTICLES) == label and label not in _COMMON
    }


def cooccurring_labels(chapters: dict[int, list[str]], controls: Collection[str]) -> tuple[str, ...]:
    """Require local repetition, zero control hits and one clear label per supporting chapter."""
    if len(chapters) < 2 or len(controls) < 2:
        return ()
    control_text = "\n".join(controls)
    candidates = set()
    for texts in chapters.values():
        unique_texts = set(texts)
        if len(unique_texts) < 2:
            continue
        counts = Counter(label for text in unique_texts for label in _ngrams(text))
        ranked = sorted(
            (label for label, count in counts.items() if 5 * count >= 4 * len(unique_texts)),
            key=lambda label: (-len(label), label),
        )
        strongest = []
        for label in ranked:
            if label not in control_text and not any(label in other for other in strongest):
                strongest.append(label)
        if len(strongest) == 1:
            candidates.add(strongest[0])
    labels = tuple(sorted(candidates))
    if len(labels) < 2 or any(not distinct(a, b) for a, b in combinations(labels, 2)):
        return ()
    if any(sum(any(label in text for text in texts) for label in labels) > 1 for texts in chapters.values()):
        return ()
    return labels


def replacement_pattern(variants: Collection[str], canonical: str) -> re.Pattern[str]:
    terms = sorted({*variants, canonical}, key=lambda term: (-len(term), term))
    return re.compile("|".join(term_pattern(term).pattern for term in terms))


def replace_text(text: str, pattern: re.Pattern[str], canonical: str) -> tuple[str, int]:
    changes = 0

    def substitute(match: re.Match[str]) -> str:
        nonlocal changes
        changes += match[0] != canonical
        return canonical

    parts = []
    start = 0
    markers = [m for m in _MARKUP.finditer(text)]
    for marker in markers:
        parts.extend((pattern.sub(substitute, text[start:marker.start()]), marker[0]))
        start = marker.end()
    parts.append(pattern.sub(substitute, text[start:]))
    updated = "".join(parts)
    if changes and [m[0] for m in _MARKUP.finditer(updated)] != [m[0] for m in markers]:
        raise ValueError("The replacement would change Markdown markers or protected text")
    return updated, changes
