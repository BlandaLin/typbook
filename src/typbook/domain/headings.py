"""Recognize section titles shared by import and export."""

import re

_REFERENCE_HEADINGS = re.compile(
    r"(?:(?:select(?:ed)?|annotated|general|primary|secondary)\s+)?"
    r"(?:bibliograph(?:y|ies)(?:\s+(?:of|for)\s+[^.!?。！？]+)?|"
    r"references(?:\s+(?:cited|and (?:bibliography|further reading)|for further reading))?|"
    r"works cited|literature cited|further reading|参考文献(?:[（(][^）)]+[）)])?)\s*[:：]?"
)


def is_reference_heading(text: str) -> bool:
    name = " ".join(text.casefold().split())
    words = name.rstrip(":：").split()
    return 0 < len(words) <= 12 and not words[-1].isdigit() and bool(_REFERENCE_HEADINGS.fullmatch(name))
