import json
from hashlib import sha256

import pymupdf as fitz
import pytest

from typbook.parser.pymupdf_parser import PyMuPDFBookParser
from typbook.storage.db import connect, init_db
from typbook.storage.repository import BookRepository

PARSER = PyMuPDFBookParser()


def bitmap(width, height, colors):
    samples = bytes(color for y in range(height) for x in range(width)
                    for color in colors(x, y))
    return fitz.Pixmap(fitz.csRGB, width, height, samples, False)


def grid(page, x, y, columns, *, merged=False):
    w, h = 34, 26
    for r in range(4):
        page.draw_line((x, y + r * h), (x + columns * w, y + r * h), width=0.5)
    for c in range(columns + 1):
        top = y + h if merged and c == 1 else y
        page.draw_line((x + c * w, top), (x + c * w, y + 3 * h), width=0.5)
    for r in range(3):
        for c in range(columns):
            if not (merged and r == 0 and c == 1):
                page.insert_text((x + c*w + 4, y + r*h + 18), f"R{r}C{c}", fontsize=9)


def narrative(page, y=85):
    page.insert_text((42, y), "A broad narrative line anchors the true prose column on this page.",
                     fontsize=12)


@pytest.fixture
def illustrated_pdf(tmp_path):
    path = tmp_path / "illustrated.pdf"
    logo = bitmap(20, 20, lambda x, y: (10 * x, 4 * y, 72))
    photo = bitmap(90, 48, lambda x, y: (2 * x, 5 * y, 130))
    with fitz.open() as doc:
        for i in range(4):
            page = doc.new_page(width=460, height=680)
            narrative(page)
            page.insert_image(fitz.Rect(388, 12, 449, 73), pixmap=logo)
            if i == 0:
                page.insert_image(fitz.Rect(77, 115, 347, 259), pixmap=photo)
                page.insert_text((90, 280), "Figure 1. A coast at sunrise.", fontsize=10)
                page.set_rotation(90)
            elif i == 1:
                page.draw_line((90, 122), (90, 303))
                page.draw_line((90, 303), (348, 303))
                page.draw_polyline([(107, 263), (162, 210), (227, 244), (310, 151)])
                for j, label in enumerate(("10", "20", "30")):
                    page.insert_text((98, 270 - j * 32), label, fontsize=9)
                page.insert_text((103, 325), "Chart 2. Annual growth.", fontsize=10)
                page.draw_rect(fitz.Rect(68, 370, 389, 470), color=(0.6,)*3, fill=(0.92,)*3)
                page.insert_text((82, 392), "Why this matters", fontsize=12, fontname="hebo")
                page.insert_text((82, 414), "The pattern shows where resources are shared.", fontsize=11)
                page.insert_text((82, 431), "Readers can check the full discussion below.", fontsize=11)
            elif i == 2:
                page.insert_text((93, 135), "Table 1. A simple grid.", fontsize=10)
                grid(page, 91, 143, 3)
                page.insert_text((93, 288), "Table 2. A wide grid.", fontsize=10)
                grid(page, 58, 296, 9)
                page.insert_text((93, 446), "Table 3. An uneven grid.", fontsize=10)
                grid(page, 91, 454, 3, merged=True)
            else:
                stanza = ("Over the dark water", "A pale silver moon rises", "Homeward again")
                for j, line in enumerate(stanza):
                    page.insert_text((110, 185 + j * 17), line, fontsize=12)
                page.insert_text((99, 325), "for n in range(3):", fontsize=11, fontname="cour")
                page.insert_text((125.4, 340), "print(n,  n + 1)", fontsize=11, fontname="cour")
                page.insert_text((155, 400), "f(x) = x + 1", fontsize=12)
                page.draw_line((42, 535), (168, 535), width=0.5)
                page.insert_text((42, 556), "1. A genuine footnote survives below the rule.", fontsize=9)
        doc.save(path)
    return path


def test_native_bitmaps_and_vector_chart_are_audited_and_saved(illustrated_pdf, tmp_path):
    parsed = PARSER.parse(illustrated_pdf)
    figures = [p for p in parsed.paragraphs if p.role == "figure"]
    assert [p.source_text for p in figures] == [
        "Figure 1. A coast at sunrise.",
        "Chart 2. Annual growth.",
        "Table 2. A wide grid.",
        "Table 3. An uneven grid.",
    ]
    assert [asset.mime_type for asset in parsed.assets] == ["image/jpeg", "image/png",
                                                            "image/png", "image/png"]
    assert [asset.source_page for asset in parsed.assets] == [1, 2, 3, 3]
    for figure, asset in zip(figures, parsed.assets, strict=True):
        clip = fitz.Rect(json.loads(asset.bbox_json))
        scale = (240 if asset.source_page == 3 else 220) / 72
        assert asset.width == pytest.approx(clip.width * scale, abs=2)
        assert asset.height == pytest.approx(clip.height * scale, abs=2)
        assert figure.asset_sha256 == asset.sha256 == sha256(asset.data).hexdigest()
    assert parsed.diagnostics.pages[0].rotation == 90
    assert any(log.rule == "visual_text_mask" and {"10", "20", "30"} <= set(
        log.before_text.splitlines()
    ) for log in parsed.clean_logs)
    assert sum(log.rule == "repeated_decorative_bitmap" for log in parsed.clean_logs) == 4
    cropped = PARSER.parse(illustrated_pdf, pages=(1, 1))
    assert [asset.sha256 for asset in cropped.assets] == [parsed.assets[0].sha256]
    log, = [log for log in cropped.clean_logs if log.rule == "repeated_decorative_bitmap"]
    assert json.loads(log.evidence_json)["pages"] == [1, 2, 3, 4]

    db = tmp_path / "portable.db"
    init_db(db)
    with connect(db) as conn:
        repo = BookRepository(conn)
        repo.save_parsed_book(parsed)
        assert {asset.sha256: asset for asset in repo.list_book_assets(parsed.book.id)} == {
            asset.sha256: asset for asset in parsed.assets
        }
        assert repo.cleaning_logs(parsed.book.id) == list(parsed.clean_logs)


def test_protected_text_and_table_do_not_leak_to_native_prose(illustrated_pdf):
    parsed = PARSER.parse(illustrated_pdf)
    paragraphs = parsed.paragraphs
    callout, = (p for p in paragraphs if p.role == "callout")
    assert "Why this matters" in callout.source_text and "full discussion below" in callout.source_text
    table, = (p for p in paragraphs if p.role == "table")
    assert json.loads(table.meta_json) == {
        "headers": ["R0C0", "R0C1", "R0C2"],
        "rows": [["R1C0", "R1C1", "R1C2"], ["R2C0", "R2C1", "R2C2"]],
        "caption": "Table 1. A simple grid.",
    }
    assert "| R0C0 | R0C1 | R0C2 |" in table.source_text
    verse, = (p for p in paragraphs if p.role == "verse")
    assert verse.source_text == "Over the dark water\nA pale silver moon rises\nHomeward again"
    code, formula = (p for p in paragraphs if p.role == "verbatim")
    assert code.source_text == "for n in range(3):\n    print(n,  n + 1)"
    assert formula.source_text == "f(x) = x + 1"
    footnote, = (p for p in paragraphs if p.role == "footnote")
    assert footnote.source_text == "1. A genuine footnote survives below the rule."
    prose = [p.source_text for p in paragraphs if p.role == "body"]
    assert len(prose) == 4 and all(text.startswith("A broad narrative") for text in prose)


def test_academic_rules_notes_and_references_are_not_detected_as_visuals(tmp_path):
    source = tmp_path / "reference.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=460, height=680)
        for y in (50, 528, 632):
            page.draw_line((45, y), (414, y), width=0.5)
        for y, chapter in ((80, "Bibliography"), (260, "Notes")):
            page.insert_text((45, y), chapter, fontsize=18)
        for i, reference in enumerate((
            "Holt, H. 1942. Data and History.", "Flood, J. 1986. Higher Ground.",
            "Childs, L. 2001. Island Villages.",
        )):
            page.insert_text((80, 132 + i * 15), reference, fontsize=11)
        for i, lines in enumerate((
            "1. This short endnote.", "An adjacent bibliographic line.", "An ordinary discussion.",
        )):
            page.insert_text((80, 310 + i * 15), lines, fontsize=11)
        for i in range(4):
            page.insert_text((47, 548 + i * 13), f"{i+1}. Left footnote text", fontsize=9)
            page.insert_text((250, 548 + i * 13), f"{i+5}. Right footnote text", fontsize=9)
        doc.save(source)
    result = PARSER.parse(source)
    assert not result.assets
    assert not {p.role for p in result.paragraphs} & {"figure", "table", "verse", "callout"}
    all_text = " ".join(p.source_text for p in result.paragraphs)
    assert all(text in all_text for text in ("Higher Ground", "Left footnote", "Right footnote"))


def test_monochrome_bar_series_without_caption_survives_as_a_visual_only_page(tmp_path):
    source = tmp_path / "bars.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=460, height=680)
        page.draw_line((90, 90), (90, 270))
        page.draw_line((90, 270), (380, 270))
        for x, top in ((117, 175), (186, 122), (265, 143)):
            page.draw_rect(fitz.Rect(x, top, x + 42, 270))
        doc.save(source)
    result = PARSER.parse(source)
    asset, = result.assets
    paragraph, = result.paragraphs
    assert result.diagnostics.pages[0].kind == "illustration"
    assert (paragraph.role, paragraph.source_text, paragraph.asset_sha256) == (
        "figure", "", asset.sha256,
    )
