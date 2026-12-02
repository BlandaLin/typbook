"""Chapter-local packing and translation response protocols."""

import json
import re
from collections.abc import Iterable
from xml.etree import ElementTree as ET

from typbook.domain.errors import BatchAlignmentError
from typbook.domain.models import ParagraphRecord, ParagraphRole
from typbook.translator.prompts import (
    BATCH_DRAFT_INSTRUCTIONS,
    BATCH_POLISH_REQUEST,
    SINGLE_DRAFT_INSTRUCTIONS,
    SINGLE_POLISH_INSTRUCTIONS,
)
from typbook.translator.terms import TermEvidence

_FENCE = re.compile(
    r"(?P<fence>`{3,}|~{3,})[^\r\n]*\r?\n(?P<body>.*?)^[ \t]*(?P=fence)[ \t]*$",
    re.DOTALL | re.MULTILINE,
)
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
ISOLATED_ROLES = {ParagraphRole.TABLE, ParagraphRole.VERSE}
_SENTENCE_SUFFIX = r"""(?:["'”’」』）】)\]]|[ \t]*\[\^[^\]\r\n]+\])*"""
_SENTENCE_END = re.compile(rf"[。！？…]+{_SENTENCE_SUFFIX}|[.!?]+{_SENTENCE_SUFFIX}(?=\s|$)")


def batches(
    paragraphs: Iterable[ParagraphRecord], max_batch_chars=2400, max_batch_items=8, *,
    polish=False, tm_matches=None,
):
    if min(max_batch_chars, max_batch_items) < 1:
        raise ValueError("Batch limits must be positive")
    batch = []
    size = 0
    for p in paragraphs:
        length = len(p.source_text) + (len(p.text_draft) if polish else 0)
        if tm_matches and (match := tm_matches.get(p.id)):
            length += len(match.target_text)
        if batch and (
            len(batch) >= max_batch_items
            or size + length > max_batch_chars
            or p.chapter_id != batch[-1].chapter_id
            or p.position != batch[-1].position + 1
            or p.role in ISOLATED_ROLES
            or batch[-1].role in ISOLATED_ROLES
        ):
            yield batch
            batch, size = [], 0
        batch.append(p)
        size += length
    if batch:
        yield batch


def last_sentence(text):
    text = text.strip()
    start = 0
    for punctuation in _SENTENCE_END.finditer(text):
        if punctuation.end() < len(text):
            start = punctuation.end()
    return text[start:].strip()


def encode_batch(batch, *, polish=False, tm_matches=None):
    """Serialize source and draft text through XML escaping, including IDs and roles."""
    nodes = []
    for p in batch:
        node = ET.Element("p", id=p.id, role=p.role.value)
        if polish:
            ET.SubElement(node, "src").text = p.source_text
            ET.SubElement(node, "draft").text = p.text_draft
        else:
            node.text = p.source_text
        if tm_matches and (match := tm_matches.get(p.id)):
            ET.SubElement(node, "tm", score=match.display_score).text = match.target_text
        nodes.append(ET.tostring(node, encoding="unicode"))
    return "\n".join(nodes)


def _prompt_context(sources, terms, anchor, english):
    parts = []
    local, variants = [], []
    approved = [term for term in terms if term.approved]
    if approved:
        evidence = TermEvidence(sources)
        for term in approved:
            spelling = evidence.match(term.term_src)
            if spelling is None:
                continue
            if spelling.lower() != term.term_src.lower():
                variants.append((spelling, term.term_src, term.term_tgt, term.local_context))
            elif term.local_context.strip():
                local.append((term.term_src, term.term_tgt, term.local_context))
    if local:
        parts.append(("Context-specific terms " if english else "语境限定词表 ") + json.dumps(local, ensure_ascii=False))
    if variants:
        parts.append(("Source spelling variants " if english else "原文拼写变体词表 ") + json.dumps(variants, ensure_ascii=False))
    if anchor:
        parts.append(("Previous sentence (context only) " if english else "上一批末句（只读参考） ") + anchor)
    return parts


def batch_prompt(batch, *, polish=False, terms=(), anchor=None, tm_matches=None, target_language="zh-Hans"):
    single = len(batch) == 1
    english = target_language == "en"
    if english:
        action = "Edit the draft against the source" if polish else "Translate the source"
        output = ("Return only the final English text, preserving paragraph breaks." if single
                  else "Return one p element per input id, in order. Escape &, < and > in its text.")
        parts = [f"{action}. {output}"]
    elif single:
        parts = [SINGLE_POLISH_INSTRUCTIONS if polish else SINGLE_DRAFT_INSTRUCTIONS]
    else:
        parts = [BATCH_POLISH_REQUEST if polish else BATCH_DRAFT_INSTRUCTIONS]
    parts.extend(_prompt_context((p.source_text for p in batch), terms, anchor, english))
    if single and english:
        parts.append(f"Register: {batch[0].role.value}")
    if single and batch[0].role == ParagraphRole.VERSE:
        parts.append("Keep every line and stanza break." if english else
                     "逐行处理，每行与原文一一对应。严格保留换行和空行，禁止合并或增删行。")
    has_memory = tm_matches and any(p.id in tm_matches for p in batch)
    if has_memory:
        parts.append("The tm element is a reference only. Follow the current source, notes and glossary."
                     if english else "tm 元素为历史参考译文。请依当前原文、注号和核定术语翻译，只输出当前译文。")
    if single and not polish and not has_memory:
        parts.append(("Source\n" if english else "原文\n") + batch[0].source_text)
    else:
        parts.append(encode_batch(batch, polish=polish, tm_matches=tm_matches))
    return "\n".join(parts)


def table_prompt(cells, *, drafts=None, polish=False, terms=(), anchor=None, target_language="zh-Hans"):
    english = target_language == "en"
    if english:
        action = "Edit each draft against its source." if polish and drafts else "Translate each cell."
        parts = [action + " Return one cell element with the original r and c for each coordinate. "
                 "Row 0 is the header and (-1, -1) is the caption. Escape &, < and > in cell text."]
    else:
        action = "校订每个表格单元格的译文。" if polish and drafts else "翻译每个表格单元格。"
        parts = [action + '只返回带原 r 和 c 坐标的 <cell r="行" c="列">译文</cell>，每个坐标恰好一次。'
                 'r="0" 是表头，r="-1" c="-1" 是表题。不要添加任何坐标。'
                 "元素内容里的 &、<、> 分别写为 &amp;、&lt;、&gt;。"]
    parts.extend(_prompt_context(cells.values(), terms, anchor, english))
    parts.append("Input cells" if english else "输入单元格")
    for (r, c), text in cells.items():
        node = ET.Element("cell", r=str(r), c=str(c))
        if polish and drafts is not None:
            ET.SubElement(node, "src").text = text
            ET.SubElement(node, "draft").text = drafts.get((r, c), "")
        else:
            node.text = text
        parts.append(ET.tostring(node, encoding="unicode"))
    return "\n".join(parts)


def strip_thinking(content: str) -> str:
    content = _THINK.sub("", content).strip()
    if content.lower().startswith("<think>"):
        return ""
    return content


def unfence(content):
    """Remove model reasoning before unwrapping the response's Markdown fence."""
    content = strip_thinking(content)
    match = _FENCE.match(content)
    return match["body"].strip() if match and match.end() == len(content) else content


def parse_single(content, paragraph_id=None):
    value = unfence(content)
    if not value:
        raise BatchAlignmentError("Empty single-paragraph translation")
    if paragraph_id is not None and re.match(r"<p(?=\s|>)", value):
        return parse_batch(value, [paragraph_id])[paragraph_id]
    return value


def parse_batch(content, requested_ids):
    ids = list(requested_ids)
    try:
        root = ET.fromstring("<batch>" + unfence(content) + "</batch>")
    except ET.ParseError as exc:
        raise BatchAlignmentError(f"Invalid batch XML: {exc}") from exc
    result = {}
    if (root.text or "").strip():
        raise BatchAlignmentError("Unexpected text before batch")
    for node in root:
        pid = node.get("id")
        value = (node.text or "").strip()
        if (
            node.tag != "p"
            or len(node)
            or not value
            or not pid
            or pid in result
            or (node.tail or "").strip()
        ):
            raise BatchAlignmentError("Unexpected, duplicate or empty paragraph in batch")
        result[pid] = value
    if not ids or len(result) != len(ids) or set(result) != set(ids):
        raise BatchAlignmentError(f"Expected IDs {ids}, received {list(result)}")
    return result


def parse_cells(content, requested):
    try:
        root = ET.fromstring("<table>" + unfence(content) + "</table>")
    except ET.ParseError as exc:
        raise BatchAlignmentError(f"Invalid table cell XML: {exc}") from exc
    result = {}
    expected = {(str(r), str(c)): (r, c) for r, c in requested}
    if (root.text or "").strip():
        raise BatchAlignmentError("Unexpected text before table cells")
    for node in root:
        coord = expected.get((node.get("r"), node.get("c")))
        value = (node.text or "").strip()
        if (
            node.tag != "cell" or len(node) or set(node.attrib) != {"r", "c"}
            or coord is None or coord in result or not value or (node.tail or "").strip()
        ):
            raise BatchAlignmentError("Unexpected, duplicate or empty table cell")
        result[coord] = value
    if set(result) != set(requested):
        raise BatchAlignmentError("Table response is missing required cell coordinates")
    return result
