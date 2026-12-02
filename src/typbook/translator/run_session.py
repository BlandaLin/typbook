"""Translation run accounting, request dispatch and atomic response saving."""

from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from itertools import groupby
from threading import Event

from typbook.domain.languages import language_key
from typbook.domain.models import RunStage, TranslationRunRecord
from typbook.domain.tables import TableGrid
from typbook.translator.batch_execution import batch_responses, translate_parallel
from typbook.translator.batcher import ISOLATED_ROLES, last_sentence
from typbook.translator.client import ChatMessage, FatalLLMError
from typbook.translator.postclean import postclean
from typbook.translator.prefix import ChapterPrefix
from typbook.translator.pricing import charge, price_for
from typbook.translator.tables import save_grid_text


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
    tm_reused_paragraphs: int = 0

    @property
    def cache_hit_rate(self):
        inputs = self.hit + self.miss + self.write
        return self.hit / inputs if inputs else 0.0


class _BudgetReached(Exception):
    pass


class _Cancelled(Exception):
    pass


class _OfflineClient:
    def chat(self, messages, *, model):
        raise ValueError("The remaining translation work requires a configured model client")


def _budget_limit(max_cost_usd):
    limit = Decimal(str(max_cost_usd)) if max_cost_usd is not None else None
    if limit is not None and (not limit.is_finite() or limit < 0):
        raise ValueError("Budget must be finite and nonnegative")
    return limit


class _Session:
    def __init__(
        self, repo, book_id, client, preset, slots, rates, limit, progress, cancel,
        *, polish_client=None, polish_reasoning="low",
    ):
        self.repo, self.book_id = repo, book_id
        self.target_language = language_key(repo.get_book(book_id).target_language, target=True)
        self.client = _OfflineClient() if client is None else client
        self.polish_client = self.client if polish_client is None else polish_client
        self.polish_reasoning = polish_reasoning
        self.preset, self.slots, self.rates = preset, slots, rates
        self.limit, self.progress = limit, progress
        self.result = RunSummary()
        self.terms = []
        self.tm_matches = None
        self.stop_retries = Event()
        self.aborted = Event()
        self.cancel = cancel
        self.stage: RunStage | None = None

    def check_cancel(self):
        if self.cancel is not None and self.cancel.is_set():
            raise _Cancelled

    def check_budget(self):
        self.check_cancel()
        if self.limit is not None and self.result.cost_usd >= self.limit:
            self.result.budget_reached = True
            raise _BudgetReached

    def stopping(self):
        return self.aborted.is_set() or (self.cancel is not None and self.cancel.is_set())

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
                if isinstance(raw, TableGrid):
                    raw_text, final_text, meta, events = save_grid_text(
                        p, raw, book_id=self.book_id, stage=stage, polish=polish,
                        target_language=self.target_language,
                    )
                    save_result(p.id, raw_text, final_text, preset=self.preset, meta_json=meta)
                else:
                    final, events = postclean(
                        raw, book_id=self.book_id, paragraph_id=p.id, page=p.page_start,
                        stage=stage, target_language=self.target_language,
                    )
                    save_result(p.id, raw, final, preset=self.preset)
                for event in events:
                    self.repo.log_cleaning(event)
            return final

        if result.response is None:
            with self.repo.atomic():
                final = save()
        else:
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
        model = self.slots.effective_polish_model if polish else self.slots.fast_model
        rate = price_for(self.rates, model)
        system = ChatMessage("system", prefix.chapter_prefix.decode())
        chat = self.client.chat
        if polish:
            controlled = getattr(self.polish_client, "chat_polish", None)
            chat = (
                partial(controlled, reasoning=self.polish_reasoning)
                if controlled is not None else self.polish_client.chat
            )

        def responses(group, anchor=None):
            return batch_responses(
                chat, model, system, group, polish, self.terms, anchor,
                self.stop_retries, self.aborted, self.stopping, self.tm_matches,
                target_language=self.target_language,
            )

        def sequential(group, anchor=None):
            attempts = responses(group, anchor)
            final = ""
            while True:
                # Record the reply already received even if cancellation arrives during the request.
                self.check_budget()
                result = next(attempts, None)
                if result is None:
                    return last_sentence(final)
                final = self.save_batch_response(stage, prefix, rate, result) or final

        prior_requests = self.result.requests
        anchor = sequential(first)
        while self.result.requests == prior_requests:
            next_group = next(groups, None)
            if next_group is None:
                return
            anchor = sequential(next_group, anchor)
        if concurrency == 1:
            for group in groups:
                anchor = sequential(group, anchor)
            return

        # Structured fallback may make many requests. Check the budget after each paid attempt.
        for isolated, stretch in groupby(groups, lambda group: group[0].role in ISOLATED_ROLES):
            if isolated:
                for group in stretch:
                    sequential(group)
            else:
                translate_parallel(
                    self, stage, prefix, rate, stretch, responses, concurrency
                )
