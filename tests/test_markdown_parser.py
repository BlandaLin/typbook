from hashlib import sha256

import httpx
import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.models import BookRecord, SourceType
from typbook.ocr.client import DeepSeekToolsOCRClient
from typbook.parser.markdown_parser import MarkdownBookParser, clean_grounding
from typbook.parser.text import normalize_glyphs
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository

PARSER = MarkdownBookParser()


def parse_markdown(text):
    return PARSER.parse_text(text, book=BookRecord(id="test-book", title="A Markdown book"))


def test_safe_glyph_cleanup_leaves_unicode_notes_case_and_spacing_intact():
    dirty = "ﬀ ﬁ ﬂ ﬃ ﬄ ﬅ ﬆ\tA\ufffd\u200b\u2060\ufeff\x00\x7fB\n1914¹ Å ①"
    assert normalize_glyphs(dirty) == "ff fi fl ffi ffl ft st\tAB\n1914¹ Å ①"


@pytest.mark.parametrize("source_type", [SourceType.MARKDOWN, SourceType.OCR])
def test_markdown_and_ocr_clean_wrapped_prose_without_joining_separate_blocks(source_type):
    parsed = PARSER.parse_text(
        "The ﬂag in 1914¹ was un\u200bmis-\r\ntak-\nably ﬁxed.\ufffd\n\n"
        "> It was over-\n> stated.\n\n"
        "left-\n\nright\n\n"
        "```text\nleft-\nright\n```\n",
        book=BookRecord(title="Wrapped pages", source_type=source_type),
    )
    assert parsed.book.source_type == source_type
    assert [paragraph.source_text for paragraph in parsed.paragraphs] == [
        "The flag in 1914[^1] was unmistakably fixed.",
        "It was overstated.",
        "left-",
        "right",
        "```text\nleft-\nright\n```",
    ]
    assert all("19141" not in paragraph.source_text for paragraph in parsed.paragraphs)


@pytest.mark.parametrize(("source", "expected"), [
    ("*Archive¹* and “the file”¹². The hearing?⁰⁴¹",
     "*Archive[^1]* and “the file”[^12]. The hearing?[^041]"),
    ("1699¹ 1700² 2099³ 2100⁴ 1914¹²³⁴ 1909-1914¹",
     "1699¹ 1700[^2] 2099[^3] 2100⁴ 1914¹²³⁴ 1909-1914[^1]"),
    ("m² cm³ mm² ft² yd² in² 2⁸ x² n² a² 1e³ V=length² A*mass²*B",
     "m² cm³ mm² ft² yd² in² 2⁸ x² n² a² 1e³ V=length² A*mass²*B"),
    ("(x+y)² $velocity²$ `Archive¹` (report)²", "(x+y)² $velocity²$ `Archive¹` (report)[^2]"),
])
def test_only_safe_superscript_note_contexts_are_normalized(source, expected):
    (paragraph,) = parse_markdown(source).paragraphs
    assert paragraph.source_text == expected


def test_closing_fence_is_a_hard_boundary_and_code_stays_literal():
    code = (
        "````python\n"
        "def read():\n"
        "\n"
        "    # <|ref|>header<|/ref|><|det|>[[0,0,1,1]]<|/det|>\n"
        "    # <!-- typbook:page 99 -->\n"
        "    ```\n"
        "    return 1  \n"
        "````"
    )
    parsed = parse_markdown(code + "\nRegular prose is on the next line.\n")
    assert [p.source_text for p in parsed.paragraphs] == [code, "Regular prose is on the next line."]
    assert parsed.clean_logs == ()
    assert parsed.diagnostics.total_pages == 1
    triple = "```text\nfirst\n\n  second\n```"
    parsed = parse_markdown(triple + "\nafter the closing fence")
    assert [p.source_text for p in parsed.paragraphs] == [triple, "after the closing fence"]


def test_deepseek_grounding_drops_only_labelled_furniture_and_keeps_audit():
    markdown = (
        "<!-- typbook:page 12 -->\n"
        "<|ref|>header<|/ref|><|det|>[[0,0,80,6]]<|/det|>\n"
        "A running header\n"
        "<|ref|>title<|/ref|>\n<|det|>[[0,6,80,12]]<|/det|>\n"
        "# Chapter title\n"
        "<|ref|>text<|/ref|><|det|>\n[[0,12,80,90]]\n<|/det|>\n"
        "This important inter-\n"
        "national passage includes a page number, 12.\n\n"
        "<|ref|>page_number<|/ref|><|det|>[[5,95,10,99]]<|/det|>12\n"
        "<|ref|>footer<|/ref|><|det|>[[12,95,50,99]]<|/det|>Footnote to the edition\n"
    )
    parsed = parse_markdown(markdown)
    assert [p.role for p in parsed.paragraphs] == ["heading_1", "body"]
    assert [p.source_text for p in parsed.paragraphs] == [
        "Chapter title", "This important international passage includes a page number, 12.",
    ]
    assert [(log.rule, log.before_text, log.page) for log in parsed.clean_logs] == [
        ("running_header", "A running header", 12),
        ("page_number", "12", 12),
        ("running_footer", "Footnote to the edition", 12),
    ]
    cleaned, logs = clean_grounding(markdown, book=parsed.book)
    assert "<|ref|>" not in cleaned and "<|det|>" not in cleaned
    assert logs == parsed.clean_logs
    assert all(p.page_start == p.page_end == 12 for p in parsed.paragraphs)


def test_grounding_preserves_untagged_structures_after_furniture():
    furniture = "<|ref|>header<|/ref|><|det|>[[0,0,50,6]]<|/det|>\n\nRunning title\n"
    parsed = parse_markdown(
        furniture + "# Untagged heading\n"
        + furniture + "Column | Value\n--- | ---\nx | y\n"
        + furniture + "```\nliteral code\n```\n"
        + "<|ref|>title<|/ref|><|det|>[[0,0,50,6]]<|/det|> Plain tagged title\n"
    )
    assert [p.source_text for p in parsed.paragraphs] == [
        "Untagged heading", "| Column | Value |\n| --- | --- |\n| x | y |", "```\nliteral code\n```",
        "Plain tagged title",
    ]
    assert [c.title for c in parsed.chapters] == ["Untagged heading", "Plain tagged title"]
    assert [log.before_text for log in parsed.clean_logs] == ["Running title"] * 3


@pytest.mark.parametrize("pipe", ["|", "｜"])
@pytest.mark.parametrize("location", ["det", "box"])
def test_grounding_removes_location_tags_and_coordinates(pipe, location):
    parsed = parse_markdown(
        f"<{pipe}ref{pipe}>sub_title<{pipe}/ref{pipe}>"
        f"<{pipe}{location}{pipe}>\n[[132,81,395,111]]\n<{pipe}/{location}{pipe}>\n"
        "Prologue\n\n"
        "The first sentence.\n"
        f"<{pipe}ref{pipe}>stamp<{pipe}/ref{pipe}>Library stamp\n"
    )
    assert [p.source_text for p in parsed.paragraphs] == ["Prologue", "The first sentence."]
    assert [p.role for p in parsed.paragraphs] == ["heading_2", "body"]
    assert [(log.rule, log.before_text) for log in parsed.clean_logs] == [("stamp", "Library stamp")]


@pytest.fixture
def deepseek_layout_pages():
    def block(kind, text):
        return f"<｜ref｜>{kind}<｜/ref｜><｜box｜>[[12,20,220,70]]<｜/box｜>{text}"

    return [
        {
            "object": "ocr.result",
            "pages": [{"index": 0, "text": "\n".join(block(*item) for item in layout)}],
        }
        for layout in (
            [
                ("title", "Chapter One"),
                ("sub_title", "The Inquiry"),
                ("text", "The archive opened in 1914¹ during the war.³"),
                ("text", "The surveyed area was 50 km². The margin read 10³ and E=mc²."),
                ("text", "The clerk compared the records"),
                ("page_number", "12"),
            ],
            [
                ("header", "Running title"),
                ("text", "with the letters in the file."),
                ("text", "The inquiry ended that evening."),
                ("sub_title", "###The Return"),
                ("text", "The next morning brought new evidence."),
            ],
        )
    ]


def test_deepseek_tools_layout_preserves_paragraphs_and_cross_page_continuation(deepseek_layout_pages):
    def respond(request):
        assert request.url.path == "/v1/tools/ocr"
        assert request.headers["content-type"].startswith("multipart/form-data;")
        for page, payload in enumerate(deepseek_layout_pages, start=12):
            if f'filename="page_{page}.jpg"'.encode() in request.content:
                return httpx.Response(200, json=payload)
        raise AssertionError("Unexpected OCR page")

    with DeepSeekToolsOCRClient(
        base_url="http://127.0.0.1:8000/v1", transport=httpx.MockTransport(respond),
    ) as client:
        markdown = "\n".join(
            f"<!-- typbook:page {page} -->\n{client.recognize(b'synthetic', page).raw_markdown}"
            for page in (12, 13)
        )
    book = BookRecord(id="scan", title="Synthetic scan", source_type=SourceType.OCR)
    cleaned, _ = clean_grounding(markdown, book=book)
    assert "# Chapter One\n\n## The Inquiry\n\nThe archive" in cleaned
    assert "\n\n### The Return\n\nThe next morning" in cleaned
    parsed = PARSER.parse_text(markdown, book=book)
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == [
        ("heading_1", "Chapter One"),
        ("heading_2", "The Inquiry"),
        ("body", "The archive opened in 1914[^1] during the war.[^3]"),
        ("body", "The surveyed area was 50 km². The margin read 10³ and E=mc²."),
        ("body", "The clerk compared the records with the letters in the file."),
        ("body", "The inquiry ended that evening."),
        ("heading_3", "The Return"),
        ("body", "The next morning brought new evidence."),
    ]
    merged = parsed.paragraphs[4]
    assert (merged.page_start, merged.page_end, merged.continues_from_prev) == (12, 13, True)
    assert parsed.diagnostics.cross_page_merges == 1
    assert [(log.rule, log.page) for log in parsed.clean_logs] == [
        ("page_number", 12), ("running_header", 13),
    ]


def test_heading_footnote_blockquote_captions_and_other_markdown_boundaries():
    parsed = parse_markdown(
        "An untitled preface.\n\n"
        "## A chapter\n"
        "### A subsection\n"
        "#### A detail\n"
        "> A quotation\n> on two lines\n"
        "[^note]: A footnote\n    with an indented continuation\n"
        "Fig. 1: A caption\n\n"
        "表 2 示例\n\n"
        "![Diagram](diagram.jpg)\na caption under the image\n\n"
        "Term | Meaning\n--- | ---\none | two\n"
        "$$\nx = y + z\n$$\n"
        "- First item\n  continued here\n- Second item\n"
        "---\n"
        "Ordinary text on a first line\nand a second line.\n"
        "## Last chapter\nLast paragraph."
    )
    assert [chapter.title for chapter in parsed.chapters] == ["Body", "A chapter", "Last chapter"]
    assert [p.role for p in parsed.paragraphs] == [
        "body", "heading_2", "heading_3", "heading_4", "blockquote", "footnote",
        "caption", "caption", "figure", "table", "verbatim", "body", "divider", "body",
        "heading_2", "body",
    ]
    assert [p.source_text for p in parsed.paragraphs[8:14]] == [
        "a caption under the image", "| Term | Meaning |\n| --- | --- |\n| one | two |", "$$\nx = y + z\n$$",
        "- First item\n  continued here\n- Second item", "---",
        "Ordinary text on a first line and a second line.",
    ]
    assert all(p.page_start is None for p in parsed.paragraphs)
    assert all(p.chapter_id in {c.id for c in parsed.chapters} for p in parsed.paragraphs)


def test_short_standalone_image_caption_across_a_blank_line():
    parsed = parse_markdown(
        "![Image](diagram.jpg)\n\nA short description.\n\n"
        "![Another image](second.jpg)\n\nAn ordinary paragraph\nwrapped over two lines.\n"
    )
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == [
        ("figure", "A short description."), ("figure", "Another image"),
        ("body", "An ordinary paragraph wrapped over two lines."),
    ]


def test_notes_are_classified_before_unescaping_non_code_text():
    code = "```text\n\\* literal code\n```"
    parsed = parse_markdown(
        "\\* Note text\n† Dagger note\n‡ Double dagger note\n[^1]: Numbered note\n"
        "* bullet\n\n"
        r"\[brackets\] \_ \(parentheses\) \- \# \* `\*` ``\_ with ` inside`` \*"
        "\n\n" + code
    )
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == [
        ("footnote", "* Note text"),
        ("footnote", "† Dagger note"),
        ("footnote", "‡ Double dagger note"),
        ("footnote", "[^1]: Numbered note"),
        ("body", "* bullet"),
        ("body", r"[brackets] _ (parentheses) - # * `\*` ``\_ with ` inside`` *"),
        ("verbatim", code),
    ]


@pytest.mark.parametrize("heading", [
    "References", "Bibliography", "Works Cited", "参考文献", "Selected bibliography",
    "BIBLIOGRAPHY OF WORKS CITED", "Further Reading",
])
def test_markdown_reference_entries_keep_their_role_across_page_anchors(heading):
    markdown = (
        "<!-- typbook:page 1 -->\n# Chapter\n\nA printed statement.[^12]\n\n"
        f"## {heading}\n\n"
        "Arden, M. 2015. A Study for Readers.\nOne University Press.\n\n"
        "<!-- typbook:page 2 -->\n"
        "- Baker, A. 2020. Photographs and Plates.\n  Second University Press.\n"
        "- Cross, E. 2022. A Third Book.\n\n"
        "[^12]: A page footnote\n\n"
        "## Index\n\nAntenna, 19, 30, 45\n\n"
        "# A new chapter\n\nNormal prose."
    )
    parsed = parse_markdown(markdown)
    assert [c.title for c in parsed.chapters] == ["Chapter", "A new chapter"]
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == [
        ("heading_1", "Chapter"), ("body", "A printed statement.[^12]"), ("heading_2", heading),
        ("reference", "Arden, M. 2015. A Study for Readers. One University Press."),
        ("reference", "- Baker, A. 2020. Photographs and Plates. Second University Press."),
        ("reference", "- Cross, E. 2022. A Third Book."), ("footnote", "[^12]: A page footnote"),
        ("heading_2", "Index"), ("body", "Antenna, 19, 30, 45"),
        ("heading_1", "A new chapter"), ("body", "Normal prose."),
    ]
    partial = PARSER.parse_text(markdown, book=parsed.book, pages=(2, 2))
    assert [p.role for p in partial.paragraphs[:3]] == ["reference", "reference", "footnote"]


def test_markdown_dividers_are_standalone_and_do_not_match_symbol_prefixes():
    dividers = ["* * *", "***", "---", "— — —", "• • •", "___"]
    prose = ["***emphasis***", "---prefix", "A * * * fragment", "```\n---\n```"]
    parsed = parse_markdown("\n\n".join(dividers + prose))
    assert [(p.role, p.source_text) for p in parsed.paragraphs] == (
        [("divider", text) for text in dividers] + [("body", text) for text in prose[:-1]]
        + [("verbatim", prose[-1])]
    )


@pytest.mark.parametrize("next_heading", ["## A new chapter", "### Notes", "### Endnotes"])
def test_markdown_reference_region_ends_at_chapter_or_notes_heading(next_heading):
    parsed = parse_markdown(
        "# Part One\n\n## Chapter One\n\nOpening prose.\n\n"
        "# Bibliography\n\nArden, M. 2015. A Study for Readers.\n\n"
        f"{next_heading}\n\nMore prose."
    )
    assert parsed.paragraphs[-3].role == "reference"
    assert parsed.paragraphs[-1].role == "body"


@pytest.mark.parametrize("next_page", [2, 3])
def test_page_anchor_continuations_require_adjacent_physical_pages(next_page):
    parsed = parse_markdown(
        "# Chapter\n\n"
        "<!-- typbook:page 1 -->\n"
        "The long passage ends with an inter-\n\n"
        f"<!-- typbook:page {next_page} -->\n\n"
        "national story.\n\n"
        f"<!-- typbook:page {next_page + 1} -->\n"
        "A separate paragraph."
    )
    heading, *body = parsed.paragraphs
    assert heading.page_start is None
    expected = [(1, 2, True), (3, 3, False)] if next_page == 2 else [
        (1, 1, False), (3, 3, False), (4, 4, False),
    ]
    assert [(p.page_start, p.page_end, p.continues_from_prev) for p in body] == expected
    assert parsed.diagnostics.cross_page_merges == int(next_page == 2)
    if next_page == 2:
        assert body[0].source_text == "The long passage ends with an international story."


@pytest.mark.parametrize(
    "left, right, expected",
    [
        ("The file is pri-", "vate today.", "The file is private today."),
        ("The file is —", "private today.", "The file is — private today."),
        ("For several rea-", "sons we paused.", "For several reasons we paused."),
        ("They wrote Comin-", "tern on the board.", "They wrote Comintern on the board."),
        ("She said “wait”", "-- then she left.", "She said “wait” -- then she left."),
        ("The light faded --", "… until dawn.", "The light faded -- … until dawn."),
        ("还未结束——", "下页继续。", "还未结束——下页继续。"),
        ("「We chose", "Morgan.」", "「We chose Morgan.」"),
        ("The whole council voted unanimously FOR", "Morgan.",
         "The whole council voted unanimously FOR Morgan."),
        ("The whole council voted at noon;", "Morgan abstained.",
         "The whole council voted at noon; Morgan abstained."),
    ],
)
def test_page_notes_follow_the_complete_blockquote(left, right, expected):
    parsed = parse_markdown(
        f"<!-- typbook:page 1 -->\n> {left}\n\\* Footnote\n† Another note\n"
        f"<!-- typbook:page 2 -->\n{right}\n\nA separate paragraph."
    )
    quote, *notes, body = parsed.paragraphs
    assert (quote.role, quote.source_text) == ("blockquote", expected)
    assert (quote.page_start, quote.page_end, quote.continues_from_prev) == (1, 2, True)
    assert [(p.role, p.source_text, p.page_start, p.position) for p in notes] == [
        ("footnote", "* Footnote", 1, 2),
        ("footnote", "† Another note", 1, 3),
    ]
    assert (body.source_text, body.page_start, body.position) == ("A separate paragraph.", 2, 4)
    assert parsed.diagnostics.cross_page_merges == 1


def test_capitalized_page_continuation_completes_unclosed_blockquote_before_footnote():
    parsed = parse_markdown(
        "<!-- typbook:page 1 -->\n> “The council named him a\n\\* Note\n"
        "<!-- typbook:page 2 -->\nMinister before dawn.”"
    )
    quote, note = parsed.paragraphs
    assert (quote.role, quote.source_text) == (
        "blockquote", "“The council named him a Minister before dawn.”",
    )
    assert (quote.page_start, quote.page_end, quote.continues_from_prev) == (1, 2, True)
    assert (note.role, note.source_text, note.page_start, note.position) == (
        "footnote", "* Note", 1, 2,
    )


@pytest.mark.parametrize(
    "left, page, right",
    [
        ("> A pri-", 3, "vate file."),
        ("> She said “wait.”", 2, "then she left."),
        ("> She said “wait.”[^1][^2]", 2, "then she left."),
        ("> Her answer:", 2, "then she left."),
        ("> Her answer", 2, "Then she left."),
        ("> “The council named him a", 3, "Minister before dawn.”"),
        ("> “We should wait.", 2, "Then she left."),
        ("> The council voted at noon —", 2, "Morgan abstained."),
        ("> A pri-\n```\ncode\n```", 2, "vate file."),
        ("> A pri-", 2, "```\ncode\n```\nvate file."),
    ],
)
def test_page_notes_do_not_bypass_continuation_boundaries(left, page, right):
    parsed = parse_markdown(
        f"<!-- typbook:page 1 -->\n{left}\n\\* Footnote\n<!-- typbook:page {page} -->\n{right}"
    )
    assert parsed.diagnostics.cross_page_merges == 0
    assert parsed.paragraphs[0].page_end == 1
    note = next(p for p in parsed.paragraphs if p.role == "footnote")
    assert (note.source_text, note.page_start, note.page_end) == ("* Footnote", 1, 1)


def test_markdown_cli_parse_replace_estimate_and_typst_render(tmp_path):
    source = tmp_path / "book.md"
    source.write_text("# A chapter\n\nA useful paragraph.\n\n\\* Note text\n", encoding="utf-8")
    db = tmp_path / "output" / "book.db"
    output = tmp_path / "rendered.typ"
    runner = CliRunner()
    args = [
        "parse", str(source), "--db", str(db), "--title", "Custom title", "--author", "Author",
        "--source-lang", "fr", "--target-lang", "zh-TW",
    ]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    renamed = tmp_path / "copy.markdown"
    renamed.write_bytes(source.read_bytes())
    args[1] = str(renamed)
    duplicate = runner.invoke(app, args)
    assert duplicate.exit_code and "already exists" in " ".join(duplicate.output.split())
    assert runner.invoke(app, args + ["--replace"]).exit_code == 0
    with connect(db) as conn:
        repo = BookRepository(conn)
        book, = repo.list_books()
        assert book.source_type == SourceType.MARKDOWN
        assert (book.title, book.author, book.source_language, book.target_language) == (
            "Custom title", "Author", "fr", "zh-Hant",
        )
        assert book.source_sha256 == sha256(source.read_bytes()).hexdigest()
        chapter, = repo.chapters(book.id)
        assert [(p.role, p.source_text) for p in repo.paragraphs(chapter.id)] == [
            ("heading_1", "A chapter"),
            ("body", "A useful paragraph."),
            ("footnote", "* Note text"),
        ]
    estimated = runner.invoke(app, ["estimate", str(db)])
    assert estimated.exit_code == 0 and "Balanced" in estimated.output
    rendered = runner.invoke(app, [
        "render", str(db), "--format", "typst", "--allow-partial", "--output", str(output),
    ])
    assert rendered.exit_code == 0, rendered.output
    typst = output.read_text(encoding="utf-8")
    assert "A useful paragraph." in typst
    assert r"#note-block[\* Note text]" in typst
    assert r"\\\*" not in typst
