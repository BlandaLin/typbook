"""Recognize native PDF headings and document sections."""
import re
import unicodedata

from typbook.domain.headings import is_reference_heading
from typbook.domain.models import ParagraphRole
from typbook.parser.geometry import ROMAN, horizontal_heading_pair, section_number
from typbook.parser.passage import STOP
from typbook.parser.text import DIVIDER, NOTE

OUTLINE_LABEL = re.compile(
    r"^(part|chapter)\s+([0-9]+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten)\b"
    r"\s*[:：.\-–—]?", re.IGNORECASE,
)
NOTES = {"notes", "endnotes", "end notes"}
INDEX_HEADINGS = {"index", "subject index", "name index", "general index", "索引"}
SECTION_ENDS = INDEX_HEADINGS | {"acknowledgments", "appendix"}
FRONT_MATTER = {
    "cover", "front cover", "half title", "title page", "copyright", "copyright page",
    "contents", "table of contents", "封面", "扉页", "版权页", "目录",
}
CHAPTER_LABEL = re.compile(
    r"^(chapter|appendix)\s+([0-9]{1,4}|[ivxlcdm]+|[a-z]|one|two|three|four|five|six|seven|eight|nine|ten)\b",
    re.IGNORECASE,
)
SPACED_SECTION = re.compile(
    r"(?<!\w)(?P<name>C\s+H\s+A\s+P\s+T\s+E\s+R|A\s+P\s+P\s+E\s+N\s+D\s+I\s+X)"
    r"\s+(?P<number>[0-9]{1,4}|[IVXLCDM]+|[A-Z])\b",
)
HEADING_PUNCTUATION = set(" -–—‐.,:;!?()[]'’‘“”\"/&+")


def key(text):
    return " ".join(text.casefold().split())


def outline_key(text):
    name = key(text.rstrip(" *†‡§").replace("’", "'").replace(":", " ").replace("：", " "))
    return OUTLINE_LABEL.sub(r"\1 \2 ", name).strip()


def spaced_section(text, *, whole=False):
    return SPACED_SECTION.fullmatch(text) if whole else SPACED_SECTION.search(text)


def chapter_label(text):
    if (spaced := spaced_section(text)) and spaced.start() == 0:
        text = "".join(spaced["name"].split()) + " " + text[spaced.start("number"):]
    match = CHAPTER_LABEL.match(text)
    return (match[1].casefold(), match[2].casefold()) if match else None


def uppercase_heading(text):
    if not 4 <= len(text) <= 90 or text.rstrip("'’”\")]}").endswith("."):
        return False
    if chapter_label(text) or ROMAN.fullmatch(text):
        return False
    label = NOTE.match(text)
    if label and len(label[1] or label[2] or "") < 4:
        return False
    letters = [char for char in text if char.isalpha()]
    if not letters or not all(char.isupper() and "LATIN" in unicodedata.name(char, "") for char in letters):
        return False
    if not all(char.isalpha() or char.isdecimal() or char in HEADING_PUNCTUATION for char in text):
        return False
    # Short runs of capital letters are indistinguishable from initialisms.
    words = re.findall(r"(?<!\w)[^\W\d_]+(?!\w)", text)
    if not words:
        return False
    if len(words) > 1:
        return any(len(word) > 1 for word in words)
    return len(words[0]) >= 6 and any(
        char in "AEIOUY" for char in unicodedata.normalize("NFD", words[0])
    )


def section_heading(text):
    name = key(text).rstrip(":：")
    return name in NOTES or name in SECTION_ENDS or is_reference_heading(name)


def isolated_label(line):
    text = line.text.visible
    return section_number(text) or section_heading(text) or bool(DIVIDER.fullmatch(text))


def outline_groups(groups, toc):
    """A printed TOC title can occupy part of a block or span adjacent blocks."""
    if not toc:
        yield from groups
        return
    rows = [(index, line) for index, group in enumerate(groups) for line in group]
    pending = []
    i = 0
    while i < len(rows):
        index, first = rows[i]
        name = ""
        end = i
        for j in range(i, min(i + 6, len(rows))):
            line = rows[j][1]
            if line.inset or (j > i and not (
                0 < line.box.y0 - rows[j-1][1].box.y0 <= 2.5 * line.size
                and line.box.x0 < rows[j-1][1].box.x1 and line.box.x1 > rows[j-1][1].box.x0
            )):
                break
            name = (name + " " + outline_key(line.text.visible)).strip()
            if name in toc and len(name) <= 160:
                end = j + 1
            if not any(title.startswith(name + " ") for title in toc):
                break
        if pending and (end > i or index != rows[i-1][0]):
            yield pending
            pending = []
        if end > i:
            yield [line for _, line in rows[i:end]]
            i = end
        else:
            pending.append(first)
            i += 1
    if pending:
        yield pending


def heading_phrase(text, toc, limit, max_outline_level):
    name = key(text)
    return (0 < len(text) <= limit and any(c.isalpha() for c in text)
            and not text.endswith((",", ";", "，", "；")) and not STOP.search(text)
            and not section_heading(name) and toc.get(outline_key(text), 5) > max_outline_level)


def numbered_heading(label, titles, following, previous, profile, toc):
    title = titles[0]
    if (label.inset or title.inset or any(ref.resolved for ref in label.text.refs)
            or not section_number(label.text.visible)):
        return 0
    if horizontal_heading_pair(label, title, profile.size):
        count = 1
        for line in titles[1:]:
            if (line.emphasized != title.emphasized or line.family != title.family
                    or abs(line.size - title.size) > 0.6
                    or abs(line.box.x0 - title.box.x0) > 2):
                break
            count += 1
        text = " ".join(line.text.visible for line in titles[:count])
        return count if heading_phrase(text, toc, 160, 2) else 0
    if not heading_phrase(title.text.visible, toc, 100, 1):
        return 0
    step = title.baseline - label.baseline
    size = max(label.size, title.size)
    left = abs(title.box.x0 - label.box.x0)
    center = abs(title.box.x0 + title.box.x1 - label.box.x0 - label.box.x1) / 2
    if not 0.45 * size <= step <= 2.5 * size or min(left, center) > size:
        return 0
    if len(titles) > 1:
        following = titles[1]
    isolated = ((previous is None or label.baseline - previous.lines[-1].baseline > 1.4 * size)
                and (following is None or following.baseline - title.baseline > 1.4 * size))
    return int(title.emphasized or title.size >= 1.1 * profile.size or isolated)


def section_after(section, name, role, *, bookmarked=False):
    name = key(name).rstrip(":：")
    if is_reference_heading(name):
        return ParagraphRole.REFERENCE
    if name in NOTES:
        return ParagraphRole.ENDNOTE
    label = OUTLINE_LABEL.match(name)
    chapter = label and label[1] == "chapter"
    if (role == ParagraphRole.HEADING_1 or name in SECTION_ENDS
            or section == ParagraphRole.REFERENCE and role == ParagraphRole.HEADING_2
            and (chapter or not bookmarked)):
        return None
    return section


def heading_continuation(previous, current, toc):
    if (previous.role != current.role or not current.role.value.startswith("heading_")
            or len(previous.lines) + len(current.lines) > 6):
        return False
    for item in (previous, current):
        if (section_heading(item.text) or outline_key(item.text) in toc
                or section_number(item.lines[0].text.visible)):
            return False
    tail, head = previous.lines[-1], current.lines[0]
    if current.role == ParagraphRole.HEADING_1 and head.block != tail.block:
        return False
    return (head.family == tail.family and abs(head.size - tail.size) <= 0.6
            and 0.45 * head.size <= head.baseline - tail.baseline <= 2.5 * head.size
            and (abs(head.box.x0 - tail.box.x0) <= 2
                 or abs(head.box.x0 + head.box.x1 - tail.box.x0 - tail.box.x1) <= head.size))


def has_page_locator(heading, pending):
    if not pending:
        return False
    candidate = pending[0][0]
    return (candidate.text.raw.isdigit() and candidate.box.x0 - heading.box.x1 > 2 * heading.size
            and abs(candidate.baseline - heading.baseline) <= 0.3 * heading.size)
