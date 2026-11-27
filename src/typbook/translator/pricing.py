"""Offline request budget using the same scope, prompts and packing as execution."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from math import ceil
from types import MappingProxyType

from typbook.domain.models import (
    DryRunEstimate,
    ModelPricing,
    ModelSlotConfig,
    ParagraphRole,
    PresetName,
)
from typbook.storage.repository import BookRepository
from typbook.translator.batcher import batch_prompt, batches, table_prompt
from typbook.translator.planning import can_polish, plan_work
from typbook.translator.prefix import build_chapter_prefix, translation_prefix
from typbook.translator.prep import ChapterTitleTask, book_prep_task, chapter_prep_tasks
from typbook.translator.tables import draft_grid, source_grid, translation_cells


def _claude_rate(model: str, input_per_m: int, output_per_m: int) -> ModelPricing:
    return ModelPricing(
        model=model,
        input_cache_hit_per_1m=input_per_m * Decimal("0.1"),
        input_cache_miss_per_1m=input_per_m,
        cache_write_per_m=input_per_m * Decimal("1.25"),
        output_per_1m=output_per_m,
    )


# Reference USD per million. Use --pricing for provider, tier or gateway-specific rates.
# https://api-docs.deepseek.com/news/news1226/ and https://api-docs.deepseek.com/news/news250120/
DEFAULT_PRICING = MappingProxyType(
    {
        "deepseek-chat": ModelPricing(
            model="deepseek-chat",
            input_cache_hit_per_1m="0.07",
            input_cache_miss_per_1m="0.27",
            output_per_1m="1.10",
        ),
        "deepseek-reasoner": ModelPricing(
            model="deepseek-reasoner",
            input_cache_hit_per_1m="0.14",
            input_cache_miss_per_1m="0.55",
            output_per_1m="2.19",
            reasoning_output_multiplier="5.0",
        ),
        "deepseek-flash": ModelPricing(
            model="deepseek-flash",
            input_cache_hit_per_1m="0.006",
            input_cache_miss_per_1m="0.30",
            output_per_1m="1.20",
        ),
        "deepseek-v4-pro": ModelPricing(
            model="deepseek-v4-pro",
            input_cache_hit_per_1m="0.044",
            input_cache_miss_per_1m="1.32",
            output_per_1m="3.96",
        ),
        "gpt-4o": ModelPricing(
            model="gpt-4o",
            input_cache_hit_per_1m="1.25",
            input_cache_miss_per_1m="2.50",
            output_per_1m="10.00",
        ),
        "gpt-4o-mini": ModelPricing(
            model="gpt-4o-mini",
            input_cache_hit_per_1m="0.075",
            input_cache_miss_per_1m="0.15",
            output_per_1m="0.60",
        ),
        "gemini-2.5-flash": ModelPricing(
            model="gemini-2.5-flash",
            input_cache_hit_per_1m="0.03",
            input_cache_miss_per_1m="0.30",
            output_per_1m="2.50",
        ),
        "claude-sonnet-4-5": _claude_rate("claude-sonnet-4-5", 3, 15),
        "claude-opus-4-5": _claude_rate("claude-opus-4-5", 5, 25),
        "claude-haiku-4-5": _claude_rate("claude-haiku-4-5", 1, 5),
    }
)

_TOKEN_PART = re.compile(r"[A-Za-z0-9]+|\s+|.", re.DOTALL)
DEFAULT_SLOTS = ModelSlotConfig()


def estimate_tokens(text: str) -> int:
    """ASCII alphanumeric runs: ceil(length/4), minimum one per word; spaces: zero.
    Each remaining code point (including Han characters and punctuation): one.
    Allow ±30% for budgeting; this uncalibrated margin is not a bound, especially
    for OCR noise, code and rare scripts. Output length and cache reuse vary separately.
    """
    count = 0
    for match in _TOKEN_PART.finditer(text):
        part = match.group()
        if not part.isspace():
            count += (len(part) + 3) // 4
    return count


def charge(rate, hit, miss, output, write=0):
    write_rate = rate.cache_write_per_m
    if write_rate is None:
        write_rate = rate.input_cache_miss_per_1m
    return (
        hit * rate.input_cache_hit_per_1m
        + miss * rate.input_cache_miss_per_1m
        + write * write_rate
        + output * rate.output_per_1m
    ) / 1_000_000


def model_rates(pricing=None):
    rates = dict(DEFAULT_PRICING)
    for name, rate in (pricing or {}).items():
        if name != rate.model:
            raise ValueError("Pricing keys must agree with the configured model names")
        if name in rates and "reasoning_output_multiplier" not in rate.model_fields_set:
            rate = rate.model_copy(update={
                "reasoning_output_multiplier": rates[name].reasoning_output_multiplier,
            })
        rates[name] = rate
    return rates


def price_for(rates, model):
    if model in rates:
        return rates[model]
    alias, _, date = model.rpartition("-")
    if alias.startswith("claude-") and len(date) == 8 and date.isdecimal() and alias in rates:
        return rates[alias].model_copy(update={"model": model})
    return ModelPricing.unpriced(model)


@dataclass
class _Budget:
    anthropic_cache: bool = False
    polish_anthropic_cache: bool = False
    independent_polish: bool = False
    warm: dict[tuple[bool, str], set[bytes]] = field(default_factory=dict)
    hit: int = 0
    miss: int = 0
    write: int = 0
    output: int = 0
    cost: Decimal = Decimal(0)
    draft_batches: int = 0
    polish_batches: int = 0
    prep_requests: int = 0
    unpriced_models: set[str] = field(default_factory=set)

    def add(self, rate, hit, miss, output, write=0):
        if rate.is_unpriced:
            self.unpriced_models.add(rate.model)
        output = ceil(output * rate.reasoning_output_multiplier)
        self.hit += hit
        self.miss += miss
        self.write += write
        self.output += output
        self.cost += charge(rate, hit, miss, output, write)

    def system_cache(self, warm, system: bytes) -> tuple[int, int]:
        """Budget cache writes and reads at the full system block breakpoint."""
        size = estimate_tokens(system.decode())
        if system in warm:
            return size, 0
        warm.add(system)
        return 0, size

    def preparation(self, rate, task, prefix=None):
        messages = task.messages(prefix) if prefix else task.messages()
        inputs = sum(estimate_tokens(m.content) for m in messages)
        hit = write = 0
        warm = self.warm.setdefault((False, rate.model), set())
        if self.anthropic_cache:
            hit, write = self.system_cache(warm, messages[0].content.encode())
        elif prefix:
            hit = estimate_tokens(messages[0].content) if warm else 0
            warm.add(prefix.book_prefix)
        self.prep_requests += 1
        self.add(rate, hit, inputs - hit - write, task.estimated_output_tokens, write)

    def batch(self, rate, prefix, group, terms, polish):
        if group[0].role == ParagraphRole.TABLE:
            payload = _table_budget(group[0], terms, polish)
            if payload is None:
                return
            prompt, output = payload
        else:
            prompt = batch_prompt(group, polish=polish, terms=terms)
            output = sum(draft_length(p) for p in group)
            if len(group) > 1:
                output += sum(estimate_tokens(f'<p id="{p.id}"></p>') for p in group)
        warm = self.warm.setdefault((polish and self.independent_polish, rate.model), set())
        book = estimate_tokens(prefix.book_prefix.decode())
        chapter = estimate_tokens(prefix.chapter_prefix[len(prefix.book_prefix) :].decode())
        write = 0
        anthropic_cache = self.polish_anthropic_cache if polish else self.anthropic_cache
        if anthropic_cache:
            hit, write = self.system_cache(warm, prefix.chapter_prefix)
        else:
            hit = (book if warm else 0) + (chapter if prefix.chapter_prefix in warm else 0)
            warm.add(prefix.chapter_prefix)
        dynamic = estimate_tokens(prompt)
        if polish:
            self.polish_batches += 1
        else:
            self.draft_batches += 1
        self.add(rate, hit, book + chapter - hit - write + dynamic, output, write)


def _draft_size(value):
    return max(1, (6 * estimate_tokens(value) + 4) // 5)


def draft_length(p):
    return _draft_size(p.source_text)


def _table_budget(paragraph, terms, polish):
    grid = source_grid(paragraph)
    if grid is None or not (cells := translation_cells(grid)):
        return None
    drafts = None
    if polish:
        draft = draft_grid(paragraph, grid)
        if draft:
            drafts = dict(draft.cells())
        elif not paragraph.text_draft:
            drafts = {key: "译" * _draft_size(value) for key, value in cells.items()}
    output = sum(
        _draft_size(value) + estimate_tokens(f'<cell r="{r}" c="{c}"></cell>')
        for (r, c), value in cells.items()
    )
    return table_prompt(cells, drafts=drafts, polish=polish, terms=terms), output


def estimate_book(
    repository: BookRepository,
    book_id: str,
    *,
    pricing: Mapping[str, ModelPricing] | None = None,
    slots=DEFAULT_SLOTS,
    chapter_seq_indices=None,
    paragraph_ids=None,
    preset=None,
    retry_failed=False,
    retranslate=False,
    translate_references=False,
    max_batch_chars=2400,
    max_batch_items=8,
    anthropic_cache=False,
    polish_anthropic_cache=None,
    independent_polish=False,
    polish_endnotes=False,
) -> list[DryRunEstimate]:
    rates = model_rates(pricing)
    book = repository.get_book(book_id)
    terms = repository.approved_terms(book_id)
    chapter_titles = [c.title_src for c in repository.chapters(book_id)]
    polish_cache = anthropic_cache if polish_anthropic_cache is None else polish_anthropic_cache
    estimates = []
    for mode in [PresetName(preset)] if preset else PresetName:
        budget = _Budget(anthropic_cache, polish_cache, independent_polish or anthropic_cache != polish_cache)
        work = plan_work(
            repository,
            book_id,
            mode,
            chapter_seq_indices,
            paragraph_ids,
            retry_failed=retry_failed,
            retranslate=retranslate,
            translate_references=translate_references,
            polish_endnotes=polish_endnotes,
        )
        prefix = translation_prefix(book, terms, mode, chapter_titles)
        prep_options = {"preset": mode, "translate_references": translate_references}
        book_task = book_prep_task(repository, book_id, work, **prep_options)
        if book_task:
            budget.preparation(price_for(rates, slots.fast_model), book_task)
        for task in chapter_prep_tasks(repository, work, **prep_options):
            title_prefix = prefix if isinstance(task, ChapterTitleTask) else None
            budget.preparation(price_for(rates, slots.fast_model), task, title_prefix)
        for target in work:
            summary = "" if mode == PresetName.ECO else target.chapter.summary
            if mode != PresetName.ECO and not summary.strip():
                # Distinct stand-ins reserve a chapter summary before its text exists.
                summary = target.chapter.id + "摘" * 120
            frozen = build_chapter_prefix(prefix, summary)
            for group in batches(target.for_stage(), max_batch_chars, max_batch_items):
                budget.batch(price_for(rates, slots.fast_model), frozen, group, terms, False)
            if mode == PresetName.LITERARY:
                drafts = [
                    p
                    if p.text_draft or p.role == ParagraphRole.TABLE
                    else p.model_copy(update={"text_draft": "译" * draft_length(p)})
                    for p in target.paragraphs
                    if can_polish(p, polish_endnotes=polish_endnotes)
                ]
                for group in batches(drafts, max_batch_chars, max_batch_items, polish=True):
                    budget.batch(price_for(rates, slots.effective_polish_model), frozen, group, terms, True)
        estimates.append(
            DryRunEstimate(
                preset=mode,
                cost_usd=budget.cost,
                paragraphs=sum(len(target.paragraphs) for target in work),
                input_cache_hit_tokens=budget.hit,
                input_cache_miss_tokens=budget.miss,
                input_cache_write_tokens=budget.write,
                output_tokens=budget.output,
                draft_batches=budget.draft_batches,
                polish_batches=budget.polish_batches,
                prep_requests=budget.prep_requests,
                unpriced_models=tuple(sorted(budget.unpriced_models)),
            )
        )
    return estimates
