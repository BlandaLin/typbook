"""Crash-resumable translation with bounded network I/O and one writer."""

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from queue import SimpleQueue
from threading import Event

from typbook.domain.errors import BatchAlignmentError
from typbook.domain.models import (
    ParagraphRecord,
    ParagraphRole,
    ParagraphStatus,
    PresetName,
    RunStage,
    TranslationRunRecord,
)
from typbook.translator.batcher import batch_prompt, batches, parse_batch, parse_single
from typbook.translator.client import ChatMessage, FatalLLMError, LLMClient, LLMResponse
from typbook.translator.planning import plan_work
from typbook.translator.postclean import postclean
from typbook.translator.prefix import ChapterPrefix, build_chapter_prefix, translation_prefix
from typbook.translator.prep import ChapterTitleTask, book_prep_task, chapter_prep_tasks
from typbook.translator.pricing import DEFAULT_SLOTS, charge, model_rates, price_for

_SENTENCE_SUFFIX = r"""(?:["'”’」』）】)\]]|[ \t]*\[\^[^\]\r\n]+\])*"""
_SENTENCE_END = re.compile(rf"[。！？…]+{_SENTENCE_SUFFIX}|[.!?]+{_SENTENCE_SUFFIX}(?=\s|$)")


@dataclass
class RunSummary:
    requests: int = 0
    drafted: int = 0
    polished: int = 0
    failed: int = 0
    hit: int = 0
    miss: int = 0
    write: int = 0
    cost_usd: Decimal = Decimal(0)
    budget_reached: bool = False
    fatal_error: FatalLLMError | None = None
    fatal_stage: RunStage | None = None
    aborted_remaining_paragraphs: int = 0
    aborted_remaining_prep_requests: int = 0

    @property
    def cache_hit_rate(self):
        inputs = self.hit + self.miss + self.write
        return self.hit / inputs if inputs else 0.0


class _BudgetReached(Exception):
    pass


@dataclass(frozen=True)
class _BatchResponse:
    response: LLMResponse
    translations: tuple[tuple[ParagraphRecord, str], ...] = ()
    failure: tuple[ParagraphRecord, str] | None = None


def _batch_responses(client, model, system, group, polish, terms, anchor, stop_retries, aborted):
    def request(paragraphs):
        messages = [
            system,
            ChatMessage("user", batch_prompt(paragraphs, polish=polish, terms=terms, anchor=anchor)),
        ]
        if aborted.is_set():
            return None
        try:
            return client.chat(messages, model=model)
        except FatalLLMError:
            aborted.set()
            raise

    multiple = len(group) > 1
    if multiple:
        response = request(group)
        if response is None:
            return
        try:
            values = parse_batch(response.content, [p.id for p in group])
        except BatchAlignmentError:
            yield _BatchResponse(response)
        else:
            yield _BatchResponse(response, tuple((p, values[p.id]) for p in group))
            return

    for paragraph in group:
        for attempt in range(2):
            if (multiple or attempt) and stop_retries.is_set():
                return
            response = request([paragraph])
            if response is None:
                return
            try:
                value = parse_single(response.content)
            except BatchAlignmentError as exc:
                failure = (paragraph, str(exc)) if attempt else None
                yield _BatchResponse(response, failure=failure)
            else:
                yield _BatchResponse(response, ((paragraph, value),))
                break


def _collect_batch_responses(responses):
    # Retain responses already received if a later isolation request fails.
    collected = []
    try:
        collected.extend(responses)
    except BaseException as exc:  # noqa: BLE001 - re-raised after paid responses are saved
        return collected, exc
    return collected, None


def _last_sentence(text):
    text = text.strip()
    start = 0
    for punctuation in _SENTENCE_END.finditer(text):
        if punctuation.end() < len(text):
            start = punctuation.end()
    return text[start:].strip()


class _Session:
    def __init__(self, repo, book_id, client, preset, slots, rates, limit, progress):
        self.repo, self.book_id, self.client = repo, book_id, client
        self.preset, self.slots, self.rates = preset, slots, rates
        self.limit, self.progress = limit, progress
        self.result = RunSummary()
        self.terms = []
        self.stop_retries = Event()
        self.aborted = Event()
        self.stage: RunStage | None = None

    def check_budget(self):
        if self.limit is not None and self.result.cost_usd >= self.limit:
            self.result.budget_reached = True
            raise _BudgetReached

    def save_response(self, stage, response, rate, save, prefix):
        hit, miss, output, write = (
            response.cache_hit_tokens,
            response.cache_miss_tokens,
            response.output_tokens,
            response.cache_write_tokens,
        )
        cost = charge(rate, hit, miss, output, write).quantize(Decimal("0.000000001"))
        run = TranslationRunRecord(
            book_id=self.book_id,
            stage=stage,
            model=response.model,
            unpriced_model=rate.model if rate.is_unpriced else None,
            preset=self.preset,
            input_cache_hit_tokens=hit,
            input_cache_miss_tokens=miss,
            input_cache_write_tokens=write,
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
                outcome = save()
                self.repo.record_run(run)
        except Exception:
            # Rejected output still incurred this charge. Its partial writes rolled back.
            self.repo.record_run(run)
            raise
        finally:
            self.result.hit += hit
            self.result.miss += miss
            self.result.write += write
            self.result.requests += 1
            self.result.cost_usd += cost
            self.result.budget_reached = (
                self.limit is not None and self.result.cost_usd >= self.limit
            )
            if self.result.budget_reached:
                self.stop_retries.set()
            if self.progress:
                self.progress(stage, self.result)

        return outcome

    def prepare(self, task, auto_approve_glossary, prefix=None):
        self.check_budget()
        self.stage = task.stage
        model = self.slots.fast_model
        rate = price_for(self.rates, model)
        response = self.client.chat(task.messages(prefix) if prefix else task.messages(), model=model)
        save = partial(
            task.save, self.repo, self.book_id, response.content, auto_approve=auto_approve_glossary
        )
        self.save_response(task.stage, response, rate, save, prefix)

    def save_batch_response(self, stage, prefix, rate, result):
        polish = stage == RunStage.POLISH
        save_result = self.repo.save_polish_result if polish else self.repo.save_draft_result

        def save():
            if result.failure:
                paragraph, error = result.failure
                self.repo.mark_paragraph_failed(
                    paragraph.id, error, expected_status=paragraph.status
                )
            final = ""
            for p, raw in result.translations:
                final, events = postclean(
                    raw, book_id=self.book_id, paragraph_id=p.id, page=p.page_start, stage=stage
                )
                save_result(p.id, raw, final, preset=self.preset)
                for event in events:
                    self.repo.log_cleaning(event)
            return final

        final = self.save_response(stage, result.response, rate, save, prefix)
        self.result.failed += int(result.failure is not None)
        if polish:
            self.result.polished += len(result.translations)
        else:
            self.result.drafted += len(result.translations)
        return final

    def translate_stage(self, prefix, groups, *, polish, concurrency):
        first = next(groups, None)
        if first is None:
            return
        stage = RunStage.POLISH if polish else RunStage.DRAFT
        self.stage = stage
        model = self.slots.smart_model if polish else self.slots.fast_model
        rate = price_for(self.rates, model)
        system = ChatMessage("system", prefix.chapter_prefix.decode())

        def responses(group, anchor=None):
            return _batch_responses(
                self.client, model, system, group, polish, self.terms, anchor,
                self.stop_retries, self.aborted,
            )

        def sequential(group, anchor=None):
            attempts = responses(group, anchor)
            final = ""
            while True:
                self.check_budget()
                result = next(attempts, None)
                if result is None:
                    return _last_sentence(final)
                final = self.save_batch_response(stage, prefix, rate, result) or final

        anchor = sequential(first)
        if concurrency == 1:
            for group in groups:
                anchor = sequential(group, anchor)
            return

        # Warm the fixed prefix and commit its results before any parallel request starts.
        self.translate_parallel(stage, prefix, rate, groups, responses, concurrency)

    def translate_parallel(self, stage, prefix, rate, groups, responses, concurrency):
        completed = SimpleQueue()
        pending = set()
        error = None
        fatal = None
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            def submit():
                group = next(groups, None)
                if group is None:
                    return False
                future = executor.submit(_collect_batch_responses, responses(group))
                pending.add(future)
                future.add_done_callback(completed.put)
                return True

            while True:
                while (
                    error is None
                    and not self.aborted.is_set()
                    and not self.result.budget_reached
                    and len(pending) < concurrency
                    and completed.empty()
                ):
                    if not submit():
                        break
                if not pending:
                    break
                future = completed.get()
                pending.remove(future)
                if future.cancelled():
                    continue
                results, worker_error = future.result()
                if self.aborted.is_set():
                    for outstanding in pending:
                        outstanding.cancel()
                for result in results:
                    try:
                        self.save_batch_response(stage, prefix, rate, result)
                    except Exception as exc:  # noqa: BLE001 - defer failure until the pool drains
                        error = error or exc
                if isinstance(worker_error, FatalLLMError):
                    fatal = fatal or worker_error
                else:
                    error = error or worker_error
        if fatal is not None and (error is None or isinstance(error, Exception)):
            raise fatal
        if error is not None:
            raise error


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
    concurrency: int = 3,
    pricing=None,
    progress=None,
):
    preset = PresetName(preset)
    limit = Decimal(str(max_cost_usd)) if max_cost_usd is not None else None
    if limit is not None and (not limit.is_finite() or limit < 0):
        raise ValueError("Budget must be finite and nonnegative")
    if min(max_batch_chars, max_batch_items) < 1:
        raise ValueError("Batch limits must be positive")
    if concurrency < 1:
        raise ValueError("Concurrency must be positive")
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
    remaining_prep = 0
    try:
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
        book_prefix = translation_prefix(repo.get_book(book_id), session.terms, preset)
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
                batches(target.for_stage(), max_batch_chars, max_batch_items),
                polish=False,
                concurrency=concurrency,
            )
            if preset == PresetName.LITERARY:
                selected = {p.id for p in target.paragraphs}
                drafts = (
                    p
                    for p in repo.paragraphs(chapter_id, status=ParagraphStatus.DRAFTED)
                    if p.id in selected and p.text_draft
                )
                session.translate_stage(
                    prefix,
                    batches(drafts, max_batch_chars, max_batch_items, polish=True),
                    polish=True,
                    concurrency=concurrency,
                )
    except _BudgetReached:
        pass
    except FatalLLMError as exc:
        result = session.result
        result.fatal_error = exc
        result.fatal_stage = session.stage
        finished = result.polished if preset == PresetName.LITERARY else result.drafted
        result.aborted_remaining_paragraphs = sum(len(target.paragraphs) for target in work) - finished
        result.aborted_remaining_prep_requests = remaining_prep
    return session.result
