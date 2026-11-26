"""Chapter-local packing and the XML wire contract."""

import json
import re
from collections.abc import Iterable
from xml.etree import ElementTree as ET

from typbook.domain.errors import BatchAlignmentError
from typbook.domain.models import ParagraphRecord
from typbook.translator.prompts import BATCH_DRAFT_INSTRUCTIONS, BATCH_POLISH_INSTRUCTIONS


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
    parts = [BATCH_POLISH_INSTRUCTIONS if polish else BATCH_DRAFT_INSTRUCTIONS]
    local = [
        (t.term_src, t.term_tgt, t.local_context)
        for t in terms
        if t.approved
        and t.local_context.strip()
        and any(t.term_src in p.source_text for p in batch)
    ]
    if local:
        parts.append("语境限定词表 " + json.dumps(local, ensure_ascii=False))
    if anchor:
        parts.append("上一批末句（只读参考） " + anchor)
    return "\n".join([*parts, encode_batch(batch, polish=polish)])


def unfence(content):
    content = content.strip()
    match = re.fullmatch(r"```[\w-]*[ \t]*\r?\n(.*?)\r?\n[ \t]*```", content, re.DOTALL)
    return match[1].strip() if match else content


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
