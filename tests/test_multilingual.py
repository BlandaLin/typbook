"""Offline multilingual parsing, translation and publication regressions."""

from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from typbook.domain.languages import (
    normalize_source_language,
    normalize_target_language,
    publication_labels,
)
from typbook.domain.models import BookRecord, ChapterRecord, GlossaryTerm, ParagraphRecord
from typbook.parser.markdown_parser import MarkdownBookParser
from typbook.parser.text import NoteRef, join_text, unwrap_words
from typbook.renderer.typst_renderer import TypstRenderer
from typbook.translator.audit import audit_book
from typbook.translator.client import LLMResponse
from typbook.translator.prefix import build_chapter_prefix, translation_prefix
from typbook.translator.scheduler import translate_book
from typbook.translator.term_cluster import scan_book_terms
from typbook.translator.terms import TermEvidence


@pytest.mark.parametrize(("left", "right", "merged"), [
    ("cré-", "èrent", "créèrent"),
    ("grö-", "ßere", "größere"),
    ("под-", "ъём", "подъём"),
    ("сё-", "ла", "сёла"),
    ("cre\u0301-", "èrent", "cre\u0301èrent"),
])
def test_multilingual_wrapped_prose_preserves_note_offsets(left, right, merged):
    ref = NoteRef("2", 1, 2, ())
    joined, (moved,) = join_text(left, (), right, (ref,))
    assert (joined, moved.offset) == (merged, len(left))
    assert unwrap_words(f"{left}\r\n{right}") == merged
    (paragraph,) = MarkdownBookParser().parse_text(
        f"<!-- typbook:page 1 -->\n{left}\n<!-- typbook:page 2 -->\n{right} ①。",
        book=BookRecord(title="Wrapped text"),
    ).paragraphs
    assert paragraph.source_text == f"{merged} ①。"


@pytest.mark.parametrize(("left", "right"), [
    ("學-", "術"), ("日-", "かな"), ("かな-", "カナ"), ("pré-", "язык"), ("при-", "école"), ("pré-", "État"),
])
def test_wrapped_prose_keeps_cross_script_and_uppercase_hyphens(left, right):
    assert unwrap_words(f"{left}\n{right}") == f"{left}\n{right}"
    assert "-" in join_text(left, (), right, ())[0]


def _language_book(repo, source_language, target_language, passages):
    book = repo.create_book(BookRecord(
        title="Language sample", source_language=source_language, target_language=target_language,
    ))
    chapter = ChapterRecord(book_id=book.id, position=1)
    repo.add_chapters([chapter])
    repo.add_paragraphs([
        ParagraphRecord(id=f"p{i}", chapter_id=chapter.id, position=i, source_text=source,
                        text_final=target, status="drafted" if target else "pending")
        for i, (source, target) in enumerate(passages, 1)
    ])
    return book.id


@pytest.mark.parametrize(("language", "passages", "names", "noise"), [
    ("ru", ["На встрече Ленин говорил. Государственная Дума собралась. Большевики спорили.",
            "В Москве Ленин выступил. Большевики ответили. Государственная Дума голосовала."],
     {"Ленин", "Большевики", "Государственная Дума"}, {"На", "В", "Государственная", "Дума"}),
    ("fr", ["Le livre cite Émile Durkheim et Étienne. La presse réagit.",
            "Les chercheurs relisent Émile Durkheim. Le rapport cite Étienne."],
     {"Émile Durkheim", "Étienne"}, {"Le", "La", "Les", "Durkheim"}),
    ("de", ["Die Arbeit von Käthe Kollwitz war bekannt. Müller schrieb über die Arbeit.",
            ("Das Archiv würdigt Käthe Kollwitz. Die Arbeit, sagte Müller, sei wichtig. "
             "Kurt Singer, Kurt Singer und Kurt Singer wurden erwähnt.")],
     {"Käthe Kollwitz", "Müller"}, {"Die", "Das", "Arbeit", "Kurt Singer", "Kollwitz"}),
])
def test_recurrent_academic_names(repo, language, passages, names, noise):
    book_id = _language_book(repo, language, "zh-Hans", [(p, "") for p in passages])
    candidates = {c.term_src: c for c in scan_book_terms(repo, book_id, min_freq=2)}
    assert names <= candidates.keys()
    assert noise.isdisjoint(candidates)
    assert all(candidates[name].paragraph_count == 2 for name in names)


@pytest.mark.parametrize("attested", ["Ульянав", "Ульяов", "Ульяянов", "Ульняов"])
def test_cyrillic_single_edit_returns_the_attested_word(attested):
    assert TermEvidence([f"В статье упомянут {attested}."]).match("Ульянов") == attested


@pytest.mark.parametrize(("term", "attested"), [
    ("Ленин", "Ленан"), ("Ленин", "Ленинград"), ("май", "маи"), ("Большевики", "Большeвики"),
])
def test_no_short_substring_or_mixed_script_fuzzy_matches(term, attested):
    assert TermEvidence([attested]).match(term) is None


def test_kana_voicing_is_significant_in_glossary_evidence():
    evidence = TermEvidence(["か\u3099く"])
    assert evidence.match("がく") == "か\u3099く"
    assert evidence.match("かく") is None


@pytest.mark.parametrize(("source", "target", "original", "leaked", "clean"), [
    ("ru", "zh-Hans", "Большевики обсуждали доклад.",
     "会上 огласили новый доклад，随后休会。", "布尔什维克（Большевики）讨论了报告。"),
    ("ja", "zh-Hans", "この資料はまだ校訂されていません。",
     "作者指出この資料はまだ校訂されていません。", "这部刊物（かいほう）于次年出版。"),
    ("zh-Hans", "en", "列宁讨论了出版问题。",
     "The speaker discussed 这个版本尚未出版。", "Lenin (列宁) discussed publication."),
    ("fr", "zh-Hant", "Ils ont étudié la thèse.",
     "該研究曾 été étudiée，其後出版。", "該研究（étude）於翌年出版。"),
    ("de", "zh-Hans", "Sie prüften die Überlieferung.",
     "研究人员 sorgfältig geprüft，翌年出版。", "研究人员（Überlieferung）讨论了该书。"),
])
def test_source_script_leaks_and_original_glosses(repo, source, target, original, leaked, clean):
    book_id = _language_book(repo, source, target, [(original, leaked), (original, clean)])
    assert [(i.paragraph_id, i.code) for i in audit_book(repo, book_id).issues] == [
        ("p1", "untranslated_or_english_leak")
    ]


@pytest.mark.parametrize(("tag", "source", "target"), [
    (None, "en", "zh-Hans"), ("zH", "zh", "zh-Hans"), ("ZH-cn", "zh-Hans", "zh-Hans"),
    ("zh-tW", "zh-Hant", "zh-Hant"), ("ZH_HK", "zh-Hant", "zh-Hant"),
    ("zh-Hans-HK", "zh-Hans", "zh-Hans"), ("en-US", "en", "en"),
])
def test_language_aliases(tag, source, target):
    assert normalize_source_language(tag) == source
    assert normalize_target_language(tag) == target


@pytest.mark.parametrize(("tag", "lang", "toc", "notes", "colophon", "imprint"), [
    (None, "zh-Hans", "目录", "注释", "译本说明与版权信息", "中文排版 · Typbook"),
    ("zh-CN", "zh-Hans", "目录", "注释", "译本说明与版权信息", "中文排版 · Typbook"),
    ("zh-HK", "zh-Hant", "目錄", "註釋", "譯本說明與版權資訊", "繁體排版 · Typbook"),
    ("en", "en", "Contents", "Notes", "Colophon & Edition Note", "Typeset with Typbook"),
])
def test_publication_language_in_typst_and_epub(repo, tmp_path, tag, lang, toc, notes, colophon, imprint):
    labels = publication_labels(tag)
    assert (labels.toc_title, labels.notes_title, labels.colophon_title, labels.imprint) == (
        toc, notes, colophon, imprint,
    )
    source = "zh-Hant" if lang == "en" else "ru"
    book = repo.create_book(BookRecord(title="A & B", approved_title="Edition <1>", author="A & B",
                                       source_language=source, **({"target_language": tag} if tag else {})))
    chapter = ChapterRecord(book_id=book.id, position=1, title="I", title_tgt="I")
    repo.add_chapters([chapter])
    repo.add_paragraphs(ParagraphRecord(chapter_id=chapter.id, position=i, role=role,
                                        source_text=src, text_final=tgt, status="drafted")
                        for i, (role, src, tgt) in enumerate([
                            ("body", "A & B[^1]", "C & D[^1]"), ("endnote", "1. E", "1. F"),
                        ]))
    renderer = TypstRenderer()
    for fmt in ("typst", "epub"):
        output = tmp_path / ("book.typ" if fmt == "typst" else "book.epub")
        renderer.render(repo, book.id, output, format=fmt, colophon=True, show_toc=True, mode="bilingual")
    main = (tmp_path / "book.typ").read_text(encoding="utf-8")
    template = (tmp_path / "zh-book-v1.typ").read_text(encoding="utf-8")
    assert f'target-lang: "{lang}", source-lang: "{source}"' in main
    assert colophon in main and "show-toc: true" in main
    assert all(label in template for label in (toc, notes, imprint))
    if lang == "zh-Hant":
        assert 'set text(lang: "zh", region: "TW") if traditional' in template
        assert '("Source Han Serif TC", "Noto Serif CJK TC", ..serif)' in template
        assert "原著書名" in main and "僅供個人研讀" in main
    elif lang == "en":
        assert 'set text(lang: "en", region: "US", hyphenate: true) if english' in template
        assert 'set par(first-line-indent: 1.5em) if english' in template
        assert "Original title" in main and "scholarly review" in main
    else:
        assert '("Source Han Serif SC", "Noto Serif CJK SC")' in template
        assert "原著书名" in main and "中文阅读校样" in main

    with ZipFile(tmp_path / "book.epub") as archive:
        docs = {name: ET.fromstring(archive.read(name)) for name in archive.namelist()
                if name.endswith((".xml", ".opf", ".xhtml"))}
    package = docs["OEBPS/content.opf"]
    assert package.get("version") == "3.0"
    assert package.findtext(".//{http://purl.org/dc/elements/1.1/}language") == lang
    for name, root in docs.items():
        if name.endswith(".xhtml"):
            assert root.get("{http://www.w3.org/XML/1998/namespace}lang") == root.get("lang") == lang
    assert docs["OEBPS/nav.xhtml"].findtext(".//{*}nav/{*}h1") == toc
    assert docs["OEBPS/text/colophon.xhtml"].findtext(".//{*}h1") == colophon
    assert notes in list(docs["OEBPS/text/ch001.xhtml"].itertext())


@pytest.mark.parametrize(("source", "target", "reply", "expected"), [
    ("ru", "zh-HK", '他說：“內文‘引語’。”[^1]', '他說：「內文『引語』。」[^1]'),
    ("zh-Hans", "en", 'They wrote, “Lenin (列宁).”[^1]', 'They wrote, “Lenin (列宁).”[^1]'),
])
def test_language_survives_preparation_draft_and_polish(repo, source, target, reply, expected):
    book = repo.create_book(BookRecord(title="原作", source_language=source, target_language=target))
    chapter = ChapterRecord(book_id=book.id, position=1, title="I")
    repo.add_chapters([chapter])
    repo.add_paragraphs([ParagraphRecord(chapter_id=chapter.id, position=1, role="blockquote",
                                         source_text="列宁[^1]" if target == "en" else "Ленин[^1]")])
    term = GlossaryTerm(book_id=book.id, term_src="列宁" if target == "en" else "Ленин",
                        term_tgt="Lenin" if target == "en" else "列寧", approved=True)
    repo.save_term(term)
    messages = []
    responses = iter(['{"profile": {}, "terms": []}', "Chapter I", "Summary", reply, reply])

    class Client:
        def chat(self, batch, *, model):
            messages.append(tuple(msg.content for msg in batch))
            return LLMResponse(next(responses), model, 0, 0, 0, 0)

    result = translate_book(repo, book.id, Client(), preset="literary", concurrency=1)
    assert (result.drafted, result.polished, result.requests) == (1, 1, 5)
    assert repo.paragraphs(chapter.id)[0].text_final == expected
    prep, title, summary, draft, polish = messages
    assert draft[0] == polish[0]
    assert draft[0].startswith(title[0]) and term.term_src + "\t" + term.term_tgt in draft[0]
    assert "[^n]" in draft[0] and all(role in polish[0] for role in ("body", "blockquote", "verse"))
    for preset in ("eco", "balanced", "literary"):
        prefix = translation_prefix(book, [term], preset)
        assert build_chapter_prefix(prefix, "x").chapter_prefix.startswith(prefix.book_prefix)
        if target == "en":
            assert b"scholarly English" in prefix.book_prefix
        else:
            assert "直角引號「」" in prefix.book_prefix.decode()
    if target == "en":
        assert "in English" in prep[0] and "English" in summary[0] and "English" in title[1]
        assert "Translate" in draft[1] and "Edit" in polish[1]
    else:
        assert all("繁體中文" in prompt for prompt in (prep[0], title[1], summary[0], polish[0]))

