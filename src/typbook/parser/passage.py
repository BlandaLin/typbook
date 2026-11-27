"""Store native passages and resolve text boundaries."""
import re
from dataclasses import dataclass

from typbook.domain.models import ParagraphRole
from typbook.parser.geometry import Line, section_number
from typbook.parser.text import NOTE, NoteRef, join_text

STOP = re.compile(r"""[.!?。！？…]["'”’»）)」』】\]]*(?:\[\^[^\]]+\])*$""")
JOIN_PUNCTUATION = ",;.)]，；。）；］】！？"
NOTE_ROLES = {ParagraphRole.FOOTNOTE, ParagraphRole.ENDNOTE}
TEXT_ROLES = {ParagraphRole.BODY, ParagraphRole.BLOCKQUOTE}


def page_follows(previous, current, transparent=()):
    return current > previous and all(page in transparent for page in range(previous + 1, current))


def inline_gap(prev, line):
    gap = line.box.x0 - prev.box.x1
    same_style = prev.family == line.family or (prev.block == line.block and prev.emphasized != line.emphasized)
    if (prev.page == line.page and same_style and abs(prev.size - line.size) <= 0.6
            and abs(prev.baseline - line.baseline) <= 0.15 * line.size
            and -0.2 * line.size <= gap <= 0.6 * line.size and prev.zone == line.zone
            and prev.inset == line.inset and prev.box.x0 < line.box.x0):
        return line.box.x0 - prev.text.right_edges[-1] if prev.text.right_edges else gap
    return None


def breaks(prev, line, left, profile):
    if inline_gap(prev, line) is not None:
        return False
    step = line.baseline - prev.baseline
    gap = line.box.y0 - prev.box.y1
    same_block = prev.page == line.page and prev.block == line.block
    if ((line.family != prev.family and not (same_block and line.emphasized != prev.emphasized))
            or abs(line.size - prev.size) > 0.6
            or min(line.box.x1, prev.box.x1) <= max(line.box.x0, prev.box.x0)
            or step < 0.3 * prev.size or (prev.zone != line.zone and not same_block)):
        return True
    leading = profile.leading.get((prev.family, prev.size), 0)
    return (gap > 0.7 * prev.size and step > leading + 0.15 * prev.size
            or line.box.x0 - left > 0.8 * prev.size and abs(prev.box.x0 - left) <= 2)


@dataclass
class Passage:
    role: ParagraphRole
    lines: list[Line]
    text: str
    refs: list[NoteRef]
    chapter: str = ""
    asset_sha256: str | None = None
    meta_json: str | None = None

    def append(self, other):
        separator = None
        if self.lines:
            tail, head = self.lines[-1], other.lines[0]
            if self.role == ParagraphRole.HEADING_3 and section_number(tail.text.visible):
                separator = " "
            elif other.text and other.text[0] in JOIN_PUNCTUATION:
                separator = ""
            elif (gap := inline_gap(tail, head)) is not None:
                spaced = tail.text.ends_space or head.text.starts_space or gap > max(1, 0.12 * head.size)
                separator = " " if spaced else ""
        self.text, self.refs = join_text(self.text, self.refs, other.text, other.refs,
                                        separator=separator)
        self.lines.extend(other.lines)


def passage(role, lines):
    result = Passage(role, [], "", [])
    for line in lines:
        text, refs = line.text.visible, list(line.text.refs)
        if not result.lines and role in NOTE_ROLES and refs and refs[0].offset == 0:
            label = NOTE.match(line.text.raw)
            if label and refs[0].label == label[0].strip():
                text, refs = join_text(refs[0].label, (), text, refs[1:])
        result.append(Passage(role, [line], text, refs))
    return result
