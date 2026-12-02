"""Crash-resumable translation with bounded network I/O and one writer."""

from pathlib import Path
from threading import Event

from typbook.domain.models import ParagraphRole, ParagraphStatus, PresetName, RunStage
from typbook.translator.batcher import batches
from typbook.translator.client import FatalLLMError, LLMClient
from typbook.translator.planning import can_polish, plan_work
from typbook.translator.polish import PolishReasoning
from typbook.translator.prefix import build_chapter_prefix, translation_prefix
from typbook.translator.prep import (
    ChapterTitleTask,
    PrepTask,
    book_prep_task,
    book_samples,
    chapter_prep_tasks,
)
from typbook.translator.pricing import DEFAULT_SLOTS, model_rates
from typbook.translator.run_session import (
    RunSummary,
    _budget_limit,
    _BudgetReached,
    _Cancelled,
    _Session,
)


def translate_book(
    repo,
    book_id,
    client: LLMClient | None,
    *,
    polish_client: LLMClient | None = None,
    polish_reasoning: PolishReasoning = PolishReasoning.LOW,
    polish_endnotes=False,
    preset=PresetName.BALANCED,
    slots=DEFAULT_SLOTS,
    chapter_seq_indices=None,
    paragraph_ids=None,
    retry_failed=False,
    retranslate=False,
    translate_references=False,
    auto_approve_glossary=False,
    max_cost_usd=None,
    max_batch_chars=2400,
    max_batch_items=8,
    concurrency: int = 3,
    pricing=None,
    progress=None,
    cancel: Event | None = None,
    memory_db: Path | None = None,
    series: str | None = None,
    tm_threshold: float = 0.78,
    tm_reuse_exact: bool = False,
) -> RunSummary:
    preset = PresetName(preset)
    limit = _budget_limit(max_cost_usd)
    if min(max_batch_chars, max_batch_items) < 1:
        raise ValueError("Batch limits must be positive")
    if concurrency < 1:
        raise ValueError("Concurrency must be positive")
    session = _Session(
        repo, book_id, client, preset, slots, model_rates(pricing), limit, progress, cancel,
        polish_client=polish_client, polish_reasoning=PolishReasoning(polish_reasoning),
    )
    work = plan_work(
        repo,
        book_id,
        preset,
        chapter_seq_indices,
        paragraph_ids,
        retry_failed=retry_failed,
        retranslate=retranslate,
        translate_references=translate_references,
        polish_endnotes=polish_endnotes,
    )
    remaining_prep = 0
    try:
        if series is not None:
            from typbook.translator.series_memory import plan_series_memory

            session.check_cancel()
            memory = plan_series_memory(
                repo, book_id, work, series, memory_db, tm_threshold, tm_reuse_exact, pull=True,
                check_cancel=session.check_cancel,
            )
            session.check_cancel()
            memory.save_reused(repo, book_id, preset, retranslate=retranslate, retry_failed=retry_failed)
            session.tm_matches = memory.references
            session.result.tm_reused_paragraphs = len(memory.reused)
            work = memory.remaining
            if memory.reused and not any(t.paragraphs or t.chapter.needs_title_translation for t in work):
                return session.result
        session.check_budget()
        prep_options = {"preset": preset, "translate_references": translate_references}
        book_task = book_prep_task(repo, book_id, work, **prep_options)
        chapter_tasks = list(chapter_prep_tasks(repo, work, **prep_options))
        remaining_prep = int(book_task is not None) + len(chapter_tasks)
        if retranslate:
            repo.reset_paragraphs(
                paragraph_ids=[p.id for target in work for p in target.paragraphs], preset=preset
            )
        elif retry_failed or preset == PresetName.LITERARY:
            repo.queue_for_polish(
                book_id,
                chapter_seq_indices,
                paragraph_ids,
                retry_failed=retry_failed,
                exclude_role=None if translate_references else ParagraphRole.REFERENCE,
            )
        if book_task:
            session.prepare(book_task, auto_approve_glossary)
            remaining_prep -= 1
        session.terms = repo.approved_terms(book_id)
        chapters = repo.chapters(book_id)
        book_prefix = translation_prefix(
            repo.get_book(book_id), session.terms, preset, [c.title_src for c in chapters]
        )
        for task in chapter_tasks:
            prefix = book_prefix if isinstance(task, ChapterTitleTask) else None
            session.prepare(task, auto_approve_glossary, prefix)
            remaining_prep -= 1
        summaries = {c.id: c.summary for c in repo.chapters(book_id)}
        for target in work:
            if not target.paragraphs:
                continue
            chapter_id = target.chapter.id
            prefix = build_chapter_prefix(
                book_prefix, "" if preset == PresetName.ECO else summaries[chapter_id]
            )
            session.translate_stage(
                prefix,
                batches(target.for_stage(), max_batch_chars, max_batch_items, tm_matches=session.tm_matches),
                polish=False,
                concurrency=concurrency,
            )
            if preset == PresetName.LITERARY:
                selected = {p.id for p in target.paragraphs}
                drafts = (
                    p
                    for p in repo.paragraphs(chapter_id, status=ParagraphStatus.DRAFTED)
                    if p.id in selected and p.text_draft
                    and can_polish(p, polish_endnotes=polish_endnotes)
                )
                session.translate_stage(
                    prefix,
                    batches(drafts, max_batch_chars, max_batch_items, polish=True, tm_matches=session.tm_matches),
                    polish=True,
                    concurrency=concurrency,
                )
    except (_BudgetReached, _Cancelled):
        pass
    except FatalLLMError as exc:
        result = session.result
        result.fatal_error = exc
        result.fatal_stage = session.stage
        for target in work:
            selected = {p.id for p in target.paragraphs}
            for p in repo.paragraphs(target.chapter.id):
                if p.id in selected and (
                    p.status in {ParagraphStatus.PENDING, ParagraphStatus.FAILED}
                    or (p.status == ParagraphStatus.DRAFTED and preset == PresetName.LITERARY
                        and can_polish(p, polish_endnotes=polish_endnotes))
                ):
                    result.aborted_remaining_paragraphs += 1
        result.aborted_remaining_prep_requests = remaining_prep
    return session.result


def prepare_book(
    repo, book_id, client: LLMClient, *, slots=DEFAULT_SLOTS, chapter_seq_indices=None,
    paragraph_ids=None, translate_references=False, auto_approve_glossary=False,
    max_cost_usd=None, progress=None, cancel: Event | None = None,
) -> RunSummary:
    """Prepare the book profile and proposed glossary without translating chapters."""
    book = repo.get_book(book_id)
    session = _Session(
        repo, book_id, client, PresetName.BALANCED, slots, model_rates(),
        _budget_limit(max_cost_usd), progress, cancel,
    )
    if book.brief_prepared:
        return session.result
    samples = book_samples(
        repo, book_id, translate_references=translate_references,
        chapter_seq_indices=chapter_seq_indices, paragraph_ids=paragraph_ids,
    )
    if not samples:
        return session.result
    try:
        session.prepare(
            PrepTask(
                RunStage.GLOSSARY, book_id, book.title, samples, book.source_type,
                include_translated_title=False, target_language=book.target_language,
            ),
            auto_approve_glossary,
        )
    except (_BudgetReached, _Cancelled):
        pass
    except FatalLLMError as exc:
        session.result.fatal_error = exc
        session.result.fatal_stage = session.stage
        session.result.aborted_remaining_prep_requests = 1
    return session.result
