"""Offline export and PDF proofing regressions. All books and tools are temporary."""

import json
import os
import re
import subprocess
import time
from importlib.resources import files
from pathlib import Path
from unittest.mock import Mock

import pymupdf
import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.errors import RenderError
from typbook.domain.models import BookRecord, ChapterRecord, GlossaryTerm, ParagraphRecord
from typbook.renderer.typst_compiler import compile_pdf, find_compiler, resolve_font_paths
from typbook.renderer.typst_renderer import TypstRenderer
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository


@pytest.fixture
def manuscript_id(repo):
    book = repo.create_book(BookRecord(title="The River", approved_title="河流", author="林泉"))
    first = ChapterRecord(book_id=book.id, position=1, title="Upstream", title_tgt="江源")
    omitted = ChapterRecord(book_id=book.id, position=2, title="Skipped chapter")
    repo.add_chapters([omitted, first])
    rows = [
        ("heading_1", "Upstream", "过期章名"),
        ("heading_2", "The valley", "河谷"),
        ("heading_3", "Two banks", "两岸"),
        ("heading_4", "The left bank", "左岸"),
        ("body", "River water.", "江水流淌。"),
        ("blockquote", "Witness account.", "目击记述。"),
        ("caption", "A sketch", "水系示意图"),
        ("footnote", "1. Author note", "作者补记。"),
        ("endnote", "17. Historical note", "史料出处。"),
        ("body", "Awaiting translation", ""),
        ("body", "Omitted paragraph", ""),
        ("footnote", "Translator's note", "译者注：河流曾在此改道。"),
    ]
    paragraphs = [
        ParagraphRecord(
            chapter_id=first.id, id=f"p{i}", position=i, source_text=src, role=role,
            text_final=tgt, status="polished" if tgt else "pending", page_start=1,
        )
        for i, (role, src, tgt) in enumerate(rows, start=1)
    ]
    repo.add_paragraphs(reversed(paragraphs))
    repo.add_paragraphs([ParagraphRecord(
        chapter_id=omitted.id, position=1, source_text="Omitted chapter body", status="skipped",
    )])
    repo.update_translation("p11", "", "skipped")
    # Legacy translation can persist next to newer polished or draft content.
    with repo.atomic():
        repo.db.execute(
            """UPDATE paragraphs SET text_polished='早期润色', text_draft='早期初稿',
            note_refs_json='[{"label":"1","page":1,"offset":12,"resolved":true}]' WHERE id='p5'"""
        )
        repo.db.execute(
            """UPDATE paragraphs SET status='pending', translation='过期译文', text_final='',
            text_polished='目击记述。', text_draft='早期初稿' WHERE id='p6'"""
        )
        repo.db.execute(
            """UPDATE paragraphs SET status='pending', translation='过期译文', text_final='',
            text_polished='', text_draft='水系示意图' WHERE id='p7'"""
        )
    return book.id


def test_typst_escapes_untrusted_paragraph_text(repo, book, tmp_path):
    special = r"#panic $price *bold* _em_ <p> @ref book\docs [x] `code` /*comment [^1].field[^2](text)"
    repo.update_translation("p1", special, "drafted")
    output = tmp_path / "manuscript.typ"
    TypstRenderer().render(repo, book.id, output, format="typst", allow_partial=True)
    text = output.read_text(encoding="utf-8")
    for escaped in (
        r"\#panic", r"\$price", "#emph[bold]", r"\_em\_", r"\<p\>", r"\@ref", r"\\docs",
        r"\[x\]", r"\`code\`", r"\/\*comment", "#noteref[1];.field#noteref[2];(text)",
    ):
        assert escaped in text
    assert special not in text


def test_typst_renders_paired_emphasis_and_preserves_literal_stars(repo, book, tmp_path):
    repo.update_translation(
        "p1",
        "* 本章扩展版本\n1909–1911*；2 * 3；https://example.invalid/a*b*c\n"
        "*什拉赫塔*、*szlachta*、**核心结论**。*文字[^3]*.field [^*] **<文本>**",
        "drafted",
    )
    output = tmp_path / "emphasis.typ"
    TypstRenderer().render(repo, book.id, output, format="typst", allow_partial=True)
    text = output.read_text(encoding="utf-8")
    for formatted in (
        "#emph[什拉赫塔]", "#emph[szlachta]", "#strong[核心结论]",
        "#emph[文字#noteref[3]];.field", r"#noteref[\*]", r"#strong[\<文本\>]",
    ):
        assert formatted in text
    for literal in (
        r"\* 本章扩展版本", r"1909–1911\*", r"2 \* 3",
        r"https:\/\/example.invalid\/a\*b\*c",
    ):
        assert literal in text
    assert text.count("#emph[") == 3
    assert text.count("#strong[") == 2
    assert all(r"\*" + word not in text for word in ("什拉赫塔", "szlachta", "核心结论"))


def test_publication_template_spacing_and_type():
    template = files("typbook.renderer").joinpath("assets", "zh-book-v1.typ").read_text(
        encoding="utf-8"
    )
    assert "let s = body-size / 12pt" in template
    assert "let leading = (18pt - 8.75pt) * s" in template
    assert "leading: leading, spacing: leading" in template
    assert "show emph: it => text(font: kai, it.body)" in template
    quote = template.split("show quote.where(block: true):", 1)[1].split("show footnote", 1)[0]
    assert "leading: leading" in quote
    assert "block(sticky: true, breakable: false, above: above, below: below," in template
    assert "inset: (bottom: room), body)" in template and "v(-room)" in template
    assert "heading-gaps = ((0pt, 18pt), (1.4em, 0.8em), (1.2em, 0.85em), (1em, 0.7em))" in template
    assert "show heading: it => keep-heading(it.level, it.body)" in template
    assert "columns: (20pt, 1fr)" in template and "align: (right, left)" in template
    assert "set text(size: 8pt, fill: luma(50))" in template
    assert "set text(size: 9pt, fill: luma(40))" in template
    assert '#let scene-divider() = block(width: 100%, above: 0.9em, below: 0.9em' in template
    assert 'align(center, text(fill: luma(120), "*  *  *"))' in template


@pytest.mark.parametrize(("format", "mode", "marker"), [
    ("typst", "monolingual", "#scene-divider()"),
    ("typst", "bilingual", "#scene-divider()"),
    ("markdown", "bilingual", "---"),
    ("markdown", "source", "---"),
])
def test_scene_dividers_export_without_translation(repo, tmp_path, format, mode, marker):
    book = repo.create_book(BookRecord(title="Original book"))
    chapter = ChapterRecord(book_id=book.id, position=1, title="A scene", title_tgt="片段")
    repo.add_chapters([chapter])
    repo.add_paragraphs([
        ParagraphRecord(chapter_id=chapter.id, position=1, role="divider", source_text="* * *"),
        ParagraphRecord(chapter_id=chapter.id, position=2, source_text="The river rose.",
                        text_final="江水上涨。", status="drafted"),
        ParagraphRecord(chapter_id=chapter.id, position=3, role="divider", source_text="• • •",
                        text_final="过期分隔符", status="drafted"),
    ])
    output = tmp_path / f"scene.{format}"
    result = TypstRenderer().render(repo, book.id, output, format=format, mode=mode)
    text = output.read_text(encoding="utf-8")
    assert text.splitlines().count(marker) == 2
    assert "过期分隔符" not in text
    assert result.fallback_count == 0
    assert result.translated_count == (0 if mode == "source" else 1)


def test_typst_omits_overlapping_opening_title_and_keeps_its_note(repo, tmp_path):
    book = repo.create_book(BookRecord(title="Original book"))
    chapter = ChapterRecord(book_id=book.id, position=1, title="Chapter 1: Along the River, 1900–1910",
                            title_tgt="第一章 沿河")
    repo.add_chapters([chapter])
    rows = [
        ("heading_4", "CHAPTER 1\nAlong the River\n1900-1910[^*]", "重复章名"),
        ("heading_4", "The River", "河谷"),
        ("body", "The river rose.", "江水上涨。"),
        ("footnote", "* Printed title note.", "刊印说明。"),
    ]
    repo.add_paragraphs([
        ParagraphRecord(chapter_id=chapter.id, position=i, role=role, source_text=source,
                        text_final=target, status="drafted", page_start=1)
        for i, (role, source, target) in enumerate(rows, 1)
    ])
    output = tmp_path / "titles.typ"
    TypstRenderer().render(repo, book.id, output, format="typst")
    text = output.read_text(encoding="utf-8")
    assert "重复章名" not in text
    assert r"#chapter([第一章 沿河#noteref[\*];], short-title: [第一章 沿河])" in text
    assert r"#note-block[\* 刊印说明。]" in text and "#fn[" not in text
    assert text.count("刊印说明。") == 1
    assert "#heading(level: 4)[河谷]\n\n江水上涨。" in text


@pytest.mark.parametrize("options", [
    [], ["--toc"], ["--latin-font", "Source Serif 4"], ["--recto", "--colophon"],
])
def test_cli_typst_toc_and_western_font_are_independent(db_path, manuscript_id, tmp_path, options):
    output = tmp_path / "book.typ"
    result = CliRunner().invoke(app, [
        "render", str(db_path), "--book", manuscript_id, "--format", "typst",
        "--allow-partial", "--output", str(output), *options,
    ])
    assert result.exit_code == 0, result.output
    source = output.read_text(encoding="utf-8")
    assert ("show-toc: true" in source) == ("--toc" in options)
    assert ('latin-font: "Source Serif 4"' in source) == ("--latin-font" in options)
    assert ("recto: true" in source) == ("--recto" in options)
    assert ("译本说明与版权信息" in source) == ("--colophon" in options)

    template = (tmp_path / "zh-book-v1.typ").read_text(encoding="utf-8")
    assert "show-toc: false, latin-font: none" in template
    assert 'let serif = ("Source Han Serif SC", "Noto Serif CJK SC")' in template
    assert "if latin-font == none { serif } else { (latin-font, ..serif) }" in template
    assert "set text(font: body-font," in template
    assert 'show regex("[“”‘’…—–‥]"): set text(font: serif) if latin-font != none' in template
    assert re.search(
        r"if show-toc \{\s+page\(header: none, footer: none, numbering: none, \{.*?"
        r"outline\(title: \[目录\], indent: 2em, depth: 3\).*?"
        r"counter\(page\)\.update\(1\).*?\n  body",
        template,
        re.DOTALL,
    )


def _notes_book(repo, problem="none"):
    book = repo.create_book(BookRecord(title="A Study of Rivers"))
    first, second, notes = (
        ChapterRecord(book_id=book.id, position=1, title="Chapter 1: Tributaries[^1]", title_tgt="第一章 支流"),
        ChapterRecord(book_id=book.id, position=2, title="Deltas", title_tgt="河口"),
        ChapterRecord(book_id=book.id, position=3, title="Notes", title_tgt="注释"),
    )
    repo.add_chapters([first, second, notes])
    introduction = "Witness accounts."
    if problem == "repeated-reference":
        introduction += "[^1]"
    first_heading = "Appendix M" if problem == "unknown-section" else "Chapter I"
    first_label = "3" if problem == "number-gap" else "1"
    first_notes = [
        ("heading_2", first_heading, "支流注释"),
        ("endnote", f"{first_label}. Field journal.", "野外记录。"),
    ]
    if problem == "duplicate-note":
        first_notes.append(("endnote", "1. Another field journal.", "另一份野外记录。"))
    for chapter, rows in (
        (first, [("body", introduction, introduction)]),
        (second, [("heading_3", "Second survey[^1]", "第二次调查"), ("body", "New data.", "新数据。")]),
        (notes, [*first_notes, ("heading_3", "Deltas", "河口注释"), ("endnote", "1. Map.", "地图。")]),
    ):
        repo.add_paragraphs([
            ParagraphRecord(chapter_id=chapter.id, position=index, role=role,
                            source_text=source, text_final=target, status="drafted")
            for index, (role, source, target) in enumerate(rows, 1)
        ])
    return book.id


@pytest.mark.parametrize("problem", ["none", "repeated-reference", "duplicate-note", "number-gap", "unknown-section"])
def test_typst_orders_endnotes_and_links_only_unique_matches(repo, tmp_path, problem):
    output = tmp_path / "notes.typ"
    TypstRenderer().render(repo, _notes_book(repo, problem), output, format="typst", show_toc=True)
    text = output.read_text(encoding="utf-8")
    notes_body = text.split("#chapter[注释]\n", 1)[1]
    assert notes_body.index("[支流注释]") < notes_body.index("野外记录。")
    assert notes_body.index("野外记录。") < notes_body.index("[河口注释]") < notes_body.index("地图。")
    assert notes_body.count("#endnotes((") == 2 and "#heading-group" not in notes_body
    assert "short-title: [第一章 支流]" in text
    assert "#book-heading(3, [第二次调查], [第二次调查#link" in text

    definitions = re.findall(r"<((?:endnote|noteref)-[^>]+)>", text)
    targets = re.findall(r'#link\(label\("((?:endnote|noteref)-[^\"]+)"\)\)', text)
    assert sorted(definitions) == sorted(targets) == sorted(set(definitions))
    assert "endnote-c2-c3" in text and "noteref-c2-c3" in text
    if problem == "none":
        assert len(definitions) == 4
        assert '#link(label("endnote-c1-c3-n1"))[#noteref[1]]<noteref-c1-c3-n1>' in text
        assert '#link(label("noteref-c1-c3-n1"))[1]<endnote-c1-c3-n1>' in notes_body
    else:
        assert len(definitions) == 2 and "#chapter([第一章 支流#noteref[1]]" in text


def test_typst_pdf_outline_anchors_and_recto(repo, tmp_path):
    try:
        compiler = find_compiler()
        fonts = resolve_font_paths()
    except RenderError as error:
        pytest.skip(str(error))
    command = [str(compiler), "fonts"]
    for directory in fonts:
        command.extend(("--font-path", str(directory)))
    listing = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", check=True, timeout=30)
    required_fonts = {
        "Source Han Serif SC", "Source Han Sans SC", "Noto Serif CJK SC", "Noto Sans CJK SC",
    }
    if missing := required_fonts.difference(listing.stdout.splitlines()):
        pytest.skip("Typst proof fonts unavailable: " + ", ".join(sorted(missing)))

    output = tmp_path / "proof.pdf"
    result = TypstRenderer().render(
        repo, _notes_book(repo), output, typst=compiler, font_paths=fonts,
        recto=True, colophon=True, colophon_date="2026 年 3 月", show_toc=True,
    )
    assert result.diagnostics == ()
    with pymupdf.open(output) as pdf:
        bookmarks = {title: page - 1 for _, title, page in pdf.get_toc()}
        assert list(bookmarks) == ["第一章 支流", "河口", "第二次调查", "注释", "支流注释", "河口注释"]
        first, second, notes = (bookmarks[title] for title in ("第一章 支流", "河口", "注释"))
        assert (first, second, notes) == (4, 6, 8)
        assert pdf[3].get_text().strip() == ""
        assert "译本说明与版权信息" in pdf[1].get_text()
        printed_outline = pdf[2].get_text()
        assert re.search(r"第一章 支流 +\.", printed_outline)
        assert re.search(r"第二次调查 +\.", printed_outline)
        assert pdf[first].get_text().splitlines()[-1] == "1"
        assert re.search(r"第一章 支流\s*1\b", pdf[first].get_text())
        assert re.search(r"第二次调查\s*1\b", pdf[second].get_text())
        for page in (first, second):
            assert [link["page"] for link in pdf[page].get_links()] == [notes]
        assert [link["page"] for link in pdf[notes].get_links()] == [first, second]
        note_text = pdf[notes].get_text()
        assert note_text.index("支流注释") < note_text.index("野外记录。")
        assert note_text.index("野外记录。") < note_text.index("河口注释") < note_text.index("地图。")


def test_typst_colophon_recto_and_breakable_citations(repo, tmp_path):
    book = repo.create_book(BookRecord(title="Lenin’s Collected Documents", approved_title="文献汇编", author="林泉"))
    chapter = ChapterRecord(book_id=book.id, position=1, title="Documents", title_tgt="文献")
    repo.add_chapters([chapter])
    url = "https://example.invalid/a-long_archive/item?query=" + "longvalue" * 12 + "&lang=en"
    repo.add_paragraphs([
        ParagraphRecord(chapter_id=chapter.id, position=index, role=role,
                        source_text=source, text_final=source, status="drafted")
        for index, (role, source) in enumerate((
            ("body", "参阅 Lenin’s Collected Documents。"),
            ("reference", f"Bibliographic entry. {url}"),
            ("endnote", f"1. Online archive. {url}"),
        ), 1)
    ])
    output = tmp_path / "edition.typ"
    TypstRenderer().render(
        repo, book.id, output, format="typst", recto=True, colophon=True,
        colophon_date="2026 年 3 月", latin_font="Source Serif 4", show_toc=True,
    )
    text = output.read_text(encoding="utf-8")
    template = (tmp_path / "zh-book-v1.typ").read_text(encoding="utf-8")
    assert '#chapter([文献], recto: true)' in text and 'pagebreak(to: "odd", weak: true)' in template
    assert 'original-title: "Lenin’s Collected Documents"' in text and "参阅 Lenin’s Collected Documents。" in text
    assert 'text(size: 9.5pt, ..original-locale,' in template
    assert 'if lang == "en" { (lang: "en", region: "US") }' in template
    assert "colophon: (title: \"译本说明与版权信息\"" in text
    for item in (
        '("中文书名", "文献汇编")', '("原著书名", "Lenin’s Collected Documents")',
        '("著者", "林泉")', '("制本日期", "2026 年 3 月")',
        "本版系依据原著文本自动解析、机器辅助翻译并经结构化排版生成之中文阅读校样，仅供个人学习、学术查考与内部审校使用。",
        "原著之章节层级、引文、脚注、尾注、文献著录及图表编号均力求依原版体例保留；正文与注释间的上标编号与原著一一对应。",
        "专有名词、历史人名、机构与核心学术概念以全书统一术语表为准；首次出现或存在译名分歧处，得于括注中保留原文以备核查。",
        "译文虽经分阶段审校与规则质检，仍难免存在疏漏或未尽之处；引用原著观点、史料与数据，请以原版文献为准。",
        "本电子书由 Typbook 学术排版管线制作",
    ):
        assert item in text
    wrapped = re.findall(r'#text\(lang: "en"\)\[([^\]]+)\]', text)
    assert len(wrapped) == 2 and all("\u200b" in value for value in wrapped)
    assert all(value.replace("\u200b", "").replace("\\", "") == url for value in wrapped)


@pytest.mark.parametrize("format, extension", [("typst", ".typ"), ("markdown", ".md")])
@pytest.mark.parametrize("mode", ["monolingual", "bilingual"])
def test_whole_book_roles_versions_and_counts(repo, manuscript_id, tmp_path, format, extension, mode):
    output = tmp_path / "中文 书稿" / f"book{extension}"
    result = TypstRenderer().render(
        repo, manuscript_id, output, format=format, mode=mode, allow_partial=True,
    )
    assert result.output_path == output
    assert (result.chapter_count, result.translated_count, result.fallback_count) == (1, 10, 1)
    text = output.read_text(encoding="utf-8")
    for expected in ("河流", "林泉", "江源", "江水流淌。", "目击记述。", "水系示意图",
                     "作者补记。", "河流曾在此改道。", "史料出处。", "Awaiting translation"):
        assert expected in text
    for absent in ("Skipped chapter", "Omitted", "早期初稿", "早期润色", "过期译文", "过期章名"):
        assert absent not in text
    assert text.index("江水流淌。") < text.index("目击记述。") < text.index("水系示意图")
    assert text.index("Awaiting translation") < text.index("史料出处。")
    assert ("River water" in text) == (mode == "bilingual")
    if format == "typst":
        assert text.count("#chapter") == 1
        assert "#heading-group[\n" in text
        assert all(re.search(rf"#(?:heading\(level: {level}\)|book-heading\({level},)", text)
                   for level in (2, 3, 4))
        assert all(markup in text for markup in (
            "#quote(block: true)", "#caption", "#fn", "#note-block", "#endnotes",
        ))
        assert text.index("#fn") < text.index("目击记述。")
        assert "17" in text[text.index("#endnotes"):]
        assert ("#bilingual-pair" in text) == (mode == "bilingual")
        if mode == "bilingual":
            assert "#chapter([#bilingual-pair[Upstream][江源]], short-title: [江源])" in text
        else:
            assert "#chapter[江源]" in text
        relative_import = re.search(r'#import\s+"([^"]+)"', text)
        assert relative_import and not Path(relative_import[1]).is_absolute()
        template = (output.parent / relative_import[1]).resolve()
        assert template.is_relative_to(output.parent) and template.is_file()
    else:
        assert re.search(r"^# .*河流", text, re.MULTILINE)
        for hashes, heading in (("##", "江源"), ("###", "河谷"), ("####", "两岸"), ("#####", "左岸")):
            assert re.search(rf"^{hashes} .*{heading}", text, re.MULTILINE)
        assert re.search(r"^> .*目击记述。", text, re.MULTILINE)
        reference = re.search(r"^\[\^([^\]]+)\]: (.*(?:\n    .*)*)", text, re.MULTILINE)
        assert reference and "作者补记。" in reference[2]
        assert f"[^{reference[1]}]" in text[:reference.start()]
        assert re.search(r"^(?:\*\*)?17\.(?:\*\*)?(?: |\n)", text, re.MULTILINE)
        assert "**17.** >" not in text


def test_detached_typst_footnote_preserves_label_without_automatic_anchor(repo, book, tmp_path):
    repo.add_paragraphs([ParagraphRecord(
        chapter_id="c1", position=3, source_text="7. A printed note.", role="footnote",
        text_final="印刷附注。", status="drafted",
    )])
    output = tmp_path / "detached.typ"
    TypstRenderer().render(repo, book.id, output, format="typst", allow_partial=True)
    source = output.read_text(encoding="utf-8")
    assert r"#note-block[7\. 印刷附注。]" in source
    assert "#fn[" not in source
    assert "#let note-block(body)" in output.with_name("zh-book-v1.typ").read_text(encoding="utf-8")


@pytest.fixture
def print_edition(repo):
    book = repo.create_book(BookRecord(title="Collected Echoes", approved_title="回声集", author="林泉"))
    chapter = ChapterRecord(
        book_id=book.id, position=1, title="Chapter 2: The Echo (Lin)", title_tgt="第二章 回声",
    )
    repo.add_chapters([chapter])
    body = "An echo.[^1] The bells sounded.[^*] The chimes answered.[^†]"
    rows = [
        ("body", "Chapter 2.", ""),
        ("heading_2", "The Echo", ""),
        ("body", body, "恐惧。[^1]铃声。[^*]回响。[^†]"),
        ("footnote", "1. Printed note.", "第一条注。"),
        ("footnote", "* Publisher's note.", "出版附注。"),
        ("footnote", "† Author's note.", "作者附注。"),
        ("heading_2", "References", "参考文献"),
        ("reference", "Lin, Q. The Echo. River Press.", ""),
    ]
    repo.add_paragraphs([
        ParagraphRecord(
            chapter_id=chapter.id, position=i, role=role, source_text=source, text_final=target,
            status="drafted" if target else "pending", page_start=1,
            note_refs_json=json.dumps([
                {"label": label, "page": 1, "offset": body.index(f"[^{label}]")}
                for label in ("1", "*", "†")
            ]) if source == body else "[]",
        )
        for i, (role, source, target) in enumerate(rows, 1)
    ])
    return book.id


def test_typst_print_edition(repo, print_edition, tmp_path):
    output = tmp_path / "edition.typ"
    result = TypstRenderer().render(repo, print_edition, output, format="typst")
    source = output.read_text(encoding="utf-8")
    assert '#chapter[第二章 回声]' in source
    assert "Chapter 2." not in source and "#heading(level: 2)[The Echo]" not in source
    assert "恐惧。#noteref[1]" in source and source.count("#noteref[1]") == 1
    assert r"铃声。#noteref[\*]回响。#noteref[†]" in source
    assert source.count("#notes-group[") == 1
    assert source.count("#note-block[") == 3
    assert source.index("#notes-group[") < source.index("第一条注。") < source.index("参考文献")
    assert "#bib-entry[Lin, Q. The Echo. River Press.]" in source
    assert result.fallback_count == 0
    assert 'title: "回声集"' in source and 'author: "林泉"' in source
    assert 'original-title: "Collected Echoes"' in source
    template = output.with_name("zh-book-v1.typ").read_text(encoding="utf-8")
    assert "super(typographic: true, size: 0.72em, body)" in template
    assert "par(first-line-indent: 0pt, hanging-indent: 2em" in template


def test_typst_bilingual_translated_reference(repo, book, tmp_path):
    repo.add_paragraphs([ParagraphRecord(
        chapter_id="c1", position=3, role="reference", source_text="Park, T. Survey.",
        text_final="帕克，《调查报告》。", status="drafted",
    )])
    output = tmp_path / "bilingual.typ"
    TypstRenderer().render(
        repo, book.id, output, format="typst", mode="bilingual", allow_partial=True,
    )
    assert "#bib-entry(source: [Park, T. Survey.])[帕克，《调查报告》。]" in output.read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("mode", ["monolingual", "bilingual", "source"])
def test_markdown_preserves_inline_notes_and_bibliography(repo, print_edition, tmp_path, mode):
    output = tmp_path / "edition.md"
    TypstRenderer().render(repo, print_edition, output, format="markdown", mode=mode)
    markdown = output.read_text(encoding="utf-8")
    assert "Lin, Q. The Echo. River Press." in markdown
    assert ("An echo.[^1]" in markdown) == (mode != "monolingual")
    assert ("恐惧。[^1]铃声。[^*]回响。[^†]" in markdown) == (mode != "source")
    if mode == "source":
        new_db = tmp_path / "reimported.db"
        result = CliRunner().invoke(app, ["parse", str(output), "--db", str(new_db)])
        assert result.exit_code == 0, result.output
        with connect(new_db, read_only=True) as db:
            imported = BookRepository(db)
            (book,) = imported.list_books()
            (chapter,) = imported.chapters(book.id)
            (reference,) = [p for p in imported.paragraphs(chapter.id) if p.role == "reference"]
            assert reference.source_text == "Lin, Q. The Echo. River Press."


def test_source_markdown_keeps_the_existing_bibliography_title(repo, book, tmp_path):
    repo.add_paragraphs([
        ParagraphRecord(
            chapter_id="c1", position=3, role="heading_2", source_text="Bibliography of Works Cited",
        ),
        ParagraphRecord(
            chapter_id="c1", position=4, role="reference", source_text="Park, T. Survey.",
        ),
    ])
    output = tmp_path / "source.md"
    TypstRenderer().render(repo, book.id, output, format="markdown", mode="source")
    markdown = output.read_text(encoding="utf-8")
    assert "## Bibliography of Works Cited\n\nPark, T. Survey." in markdown
    assert "## References" not in markdown


def test_source_markdown_keeps_canonical_note_definitions(repo, book, tmp_path):
    repo.add_paragraphs([
        ParagraphRecord(chapter_id="c1", position=3, source_text="The river rose.[^12]"),
        ParagraphRecord(chapter_id="c1", position=4, role="footnote", source_text="[^12]: x < y"),
    ])
    output = tmp_path / "source.md"
    TypstRenderer().render(repo, book.id, output, format="markdown", mode="source")
    markdown = output.read_text(encoding="utf-8")
    assert "The river rose.[^12]" in markdown and r"[^12]: x \< y" in markdown


def test_incomplete_manuscript_rejected_before_writing(repo, manuscript_id, tmp_path):
    output = tmp_path / "not-created" / "out.typ"
    with pytest.raises(RenderError):
        TypstRenderer().render(repo, manuscript_id, output, format="typst")
    assert not output.parent.exists()


def test_custom_template_survives_portable_export(repo, book, tmp_path):
    custom = tmp_path / "zh-book-v1.typ"
    contents = b"// local typesetter's edition\n"
    custom.write_bytes(contents)
    output = tmp_path / "book.typ"
    TypstRenderer().render(repo, book.id, output, format="typst", allow_partial=True)
    assert custom.read_bytes() == contents
    imported = re.search(r'^#import\s+"([^"]+)"', output.read_text(encoding="utf-8"), re.MULTILINE)
    assert imported and not Path(imported[1]).is_absolute()
    template = (output.parent / imported[1]).resolve()
    assert template.parent == output.parent and template != custom
    assert template.read_bytes() == files("typbook.renderer").joinpath("assets", custom.name).read_bytes()


def test_cli_rejects_nonexecutable_before_creating_output(book, db_path, tmp_path):
    invalid = tmp_path / "typst.txt"
    invalid.write_text("compiler installation notes", encoding="utf-8")
    output = tmp_path / "uncreated" / "book.pdf"
    result = CliRunner().invoke(app, [
        "render", str(db_path), "--allow-partial", "--output", str(output), "--typst", str(invalid),
    ])
    assert result.exit_code != 0 and invalid.name in result.output
    assert not output.parent.exists()


def fake_executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    path.chmod(0o755)
    return path


def test_compiler_and_font_path_precedence(monkeypatch, tmp_path):
    name = "typst.exe" if os.name == "nt" else "typst"
    cli, env, path = (fake_executable(tmp_path / d / name) for d in ("CLI dir", "env", "bin"))
    monkeypatch.setenv("PATH", str(path.parent))
    monkeypatch.setenv("TYPBOOK_TYPST", str(env))
    assert find_compiler(cli) == cli
    assert find_compiler() == env
    with pytest.raises(RenderError):
        find_compiler(tmp_path / "missing-typst")
    monkeypatch.delenv("TYPBOOK_TYPST")
    assert find_compiler() == path
    fonts = (cli.parent, env.parent)
    monkeypatch.setenv("TYPBOOK_FONT_PATH", os.pathsep.join(map(str, fonts)))
    assert tuple(resolve_font_paths()) == fonts
    assert tuple(resolve_font_paths([path.parent])) == (path.parent,)
    with pytest.raises(RenderError):
        resolve_font_paths([tmp_path / "missing-font-dir"])


FONT_WARNING = "warning: UNKNOWN FONT FAMILY: Source Han Serif SC\n  at zh-book-v1.typ:17"


@pytest.mark.parametrize("existing", [False, True], ids=["new-directory", "existing-pdf"])
def test_compile_pdf_publishes_atomically(monkeypatch, tmp_path, existing):
    compiler = fake_executable(tmp_path / "tools" / "typst.exe")
    source = tmp_path / "原 稿.typ"
    source.write_text("Hello", encoding="utf-8")
    output = tmp_path / "排版 成品" / "book.pdf"
    if existing:
        output.parent.mkdir()
        output.write_bytes(b"existing print edition")
    temporary_paths = []

    def run(argv, **kwargs):
        if argv[1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "typst test", "")
        assert argv[1] == "compile"
        temporary = Path(argv[-1])
        assert temporary.parent == output.parent and temporary != output
        assert not temporary.exists()
        assert output.exists() == existing
        temporary_paths.append(temporary)
        temporary.write_bytes(b"%PDF-proof")
        return subprocess.CompletedProcess(argv, 0, "", "")

    replace = Mock(wraps=os.replace)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(os, "replace", replace)
    compile_pdf(source, output, root=tmp_path, compiler=compiler)

    replace.assert_called_once_with(temporary_paths[0], output)
    assert output.read_bytes() == b"%PDF-proof"
    assert list(output.parent.iterdir()) == [output]


@pytest.mark.parametrize(
    "failures, stderr",
    [
        (2, "failed to write PDF file (拒绝访问。 (os error 5))"),
        (1, "拒绝访问"),
        (1, "ACCESS IS DENIED"),
        (4, "OS ERROR 5"),
        (1, None),
    ],
    ids=["typst-recovers", "chinese", "english", "exhausted", "replace-recovers"],
)
def test_compile_pdf_retries_transient_write_errors(monkeypatch, tmp_path, failures, stderr):
    source = tmp_path / "book.typ"
    source.write_text("Hello", encoding="utf-8")
    output = source.with_suffix(".pdf")
    output.write_bytes(b"previous edition")
    compiler = fake_executable(tmp_path / "typst.exe")
    temporary_paths, delays, publications = [], [], []
    replace = os.replace

    def assert_no_residue():
        assert output.read_bytes() == b"previous edition"
        assert all(not path.exists() for path in temporary_paths)

    def run(argv, **kwargs):
        if argv[1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "typst test", "")
        assert argv[1] == "compile"
        assert_no_residue()
        temporary = Path(argv[-1])
        assert temporary.parent == output.parent
        assert re.fullmatch(r"\.book\.[a-f0-9]{32}\.tmp\.pdf", temporary.name)
        assert not temporary.exists() and temporary not in temporary_paths
        temporary_paths.append(temporary)
        if stderr is not None and len(temporary_paths) <= failures:
            temporary.write_bytes(b"partial output")
            return subprocess.CompletedProcess(argv, 1, "", stderr)
        temporary.write_bytes(b"%PDF-new edition")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def publish(temporary, destination):
        assert temporary == temporary_paths[-1] and destination == output
        assert output.read_bytes() == b"previous edition"
        publications.append(temporary)
        if stderr is None and len(publications) <= failures:
            raise PermissionError("temporary sharing violation")
        replace(temporary, destination)

    def sleep(delay):
        assert_no_residue()
        delays.append(delay)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(os, "replace", publish)
    monkeypatch.setattr(time, "sleep", sleep)
    args = {"root": tmp_path, "compiler": compiler}
    if failures == 4:
        with pytest.raises(RenderError, match=stderr):
            compile_pdf(source, output, **args)
        assert_no_residue()
        assert not publications
    else:
        assert compile_pdf(source, output, **args).version == "typst test"
        assert output.read_bytes() == b"%PDF-new edition"
        assert publications == (temporary_paths if stderr is None else temporary_paths[-1:])

    assert delays == [0.2, 0.5, 1.0][:failures]
    assert len(temporary_paths) == len(delays) + 1
    assert not list(tmp_path.glob(".*.tmp.pdf"))


@pytest.mark.parametrize(
    "exit_code, payload, stderr",
    [
        (0, b"%PDF-draft", FONT_WARNING),
        (1, b"%PDF-partial", "syntax error: unclosed delimiter"),
        (0, b"", "Access is denied"),
        (0, None, ""),
    ],
)
def test_failed_proof_keeps_old_pdf(monkeypatch, tmp_path, exit_code, payload, stderr):
    compiler = fake_executable(tmp_path / "tools" / "typst.exe")
    source = tmp_path / "原 稿.typ"
    source.write_text("Hello", encoding="utf-8")
    output = source.with_suffix(".pdf")
    output.write_bytes(b"existing print edition")
    before = set(tmp_path.iterdir())
    calls, delays = [], []

    def run(argv, **kwargs):
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, "typst test", "")
        calls.append(argv)
        temp = Path(argv[-1])
        assert temp.parent == output.parent and temp != output
        assert not temp.exists()
        if payload is not None:
            temp.write_bytes(payload)
        return subprocess.CompletedProcess(argv, exit_code, "", stderr)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(time, "sleep", delays.append)
    with pytest.raises(RenderError) as error:
        compile_pdf(source, output, root=tmp_path, compiler=compiler, strict_fonts=True)
    if stderr:
        assert stderr in str(error.value)
    assert set(tmp_path.iterdir()) == before
    assert output.read_bytes() == b"existing print edition"
    assert len(calls) == 1 and not delays


def test_pdf_cli_accepts_font_warnings_when_requested(repo, book, db_path, tmp_path, monkeypatch):
    compiler = fake_executable(tmp_path / "tools" / "typst.exe")
    fonts = [tmp_path / "字体 A", tmp_path / "Fonts B"]
    for directory in fonts:
        directory.mkdir()
    output = tmp_path / "排版 成品" / "book.pdf"
    source = output.with_suffix(".typ")
    calls = []

    def run(argv, **kwargs):
        argv = list(map(str, argv))
        calls.append(argv)
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, "typst test-version", "")
        assert argv[:-1] == [
            str(compiler), "compile", "--root", str(output.parent), "--font-path", str(fonts[0]),
            "--font-path", str(fonts[1]), str(source),
        ]
        assert kwargs["encoding"].lower() == "utf-8" and kwargs["errors"] == "replace"
        assert source.is_file()
        Path(argv[-1]).write_bytes(b"%PDF-proof")
        return subprocess.CompletedProcess(argv, 0, "", FONT_WARNING)

    monkeypatch.setattr(subprocess, "run", run)
    result = CliRunner().invoke(app, [
        "render", str(db_path), "--allow-partial", "--allow-fallback-fonts", "--output", str(output),
        "--typst", str(compiler), "--font-path", str(fonts[0]), "--font-path", str(fonts[1]),
    ], terminal_width=160)
    assert result.exit_code == 0, result.output
    assert "test-version" in result.output and "Source Han Serif SC" in result.output
    assert len(calls) == 2
    assert output.read_bytes() == b"%PDF-proof"


@pytest.mark.parametrize("format, extension", [("typst", ".typ"), ("markdown", ".md")])
def test_cli_exports_without_compiler(db_path, manuscript_id, format, extension, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Source-only exports must work without a Typst binary")

    monkeypatch.setattr(subprocess, "run", forbidden)
    result = CliRunner().invoke(app, ["render", str(db_path), "--format", format, "--allow-partial"])
    assert result.exit_code == 0, result.output
    assert "江水流淌。" in db_path.with_suffix(extension).read_text(encoding="utf-8")


def test_cli_render_selected_chapter_checks_only_its_translations(repo, book, db_path, tmp_path):
    repo.update_translation("p3", "他们离开了城市。", "drafted")
    output = tmp_path / "selected.md"
    result = CliRunner().invoke(app, [
        "render", str(db_path), "--format", "markdown", "--chapters", "2", "--output", str(output),
    ])
    assert result.exit_code == 0, result.output
    markdown = output.read_text(encoding="utf-8")
    assert "## 第 2 章" in markdown and "他们离开了城市。" in markdown
    assert "## 第 1 章" not in markdown and "A river ran east." not in markdown


@pytest.fixture
def chapter_range(repo):
    book = repo.create_book(BookRecord(title="Original book", approved_title="译书名"))
    chapters = [
        ChapterRecord(book_id=book.id, position=10 * i, title=f"Section {i}", title_tgt=f"译章 {i}")
        for i in range(1, 5)
    ]
    repo.add_chapters(reversed(chapters))
    repo.add_paragraphs([
        ParagraphRecord(
            chapter_id=chapter.id, position=1, source_text=f"Source {i}: x < y & y > 0.",
            text_final="这行已译。" if i == 3 else "", status="drafted" if i == 3 else "pending",
        )
        for i, chapter in enumerate(chapters, 1)
    ])
    return chapters


def test_cli_source_markdown_exports_chapter_range_and_reimports(
    repo, db_path, chapter_range, tmp_path,
):
    repo.add_paragraphs([
        ParagraphRecord(chapter_id=chapter_range[2].id, position=i, role=role, source_text=source)
        for i, (role, source) in enumerate((
            ("heading_2", "More details"),
            ("caption", "Figure 1: Your book"),
            ("footnote", "7. Publisher note."),
            ("endnote", "17. Archived note."),
        ), 2)
    ])
    output = tmp_path / "source.md"
    runner = CliRunner()
    result = runner.invoke(app, [
        "render", str(db_path), "--format", "markdown", "--mode", "source",
        "--chapters", "1,3-4", "--output", str(output),
    ])
    assert result.exit_code == 0, result.output
    markdown = output.read_text(encoding="utf-8")
    assert re.findall(r"^# (.*)$", markdown, re.MULTILINE) == ["Section 1", "Section 3", "Section 4"]
    assert "Source 2:" not in markdown
    assert all(target not in markdown for target in ("译书名", "译章", "这行已译。"))
    assert r"Source 3: x \< y \& y \> 0." in markdown

    new_db = tmp_path / "reimported.db"
    result = runner.invoke(app, ["parse", str(output), "--db", str(new_db)])
    assert result.exit_code == 0, result.output
    with connect(new_db, read_only=True) as db:
        imported = BookRepository(db)
        (book,) = imported.list_books()
        chapters = imported.chapters(book.id)
        assert [chapter.title for chapter in chapters] == ["Section 1", "Section 3", "Section 4"]
        paragraphs = imported.paragraphs(chapters[1].id)
        assert paragraphs[1].source_text == "Source 3: x < y & y > 0."
        assert [p.role for p in paragraphs] == [
            "heading_1", "body", "heading_2", "caption", "footnote", "footnote",
        ]
        assert paragraphs[-2].source_text.endswith("7. Publisher note.")
        assert paragraphs[-1].source_text.endswith("17. Archived note.")


def test_cli_skip_chapter_range_and_repeated_chapter_options(repo, db_path, chapter_range):
    runner = CliRunner()
    command = ["skip-chapter", str(db_path)]
    result = runner.invoke(app, [*command, "--chapters", "1,3-4"])
    assert result.exit_code == 0, result.output
    assert [repo.paragraphs(c.id)[0].status for c in chapter_range] == [
        "skipped", "pending", "skipped", "skipped",
    ]

    result = runner.invoke(app, [*command, "--chapter", "1", "--chapter", "3", "--unskip"])
    assert result.exit_code == 0, result.output
    assert [repo.paragraphs(c.id)[0].status for c in chapter_range] == [
        "pending", "pending", "drafted", "skipped",
    ]


def test_cli_glossary_limit_only_affects_table(repo, book, db_path, tmp_path):
    for source in ("Beta", "Alpha"):
        repo.save_term(GlossaryTerm(book_id=book.id, term_src=source, term_tgt=f"译 {source}"))
    runner = CliRunner()
    command = ["glossary", str(db_path), "--limit", "1"]
    result = runner.invoke(app, command)
    assert result.exit_code == 0, result.output
    assert "Alpha" in result.output and "Beta" not in result.output

    export = tmp_path / "terms.tsv"
    result = runner.invoke(app, [*command, "--export", str(export)])
    assert result.exit_code == 0, result.output
    assert "Beta" in export.read_text(encoding="utf-8")


@pytest.mark.parametrize("target", ["ir", "original_pdf"])
def test_cli_preserves_input_files(repo, book, db_path, tmp_path, monkeypatch, target):
    original = db_path.with_suffix(".pdf")
    original.write_bytes(b"Original input PDF")
    with repo.atomic():
        repo.db.execute("UPDATE books SET source_path=? WHERE id=?", (str(original), book.id))
    command = ["render", str(db_path), "--allow-partial"]
    if target == "ir":
        command += ["--format", "markdown", "--output", str(db_path)]
    else:
        tool = fake_executable(tmp_path / "bin" / "typst.exe")
        command += ["--typst", str(tool)]

    def forbidden(*args, **kwargs):
        pytest.fail("Input collisions must be caught before the compiler starts")

    monkeypatch.setattr(subprocess, "run", forbidden)
    before = db_path.read_bytes()
    result = CliRunner().invoke(app, command)
    assert result.exit_code != 0
    assert db_path.read_bytes() == before and original.read_bytes() == b"Original input PDF"
    assert not db_path.with_suffix(".typ").exists()
