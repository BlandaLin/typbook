"""Chapter-local packing and translation response protocols."""

import json
import re
from collections.abc import Iterable
from xml.etree import ElementTree as ET

from typbook.domain.errors import BatchAlignmentError
from typbook.domain.models import ParagraphRecord
from typbook.translator.prompts import (
    BATCH_DRAFT_INSTRUCTIONS,
    BATCH_POLISH_INSTRUCTIONS,
    SINGLE_DRAFT_INSTRUCTIONS,
    SINGLE_POLISH_INSTRUCTIONS,
)
from typbook.translator.terms import TermEvidence

_FENCE = re.compile(
    r"(?P<fence>`{3,}|~{3,})[^\r\n]*\r?\n(?P<body>.*?)^[ \t]*(?P=fence)[ \t]*$",
    re.DOTALL | re.MULTILINE,
)
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def batches(
    paragraphs: Iterable[ParagraphRecord], max_batch_chars=2400, max_batch_items=8, *, polish=False
):
    if min(max_batch_chars, max_batch_items) < 1:
        raise ValueError("Batch limits must be positive")
    batch = []
    size = 0
    for p in paragraphs:
        length = len(p.source_text) + (len(p.text_draft) if polish else 0)
        if batch and (
            len(batch) >= max_batch_items
            or size + length > max_batch_chars
            or p.chapter_id != batch[-1].chapter_id
            or p.position != batch[-1].position + 1
        ):
            yield batch
            batch, size = [], 0
        batch.append(p)
        size += length
    if batch:
        yield batch


def encode_batch(batch, *, polish=False):
    """Serialize source and draft text through XML escaping, including IDs and roles."""
    nodes = []
    for p in batch:
        node = ET.Element("p", id=p.id, role=p.role.value)
        if polish:
            ET.SubElement(node, "src").text = p.source_text
            ET.SubElement(node, "draft").text = p.text_draft
        else:
            node.text = p.source_text
        nodes.append(ET.tostring(node, encoding="unicode"))
    return "\n".join(nodes)


def batch_prompt(batch, *, polish=False, terms=(), anchor=None):
    single = len(batch) == 1
    if single:
        parts = [SINGLE_POLISH_INSTRUCTIONS if polish else SINGLE_DRAFT_INSTRUCTIONS]
    else:
        parts = [BATCH_POLISH_INSTRUCTIONS if polish else BATCH_DRAFT_INSTRUCTIONS]
    local, variants = [], []
    approved = [term for term in terms if term.approved]
    if approved:
        evidence = TermEvidence(p.source_text for p in batch)
        for term in approved:
            spelling = evidence.match(term.term_src)
            if spelling is None:
                continue
            if spelling.lower() != term.term_src.lower():
                variants.append((spelling, term.term_src, term.term_tgt, term.local_context))
            elif term.local_context.strip():
                local.append((term.term_src, term.term_tgt, term.local_context))
    if local:
        parts.append("语境限定词表 " + json.dumps(local, ensure_ascii=False))
    if variants:
        parts.append("原文拼写变体词表 " + json.dumps(variants, ensure_ascii=False))
    if anchor:
        parts.append("上一批末句（只读参考） " + anchor)
    if single:
        paragraph = batch[0]
        parts.append("原文\n" + paragraph.source_text)
        if polish:
            parts.append("初译\n" + paragraph.text_draft)
    else:
        parts.append(encode_batch(batch, polish=polish))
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


def parse_single(content):
    value = unfence(content)
    if not value:
        raise BatchAlignmentError("Empty single-paragraph translation")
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
