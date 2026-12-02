"""Order-sensitive Chinese typography with reversible protected spans."""

import json
import re

from typbook.domain.languages import language_key
from typbook.domain.models import CleanAuditRecord

HAN = r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]"
CONTEXT = re.compile(HAN + r"|[，。；：？！「」『』“”‘’（）……、]")
WORD = r"[A-Za-z]+(?:['’\-][A-Za-z]+)*"
LATIN_PHRASE = re.compile(WORD + r"(?:[ \t]+" + WORD + r")*")
PROTECTED = re.compile(
    r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|<sup\b[^>]*>.*?</sup>"
    r"|\[\^[^\]\r\n]+\]"  # Canonical [^12], [^*], [^†] and existing Markdown labels.
    r"|\[(?:注\s*)?\d+(?:[-–, ]\d+)*\]"
    r"|【注\s*\d+】|[⁰¹²³⁴⁵⁶⁷⁸⁹①-⑳]+"
    r"|[+−-]?\d+(?:[,.]\d+)*(?:[-–—][+−-]?\d+(?:\.\d+)?)?",
    re.IGNORECASE,
)
PUNCT = str.maketrans(",;:?!()", "，；：？！（）")


def _near_chinese(text, start, end):
    left, right = start - 1, end
    while left >= 0 and text[left].isspace():
        left -= 1
    while right < len(text) and text[right].isspace():
        right += 1
    return bool((left >= 0 and CONTEXT.match(text, left)) or CONTEXT.match(text, right))


def _punctuation(value):
    # An ASCII parenthesis beside Chinese prose also determines its matching partner.
    changes = {}
    stack = []
    for match in re.finditer(r"[,;:?!()]+", value):
        if _near_chinese(value, *match.span()):
            changes.update((i, value[i].translate(PUNCT)) for i in range(*match.span()))
    for i, ch in enumerate(value):
        if ch == "(":
            stack.append(i)
        elif ch == ")" and stack:
            start = stack.pop()
            if i in changes or start in changes:
                changes[start], changes[i] = "（", "）"
    return "".join(changes.get(i, ch) for i, ch in enumerate(value))


def _quotes(text, outer, inner):
    stack = []
    result = []
    opening = "「『“‘"
    closing = "」』”’"
    for i, ch in enumerate(text):
        if ch in opening:
            opens = True
        elif ch in closing:
            opens = False
        elif ch in "\"'" and (_near_chinese(text, i, i + 1) or (stack and stack[-1] == ch)):
            opens = not stack or stack[-1] != ch
        else:
            result.append(ch)
            continue
        if opens:
            result.append((inner if len(stack) % 2 else outer)[0])
            stack.append(ch)
        else:
            if stack:
                stack.pop()
            result.append((inner if len(stack) % 2 else outer)[1])
    return "".join(result)


def postclean(text, *, target_language="zh-Hans", book_id="standalone", paragraph_id=None,
              page=None, stage=None):
    target = language_key(target_language, target=True)
    if target == "en":
        return text, []
    marker = "\ufdd0"
    while marker in text:
        marker += "\ufdd0"
    spans = []

    def protect(match):
        value = match[0]
        tail = ""
        if value.lower().startswith(("https://", "http://")):
            core = value
            while core.endswith(")") and core.count(")") > core.count("("):
                core = core[:-1]
            value, tail = core, value[len(core) :]
        spans.append(value)
        return f"{marker}{len(spans) - 1}\ufdd1{tail}"

    token = re.compile(re.escape(marker) + r"(\d+)\ufdd1")

    def restore(value):
        return token.sub(lambda m: spans[int(m[1])], value)

    # Match structured spans first, even after a Latin word such as “see https://…”.
    masked = LATIN_PHRASE.sub(protect, PROTECTED.sub(protect, text))
    events = []

    def apply(rule, replacement):
        nonlocal masked
        updated = replacement(masked)
        if updated != masked:
            events.append(
                CleanAuditRecord(
                    book_id=book_id,
                    page=page,
                    rule=rule,
                    before_text=restore(masked),
                    after_text=restore(updated),
                    evidence_json=json.dumps(
                        {"paragraph_id": paragraph_id, "stage": stage}, ensure_ascii=False
                    ),
                )
            )
            masked = updated

    def in_context(value, pattern, replace):
        return re.sub(
            pattern, lambda m: replace(m[0]) if _near_chinese(value, *m.span()) else m[0], value
        )

    if re.search(HAN, masked):
        apply("ellipsis", lambda v: in_context(v, r"(?<!\.)(?:\.{6}|\.{3})(?!\.)", lambda _: "……"))
        apply("punctuation", _punctuation)
        outer, inner = ("「」", "『』") if target == "zh-Hant" else ("“”", "‘’")
        apply("quotes", lambda v: _quotes(v, outer, inner))
        apply("han_spaces", lambda v: re.sub(f"(?<={HAN}) +(?={HAN})", "", v))
    return restore(masked), events
