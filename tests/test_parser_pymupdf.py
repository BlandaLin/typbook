import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import fitz
import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.errors import ScanOnlyPdfError, StorageError, TypbookError
from typbook.parser.geometry import font_family
from typbook.parser.pymupdf_parser import PyMuPDFBookParser
from typbook.storage.db import connect, init_db
from typbook.storage.repository import BookRepository

FIXTURES = Path(__file__).parent / "fixtures"
FILES = ("G01-uniform-body.pdf", "G02-many-small-spans.pdf", "G03-full-page-background.pdf",
         "G04-mixed-page-orientation.pdf", "continuation.pdf")
PARSER = PyMuPDFBookParser()


def pdf(tmp_path, pages, *, toc=(), rotation=0, password=None):
    path = tmp_path / "synthetic.pdf"
    with fitz.open() as doc:
        for rows in pages:
            page = doc.new_page(width=400, height=600)
            for x, y, text, size, *font in rows:
                page.insert_text((x, y), text, fontsize=size, fontname=font[0] if font else "helv")
            page.set_rotation(rotation)
        if toc:
            doc.set_toc(list(toc))
        options = {}
        if password:
            options.update(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw=password, user_pw=password)
        doc.save(path, **options)
    return path


def refs(para):
    return json.loads(para.note_refs_json)


@pytest.mark.parametrize("name", FILES)
def test_fixture_geometry_and_repeatability(name):
    source = FIXTURES / name
    parsed = PARSER.parse(source)
    assert parsed == PARSER.parse(source)
    assert parsed.book.source_sha256 == sha256(source.read_bytes()).hexdigest()
    pages = parsed.diagnostics.pages
    if name == FILES[3]:
        assert [(p.width, p.height, p.kind) for p in pages] == [(420, 595, "blank"), (595, 420, "blank")]
        assert parsed.paragraphs == ()
        return
    assert all(p.kind == "body" for p in pages)
    assert any(p.role == "body" for p in parsed.paragraphs)
    for para in parsed.paragraphs:
        assert para.chapter_id in {c.id for c in parsed.chapters}
        for box in json.loads(para.bboxes_json):
            page = pages[box["page"] - 1]
            x0, y0, x1, y1 = box["bbox"]
            assert 0 <= x0 < x1 <= page.width and 0 <= y0 < y1 <= page.height
    if name == FILES[2]:
        # The square image is letterboxed on this rectangular fixture.
        assert pages[0].largest_image_ratio == pytest.approx(2 / 3)
        assert pages[0].effective_characters > 20
    if name == FILES[4]:
        assert any("continuation remains" in p.source_text for p in parsed.paragraphs)


def test_superscript_stays_on_its_page_and_in_its_column(tmp_path):
    text = "A sentence in the left column"
    edge = 40 + fitz.get_text_length(text, fontsize=12)
    source = pdf(tmp_path, [[(40, 200, text, 12)],
                            [(edge, 196, "7", 7), (280, 200, "Right column", 12)]])
    parsed = PARSER.parse(source)
    marker, = [p for p in parsed.paragraphs if refs(p)]
    assert marker.page_start == marker.page_end == 2
    assert marker.source_text == "7"
    ref, = refs(marker)
    assert (ref["page"], ref["label"], ref["resolved"]) == (2, "7", False)


def test_detached_marker_attaches_to_unique_touching_host(tmp_path):
    text = "Here is the host"
    edge = 40 + fitz.get_text_length(text, fontsize=12)
    # Write a distant block between the host and marker so MuPDF emits distinct lines.
    source = pdf(tmp_path, [[(40, 200, text, 12), (40, 430, "Separate paragraph.", 12),
                             (edge + 1, 196, "9", 7)]])
    parsed = PARSER.parse(source)
    host, = [p for p in parsed.paragraphs if refs(p)]
    ref, = refs(host)
    assert host.source_text == text + "[^9]"
    assert (ref["page"], ref["offset"], ref["resolved"]) == (1, len(text), True)


def test_detached_marker_cannot_cross_observed_column_boundary(tmp_path):
    text = "A long host from the left extends into the other column"
    edge = 40 + fitz.get_text_length(text, fontsize=12)
    rows = [(40, 140, "Left column", 12), (240, 140, "Right column", 12),
            (40, 250, text, 12), (40, 400, "Other body.", 12), (edge, 246, "8", 7)]
    parsed = PARSER.parse(pdf(tmp_path, [rows]))
    marker, = [p for p in parsed.paragraphs if refs(p)]
    assert marker.source_text == "8" and not refs(marker)[0]["resolved"]


def test_marginals_require_distinct_physical_pages(tmp_path):
    pages = []
    for n in range(3):
        rows = [(30, 50, f"Chapter 1  {12+n}", 10), (40, 250, "Main text.", 12),
                (180, 580, str(n + 1), 9), (30, 578, "Journal", 9)]
        if n == 0:
            rows.extend([(40, 20, "Echo", 9), (260, 20, "Echo", 9), (240, 578, "IIV", 9)])
        pages.append(rows)
    parsed = PARSER.parse(pdf(tmp_path, pages))
    text = " ".join(p.source_text for p in parsed.paragraphs)
    assert text.count("Echo") == 2 and "IIV" in text
    assert "Chapter" not in text and "Journal" not in text
    for rule in ("running_header", "running_footer", "page_number"):
        logs = [log for log in parsed.clean_logs if log.rule == rule]
        assert [log.page for log in logs] == [1, 2, 3]
        assert all(json.loads(log.evidence_json)["atom"] for log in logs)


@pytest.mark.parametrize(("first", "second", "expected"), [
    ("inter-", "national", "international"),
    ("ordinary", "words", "ordinary words"),
    ("term-", "Name", "term- Name"),
])
def test_inline_note_offset_after_join(tmp_path, first, second, expected):
    x = 40 + fitz.get_text_length(second, fontsize=12)
    source = pdf(tmp_path, [[(40, 160, first, 12), (40, 175, second, 12), (x, 171, "1", 7)]])
    para, = PARSER.parse(source).paragraphs
    assert para.source_text == expected + "[^1]"
    ref, = refs(para)
    assert (ref["label"], ref["offset"], ref["page"]) == ("1", len(expected), 1)


def test_superscript_cannot_split_year(tmp_path):
    x = 40 + fitz.get_text_length("In 202", fontsize=12)
    para, = PARSER.parse(pdf(tmp_path, [[(40, 160, "In 202", 12), (x, 156, "4", 7)]])).paragraphs
    assert para.source_text == "In 2024" and refs(para) == []


def test_inline_markers_attach_tightly_and_index_the_stored_text(tmp_path):
    before = "An observation."
    following = " A second observation."
    x1 = 40 + fitz.get_text_length(before, fontsize=12) + 2
    x2 = x1 + fitz.get_text_length("12", fontsize=7)
    x3 = x2 + fitz.get_text_length(following, fontsize=12)
    para, = PARSER.parse(pdf(tmp_path, [[
        (40, 160, before, 12), (x1, 156, "12", 7), (x2, 160, following, 12), (x3, 156, "*", 7),
    ]])).paragraphs
    assert para.source_text == "An observation.[^12] A second observation.[^*]"
    assert [(ref["label"], ref["offset"]) for ref in refs(para)] == [
        ("12", para.source_text.index("[^12]")), ("*", para.source_text.index("[^*]")),
    ]


@pytest.mark.parametrize("x, y", [(49, 130), (53, 130), (49, 55)])
def test_page_start_superscript_is_independent_of_prose(tmp_path, x, y):
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 455, "An unfinished passage across the page break", 12)],
        [(39, y - 4, "27", 7), (x, y, "continues here.", 12)],
    ]))
    paragraph, marker = parsed.paragraphs
    assert paragraph.source_text == "An unfinished passage across the page break continues here."
    assert (paragraph.page_start, paragraph.page_end, paragraph.continues_from_prev) == (1, 2, True)
    assert marker.source_text == "[^27]" and (marker.page_start, marker.page_end) == (2, 2)
    ref, = refs(marker)
    assert (ref["label"], ref["offset"], ref["resolved"]) == ("27", 0, False)


def test_italic_and_bold_font_variants_stay_in_one_paragraph(tmp_path):
    start = "She named "
    italic = "The synthetic story of the midnight watch"
    regular_x = 40 + fitz.get_text_length(start, fontname="tiro", fontsize=12)
    italic_x = regular_x + fitz.get_text_length(italic, fontname="tiit", fontsize=12)
    rows = [(40, 130, start, 12, "tiro"), (regular_x, 130, italic, 12, "tiit"),
            (italic_x, 130, " in her notes", 12, "tiro"),
            (40, 145, "before the interview", 12, "tibo"),
            (40, 160, "with the editor.", 12, "tiro")]
    para, = PARSER.parse(pdf(tmp_path, [rows])).paragraphs
    assert para.source_text == f"{start}{italic} in her notes before the interview with the editor."
    assert para.role == "body"


def test_separate_pdf_blocks_with_same_baseline_join_through_inline_italic(tmp_path):
    start = "She named "
    italic = "The Midnight Watch"
    x1 = 40 + fitz.get_text_length(start, fontname="tiro", fontsize=12)
    x2 = x1 + fitz.get_text_length(italic, fontname="tiit", fontsize=12)
    rows = [(40, 130, start, 12, "tiro"), (40, 370, "Unrelated later prose.", 12, "tiro"),
            (x1, 130, italic, 12, "tiit"), (x2, 130, " in her notes.", 12, "tiro")]
    parsed = PARSER.parse(pdf(tmp_path, [rows]))
    assert [p.source_text for p in parsed.paragraphs] == [
        "She named The Midnight Watch in her notes.", "Unrelated later prose.",
    ]


def test_pdf_subset_and_postscript_style_suffixes_share_family():
    assert font_family("ABCDEF+TimesNewRomanPSMT") == font_family("BCDEFA+TimesNewRomanPS-BoldItalicMT")
    assert font_family("ABCDEF+BookFaceRoman") == font_family("BookFaceOblique")


@pytest.mark.parametrize("label", ["1", "1.1", "I."])
def test_standalone_section_number_and_styled_title_are_one_heading(tmp_path, label):
    rows = [(40, 100, "An opening paragraph sets the book's plain text style.", 12),
            (40, 155, label, 12), (40, 171, "Evidence and interpretation", 12, "hebo"),
            (40, 185, "A short prose paragraph follows.", 12)]
    parsed = PARSER.parse(pdf(tmp_path, [rows]))
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == [
        ("body", rows[0][2]), ("heading_3", f"{label} {rows[2][2]}"), ("body", rows[3][2]),
    ]


@pytest.mark.parametrize("label", ["1", "1.1", "I."])
@pytest.mark.parametrize("heading_y", [55, 90])
def test_same_row_section_number_precedes_cross_page_continuation(tmp_path, label, heading_y):
    tail = "An unfinished sentence at the bottom of the first page"
    title = "Section Title"
    body = "A new paragraph begins below the section heading."
    title_x = 40 + fitz.get_text_length(label, fontname="hebo", fontsize=11) + 30
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 490, tail, 11)],
        [(40, heading_y, label, 11, "hebo"), (title_x, heading_y, title, 11, "hebo"),
         (40, 137, body, 11)],
    ]))
    assert [(p.role, p.source_text, p.page_start, p.page_end) for p in parsed.paragraphs] == [
        ("body", tail, 1, 1), ("heading_3", f"{label} {title}", 2, 2), ("body", body, 2, 2),
    ]
    assert parsed.diagnostics.cross_page_merges == 0


@pytest.mark.parametrize(("font", "gap"), [("helv", 30), ("hebo", 70)])
def test_same_row_number_requires_heading_style_and_bounded_gap(tmp_path, font, gap):
    title_x = 40 + fitz.get_text_length("1", fontname=font, fontsize=11) + gap
    rows = [(40, 90, "1", 11, font), (title_x, 90, "Short title", 11, font),
            (40, 137, "An ordinary paragraph sets the size of the body text.", 11)]
    parsed = PARSER.parse(pdf(tmp_path, [rows]))
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == [
        ("body", row[2]) for row in rows
    ]


def test_reference_hanging_indents_join_on_and_across_pages_then_exit_at_index(tmp_path):
    source = pdf(tmp_path, [
        [(40, 95, "A study of ordinary typesetting", 18),
         (40, 130, "This synthetic narrative establishes the text size and left margin.", 12),
         (40, 380, "References", 12, "hebo"),
         (40, 405, "Arden, M. 2015. A Study for Readers.", 12),
         (54, 421, "One University Press.", 12),
         (40, 437, "Baker, A. 2020. Photographs and Plates.", 12)],
        [(54, 100, "Second University Press.", 12),
         (40, 117, "Cross, E. 2022. A Third Book.", 12),
         (40, 145, "Index", 12, "hebo"), (40, 172, "Antenna, 19, 30, 45", 12)],
    ])
    parsed = PARSER.parse(source)
    assert [c.title for c in parsed.chapters] == ["A study of ordinary typesetting"]
    assert [(p.role, p.source_text) for p in parsed.paragraphs[2:]] == [
        ("heading_2", "References"),
        ("reference", "Arden, M. 2015. A Study for Readers. One University Press."),
        ("reference", "Baker, A. 2020. Photographs and Plates. Second University Press."),
        ("reference", "Cross, E. 2022. A Third Book."),
        ("heading_2", "Index"), ("body", "Antenna, 19, 30, 45"),
    ]
    assert (parsed.paragraphs[4].page_start, parsed.paragraphs[4].page_end) == (1, 2)
    assert PARSER.parse(source, pages=(2, 2)).paragraphs[0].role == "reference"


def test_reference_region_ends_at_next_top_level_chapter(tmp_path):
    rows = [(40, 110, "Bibliography", 12, "hebo"),
            (40, 140, "A. Reader. 2025. The Open Library.", 12),
            (40, 175, "A new chapter", 18),
            (40, 205, "This prose no longer belongs to the bibliography section.", 12)]
    parsed = PARSER.parse(pdf(tmp_path, [rows]))
    assert [p.role for p in parsed.paragraphs] == ["heading_2", "reference", "heading_1", "body"]


def test_reference_region_ends_at_nested_chapter_in_same_part(tmp_path):
    first_body = "The first chapter establishes the normal prose style."
    second_body = "The second chapter begins with normal prose again."
    first_entry = "A. Reader. 2025. The First Book."
    second_entry = "B. Reader. 2026. The Second Book."
    source = pdf(tmp_path, [
        [(40, 90, "Part 1", 21), (40, 135, "Chapter 1", 16), (40, 180, first_body, 12),
         (40, 360, "Bibliography", 12, "hebo"), (40, 395, first_entry, 12)],
        [(40, 90, "Chapter 2", 16), (40, 150, second_body, 12),
         (40, 360, "Bibliography", 12, "hebo"), (40, 395, second_entry, 12)],
    ])
    parsed = PARSER.parse(source)
    expected = [
        ("heading_2", "Chapter 2"), ("body", second_body),
        ("heading_2", "Bibliography"), ("reference", second_entry),
    ]
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == [
        ("heading_1", "Part 1"), ("heading_2", "Chapter 1"), ("body", first_body),
        ("heading_2", "Bibliography"), ("reference", first_entry), *expected,
    ]
    assert [(p.role, p.source_text) for p in PARSER.parse(source, pages=(2, 2)).paragraphs] == expected


def test_reference_hanging_indent_is_relative_to_the_new_page_margin(tmp_path):
    source = pdf(tmp_path, [
        [(40, 145, "Works Cited", 12, "hebo"), (40, 170, "First Reader. 2019. A Book.", 12)],
        [(57, 144, "Second Reader. 2020. A Book.", 12),
         (57, 159, "Third Reader. 2021. A Book.", 12)],
    ])
    parsed = PARSER.parse(source)
    assert [p.source_text for p in parsed.paragraphs if p.role == "reference"] == [
        "First Reader. 2019. A Book.", "Second Reader. 2020. A Book.", "Third Reader. 2021. A Book.",
    ]


@pytest.mark.parametrize(("blank", "joined"), [(True, False), (False, True)])
def test_continuation_requires_adjacent_physical_pages(tmp_path, blank, joined):
    start = [(40, 490, "These six words lead into an inter-", 12)]
    end = [(40, 140, "national chapter of this book.", 12)]
    parsed = PARSER.parse(pdf(tmp_path, [start, [], end] if blank else [start, end]))
    assert parsed.diagnostics.cross_page_merges == int(joined)
    if joined:
        para, = parsed.paragraphs
        assert para.source_text.endswith("an international chapter of this book.")
        assert (para.page_start, para.page_end, para.continues_from_prev) == (1, 2, True)
        assert [b["page"] for b in json.loads(para.bboxes_json)] == [1, 2]
    else:
        assert [(p.page_start, p.page_end) for p in parsed.paragraphs] == [(1, 1), (3, 3)]


@pytest.mark.parametrize(("tail", "x", "head", "joined"), [
    ("The sentence has more than six words", 40, "Then it continues.", True),
    ("The sentence has more than six words.", 40, "continues here.", False),
    ("Too short", 40, "A separate paragraph.", False),
    ("The sentence has more than six words", 48, "An indented paragraph.", False),
    ("Too short", 40, "continues here.", True),
    ("The sentence has more than six words", 48, "continues here.", True),
])
def test_continuation_uses_geometry_or_fragment_start(tmp_path, tail, x, head, joined):
    source = pdf(tmp_path, [[(40, 490, tail, 12)], [(x, 100, head, 12),
                                                    (40, 320, "Other paragraph.", 12)]])
    assert PARSER.parse(source).diagnostics.cross_page_merges == int(joined)


def test_same_span_note_markers_use_physical_page_notes_and_stop_continuation(tmp_path):
    first = "The synthetic word.1 precedes 3.14, a date in 1921. and p. 207."
    last = "The closing line ends with a quote’.2"
    next_body = "A new page repeats the quote’.2 without a corresponding note."
    # The built-in Helvetica font takes the WinAnsi byte for a right curly quote.
    source = pdf(tmp_path, [
        [(40, 135, first, 11), (40, 400, last.replace("’", "\x92"), 11),
         (40, 480, "1 Explanation of the synthetic word.", 9),
         (40, 510, "2 Explanation of the synthetic quotation.", 9)],
        [(40, 100, next_body.replace("’", "\x92"), 11)],
    ])
    with fitz.open(source) as doc:
        spans = [span for block in doc[0].get_text("dict")["blocks"]
                 for line in block["lines"] for span in line["spans"]]
        assert [(s["text"], s["size"]) for s in spans[:2]] == [(first, 11), (last, 11)]
    parsed = PARSER.parse(source)
    first_para, last_para, next_para = [p for p in parsed.paragraphs if p.role == "body"]
    assert [p.source_text for p in (first_para, last_para, next_para)] == [
        first.replace("word.1", "word.[^1]"), "The closing line ends with a quote’.[^2]", next_body,
    ]
    assert (last_para.page_start, last_para.page_end) == (1, 1)
    assert parsed.diagnostics.cross_page_merges == 0
    for para, label in [(first_para, "1"), (last_para, "2")]:
        ref, = refs(para)
        assert (ref["label"], ref["page"], ref["resolved"], ref["offset"]) == (
            label, 1, True, para.source_text.index(f"[^{label}]"),
        )
    assert refs(next_para) == []
    assert [p.source_text for p in parsed.paragraphs if p.role == "footnote"] == [
        "1 Explanation of the synthetic word.", "2 Explanation of the synthetic quotation.",
    ]


def test_same_span_note_markers_in_blockquote_are_unique_and_increasing(tmp_path):
    last = "The decimal 3.14 and out of order mark.2 stay."
    raised_x = 65 + fitz.get_text_length(last, fontsize=11)
    rows = [
        (40, 120, "A wide body line establishes both sides of the prose column for this page.", 11),
        (40, 135, "A second body line confirms the width of the ordinary paragraph.", 11),
        (65, 235, "A quotation begins here.1", 11),
        (65, 250, "It repeats a marker.1 and starts in 1902.14", 11),
        (65, 265, last, 11), (raised_x, 261, "15", 7),
        (40, 465, "1 First quotation note.", 9), (40, 500, "2 A later reference.", 9),
        (40, 535, "14 A note attached to a year.", 9), (40, 565, "15 A raised reference.", 9),
    ]
    parsed = PARSER.parse(pdf(tmp_path, [rows]))
    quote, = [p for p in parsed.paragraphs if p.role == "blockquote"]
    assert quote.source_text == (
        "A quotation begins here.1 It repeats a marker.1 and starts in 1902.[^14] "
        f"{last}[^15]"
    )
    assert [(r["label"], r["page"], r["offset"], r["resolved"]) for r in refs(quote)] == [
        (label, 1, quote.source_text.index(f"[^{label}]"), True) for label in ("14", "15")
    ]


def image_pdf(tmp_path, page_number=False, body=""):
    path = tmp_path / "raster.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 8, 8), False)
        pix.clear_with(180)
        page.insert_image(page.rect, pixmap=pix, keep_proportion=False)
        if page_number:
            page.insert_text((150, page.rect.height-15), "23")
        if body:
            page.insert_text((40, 150), body)
        doc.save(path)
    return path


def test_full_page_raster_with_native_text_is_accepted(tmp_path):
    source = image_pdf(tmp_path, body="Visible over the full-page image.")
    parsed = PARSER.parse(source)
    page, = parsed.diagnostics.pages
    assert page.background and page.largest_image_ratio == 1 and page.kind == "body"
    assert parsed.paragraphs[0].source_text == "Visible over the full-page image."


@pytest.mark.parametrize("page_number", [False, True])
def test_scan_rejected_even_with_override_and_no_db_created(tmp_path, page_number):
    source = image_pdf(tmp_path, page_number)
    with pytest.raises(ScanOnlyPdfError) as err:
        PARSER.parse(source, allow_low_text=True)
    page, = err.value.diagnostics.pages
    assert page.effective_characters == 0 and page.background
    db = tmp_path / "missing" / "scan.db"
    result = CliRunner().invoke(app, ["parse", str(source), "--db", str(db)])
    assert result.exit_code and "No usable text" in result.output and "Valid chars" in result.output
    assert 'typbook ocr' in result.output and 'typbook parse "<file.md>"' in result.output
    assert not db.parent.exists()


def test_low_text_boundary_and_diagnostics(tmp_path):
    rows = [[(40, 150, "a", 12)]] * 4 + [[(40, 150, "This page has twenty valid letters.", 12)]]
    source = pdf(tmp_path, [[], *rows])
    with pytest.raises(ScanOnlyPdfError) as err:
        PARSER.parse(source)
    assert err.value.diagnostics.suspected_scan_pages == (2, 3, 4, 5)
    assert PARSER.parse(source, allow_low_text=True).diagnostics.rejected is False
    assert len(PARSER.parse(source, pages=(1, 5)).diagnostics.pages) == 5


def test_roles_chapters_and_note_split(tmp_path):
    body = "This longer body provides the normal text size and column edges."
    rows = [(40, 80, "First chapter", 12), (40, 140, body, 12), (40, 155, body, 12),
            (60, 230, "An indented quotation with a full sentence.", 12), (40, 445, "Fig. 1 A sketch", 9),
            (40, 470, "1. A first footnote", 9), (40, 482, "2. A second footnote", 9)]
    notes = [(40, 100, "Endnotes", 18), (40, 180, "1. An endnote near the top.", 9)]
    parsed = PARSER.parse(pdf(tmp_path, [rows, notes], toc=[[1, "First chapter", 1], [1, "Endnotes", 2]]))
    assert [c.title for c in parsed.chapters] == ["First chapter", "Endnotes"]
    assert [p.role.value for p in parsed.paragraphs] == [
        "heading_1", "body", "blockquote", "caption", "footnote", "footnote", "heading_1", "endnote"]
    assert parsed.paragraphs[-1].chapter_id == parsed.chapters[-1].id


def test_decorative_glyph_cannot_start_a_chapter_or_demote_a_heading(tmp_path):
    path = tmp_path / "format-controls.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((40, 100), "D", fontsize=32)
        page.insert_text((40, 160), "ABCOrdinary title", fontsize=20)
        page.insert_text((40, 220), "This synthetic paragraph sets the main text size.", fontsize=12)
        font = page.get_fonts()[0][0]
        cmap = doc.get_new_xref()
        doc.update_object(cmap, "<<>>")
        doc.update_stream(cmap, b"""
            /CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapType 2 def
            1 begincodespacerange <00> <FF> endcodespacerange
            4 beginbfchar <41> <200E> <42> <200F> <43> <FEFF>
            <44> <2235> endbfchar endcmap end end
        """)
        doc.xref_set_key(font, "ToUnicode", f"{cmap} 0 R")
        doc.set_toc([[1, "∵", 1]])
        doc.save(path)

    parsed = PARSER.parse(path)
    assert [(p.source_text, p.role) for p in parsed.paragraphs] == [
        ("∵", "body"), ("Ordinary title", "heading_1"),
        ("This synthetic paragraph sets the main text size.", "body"),
    ]
    assert [c.title for c in parsed.chapters] == ["Body", "Ordinary title"]


def test_short_indented_fragments_are_body(tmp_path):
    body = "This wide synthetic sentence sets both edges of the main body column."
    fragments = [(64, 210, "A. Example", 12), (64, 255, "Short section title", 12),
                 (64, 300, "63", 12), (64, 345, "Long Section Heading About Example Plants", 12)]
    quote = [(64, 390, "Along the silent river", 12), (64, 404, "we walked", 12)]
    rows = [(40, 105, body, 12), (40, 120, body, 12), *fragments, *quote]
    parsed = PARSER.parse(pdf(tmp_path, [rows]))
    roles = {p.source_text: p.role for p in parsed.paragraphs}
    assert all(roles[text] == "body" for _, _, text, _ in fragments)
    assert roles["Along the silent river we walked"] == "blockquote"


@pytest.mark.parametrize("note_y", [470, 560])
def test_detached_footnote_baseline_does_not_join_body_across_pages(tmp_path, note_y):
    rows = [(40, note_y - 36, "This deliberately unfinished body sentence carries", 12),
            (40, note_y - 2, "4", 7), (40, 140, "An opening sentence of normal size.", 12),
            (61, note_y, "Synthetic reference contains more than six words", 9)]
    next_page = [(40, 120, "over to the next page.", 12)]
    parsed = PARSER.parse(pdf(tmp_path, [rows, next_page]))
    note, = [p for p in parsed.paragraphs if p.role == "footnote"]
    assert note.source_text == "4 Synthetic reference contains more than six words"
    assert (note.page_start, note.page_end, refs(note)) == (1, 1, [])
    first, second = json.loads(note.bboxes_json)
    assert first["atom"].split(".")[1] != second["atom"].split(".")[1]
    assert all(p.source_text != "4" for p in parsed.paragraphs)
    joined, = [p for p in parsed.paragraphs if p.continues_from_prev]
    assert joined.source_text == "This deliberately unfinished body sentence carries over to the next page."
    assert parsed.diagnostics.cross_page_merges == 1


def test_page_number_near_body_sized_text_stays_a_marginal(tmp_path):
    rows = [(40, 130, "The regular body sets the type size for this page.", 12),
            (30, 570, "6", 7), (40, 210, "An intervening block.", 12),
            (49, 572, "Body-sized text by the margin.", 12)]
    parsed = PARSER.parse(pdf(tmp_path, [rows]))
    assert "6" not in [p.source_text for p in parsed.paragraphs]
    log, = parsed.clean_logs
    assert (log.rule, log.before_text) == ("page_number", "6")


def test_endnote_does_not_join_next_page_body(tmp_path):
    rows = [(40, 90, "Endnotes", 18),
            (40, 145, "This ordinary sentence sets the size of the main body.", 12),
            (40, 485, "1. A synthetic endnote with no closing punctuation", 9)]
    following = [(40, 145, "ordinary body starts on the next page.", 12)]
    parsed = PARSER.parse(pdf(tmp_path, [rows, following]))
    note, = [p for p in parsed.paragraphs if p.role == "endnote"]
    assert note.source_text == "1. A synthetic endnote with no closing punctuation"
    assert (note.page_start, note.page_end) == (1, 1)
    assert parsed.paragraphs[-1].source_text == following[0][2]
    assert parsed.diagnostics.cross_page_merges == 0


@pytest.mark.parametrize("footer", [
    "© Author, 2026 | doi:10.1163/example",
    "© Author, 2026",
    "https://doi.org/10.1163/example",
])
def test_single_publisher_footer_is_audited_only_at_the_page_edge(tmp_path, footer):
    row = [(40, 130, "This ordinary body has enough normal-sized text.", 12)]
    parsed = PARSER.parse(pdf(tmp_path, [
        [*row, (42, 300, footer, 10), (40, 440, "An ordinary closing sentence.", 12),
         (42, 548, footer, 10)],
        row,
    ]))
    assert [p.page_start for p in parsed.paragraphs if p.source_text == footer] == [1]
    log, = parsed.clean_logs
    assert (log.rule, log.page, log.before_text, log.after_text) == (
        "publisher_copyright", 1, footer, "",
    )
    assert json.loads(log.evidence_json)["bbox"][1] > 0.88 * 600


def test_rotated_text_uses_unrotated_source_coordinates(tmp_path):
    source = pdf(tmp_path, [[(40, 200, "Rotated text.", 12)]], rotation=90)
    parsed = PARSER.parse(source)
    page, = parsed.diagnostics.pages
    assert (page.width, page.height, page.rotation) == (400, 600, 90)
    para, = parsed.paragraphs
    assert para.role == "body"
    box, = json.loads(para.bboxes_json)
    assert box["bbox"][0] == 40 and box["bbox"][1] < 200 < box["bbox"][3]
    with fitz.open(source) as doc:
        assert doc[0].rotation == 90


@pytest.mark.parametrize("pages", [(0, 1), (2, 1), (1, 3)])
def test_invalid_page_ranges(pages):
    with pytest.raises(TypbookError, match="Invalid page range"):
        PARSER.parse(FIXTURES / FILES[4], pages=pages)


def test_encrypted_source(tmp_path):
    with pytest.raises(TypbookError, match="Encrypted"):
        PARSER.parse(pdf(tmp_path, [[]], password="local"))


def test_cli_parse_status_estimate_and_atomic_replace(tmp_path):
    db = tmp_path / "nested" / "book.db"
    path = FIXTURES / FILES[0]
    args = ["parse", str(path), "--db", str(db), "--pages", "1-1", "--title", "Test book",
            "--author", "Test author", "--source-lang", "de", "--target-lang", "zh-CN"]
    runner = CliRunner()
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "typbook estimate" in result.output and "PUA / U+FFFD" in result.output
    for command, expected in [("status", "pending"), ("estimate", "Balanced")]:
        result = runner.invoke(app, [command, str(db)])
        assert result.exit_code == 0 and expected in result.output
    duplicate = runner.invoke(app, args)
    assert duplicate.exit_code != 0 and "already exists" in " ".join(duplicate.output.split())
    with connect(db) as conn:
        repo = BookRepository(conn)
        book, = repo.list_books()
        assert (book.author, book.source_language, book.target_language) == ("Test author", "de", "zh-Hans")
        parsed = PARSER.parse(path)
        para, = parsed.paragraphs
        repo.update_translation(para.id, "draft", "drafted")
        broken = replace(parsed, paragraphs=(para.model_copy(update={"chapter_id": "missing"}),))
        with pytest.raises(StorageError):
            repo.save_parsed_book(broken, replace=True)
        assert repo.get_book(book.id).title == "Test book"
        assert repo.paragraphs(para.chapter_id)[0].translation == "draft"
    assert runner.invoke(app, args + ["--replace"]).exit_code == 0
    with connect(db) as conn:
        repo = BookRepository(conn)
        assert repo.paragraphs(para.chapter_id) == [para]
        assert repo.cleaning_logs(book.id) == list(parsed.clean_logs)


def test_phase_one_database_migration_preserves_rows(tmp_path):
    db = tmp_path / "legacy.db"
    with connect(db, create=True) as conn:
        conn.executescript("""
            CREATE TABLE books (id TEXT PRIMARY KEY, title, approved_title, source_language,
                                target_language, profile);
            CREATE TABLE chapters (id TEXT PRIMARY KEY, book_id REFERENCES books(id) ON DELETE CASCADE,
                                  position, title, summary);
            CREATE TABLE paragraphs (id TEXT PRIMARY KEY, chapter_id REFERENCES chapters(id),
                position, source_text, role CHECK(role IN ('body','caption')), page_start, page_end,
                batch_id, translation, status, preset);
            CREATE TABLE clean_audit_logs (id TEXT PRIMARY KEY, book_id, rule, before_text, after_text, page);
            INSERT INTO books VALUES ('old', 'Legacy book', '', 'en', 'zh-CN', '{}');
            INSERT INTO chapters VALUES ('c', 'old', 1, 'One', '');
            INSERT INTO paragraphs VALUES ('p', 'c', 1, 'Source', 'body', 1, 1, NULL, 'Draft', 'drafted', 'eco');
            INSERT INTO clean_audit_logs VALUES ('log', 'old', 'rule', 'A', 'B', 1);
        """)
    init_db(db)
    init_db(db)
    with connect(db) as conn:
        repo = BookRepository(conn)
        book = repo.get_book("old")
        assert (book.author, book.source_path, book.source_sha256) == ("", "", "")
        para, = repo.paragraphs("c")
        assert (para.translation, para.bboxes_json, para.note_refs_json, para.continues_from_prev) == (
            "Draft", "[]", "[]", False)
        log, = repo.cleaning_logs("old")
        assert log.evidence_json == "{}" and log.before_text == "A"
        conn.execute("UPDATE paragraphs SET role='inset' WHERE id='p'")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_native_unicode_cmap_and_glyph_gap(tmp_path):
    path = tmp_path / "unicode.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((40, 100), "ABCDEFGH", fontsize=12)
        font = page.get_fonts()[0][0]
        cmap = doc.get_new_xref()
        doc.update_object(cmap, "<<>>")
        doc.update_stream(cmap, b"""
            /CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapType 2 def
            1 begincodespacerange <00> <FF> endcodespacerange
            8 beginbfchar <41> <FB00> <42> <FB01> <43> <FB02> <44> <FB03> <45> <FB04>
            <46> <00AD> <47> <E001> <48> <FFFD> endbfchar endcmap end end
        """)
        doc.xref_set_key(font, "ToUnicode", f"{cmap} 0 R")
        page.insert_text((40, 200), "one", fontname="cour", fontsize=12)
        page.insert_text((40 + 3 * 7.2 + 2, 200), "two", fontname="cour", fontsize=12)
        doc.save(path)
    parsed = PARSER.parse(path)
    assert [p.source_text for p in parsed.paragraphs] == ["fffiflffiffl\ue001", "one two"]
    page, = parsed.diagnostics.pages
    assert (page.pua, page.replacements, page.effective_characters) == (1, 1, 18)
    assert parsed.diagnostics.pua_codepoints == (("U+E001", 1),)


def test_outline_wraps_across_blocks_and_survives_partial_scope(tmp_path):
    rows = [(40, 120, "A chapter", 12), (40, 370, "Ordinary narrative.", 12),
            (40, 136, "in two lines", 12)]
    source = pdf(tmp_path, [rows, [(40, 120, "Later narrative.", 12)]],
                 toc=[[1, "A chapter in two lines", 1]])
    parsed = PARSER.parse(source)
    assert [p.role for p in parsed.paragraphs] == ["heading_1", "body", "body"]
    assert [c.title for c in parsed.chapters] == ["A chapter in two lines"]
    assert PARSER.parse(source, pages=(2, 2)).chapters[0].title == "A chapter in two lines"


def test_overlap_is_inset_before_heading_or_caption(tmp_path):
    rows = [(40, 150, "Broad body paragraph sets the width of this original block.", 12),
            (40, 165, "Second line of the same original body block.", 12),
            (40, 350, "Distant block.", 12), (70, 157, "Fig. 1", 16)]
    parsed = PARSER.parse(pdf(tmp_path, [rows]))
    inset, = [p for p in parsed.paragraphs if p.role == "inset"]
    assert inset.source_text == "Fig. 1"


def test_scope_uses_book_wide_furniture_and_body_size(tmp_path):
    header = (40, 28, "Journal 11", 9)
    pages = [[header, (40, 220, "A short chapter", 18)],
             [header, (40, 220, "This longer ordinary body paragraph sets the book baseline.", 12)]]
    parsed = PARSER.parse(pdf(tmp_path, pages), pages=(1, 1))
    para, = parsed.paragraphs
    assert (para.role, para.page_start, para.source_text) == ("heading_1", 1, "A short chapter")
    log, = parsed.clean_logs
    assert log.page == 1 and json.loads(log.evidence_json)["pages"] == [1, 2]
    assert len(parsed.diagnostics.pages) == 1 and parsed.diagnostics.total_pages == 2


def test_physical_block_tail_stays_with_paragraph_across_page(tmp_path):
    opening = "The first line of the paragraph ends with a name."
    tail = "The author also described the view from"
    continuation = "Mount Pleasant and the edge of the harbor."
    source = pdf(tmp_path, [
        [(40, 542, opening, 12), (40, 557, tail, 12)],
        [(40, 100, continuation, 12)],
    ])
    with fitz.open(source) as doc:
        block, = doc[0].get_text("dict")["blocks"]
        assert len(block["lines"]) == 2
        assert block["lines"][0]["bbox"][1] < 540 < block["lines"][1]["bbox"][1]
    paragraph, = PARSER.parse(source).paragraphs
    assert paragraph.source_text == f"{opening} {tail} {continuation}"
    assert (paragraph.page_start, paragraph.page_end, paragraph.continues_from_prev) == (1, 2, True)


def test_period_fragment_rejoins_at_indent_and_keeps_note_offsets(tmp_path):
    left = "The first sentence has no period yet"
    right = ". As discussed before, this is the next one."
    marker_left = 40 + fitz.get_text_length(left, fontsize=12)
    marker_right = 48 + fitz.get_text_length(right, fontsize=12)
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 490, left, 12), (marker_left, 486, "1", 7)],
        [(48, 100, right, 12), (marker_right, 96, "2", 7),
         (40, 230, "A separate passage at the body margin.", 12)],
    ]))
    joined, separate = parsed.paragraphs
    assert joined.source_text == f"{left}[^1]{right}[^2]"
    assert (joined.page_start, joined.page_end, joined.continues_from_prev) == (1, 2, True)
    assert [r["offset"] for r in refs(joined)] == [joined.source_text.index(f"[^{n}]") for n in (1, 2)]
    assert separate.source_text == "A separate passage at the body margin."


def test_fullwidth_period_fragment_rejoins_without_whitespace(tmp_path):
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 490, "前段尚未结束", 12, "china-s")],
        [(40, 100, "。正如史料所示。", 12, "china-s")],
    ]))
    paragraph, = parsed.paragraphs
    assert paragraph.source_text == "前段尚未结束。正如史料所示。"
    assert (paragraph.page_start, paragraph.page_end, paragraph.continues_from_prev) == (1, 2, True)


def test_indented_blockquote_continues_across_page(tmp_path):
    body = "This wide prose paragraph establishes the left and the right body margins."
    opening = "The following words form a quotation"
    tail = "that was printed at the bottom of the page"
    head = "When the quotation resumes on the new page it"
    end = "is still set away from the body margins."
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 110, body, 12), (40, 125, body, 12), (65, 495, opening, 11), (65, 509, tail, 11)],
        [(65, 100, head, 11), (65, 114, end, 11), (40, 280, body, 12), (40, 295, body, 12)],
    ]))
    quote, = [p for p in parsed.paragraphs if p.role == "blockquote"]
    assert quote.source_text == f"{opening} {tail} {head} {end}"
    assert (quote.page_start, quote.page_end, quote.continues_from_prev) == (1, 2, True)


@pytest.mark.parametrize("contributors", [False, True])
def test_part_outline_matches_wrapped_headings_and_preserves_contributed_collections(tmp_path, contributors):
    first = "Chapter 1: Origins of a Community"
    second = "Chapter 2: Later Developments"
    part = "Part One: Early History, 1910–1914"
    parsed = PARSER.parse(pdf(tmp_path, [
        [(150, 95, "PART ONE", 17), (135, 124, "EARLY HISTORY,", 17),
         (155, 150, "1910\x961914", 17)],
        [(40, 90, "CHAPTER 1", 17), (40, 120, "Origins of a Community", 17),
         (40, 190, "Narrative before the first chapter ends.", 12)],
        [(40, 90, "CHAPTER 2", 17), (40, 120, "Later Developments", 17),
         (40, 190, "Narrative at the start of the second chapter.", 12)],
    ], toc=[[1, part, 1], [2, first + (" (Morgan)" if contributors else ""), 2],
            [2, second + (" (Cheng)" if contributors else ""), 3]]))
    assert [c.title for c in parsed.chapters] == ([part] if contributors else [part, first, second])
    part_heading, = [p for p in parsed.paragraphs if p.page_start == 1]
    assert (part_heading.role, part_heading.source_text) == ("heading_1", "PART ONE EARLY HISTORY, 1910–1914")
    if not contributors:
        assert [(p.role, p.source_text) for p in parsed.paragraphs if p.role == "heading_2"] == [
            ("heading_2", "CHAPTER 1 Origins of a Community"),
            ("heading_2", "CHAPTER 2 Later Developments"),
        ]


def test_unbookmarked_same_level_heading_fragments_join(tmp_path):
    parsed = PARSER.parse(pdf(tmp_path, [[
        (40, 100, "Book title", 30), (40, 160, "This book begins with a short narrative.", 12),
        (40, 220, "Large section", 25), (40, 260, "A second narrative paragraph.", 12),
        (40, 310, "Medium section", 20), (40, 350, "A third narrative paragraph.", 12),
        (160, 400, "PART ONE", 17), (160, 433, "EARLY HISTORY", 17),
        (160, 465, "1910\x961914", 17), (40, 525, "A fourth narrative paragraph.", 12),
    ]]))
    heading, = [p for p in parsed.paragraphs if p.role == "heading_4"]
    assert heading.source_text == "PART ONE EARLY HISTORY 1910–1914"


def test_bibliography_variant_keeps_nested_sections_and_divider(tmp_path):
    parsed = PARSER.parse(pdf(tmp_path, [[
        (40, 90, "BIBLIOGRAPHY OF WORKS CITED", 18), (40, 135, "Books", 14),
        (40, 175, "Jones, A. 1910. An Early Account.", 12), (185, 207, "* * *", 12),
        (40, 239, "Smith, J. 1914. A Later Account.", 12),
    ]], toc=[[1, "Bibliography of Works Cited", 1], [2, "Books", 1]]))
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == [
        ("heading_1", "BIBLIOGRAPHY OF WORKS CITED"), ("heading_2", "Books"),
        ("reference", "Jones, A. 1910. An Early Account."), ("divider", "* * *"),
        ("reference", "Smith, J. 1914. A Later Account."),
    ]


@pytest.mark.parametrize("first_line_y", [180, 191])
def test_endnotes_join_standalone_labels_and_hanging_lines(tmp_path, first_line_y):
    parsed = PARSER.parse(pdf(tmp_path, [[
        (40, 100, "NOTES", 18), (40, 180, "1", 8),
        (66, first_line_y, "A detailed account includes more than one sentence.", 10),
        (66, first_line_y + 13, "(n.p., [1910]), from a contemporary account.", 10, "heit"),
        (40, first_line_y + 26, "2 A separate note begins on this line.", 10),
    ]]))
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == [
        ("heading_1", "NOTES"),
        ("endnote", "1 A detailed account includes more than one sentence. (n.p., [1910]), from a contemporary account."),
        ("endnote", "2 A separate note begins on this line."),
    ]


def test_endnote_hanging_continuation_keeps_page_span(tmp_path):
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 100, "NOTES", 18), (40, 490, "1 A citation is the first sentence.", 10),
         (65, 503, "A second sentence gives more detail in the endnote.", 10)],
        [(65, 105, "A final sentence continues at the hanging margin.", 10),
         (40, 118, "2 The next note.", 10)],
    ]))
    _, note, following = parsed.paragraphs
    assert (note.role, note.page_start, note.page_end, note.continues_from_prev) == ("endnote", 1, 2, True)
    assert note.source_text.endswith("A final sentence continues at the hanging margin.")
    assert (following.role, following.source_text) == ("endnote", "2 The next note.")


def test_reference_heading_variant_does_not_open_region_at_prose_prefix(tmp_path):
    parsed = PARSER.parse(pdf(tmp_path, [[
        (40, 105, "This first line ends the sentence.", 12),
        (40, 205, "references to a related series of events. According to witnesses", 12),
        (40, 305, "This remains a paragraph of the main text.", 12),
    ]]))
    assert [p.role for p in parsed.paragraphs] == ["body", "body", "body"]


def test_fragment_repair_preserves_index_entries_with_lowercase_labels(tmp_path):
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 100, "Index", 18), (40, 220, "Agriculture and local policy 12, 14, 22", 12),
         (40, 255, "bread 19, 20", 12), (40, 490, "Education and work 23, 25, 28, 32", 12)],
        [(40, 105, "industry 38, 50", 12), (40, 230, "land use 52, 58", 12)],
    ]))
    assert [p.source_text for p in parsed.paragraphs] == [
        "Index", "Agriculture and local policy 12, 14, 22", "bread 19, 20",
        "Education and work 23, 25, 28, 32", "industry 38, 50", "land use 52, 58",
    ]
    assert parsed.diagnostics.cross_page_merges == 0


def test_native_precleaning_preserves_quote_and_endnote_continuation(tmp_path):
    body = "Ordinary prose establishes the width and type size of the main text."
    quote_head = "A long quotation begins here and proceeds"
    quote_tail = "across the pages to finish its argument."
    note_head = "1 A first sentence is followed by an observation."
    note_tail = "The end of the observation is set at the hanging margin."
    pages = [
        [(40, 110, body, 12), (40, 125, body, 12),
         (65, 489, "An opening line records the original words", 11),
         (65, 503, quote_head, 11),
         (65 + fitz.get_text_length(quote_head, fontsize=11), 499, "3", 7)],
        [(93, 290, "This page intentionally left blank", 10),
         (40, 520, "Copyright material from https://example.org/archive", 9)],
        [(65, 100, quote_tail, 11),
         (65 + fitz.get_text_length(quote_tail, fontsize=11), 96, "4", 7),
         (40, 250, body, 12), (40, 280, "Notes", 18), (40, 485, note_head, 10),
         (65, 500, "One more sentence is present in this endnote.", 10)],
        [(65, 105, note_tail, 10),
         (65 + fitz.get_text_length(note_tail, fontsize=10), 101, "2", 7),
         (40, 135, "2 A distinct note begins here.", 10),
         (40, 548, "All rights reserved. Access provided by the University Library.", 7)],
    ]
    dates = ("2024-08-09T08:10:11Z", "2025-02-13T15:16:17Z", "2025-12-11T10:28:52Z", "2026-01-03T10:11:59Z")
    addresses = ("2001:db8::1", "2001:db8:5::2", "192.0.2.15", "198.51.100.4")
    for i, (rows, date, address) in enumerate(zip(pages, dates, addresses, strict=True), 1):
        slug = ("red", "green", "brown", "blue")[i - 1]
        rows.append((25, 584, f"Access record https://example.org/{slug} {date} {address} page {i}", 7))
    source = pdf(tmp_path, pages)
    parsed = PARSER.parse(source)
    quote, = [p for p in parsed.paragraphs if p.role == "blockquote"]
    note, second = [p for p in parsed.paragraphs if p.role == "endnote"]
    assert parsed.diagnostics.pages[1].kind == "blank"
    assert (quote.page_start, quote.page_end, quote.continues_from_prev) == (1, 3, True)
    assert quote.source_text.endswith(f"{quote_head}[^3] {quote_tail}[^4]")
    assert (note.page_start, note.page_end, note.continues_from_prev) == (3, 4, True)
    assert note.source_text.startswith(note_head) and note.source_text.endswith(f"{note_tail}[^2]")
    assert second.source_text == "2 A distinct note begins here."
    for paragraph, labels in ((quote, ["3", "4"]), (note, ["2"])):
        assert [(item["label"], item["offset"]) for item in refs(paragraph)] == [
            (label, paragraph.source_text.index(f"[^{label}]")) for label in labels
        ]
    fingerprints = [log for log in parsed.clean_logs if log.rule == "watermark_fingerprint"]
    assert [log.page for log in fingerprints] == [1, 2, 3, 4]
    assert all(json.loads(log.evidence_json)["pages"] == [1, 2, 3, 4] for log in fingerprints)
    assert [log.page for log in parsed.clean_logs if log.rule == "drm_notice"] == [2, 4]
    assert [log.page for log in parsed.clean_logs if log.rule == "intentional_blank"] == [2]
    scoped = PARSER.parse(source, pages=(1, 1))
    only, = scoped.clean_logs
    assert json.loads(only.evidence_json)["pages"] == [1, 2, 3, 4]


def test_endnote_hanging_indent_tracks_each_pages_mirrored_margin(tmp_path):
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 98, "Notes", 18), (40, 480, "1. The first note begins on this page.", 10),
         (65, 493, "A continuation ends at this margin.", 10),
         (40, 582, "This content was downloaded from https://example.org/archive", 8)],
        [(85, 105, "The note resumes at the mirrored hanging margin.", 10),
         (60, 118, "2. Another note starts on the next line.", 10),
         (60, 131, "3. This note has its own entry.", 10)],
    ]))
    first, second, third = [p for p in parsed.paragraphs if p.role == "endnote"]
    assert (first.page_start, first.page_end) == (1, 2)
    assert first.source_text.endswith("The note resumes at the mirrored hanging margin.")
    assert second.source_text == "2. Another note starts on the next line."
    assert third.source_text == "3. This note has its own entry."
    assert [log.rule for log in parsed.clean_logs] == ["drm_notice"]


def test_unindented_endnote_can_continue_an_unfinished_sentence(tmp_path):
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 98, "Notes", 18), (40, 480, "1. The first note begins with", 10)],
        [(60, 105, "further text at the new note margin.", 10),
         (60, 118, "2. Another note starts on the next line.", 10)],
    ]))
    first, second = [p for p in parsed.paragraphs if p.role == "endnote"]
    assert first.source_text == "1. The first note begins with further text at the new note margin."
    assert (first.page_start, first.page_end) == (1, 2)
    assert second.source_text == "2. Another note starts on the next line."


def test_blank_notice_inside_printed_prose_is_not_standalone(tmp_path):
    text = "The typesetter imprinted these words as an example:\nThis page intentionally left blank\nin the next copy of the edition."
    parsed = PARSER.parse(pdf(tmp_path, [[(40, 190, text, 12)]]))
    para, = parsed.paragraphs
    assert para.source_text == text.replace("\n", " ")
    assert not parsed.clean_logs


@pytest.mark.parametrize("baselines", [(584, 584), (559, 573, 587)])
def test_variable_fingerprint_needs_three_pages_in_one_band(tmp_path, baselines):
    rows = [[(40, 140, "Main text.", 12),
             (40, y, f"Archive record https://example.org/copy-{i} at 12:34:5{i} page {i}", 8)]
            for i, y in enumerate(baselines, 1)]
    parsed = PARSER.parse(pdf(tmp_path, rows))
    assert all(log.rule != "watermark_fingerprint" for log in parsed.clean_logs)
    assert sum("Archive record" in p.source_text for p in parsed.paragraphs) == len(rows)


@pytest.mark.parametrize(("x", "size", "head", "joined"), [
    (40, 12, "Russia is discussed next.", True),
    (49, 12, "Russia starts a new indented paragraph.", False),
    (40, 11, "Russia appears in a different point size.", False),
    (40, 12, "1. Russia appears in a list.", False),
])
def test_dangling_function_word_merges_proper_name_only_in_same_flow(tmp_path, x, size, head, joined):
    source = pdf(tmp_path, [[(40, 480, "The history of", 12)],
                            [(x, 120, head, size),
                             (40, 280, "An ordinary separate paragraph sets the baseline.", 12)]])
    parsed = PARSER.parse(source)
    assert parsed.diagnostics.cross_page_merges == int(joined)
    if joined:
        assert parsed.paragraphs[0].source_text == "The history of Russia is discussed next."


@pytest.mark.parametrize("shell", ["C H A P T E R 1", "Chapter 1: An Archival Study"])
def test_chapter_shell_joins_the_real_chapter_without_a_duplicate_entry(tmp_path, shell):
    title = "Chapter 1: An Archival Study"
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 200, shell, 18)],
        [(40, 105, "An Archival Study", 18), (40, 185, "The sustained narrative follows here.", 12),
         (40, 230, "The next paragraph stays under the existing chapter.", 12)],
    ], toc=[[1, title, 1]]))
    chapter, = parsed.chapters
    assert chapter.title == title
    assert [(p.role, p.source_text) for p in parsed.paragraphs][:1] == [("heading_1", "An Archival Study")]
    assert all(p.chapter_id == chapter.id for p in parsed.paragraphs)
    actual, = [log for log in parsed.clean_logs if log.rule == "chapter_shell"]
    assert actual.before_text == shell


def test_body_sized_separator_without_outline_merges_into_the_printed_chapter(tmp_path):
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 210, "C H A P T E R 1", 12)],
        [(40, 105, "An Archival Study", 18), (40, 185, "The narrative occupies the real chapter.", 12)],
    ]))
    assert [c.title for c in parsed.chapters] == ["Chapter 1: An Archival Study"]
    assert [p.source_text for p in parsed.paragraphs] == [
        "An Archival Study", "The narrative occupies the real chapter.",
    ]
    assert [log.rule for log in parsed.clean_logs] == ["chapter_shell"]


def test_spaced_running_labels_trim_only_furniture_and_keep_the_real_heading(tmp_path):
    parsed = PARSER.parse(pdf(tmp_path, [
        [(40, 90, "C H A P T E R 3", 17), (40, 145, "This is a substantive opening paragraph.", 12),
         (40, 525, "The first page ends here. A P P E N D I X E", 12)],
        [(40, 89, "A P P E N D I X E The next page carries on.", 12),
         (40, 160, "Its ordinary text is retained.", 12)],
    ], toc=[[1, "C H A P T E R 3", 1]]))
    assert [p.source_text for p in parsed.paragraphs] == [
        "C H A P T E R 3", "This is a substantive opening paragraph.", "The first page ends here.",
        "The next page carries on.", "Its ordinary text is retained.",
    ]
    assert [log.after_text for log in parsed.clean_logs if log.rule == "spaced_running_label"] == [
        "The first page ends here.", "The next page carries on.",
    ]


def test_uppercase_subheading_promotion_preserves_acronyms_and_scholarly_roles(tmp_path):
    parsed = PARSER.parse(pdf(tmp_path, [[
        (40, 91, "Main Chapter", 18), (40, 130, "An ordinary prose paragraph starts the chapter.", 12),
        (40, 170, "AGAINST BOYCOTT", 12), (40, 200, "USSR", 12),
        (40, 238, "RSDLP", 12), (40, 270, "CHRONOLOGY", 12),
        (40, 308, "RÉCITS ET SOURCES", 12), (40, 342, "2024 AND THE U.S. CASE", 12),
        (40, 378, "AB123.X4A56 2024", 12), (40, 415, "The chapter continues here.", 12),
        (40, 452, "Bibliography", 12), (40, 488, "UPPERCASE BOOK TITLE", 12),
    ]]))
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == [
        ("heading_1", "Main Chapter"), ("body", "An ordinary prose paragraph starts the chapter."),
        ("heading_3", "AGAINST BOYCOTT"), ("body", "USSR"), ("body", "RSDLP"),
        ("heading_3", "CHRONOLOGY"), ("heading_3", "RÉCITS ET SOURCES"), ("heading_3", "2024 AND THE U.S. CASE"),
        ("body", "AB123.X4A56 2024"), ("body", "The chapter continues here."),
        ("heading_2", "Bibliography"), ("reference", "UPPERCASE BOOK TITLE"),
    ]
