"""Synchronous, crash-resumable translation with per-response billing."""

from dataclasses import dataclass
from decimal import Decimal
from functools import partial

from typbook.domain.errors import BatchAlignmentError
from typbook.domain.models import (
    ParagraphRole,
    ParagraphStatus,
    PresetName,
    RunStage,
    TranslationRunRecord,
)
from typbook.translator.batcher import batch_prompt, batches, parse_batch, parse_single
from typbook.translator.client import ChatMessage, LLMClient
from typbook.translator.planning import plan_work
from typbook.translator.postclean import postclean
from typbook.translator.prefix import ChapterPrefix, build_chapter_prefix, translation_prefix
from typbook.translator.prep import ChapterTitleTask, book_prep_task, chapter_prep_tasks
from typbook.translator.pricing import DEFAULT_SLOTS, charge, model_rates, price_for


@dataclass
class RunSummary:
    requests: int = 0
    drafted: int = 0
    polished: int = 0
    failed: int = 0
    hit: int = 0
    miss: int = 0
    cost_usd: Decimal = Decimal(0)
    budget_reached: bool = False

    @property
    def cache_hit_rate(self):
        return self.hit / (self.hit + self.miss) if self.hit + self.miss else 0.0


class _BudgetReached(Exception):
    pass


class _Session:
    def __init__(self, repo, book_id, client, preset, slots, rates, limit, progress):
        self.repo, self.book_id, self.client = repo, book_id, client
        self.preset, self.slots, self.rates = preset, slots, rates
        self.limit, self.progress = limit, progress
        self.result = RunSummary()
        self.terms = []

    def check_budget(self):
        if self.limit is not None and self.result.cost_usd >= self.limit:
            self.result.budget_reached = True
            raise _BudgetReached

    def request(self, stage, messages, save, prefix=None):
        self.check_budget()
        model = self.slots.smart_model if stage == RunStage.POLISH else self.slots.fast_model
        rate = price_for(self.rates, model)
        response = self.client.chat(messages, model=model)
        hit, miss, output = (
            response.cache_hit_tokens,
            response.cache_miss_tokens,
            response.output_tokens,
        )
        cost = charge(rate, hit, miss, output).quantize(Decimal("0.000000001"))
        run = TranslationRunRecord(
            book_id=self.book_id,
            stage=stage,
            model=response.model,
            preset=self.preset,
            input_cache_hit_tokens=hit,
            input_cache_miss_tokens=miss,
            output_tokens=output,
            reasoning_tokens=response.reasoning_tokens,
            cost_usd=cost,
            book_prefix_sha256=prefix.book_prefix_sha256 if prefix else None,
            chapter_prefix_sha256=(
                prefix.chapter_prefix_sha256 if isinstance(prefix, ChapterPrefix) else None
            ),
        )
        try:
            with self.repo.atomic():
                outcome = save(response.content)
                self.repo.record_run(run)
        except Exception:
            # Rejected output still incurred this charge. Its partial writes rolled back.
            self.repo.record_run(run)
            raise
        finally:
            self.result.hit += hit
            self.result.miss += miss
            self.result.requests += 1
            self.result.cost_usd += cost
            self.result.budget_reached = (
                self.limit is not None and self.result.cost_usd >= self.limit
            )
            if self.progress:
                self.progress(stage, self.result)

        return outcome

    def prepare(self, task, auto_approve_glossary, prefix=None):
        self.request(
            task.stage,
            task.messages(prefix) if prefix else task.messages(),
            partial(task.save, self.repo, self.book_id, auto_approve=auto_approve_glossary),
            prefix,
        )

    def translate_batch(self, prefix, group, polish):
        stage = RunStage.POLISH if polish else RunStage.DRAFT
        save_result = self.repo.save_polish_result if polish else self.repo.save_draft_result
        single = len(group) == 1
        messages = [
            ChatMessage("system", prefix.chapter_prefix.decode()),
            ChatMessage("user", batch_prompt(group, polish=polish, terms=self.terms)),
        ]

        def save(content, *, isolate):
            try:
                values = (
                    {group[0].id: parse_single(content)} if single
                    else parse_batch(content, [p.id for p in group])
                )
            except BatchAlignmentError as exc:
                if not isolate:
                    raise
                paragraph = group[0]
                self.repo.mark_paragraph_failed(
                    paragraph.id, str(exc), expected_status=paragraph.status
                )
                return False
            for p in group:
                raw = values[p.id]
                final, events = postclean(
                    raw, book_id=self.book_id, paragraph_id=p.id, page=p.page_start, stage=stage
                )
                save_result(p.id, raw, final, preset=self.preset)
                for event in events:
                    self.repo.log_cleaning(event)
            return True

        for attempt in range(2 if single else 1):
            try:
                accepted = self.request(
                    stage, messages, partial(save, isolate=attempt == 1), prefix
                )
            except BatchAlignmentError:
                continue
            else:
                if not accepted:
                    self.result.failed += 1
                elif polish:
                    self.result.polished += len(group)
                else:
                    self.result.drafted += len(group)
                return
        for paragraph in group:
            self.translate_batch(prefix, [paragraph], polish)


def translate_book(
    repo,
    book_id,
    client: LLMClient,
    *,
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
    pricing=None,
    progress=None,
):
    preset = PresetName(preset)
    limit = Decimal(str(max_cost_usd)) if max_cost_usd is not None else None
    if limit is not None and (not limit.is_finite() or limit < 0):
        raise ValueError("Budget must be finite and nonnegative")
    if min(max_batch_chars, max_batch_items) < 1:
        raise ValueError("Batch limits must be positive")
    session = _Session(repo, book_id, client, preset, slots, model_rates(pricing), limit, progress)
    work = plan_work(
        repo,
        book_id,
        preset,
        chapter_seq_indices,
        paragraph_ids,
        retry_failed=retry_failed,
        retranslate=retranslate,
        translate_references=translate_references,
    )
    try:
        session.check_budget()
        # Validate all rates before any reset or paid call.
        prep_options = {"preset": preset, "translate_references": translate_references}
        book_task = book_prep_task(repo, book_id, work, **prep_options)
        chapter_tasks = list(chapter_prep_tasks(repo, work, **prep_options))
        if book_task or chapter_tasks or any(target.for_stage() for target in work):
            price_for(session.rates, slots.fast_model)
        if preset == PresetName.LITERARY and any(target.paragraphs for target in work):
            price_for(session.rates, slots.smart_model)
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
        session.terms = repo.approved_terms(book_id)
        book_prefix = translation_prefix(repo.get_book(book_id), session.terms, preset)
        for task in chapter_tasks:
            prefix = book_prefix if isinstance(task, ChapterTitleTask) else None
            session.prepare(task, auto_approve_glossary, prefix)
        summaries = {c.id: c.summary for c in repo.chapters(book_id)}
        for target in work:
            if not target.paragraphs:
                continue
            chapter_id = target.chapter.id
            prefix = build_chapter_prefix(
                book_prefix, "" if preset == PresetName.ECO else summaries[chapter_id]
            )
            for group in batches(target.for_stage(), max_batch_chars, max_batch_items):
                session.translate_batch(prefix, group, False)
            if preset == PresetName.LITERARY:
                selected = {p.id for p in target.paragraphs}
                drafts = (
                    p
                    for p in repo.paragraphs(chapter_id, status=ParagraphStatus.DRAFTED)
                    if p.id in selected and p.text_draft
                )
                for group in batches(drafts, max_batch_chars, max_batch_items, polish=True):
                    session.translate_batch(prefix, group, True)
    except _BudgetReached:
        pass
    return session.result
