import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.models import (
    BookRecord,
    ChapterRecord,
    GlossaryTerm,
    ParagraphRecord,
    ParagraphRole,
    ParagraphStatus,
)
from typbook.domain.tables import TableGrid
from typbook.translator.consistency import scan_term_consistency, unify_term
from typbook.web.app import create_app


def _paragraph(repo, paragraph_id):
    return ParagraphRecord(**repo.db.execute("SELECT * FROM paragraphs WHERE id=?", (paragraph_id,)).fetchone())


@pytest.fixture
def translated_book(repo):
    book = repo.create_book(BookRecord(id="review", title="The Assembly Records"))
    chapters = [
        ChapterRecord(id=f"chapter-{number}", book_id=book.id, position=number * 10)
        for number in range(1, 4)
    ]
    repo.add_chapters(chapters)

    def add(chapter, para_id, source, target, *, position, role="body", status="polished"):
        repo.add_paragraphs([ParagraphRecord(
            id=para_id, chapter_id=chapters[chapter - 1].id, position=position,
            source_text=source, text_final=target, role=role, status=status,
        )])

    add(1, "split-a", "The Cadets spoke first.", "**卡德党**（Cadets）率先发言[^1]。", position=1)
    add(1, "split-b", "The Cadets signed the letter.", "卡德党［Cadets］署名。", position=2,
        status=ParagraphStatus.DRAFTED)
    add(3, "split-c", "The Cadets convened.", "立宪民主党 (Cadets) 召开会议。", position=1)
    add(3, "split-d", "The Cadets circulated the draft.", "立宪民主党（Cadets）传阅草案。", position=2)
    add(1, "locked-good", "They crossed the Rhône at dawn.", "他们在黎明横渡罗讷河。", position=3)
    add(2, "locked-bound", "A boat followed the RHONE.", "隆河（Rhone）遇涨水。", position=1)
    add(2, "locked-unknown", "The stream joined the Rhone.", "两条河流交汇。", position=2)
    add(3, "near-match", "The Rhôneville archives reopened.", "档案馆重新开放。", position=3)
    add(1, "verbatim", "Cadets", "```text\n卡德党（Cadets）\n```", position=4,
        role=ParagraphRole.VERBATIM)
    add(2, "reference", "The Cadets collection.", "近卫党（Cadets）文集。", position=3,
        role=ParagraphRole.REFERENCE)
    add(2, "skipped", "The Cadets collection.", "会员党（Cadets）文集。", position=4,
        status=ParagraphStatus.SKIPPED)
    for chapter in range(1, 4):
        add(chapter, f"consistent-{chapter}", "They cited Kepler in the notes.",
            "他们在注释中引用开普勒（Kepler）。", position=6)
        add(chapter, f"control-{chapter}", "Costs rose by 40% in June.", "六月的开支增加了。", position=7)
    repo.save_term(GlossaryTerm(book_id=book.id, term_src="Rhône", term_tgt="罗讷河", approved=True))
    return book.id


def test_scan_finds_locked_drift_and_bound_splits(repo, translated_book):
    report = scan_term_consistency(repo, translated_book)
    assert report.book_id == translated_book and report.chapters_checked == 3
    assert report.terms_checked >= 3
    split, drift = report.findings
    assert (split.kind, split.term_src, split.canonical_tgt, split.chapter_count) == (
        "unapproved_split", "Cadets", None, 2,
    )
    assert set(split.affected_paragraph_ids) == {"split-a", "split-b", "split-c", "split-d"}
    assert {v.text: (v.count, tuple(v.chapter_seqs)) for v in split.variants} == {
        "卡德党": (2, (1,)), "立宪民主党": (2, (3,)),
    }
    assert (drift.kind, drift.term_src, drift.canonical_tgt, drift.chapter_count) == (
        "approved_drift", "Rhône", "罗讷河", 1,
    )
    assert set(drift.affected_paragraph_ids) == {"locked-bound", "locked-unknown"}
    variant = next(variant for variant in drift.variants if variant.text == "隆河")
    assert tuple(variant.paragraph_ids) == ("locked-bound",)
    assert tuple(variant.chapter_seqs) == (2,) and variant.count == 1 and "隆河" in variant.sample
    assert [finding["kind"] for finding in json.loads(report.to_json())["findings"]] == [
        "unapproved_split", "approved_drift",
    ]
    assert scan_term_consistency(repo, translated_book).to_json() == report.to_json()
    for scope in ({"chapter_seqs": [2]}, {"min_chapters": 3}):
        scoped = scan_term_consistency(repo, translated_book, **scope)
        assert [finding.term_src for finding in scoped.findings] == ["Rhône"]


def test_scan_detects_unbound_chapter_specific_cooccurrence(repo, translated_book):
    for para_id, target in {
        "split-a": "卡德党，率先发言。", "split-b": "最终签了字的是卡德党。",
        "split-c": "立宪民主党，举行大会。", "split-d": "草案传到了立宪民主党。",
    }.items():
        repo.update_translation(para_id, target, ParagraphStatus.POLISHED)
    split = next(finding for finding in scan_term_consistency(repo, translated_book).findings
                 if finding.kind == "unapproved_split")
    assert {variant.text: set(variant.paragraph_ids) for variant in split.variants} == {
        "卡德党": {"split-a", "split-b"}, "立宪民主党": {"split-c", "split-d"},
    }
    # Without chapter-local exclusivity the same evidence is too ambiguous to report.
    repo.update_translation("split-c", "卡德党、立宪民主党，举行大会。", ParagraphStatus.POLISHED)
    findings = scan_term_consistency(repo, translated_book).findings
    assert all(finding.kind != "unapproved_split" for finding in findings)


def test_explicit_bindings_detect_a_short_and_long_name(repo, translated_book):
    for para_id in ("split-c", "split-d"):
        repo.update_translation(para_id, "新卡德党（Cadets）召开会议。", ParagraphStatus.POLISHED)
    split = next(finding for finding in scan_term_consistency(repo, translated_book).findings
                 if finding.kind == "unapproved_split")
    assert {variant.text for variant in split.variants} == {"卡德党", "新卡德党"}


def test_replace_locks_and_preserves_protected_paragraphs_and_markup(repo, translated_book):
    repo.save_term(GlossaryTerm(book_id=translated_book, term_src="Cadets", term_tgt="待核", note="keep"))
    result = unify_term(
        repo, translated_book, "Cadets", "立宪民主党", mode="replace",
        replace_variants=["卡德党"], paragraph_ids=["split-a", "split-b", "verbatim", "reference", "skipped"],
    )
    assert result == {
        "term_src": "Cadets", "term_tgt": "立宪民主党", "mode": "replace",
        "updated_paragraphs": 2, "replacements": 2, "paragraph_ids": ["split-a", "split-b"],
    }
    term, = (term for term in repo.approved_terms(translated_book) if term.term_src == "Cadets")
    assert term.term_tgt == "立宪民主党" and term.note == "keep"
    edited = _paragraph(repo, "split-a")
    assert edited.text_final == edited.text_polished == edited.translation == "**立宪民主党**（Cadets）率先发言[^1]。"
    assert edited.status == _paragraph(repo, "split-b").status == ParagraphStatus.POLISHED
    assert _paragraph(repo, "verbatim").text_final == "```text\n卡德党（Cadets）\n```"
    assert _paragraph(repo, "reference").text_final == "近卫党（Cadets）文集。"
    assert _paragraph(repo, "skipped").text_final == "会员党（Cadets）文集。"
    assert not scan_term_consistency(repo, translated_book, chapter_seqs=[1, 3]).findings


def test_requeue_locks_and_resets_only_selected_drift(repo, translated_book):
    result = unify_term(repo, translated_book, "Cadets", "立宪民主党", chapter_seqs=[1, 3])
    assert result["paragraph_ids"] == ["split-a", "split-b"] and result["replacements"] == 0
    assert _paragraph(repo, "split-a").status == _paragraph(repo, "split-b").status == ParagraphStatus.PENDING
    assert _paragraph(repo, "split-c").status == ParagraphStatus.POLISHED
    assert _paragraph(repo, "verbatim").status == ParagraphStatus.POLISHED
    assert any(term.term_src == "Cadets" and term.term_tgt == "立宪民主党"
               for term in repo.approved_terms(translated_book))


def test_replacement_is_idempotent_and_protects_markdown(repo, translated_book):
    markup = "\n\n---\n\n![图](figure.png)"
    repo.update_translation(
        "split-a", "卡德党[^1]与`卡德党`。**卡德党**和新卡德党。" + markup, ParagraphStatus.POLISHED,
    )
    options = {"mode": "replace", "replace_variants": ["卡德党", "---", "!"], "paragraph_ids": ["split-a"]}
    assert unify_term(repo, translated_book, "Cadets", "新卡德党", **options)["replacements"] == 2
    assert _paragraph(repo, "split-a").text_final == "新卡德党[^1]与`卡德党`。**新卡德党**和新卡德党。" + markup
    assert unify_term(repo, translated_book, "Cadets", "新卡德党", **options)["updated_paragraphs"] == 0


def test_replacement_updates_the_grid_used_by_export(repo, translated_book):
    source = TableGrid(("Group",), (("Cadets",),))
    grid = TableGrid(("团体",), (("卡德党",),), "名单")
    metadata = source.to_dict() | {"draft": grid.to_dict(), "translated": grid.to_dict()}
    repo.add_paragraphs([ParagraphRecord(
        id="table", chapter_id="chapter-1", position=8, role=ParagraphRole.TABLE,
        source_text=source.to_markdown(), text_final=grid.to_markdown(), status=ParagraphStatus.POLISHED,
        meta_json=json.dumps(metadata),
    )])
    result = unify_term(
        repo, translated_book, "Cadets", "立宪民主党", mode="replace",
        replace_variants=["卡德党"], paragraph_ids=["table"],
    )
    edited = _paragraph(repo, "table")
    updated = json.loads(edited.meta_json)
    assert result["replacements"] == 1 and updated["translated"]["rows"] == [["立宪民主党"]]
    assert updated["draft"] == metadata["draft"] and updated["rows"] == metadata["rows"]
    assert TableGrid.from_mapping(updated["translated"]).to_markdown() == edited.text_final


@pytest.mark.parametrize("options", [{}, {"mode": "replace", "replace_variants": ["卡德党"]}])
def test_repair_rolls_back_glossary_and_paragraph_changes(repo, translated_book, options):
    with repo.atomic():
        repo.db.execute("""CREATE TRIGGER block_repair BEFORE UPDATE ON paragraphs
            WHEN old.id = 'split-b' BEGIN SELECT RAISE(ABORT, 'repair blocked'); END""")
    before = _paragraph(repo, "split-a")
    with pytest.raises(sqlite3.IntegrityError, match="repair blocked"):
        unify_term(repo, translated_book, "Cadets", "立宪民主党", **options)
    assert _paragraph(repo, "split-a") == before
    assert [term.term_src for term in repo.approved_terms(translated_book)] == ["Rhône"]


def test_consistency_cli(db_path, repo, translated_book, tmp_path):
    runner = CliRunner()
    prefix = ["glossary"]
    output = tmp_path / "consistency.json"
    result = runner.invoke(app, prefix + [
        "consistency", str(db_path), "--chapters", "1-3", "--json-out", str(output),
    ], terminal_width=125)
    assert result.exit_code == 0, result.output
    assert all(value in result.output for value in ("Cadets", "Locked drift", "Cross-chapter split", "卡德党"))
    assert len(json.loads(output.read_text(encoding="utf-8"))["findings"]) == 2
    assert runner.invoke(app, prefix + ["consistency", str(db_path), "--json-out", str(db_path)]).exit_code

    unify = prefix + ["unify", str(db_path), "Cadets", "立宪民主党"]
    for options in ([], ["--replace", "卡德党", "--requeue"]):
        result = runner.invoke(app, unify + options)
        assert result.exit_code != 0 and "Choose exactly one repair mode" in result.output
    result = runner.invoke(app, unify + ["--replace", "卡德党", "--chapters", "1"])
    assert result.exit_code == 0 and "Updated 2 paragraphs (2 replacements)" in result.output
    result = runner.invoke(app, prefix + ["unify", str(db_path), "Rhône", "罗讷河", "--requeue", "--chapters", "2"])
    assert result.exit_code == 0 and "Requeued 2 paragraphs" in result.output
    assert _paragraph(repo, "locked-bound").status == ParagraphStatus.PENDING
    assert {term.term_src for term in repo.approved_terms(translated_book)} == {"Cadets", "Rhône"}


def test_web_consistency_and_paragraph_search(db_path, repo, translated_book, tmp_path):
    token = "local-consistency-session"
    base = f"/api/books/{translated_book}"
    web = create_app(workspace=tmp_path, db=db_path, session_token=token, environ={})
    repair = {
        "term_src": "Cadets", "term_tgt": "立宪民主党", "mode": "replace",
        "replace_variants": ["卡德党"], "paragraph_ids": ["split-a"], "chapter_seqs": [1],
    }
    repo.update_translation("control-1", "前情" * 80 + "关键片段。", ParagraphStatus.POLISHED)
    with TestClient(web) as client:
        assert client.get(base + "/consistency").status_code == 403
        assert client.post(base + "/consistency/unify", json=repair).status_code == 403
        assert client.get(base + "/paragraphs", params={"q": "Cadets"}).status_code == 403
        client.headers["X-Typbook-Token"] = token

        report = client.get(base + "/consistency", params={"chapters": "1,3", "min_chapters": 2})
        assert report.status_code == 200, report.text
        finding, = report.json()["findings"]
        assert report.json()["book_id"] == translated_book and finding["term_src"] == "Cadets"
        assert client.get(base + "/consistency", params={"min_chapters": 0}).status_code == 422
        invalid = client.post(base + "/consistency/unify", json=repair | {"replace_variants": []})
        assert invalid.status_code == 422
        with web.state.workbench.jobs.writer(db_path):
            assert client.post(base + "/consistency/unify", json=repair).status_code == 409

        def search(**params):
            response = client.get(base + "/paragraphs", params=params)
            assert response.status_code == 200, response.text
            return response.json()["paragraphs"]

        paragraph, = search(q=" cadets ", chapter=1, role="body", status="drafted")
        assert paragraph["id"] == "split-b" and "卡德党" in paragraph["target_excerpt"]
        assert {row["id"] for row in search(q="立宪民主党")} == {"split-c", "split-d"}
        assert len(search(q="40%")) == 3 and not search(q="%missing%")
        paragraph, = search(q="RHÔNE AT DAWN")
        assert paragraph["id"] == "locked-good"
        paragraph, = search(q="关键片段")
        assert paragraph["id"] == "control-1" and "关键片段" in paragraph["target_excerpt"]

        response = client.post(base + "/consistency/unify", json=repair)
        assert response.status_code == 200, response.text
        assert response.json()["paragraph_ids"] == ["split-a"]
        assert {row["id"] for row in search(q="立宪民主党")} == {"split-a", "split-c", "split-d"}
        terms = client.get(base + "/glossary").json()["terms"]
        assert any(term["term_src"] == "Cadets" and term["approved"] for term in terms)
        response = client.get(base + "/consistency")
        findings = {finding["term_src"]: finding for finding in response.json()["findings"]}
        assert findings["Cadets"]["kind"] == "approved_drift"
        assert findings["Cadets"]["affected_paragraph_ids"] == ["split-b"]
