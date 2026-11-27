import json

import pytest

from typbook.domain.models import GlossaryTerm, RunStage
from typbook.translator import pricing
from typbook.translator.batcher import batch_prompt
from typbook.translator.client import LLMResponse
from typbook.translator.planning import plan_work
from typbook.translator.prefix import build_chapter_prefix, translation_prefix
from typbook.translator.prep import PrepTask, book_prep_task, chapter_prep_tasks
from typbook.translator.prompts import OCR_SOURCE_CONTEXT
from typbook.translator.scheduler import translate_book
from typbook.translator.terms import TermEvidence


@pytest.mark.parametrize("source_type", ["ocr", "native_pdf", "markdown"])
@pytest.mark.parametrize("preset", ["eco", "balanced", "literary"])
def test_estimate_and_execution_share_source_aware_prefix(
    repo, book, monkeypatch, source_type, preset,
):
    with repo.atomic():
        repo.db.execute("UPDATE books SET source_type=? WHERE id=?", (source_type, book.id))
    record = repo.get_book(book.id)
    book_prefix = translation_prefix(record, [], preset)
    summary = "" if preset == "eco" else repo.chapters(book.id)[0].summary
    expected = build_chapter_prefix(book_prefix, summary).chapter_prefix.decode()
    assert expected.count(OCR_SOURCE_CONTEXT) == int(source_type == "ocr")
    if source_type != "ocr":
        assert book_prefix == translation_prefix(book, [], preset)

    estimated_texts = []
    real_estimate = pricing.estimate_tokens

    def estimate_tokens(text):
        estimated_texts.append(text)
        return real_estimate(text)

    monkeypatch.setattr(pricing, "estimate_tokens", estimate_tokens)
    options = {"preset": preset, "paragraph_ids": ["p1"]}
    (estimate,) = pricing.estimate_book(repo, book.id, anthropic_cache=True, **options)
    systems = []

    class Fake:
        def chat(self, messages, *, model):
            systems.append(messages[0].content)
            return LLMResponse("译文", model, 10, 0, 10, 2)

    summary = translate_book(repo, book.id, Fake(), **options)
    assert summary.requests == estimate.requests == len(systems)
    assert systems == [expected] * summary.requests
    assert all(system in estimated_texts for system in systems)


def test_ocr_preparation_receives_source_context(repo, book):
    with repo.atomic():
        repo.db.execute("UPDATE books SET source_type='ocr', brief_prepared=0 WHERE id=?", (book.id,))
    repo.update_chapter_summary("c1", "")
    work = plan_work(repo, book.id, "balanced", [1])
    book_task = book_prep_task(repo, book.id, work, preset="balanced")
    (chapter_task,) = chapter_prep_tasks(repo, work, preset="balanced")
    assert all(task.messages()[0].content.endswith(OCR_SOURCE_CONTEXT)
               for task in (book_task, chapter_task))


def test_batch_glossary_matches_ocr_noise_and_preserves_source(repo, book):
    source = "Vpered interviewed Malinovskli and Lening."
    with repo.atomic():
        repo.db.execute("UPDATE paragraphs SET source_text=? WHERE id='p1'", (source,))
    term_pairs = [
        ("Vperëd", "前进"), ("Malinovskii", "马林诺夫斯基"), ("Lenin", "列宁"),
    ]
    for term, translation in term_pairs:
        repo.save_term(GlossaryTerm(
            book_id=book.id, term_src=term, term_tgt=translation, approved=True,
            local_context="person" if term == "Lenin" else "",
        ))
    paragraph = repo.paragraphs("c1")[0]
    prompt = batch_prompt([paragraph], terms=repo.approved_terms(book.id))
    assert '["Vpered", "Vperëd", "前进", ""]' in prompt
    assert '["Malinovskli", "Malinovskii", "马林诺夫斯基", ""]' in prompt
    assert "列宁" not in prompt
    assert prompt.endswith(source) and repo.paragraphs("c1")[0].source_text == source


@pytest.mark.parametrize("source", ["Malinovskli", "MalinovksiI", "Malinovski", "Mallinovskii"])
def test_single_edit_operations_for_latin_terms(source):
    assert TermEvidence([source]).match("Malinovskii") == source


def test_preparation_uses_attested_spelling_and_rejects_short_substrings(repo, book):
    source = "Ve\u0301ra met Vpered and Malinovskli, then Lening."
    result = {
        "profile": {},
        "terms": [
            {"term_src": term, "term_tgt": "译名"}
            for term in ("Vera", "Vperëd", "vpered", "Malinovskii", "Lenin")
        ],
    }
    task = PrepTask(RunStage.GLOSSARY, book.id, book.title, [{"id": "p1", "text": source}])
    task.save(repo, book.id, json.dumps(result), auto_approve=True)
    assert {term.term_src for term in repo.approved_terms(book.id)} == {
        "Ve\u0301ra", "Vpered", "Malinovskli",
    }
