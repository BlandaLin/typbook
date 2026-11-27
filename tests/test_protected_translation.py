import json
from xml.etree import ElementTree as ET

import pytest

from typbook.domain.models import GlossaryTerm, ParagraphRecord
from typbook.domain.tables import TableGrid, load_table_meta
from typbook.translator.audit import audit_book
from typbook.translator.client import LLMResponse
from typbook.translator.pricing import estimate_book
from typbook.translator.scheduler import translate_book


def add_row(repo, role, source, *, meta=None, status="pending", final=""):
    paragraph = ParagraphRecord(
        chapter_id="c1", position=10 + len(repo.paragraphs("c1")), role=role,
        source_text=source, meta_json=json.dumps(meta) if meta is not None else None,
        status=status, text_final=final,
    )
    repo.add_paragraphs([paragraph])
    return paragraph.id


class Model:
    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    def chat(self, messages, *, model):
        prompt = messages[-1].content
        self.prompts.append(prompt)
        return LLMResponse(self.reply(prompt), model, 10, 0, 10, 4)


def test_verbatim_and_unlabelled_figures_skip_all_requests(repo, book):
    ids = [
        add_row(repo, "verbatim", "def example():\n    return 30"),
        add_row(repo, "figure", ""),
        add_row(repo, "figure", " \n\t"),
    ]
    caption = add_row(repo, "figure", "Figure 2. A steep slope.")
    callout = add_row(repo, "callout", "Read the next passage carefully.")
    (estimate,) = estimate_book(repo, book.id, preset="literary", paragraph_ids=ids)
    assert estimate.requests == estimate.total_tokens == estimate.cost_usd == 0

    def reply(prompt):
        assert "return 30" not in prompt
        nodes = ET.fromstring("<batch>" + prompt[prompt.index("<p id="):] + "</batch>")
        assert [(p.get("role"), p.text) for p in nodes] == [
            ("figure", "Figure 2. A steep slope."), ("callout", "Read the next passage carefully."),
        ]
        return f'<p id="{caption}">图二。陡坡。</p><p id="{callout}">请细读下段文字。</p>'

    client = Model(reply)
    assert translate_book(repo, book.id, client, paragraph_ids=ids).requests == 0
    result = translate_book(repo, book.id, client, preset="eco", paragraph_ids=[*ids, caption, callout])
    assert (result.requests, result.drafted) == (1, 2)
    rows = {p.id: p for p in repo.paragraphs("c1")}
    assert all(rows[pid].translation_exempt and not rows[pid].text_final for pid in ids)
    assert rows[caption].text_final == "图二。陡坡。"
    assert rows[callout].text_final == "请细读下段文字。"


@pytest.mark.parametrize("bad_dimensions", [False, True])
def test_table_draft_polish_and_cell_recovery(repo, book, bad_dimensions):
    grid = TableGrid(("Region", "Count"), (("A & B", "1,125 ± 3"), ("—", "")), "Table 1. Results")
    pid = add_row(repo, "table", grid.to_markdown(), meta=grid.to_dict())

    def reply(prompt):
        assert "1,125" not in prompt and "—" not in prompt
        nodes = ET.fromstring("<grid>" + prompt.split("输入单元格\n")[1] + "</grid>")
        polish = nodes[0].find("draft") is not None
        if bad_dimensions and len(nodes) > 1:
            return '<cell r="88" c="0">错位</cell>'
        result = []
        values = {(-1, -1): "表一。结果", (0, 0): "地区", (0, 1): "数量", (1, 0): "甲 | 乙"}
        for node in nodes:
            r, c = int(node.get("r")), int(node.get("c"))
            if (r, c) == (1, 0):
                input_text = node.findtext("src") if polish else node.text
                assert input_text == "A & B"
            if polish:
                assert node.findtext("draft") == values[r, c]
            text = ET.Element("cell", node.attrib)
            text.text = values[r, c] + ("修订" if polish else "")
            result.append(ET.tostring(text, encoding="unicode"))
        return "\n".join(result)

    (estimate,) = estimate_book(repo, book.id, paragraph_ids=[pid], preset="literary")
    assert (estimate.draft_batches, estimate.polish_batches) == (1, 1)
    client = Model(reply)
    result = translate_book(repo, book.id, client, paragraph_ids=[pid], preset="literary")
    assert (result.requests, result.drafted, result.polished, result.failed) == (
        (10 if bad_dimensions else 2), 1, 1, 0,
    )
    table = repo.paragraphs("c1")[-1]
    metadata = load_table_meta(table.meta_json)
    raw_grid = TableGrid.from_mapping(metadata["draft"])
    final_grid = TableGrid.from_mapping(metadata["translated"])
    assert raw_grid and final_grid and grid.same_shape(raw_grid) and grid.same_shape(final_grid)
    assert final_grid.rows == (("甲 | 乙修订", "1,125 ± 3"), ("—", ""))
    assert final_grid.caption == "表一。结果修订"
    assert table.text_draft == raw_grid.to_markdown()
    assert table.text_final == table.text_polished == final_grid.to_markdown()
    assert r"甲 \| 乙修订" in table.text_final


def test_numeric_only_table_commits_without_tokens(repo, book):
    grid = TableGrid((), (("123", "–"), ("456", "+12.5%")))
    source = grid.to_markdown()
    pid = add_row(repo, "table", source, meta=grid.to_dict())
    (estimate,) = estimate_book(repo, book.id, paragraph_ids=[pid], preset="literary")
    assert estimate.requests == 0
    client = Model(lambda _: pytest.fail("Numeric tables never call the model"))
    result = translate_book(repo, book.id, client, paragraph_ids=[pid], preset="literary")
    assert (result.requests, result.polished) == (0, 1)
    table = repo.paragraphs("c1")[-1]
    assert table.text_final == table.text_polished == table.text_draft == source


def test_failed_polish_keeps_last_valid_grid_until_retry_or_reset(repo, book):
    grid = TableGrid(("Place", "123"), (("456", "789"),))
    pid = add_row(repo, "table", grid.to_markdown(), meta=grid.to_dict())
    draft = Model(lambda _: '<cell r="0" c="0">地点</cell>')
    assert translate_book(repo, book.id, draft, paragraph_ids=[pid], preset="eco").drafted == 1
    before = repo.paragraphs("c1")[-1]

    broken = Model(lambda _: '<cell r="0" c="1">错位</cell>')
    result = translate_book(repo, book.id, broken, paragraph_ids=[pid], preset="literary")
    assert (result.requests, result.failed) == (3, 1)
    failed = repo.paragraphs("c1")[-1]
    assert failed.status == "failed" and failed.text_final == before.text_final
    assert failed.meta_json == before.meta_json

    polished = Model(lambda _: '<cell r="0" c="0">地区</cell>')
    result = translate_book(
        repo, book.id, polished, paragraph_ids=[pid], preset="literary", retry_failed=True,
    )
    assert (result.requests, result.polished) == (1, 1)
    table = repo.paragraphs("c1")[-1]
    assert table.status == "polished" and "地区" in table.text_final
    repo.reset_paragraphs(paragraph_ids=[pid])
    reset = repo.paragraphs("c1")[-1]
    assert reset.status == "pending" and not reset.text_final
    assert load_table_meta(reset.meta_json) == grid.to_dict()


def test_table_fallback_stops_at_budget_with_parallel_prose(repo, book):
    grid = TableGrid(("Place", "Count"), (("Hill", "20"),))
    pid = add_row(repo, "table", grid.to_markdown(), meta=grid.to_dict())

    def reply(prompt):
        return "错位" if "输入单元格" in prompt else "河流向东。"

    result = translate_book(
        repo, book.id, Model(reply), paragraph_ids=["p1", pid], preset="eco",
        concurrency=3, max_cost_usd="0.000010",
    )
    assert result.budget_reached and (result.requests, result.drafted, result.failed) == (2, 1, 0)
    table = repo.paragraphs("c1")[-1]
    assert table.status == "pending" and load_table_meta(table.meta_json) == grid.to_dict()


def test_verse_recovers_line_and_stanza_breaks(repo, book):
    pid = add_row(repo, "verse", "The moon rose\nThe wind went quiet\n\nWe walked on")
    lines = {"The moon rose": "月升", "The wind went quiet": "风静", "We walked on": "继续前行"}

    def reply(prompt):
        assert "严格保留换行和空行" in prompt
        source = prompt.split("\n原文\n")[1]
        return lines.get(source, "月升风静我们继续前行。")

    result = translate_book(repo, book.id, Model(reply), paragraph_ids=[pid], preset="eco")
    assert (result.requests, result.drafted, result.failed) == (4, 1, 0)
    assert repo.paragraphs("c1")[-1].text_final == "月升\n风静\n\n继续前行"


def test_table_audit_dimensions_cells_and_passthrough_roles(repo, book):
    source = TableGrid(("Regional trade", "River"), (("Local production levels", "1,125"),))
    mismatch = add_row(repo, "table", source.to_markdown(), status="drafted", final="wrong", meta={
        **source.to_dict(), "translated": {"headers": ["失配"], "rows": [["失配"]]},
    })
    translated = TableGrid(("regional trade remained steady", "水系"), (("", "1,125"),))
    leaked = add_row(repo, "table", source.to_markdown(), status="drafted", meta={
        **source.to_dict(), "translated": translated.to_dict(),
    }, final=translated.to_markdown())
    add_row(repo, "verbatim", "This is an English string.", status="drafted", final="English text.")
    add_row(repo, "figure", "", status="drafted", final="This is still English.")
    repo.save_term(GlossaryTerm(book_id=book.id, term_src="River", term_tgt="河流", approved=True))
    report = audit_book(repo, book.id)
    assert {(i.paragraph_id, i.code, i.severity) for i in report.issues} == {
        (mismatch, "table_structure_mismatch", "high"),
        (leaked, "untranslated_or_english_leak", "high"),
        (leaked, "glossary_drift", "medium"),
    }
    assert any("r=1 c=0" in i.detail for i in report.issues)
