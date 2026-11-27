import json

import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.models import BookRecord, ChapterRecord, GlossaryTerm, ParagraphRecord
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.translator.audit import RULE_CODES, audit_book, requeue_audited_paragraphs


def add_rows(repo, rows, chapter_id="c1"):
    repo.add_paragraphs(
        ParagraphRecord(
            chapter_id=chapter_id, position=position, id=pid, source_text=source,
            text_final=target, status="drafted",
        )
        for position, (pid, source, target) in enumerate(rows, start=10)
    )


def flags(report):
    return {(i.paragraph_id, i.code, i.severity) for i in report.issues}


def test_english_leak_detects_copy_ratio_and_mixed_runs(repo, book):
    add_rows(repo, [
        ("copy", "The workers were waiting.", "The workers were   waiting."),
        ("uppercase_copy", "THE WORKERS WERE WAITING.", "THE WORKERS WERE WAITING."),
        ("uppercase_ratio", "The council met.", "WORKERS WERE WAITING FOR THE VOTE."),
        ("ratio", "The talks failed.", "Workers were organizing near the factory."),
        ("verbatim", "已有译文应覆盖 the small part", "已有译文应覆盖 the small part"),
        ("word", "They faced precarious conditions.", "他所面临的 precarious 条件下"),
        ("run", "The city declined.", "经济上的 a bad 结果持续了数年"),
    ])
    code = "untranslated_or_english_leak"
    assert flags(audit_book(repo, book.id)) == {
        ("copy", code, "high"), ("uppercase_copy", code, "high"),
        ("ratio", code, "high"), ("uppercase_ratio", code, "high"), ("verbatim", code, "high"),
        ("word", code, "medium"), ("run", code, "medium"),
    }


def test_english_leak_exemptions(repo, book):
    repo.save_term(GlossaryTerm(
        book_id=book.id, term_src="materialist", term_tgt="materialist", approved=True,
    ))
    add_rows(repo, [
        ("acronyms", "Organizations", "该时期的 USSR、NEP、PDF、RSFSR 和 RKP(b)"),
        ("link", "Website", "https://example.net/english-history?chapter=1921"),
        ("urls_email", "Contact", "详情浏览 https://example.net/archive 或写信 reader@example.net。"),
        ("bare_link", "Website", "详情请见example.net/history页面。"),
        ("asides", "Notes", "谈判（precarious balance）及交接 (the RKP(b) congress) 已结束。"),
        ("brackets", "Notes", "劳工[workers and farmers]的故事在此重述。"),
        ("titles", "Books", "他读了《history of trade》和“the difficult years”两部作品。"),
        ("straight_quotes", "Another book", '书名为 "the history of trade"。'),
        ("term", "Known spelling", "他们沿用了 materialist 这一说法。"),
        ("name", "Vladimir Ilyich Lenin", "Vladimir Ilyich Lenin"),
    ])
    assert not audit_book(repo, book.id).issues


def test_academic_originals_leave_unparenthesized_english_visible(repo, book):
    add_rows(repo, [
        ("transliteration", "The good lads", "好小伙子们［rebiata］"),
        ("name", "Lenin", "列宁（Lenin）"),
        ("nested", "The workers", "工人【workers【 原文： workers 】】出场。"),
        ("mixed", "A disagreement", "只要 bogdanov 的思想分歧"),
    ])
    report = audit_book(repo, book.id)
    assert flags(report) == {("mixed", "untranslated_or_english_leak", "medium")}
    assert "bogdanov" in report.issues[0].detail


def test_english_leak_inside_chinese_quotes(repo, book):
    add_rows(repo, [
        ("transliteration", "The good lads", "“虽然缺乏政治成熟度的好小伙子们［rebiata］”"),
        ("name", "He mentioned Lenin's views", "“他提到列宁（Lenin）的观点”"),
        ("mixed", "A disagreement", "“只要 bogdanov 的思想分歧不构成威胁”"),
    ])
    report = audit_book(repo, book.id)
    assert flags(report) == {("mixed", "untranslated_or_english_leak", "medium")}
    assert report.issues[0].detail == "English text in translation (bogdanov)"


@pytest.mark.parametrize(("language", "expected"), [("ja-JP", True), ("ko_KR", True), ("en", False)])
def test_english_leak_depends_on_target_language(repo, language, expected):
    book = repo.create_book(BookRecord(title="Another book", target_language=language))
    chapter = ChapterRecord(book_id=book.id, position=10)
    repo.add_chapters([chapter])
    add_rows(repo, [("copy", "Nothing has changed.", "Nothing has changed.")], chapter.id)
    assert bool(audit_book(repo, book.id).issues) == expected


def test_notes_compare_marker_counts_and_ids(repo, book):
    add_rows(repo, [
        ("missing", "The rains ended.[^3]", "雨季结束了。"),
        ("added", "An account.[^3]", "一份记录。[^3][^3]"),
        ("renumbered", "An account.[^300]", "一份记录。[^301]"),
        ("reordered", "An account.[^3][^a][^3]", "一份记录。[^a][^3][^3]"),
    ])
    report = audit_book(repo, book.id)
    assert flags(report) == {
        (pid, "note_ref_mismatch", "high") for pid in ("missing", "added", "renumbered")
    }
    assert "[^300]" in report.issues[2].detail and "[^301]" in report.issues[2].detail


def test_significant_numbers_are_normalized_and_checked(repo, book):
    add_rows(repo, [
        ("lost_year", "The market recovered in 1921.", "市场随后恢复。"),
        ("lost_values", "There were 847 members, up 12.5% with a 3.25 fee.", "人数增长，另收会费。"),
        ("equivalent", "In 1,921, 1,250 people paid 3.25 each, a 12.50% increase.",
         "1921年，1250人缴了3.250，增幅为１２.５％。"),
        ("short_source", "From 1917–23 the share was 5%.", "1917至1923年，占百分之5。"),
        ("short_target", "From 1999–2003.", "1999–03年间。"),
        ("short_chinese", "From 1917–1923.", "1917年至23年。"),
        ("thin_separator", "It cost 1 250 francs.", "花了1250法郎。"),
        ("iso_date", "On 1921-03-06 it reopened.", "1921年3月6日重新开放。"),
        ("small_integer", "The report counted 8 cases.", "报告列出了多起案件。"),
    ])
    report = audit_book(repo, book.id)
    assert flags(report) == {
        (pid, "number_year_mismatch", "medium") for pid in ("lost_year", "lost_values")
    }
    assert "1921" in report.issues[0].detail
    assert all(value in report.issues[1].detail for value in ("847", "12.5%", "3.25"))


def test_ocr_fused_year_rule_is_conservative_and_medium(repo, book, db_path):
    with repo.atomic():
        repo.db.execute("UPDATE books SET source_type='ocr' WHERE id=?", (book.id,))
    add_rows(repo, [
        ("copied", "in 19141 the party met", "19141年该党举行了会议。"),
        ("lost", "Its minutes survived. 191402 was the year.", "会议纪要得以保存。"),
        ("corrected", "in 19142 the party met", "1914年该党举行了会议。"),
        ("wide", "in １９１４１ the party met", "19141年开会。"),
        ("grouped", "19,141 soldiers", "共19,141名士兵。"),
        ("currency_prefix", "£ 19141 was set aside", "拨出19141英镑。"),
        ("currency_suffix", "It cost 19141 francs", "花了19141法郎。"),
        ("percent_prefix", "百分之 19141", "19141%。"),
        ("percent_prefix_symbol", "％19141 of the previous amount", "达到原值的19141%。"),
        ("percent_suffix", "19141 % of the previous amount", "达到原值的19141%。"),
        ("table", "1888 | 19141\t19554", "1888 | 19141 | 19554"),
        ("decimal", "A value of 19141.5", "数值为19141.5。"),
        ("year", "in 1914 the party met", "1914年该党举行了会议。"),
        ("superscript", "in 1914¹ the party met", "1914年该党举行了会议。"),
        ("out_of_range", "Estimated volume 20311", "估算为20311。"),
    ])
    report = audit_book(repo, book.id)
    assert flags(report) == {
        (pid, "ocr_fused_year_suspect", "medium") for pid in ("copied", "lost", "wide")
    }
    assert all("1914" in issue.detail for issue in report.issues)
    result = CliRunner().invoke(app, ["audit", str(db_path), "--requeue"], terminal_width=140)
    assert result.exit_code == 0 and "Requeued 0 paragraphs." in result.output
    assert next(p for p in repo.paragraphs("c1") if p.id == "copied").status == "drafted"


def test_exact_fused_year_is_detected_without_ocr_metadata(repo, book):
    add_rows(repo, [("suspect", "in 17001 they met", "17001年他们相会。")])
    assert flags(audit_book(repo, book.id)) == {("suspect", "ocr_fused_year_suspect", "medium")}


def test_global_glossary_drift_in_paragraphs_and_chapter_titles(repo, book):
    with repo.atomic():
        repo.db.execute(
            "UPDATE chapters SET title='The Soviets and the Assembly', title_tgt='苏俄的议会' WHERE id='c1'"
        )
    for term, target, approved, context in [
        ("soviets", "苏维埃", True, ""), ("assembly", "议会", True, ""),
        ("state", "国家", True, ""), ("estate", "庄园", False, ""),
        ("land", "土地", True, "agriculture"),
        ("central committee", "中央委员会", True, ""),
        ("the right to strike", "罢工的权利", True, ""),
    ]:
        repo.save_term(GlossaryTerm(
            book_id=book.id, term_src=term, term_tgt=target, approved=approved, local_context=context,
        ))
    add_rows(repo, [
        ("drift", "The SOVIETS took the estate and land.", "苏俄收归地产。"),
        ("kept", "The Soviets met.", "苏维埃开会了。"),
        ("descriptive", "The Central Committee recognized the right to strike.",
         "中央委员会承认工人可以罢工。"),
    ])
    report = audit_book(repo, book.id)
    assert len(report.issues) == 2
    assert flags(report) == {
        (None, "glossary_drift", "medium"), ("drift", "glossary_drift", "medium"),
    }


def test_audit_respects_chapter_order_status_role_and_read_only_connection(repo, book, db_path):
    with repo.atomic():
        repo.db.execute(
            "UPDATE chapters SET title='Events of 1921', title_tgt='当年大事' WHERE book_id=?",
            (book.id,),
        )
    repo.add_paragraphs(
        ParagraphRecord(
            chapter_id="c1", position=position, id=pid, source_text="The rain stopped.[^2]",
            text_final=target, status=status, role=role,
        )
        for position, (pid, target, status, role) in enumerate([
            ("pending", "雨停了。", "pending", "body"),
            ("skipped", "雨停了。", "skipped", "body"),
            ("reference", "雨停了。", "drafted", "reference"),
            ("divider", "雨停了。", "drafted", "divider"),
            ("failed", "雨停了。", "failed", "body"),
        ], 10)
    )
    repo.set_chapter_skipped(book.id, [2])
    with connect(db_path, read_only=True) as db:
        read_only = BookRepository(db)
        report = audit_book(read_only, book.id, chapter_seqs={1, 2})
        excluded = audit_book(read_only, book.id, chapter_seqs={2})
        assert db.total_changes == 0
    assert (report.chapters_checked, report.titles_checked, report.paragraphs_checked) == (1, 1, 0)
    assert flags(report) == {(None, "number_year_mismatch", "medium")}
    assert report.issues[0].chapter_seq == 1
    assert not excluded.issues and excluded.chapters_checked == 0


def test_requeue_uses_complete_report_deduplicates_and_clears_translation(repo, book):
    add_rows(repo, [
        ("high", "The talks failed.[^2]", "The talks failed."),
        ("medium", "It happened in 1921.", "事情发生在当年。"),
        ("okay", "The talks failed.[^2]", "谈判失败了。[^2]"),
    ])
    with repo.atomic():
        repo.db.execute("UPDATE paragraphs SET error_message='old error' WHERE id='high'")
        repo.db.execute(
            "UPDATE chapters SET title='It happened.[^4]', title_tgt='已经发生。' WHERE id='c1'"
        )
    report = audit_book(repo, book.id)
    assert requeue_audited_paragraphs(repo, report) == ["high"]
    rows = {row.id: row for row in repo.paragraphs("c1")}
    high = rows["high"]
    assert high.status == "pending"
    assert not any((high.translation, high.text_draft, high.text_polished, high.text_final,
                    high.error_message))
    assert rows["medium"].status == rows["okay"].status == "drafted"
    assert repo.chapters(book.id)[0].title_tgt == "已经发生。"
    assert requeue_audited_paragraphs(repo, audit_book(repo, book.id), "medium") == ["medium"]


def test_cli_audit_selection_full_json_and_requeue(repo, book, db_path, tmp_path):
    other = repo.create_book(BookRecord(title="Second book"))
    assert other.id != book.id
    add_rows(repo, [
        ("high", "A report.[^3]", "一份报告。"),
        ("medium", "In 1921 a report appeared.", "当年发表了一份报告。"),
        ("okay", "Another report.", "另一份报告。"),
    ])
    repo.update_translation("p3", "They left the city.", "drafted")
    path = tmp_path / "audit.json"
    command = ["audit", str(db_path), "--book", book.id, "--chapters", "1"]
    runner = CliRunner()
    result = runner.invoke(app, [
        *command, "--limit", "1", "--severity", "medium", "--json-out", str(path), "--requeue",
    ], terminal_width=140)
    assert result.exit_code == 0, result.output
    assert "Para ID" in result.output and "Requeued 1 paragraphs." in result.output
    assert "Missing 1921" in result.output and "Missing [^3]" not in result.output
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["book_id"] == book.id and report["paragraphs_checked"] == 3
    assert [(i["paragraph_id"], i["severity"]) for i in report["issues"]] == [
        ("high", "high"), ("medium", "medium"),
    ]
    assert report["issues"][0]["tgt_excerpt"] == "一份报告。"
    state = {p.id: p.status for p in repo.paragraphs("c1")}
    assert (state["high"], state["medium"], state["okay"]) == ("pending", "drafted", "drafted")
    assert repo.paragraphs("c2")[0].status == "drafted"

    collision = runner.invoke(app, [
        *command, "--requeue", "--requeue-severity", "medium", "--json-out", str(db_path),
    ])
    assert collision.exit_code == 1 and "JSON destination" in collision.output
    assert next(p for p in repo.paragraphs("c1") if p.id == "medium").status == "drafted"

    result = runner.invoke(app, [*command, "--requeue", "--requeue-severity", "medium", "--limit", "0"])
    assert result.exit_code == 0, result.output
    assert next(p for p in repo.paragraphs("c1") if p.id == "medium").status == "pending"


@pytest.mark.parametrize("options", [
    ["--requeue-code", "untranslated_or_english_leak"],
    ["--requeue-code", "untranslated_or_english_leak, note_ref_mismatch",
     "--requeue-code", "glossary_drift"],
])
def test_cli_audit_requeue_by_rule_overrides_severity(repo, book, db_path, options):
    add_rows(repo, [
        ("leak", "They faced precarious conditions.", "他们面临 precarious 的处境。"),
        ("numbers", "In 1921 a report appeared.", "当年发表了一份报告。"),
    ])
    assert flags(audit_book(repo, book.id)) == {
        ("leak", "untranslated_or_english_leak", "medium"),
        ("numbers", "number_year_mismatch", "medium"),
    }
    result = CliRunner().invoke(app, ["audit", str(db_path), "--requeue", *options])
    assert result.exit_code == 0, result.output
    assert "Requeued 1 paragraphs." in result.output
    rows = {p.id: p for p in repo.paragraphs("c1")}
    assert rows["leak"].status == "pending" and rows["leak"].text_final == ""
    assert rows["numbers"].status == "drafted" and rows["numbers"].text_final


def test_audit_rejects_unknown_requeue_rules_before_opening_db(repo, book, tmp_path):
    with pytest.raises(ValueError, match="Unknown --requeue-code"):
        requeue_audited_paragraphs(repo, audit_book(repo, book.id), codes={"unknown_rule"})
    missing_db = tmp_path / "missing.db"
    result = CliRunner().invoke(
        app, ["audit", str(missing_db), "--requeue", "--requeue-code", "unknown_rule"],
    )
    assert result.exit_code != 0 and not missing_db.exists()
    assert "Unknown --requeue-code 'unknown_rule'" in result.output
    assert all(code in result.output for code in RULE_CODES)


def test_cli_audit_requeue_code_requires_requeue(tmp_path):
    missing_db = tmp_path / "missing.db"
    result = CliRunner().invoke(
        app, ["audit", str(missing_db), "--requeue-code", "untranslated_or_english_leak"],
    )
    assert result.exit_code != 0 and not missing_db.exists()
    assert "--requeue-code requires --requeue" in result.output
