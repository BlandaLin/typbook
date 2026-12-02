"""Adapt the core OCR, preparation, and translation jobs to workbench telemetry."""

from contextlib import ExitStack, nullcontext
from decimal import Decimal
from pathlib import Path
from threading import Lock

import httpx

from typbook.domain.errors import StorageError, TypbookError
from typbook.domain.models import ModelSlotConfig, OCRPageStatus, PresetName, SourceType
from typbook.http_api import is_loopback
from typbook.ocr.client import (
    DEFAULT_PURPOSE,
    OCRApiStyle,
    PromptStyle,
    resolve_ocr_config,
)
from typbook.ocr.markdown import ingest_ocr_to_ir
from typbook.ocr.runner import OCRPricing, run_ocr
from typbook.parser.markdown_parser import MarkdownBookParser, clean_grounding, close_page_fence
from typbook.storage.db import connect
from typbook.storage.repository import BookRepository
from typbook.translator.anthropic_client import AnthropicClient
from typbook.translator.client import OpenAICompatibleClient, TranslationProvider
from typbook.translator.pricing import estimate_book
from typbook.translator.scheduler import prepare_book, translate_book
from typbook.web.jobs import JobError, JobFailure
from typbook.web.translation_settings import translation_routes


def _local_endpoint(url):
    try:
        return is_loopback(httpx.URL(url).host.lower())
    except httpx.InvalidURL:
        raise JobFailure(JobError("invalid_endpoint", "Check the provider base URL.")) from None


def _check_credential(url, key):
    if not _local_endpoint(url) and not key:
        raise JobFailure(JobError("credential_unset", "Set an API key in system configuration."))


def make_translation_client(config, preferences, concurrency):
    provider = preferences["provider"]
    base_url = preferences["base_url"]
    client_type = AnthropicClient if provider == "anthropic" else OpenAICompatibleClient
    if provider == "ollama" and not _local_endpoint(base_url):
        raise JobFailure(JobError("invalid_endpoint", "Ollama requires a loopback base URL."))
    key = config.credential("translation", provider=provider)
    _check_credential(base_url, key)
    return client_type(
        base_url=base_url, api_key=key, concurrency=concurrency,
        timeout=preferences.get("timeout", 120.0),
    )


def make_polish_client(routes, key, preferences, concurrency):
    endpoint = routes.polish_endpoint
    if not is_loopback(endpoint.host) and not key:
        raise JobFailure(JobError("credential_unset", "Set the polish API key in system configuration."))
    client_type = AnthropicClient if routes.polish_provider == TranslationProvider.ANTHROPIC else OpenAICompatibleClient
    return client_type(
        base_url=str(endpoint), api_key=key, concurrency=concurrency,
        timeout=preferences["timeout"], use_main_key_env=False,
    )


def _ocr_configuration(preferences, purpose):
    return resolve_ocr_config(
        api_style=preferences.get("ocr_api_style"), base_url=preferences.get("ocr_base_url"),
        model=preferences.get("ocr_model"),
        purpose=purpose or preferences.get("ocr_purpose") or DEFAULT_PURPOSE,
    )


def make_ocr_client(config, preferences, concurrency, purpose):
    route = _ocr_configuration(preferences, purpose)
    key = config.credential("ocr", ocr_api_style=route.api_style)
    _check_credential(route.base_url, key)
    return route.connect(
        api_key=key, concurrency=concurrency, timeout=preferences.get("timeout", 120.0),
        prompt_style=PromptStyle.DEEPSEEK_OCR if "deepseek" in route.model.lower() else PromptStyle.GENERIC,
    )


class _JobChat:
    def __init__(self, job, lifetime, factory):
        self.job, self.lifetime, self.factory = job, lifetime, factory
        self.client = None
        self.lock = Lock()

    def _connection(self):
        with self.lock:
            if self.client is None:
                client = self.factory()
                manager = client if hasattr(client, "__enter__") else nullcontext(client)
                self.client = self.lifetime.enter_context(manager)
            return self.client

    def chat(self, messages, *, model):
        client = self._connection()
        with self.job.activity():
            return client.chat(messages, model=model)

    def chat_polish(self, messages, *, model, reasoning):
        client = self._connection()
        with self.job.activity():
            chat_polish = getattr(client, "chat_polish", None)
            if chat_polish is not None:
                return chat_polish(messages, model=model, reasoning=reasoning)
            return client.chat(messages, model=model)


def _provider_failure(fatal, stage):
    status = fatal.status_code
    code, message = {
        401: ("provider_unauthorized", "The provider rejected the API key. Check system configuration."),
        403: ("provider_forbidden", "The provider refused access. Check key and model permissions."),
        404: ("provider_not_found", "The provider could not find the requested endpoint or model."),
    }.get(status, ("provider_aborted", "The provider stopped the operation. Check system configuration."))
    return JobFailure(JobError(code, message, status=status, stage=stage))


def _budget_reached(stage):
    return JobFailure(JobError("budget_reached", "Budget reached. Completed work was saved.", stage=stage))


def _review_required(repo, book_id):
    if not repo.get_book(book_id).brief_prepared:
        raise JobFailure(JobError("glossary_unprepared", "Extract terms and a style card first."))
    if any(not term.approved for term in repo.list_glossary_terms(book_id)):
        raise JobFailure(JobError("glossary_unapproved", "Review and approve the glossary first."))


def run_translation(job, db_path, record_id, config, preferences, options, memory_db=None):
    fast_model, smart_model = preferences["fast_model"], preferences["smart_model"]
    translating = job.kind == "translate"
    model = fast_model or smart_model
    if not model and not (translating and options.series and options.tm_reuse_exact):
        raise JobFailure(JobError("model_unset", "Set a model name in system configuration."))
    slots = ModelSlotConfig(
        fast_model=fast_model or smart_model, smart_model=smart_model or fast_model,
        polish_model=preferences["polish_model"] or None,
    ) if model else ModelSlotConfig()
    scope = {
        "slots": slots,
        "chapter_seq_indices": options.chapters,
        "paragraph_ids": options.paragraph_ids,
        "translate_references": options.translate_references,
    }
    polish = {}
    with connect(db_path) as db, ExitStack() as lifetime:
        repo = BookRepository(db)
        client = _JobChat(
            job, lifetime, lambda: make_translation_client(config, preferences, job.concurrency),
        ) if model else None
        if translating:
            if options.require_approved_glossary:
                _review_required(repo, record_id)
            scope.update(
                preset=options.preset, retry_failed=options.retry_failed, retranslate=options.retranslate,
                polish_endnotes=options.polish_endnotes,
                series=options.series, tm_reuse_exact=options.tm_reuse_exact, memory_db=memory_db,
            )
            routes = translation_routes(preferences, polish_model=slots.effective_polish_model)
            polish_key = config.polish_credential(routes) if model and options.preset == PresetName.LITERARY else None
            independent = routes.independent_endpoint or polish_key is not None
            polish_client = None
            if model and independent:
                polish_client = _JobChat(job, lifetime, lambda: make_polish_client(
                    routes, polish_key, preferences, job.concurrency,
                ))
            polish = {"polish_client": polish_client, "polish_reasoning": preferences["polish_reasoning"]}
            try:
                estimate, = estimate_book(
                    repo, record_id, **scope, **routes.estimate_options(independent_polish=independent),
                )
            except StorageError:
                raise JobFailure(JobError(
                    "invalid_scope", "Review the selected chapter and paragraph IDs.", stage="planning",
                )) from None
            if not model and (estimate.requests or not estimate.tm_reused_paragraphs):
                raise JobFailure(JobError("model_unset", "Set a model name in system configuration."))
            job.update(stage="planning", total=estimate.requests, log="Translation scope prepared")
            if estimate.unpriced_models:
                job.update(log="Budget checks cover priced models only")
        else:
            job.update(stage="glossary", total=1)

        def progress(stage, result):
            job.update(
                stage=stage.value, completed=result.requests, failed=result.failed,
                cost_usd=result.cost_usd, cache_hit_rate=result.cache_hit_rate,
                log=f"{stage.value.capitalize()} request {result.requests} recorded",
            )

        operation = translate_book if translating else prepare_book
        result = operation(
            repo, record_id, client, **scope, **polish, cancel=job.cancel, progress=progress,
            max_cost_usd=options.max_cost_usd, auto_approve_glossary=options.auto_approve_glossary,
        )
        interrupted = result.fatal_error or result.budget_reached or job.cancel.is_set()
        job.update(completed=result.requests, failed=result.failed,
                   total=None if interrupted else result.requests, cost_usd=result.cost_usd,
                   cache_hit_rate=result.cache_hit_rate, tm_reused_paragraphs=result.tm_reused_paragraphs)
        if result.fatal_error:
            raise _provider_failure(result.fatal_error, result.fatal_stage)
        if result.budget_reached:
            raise _budget_reached(job.stage)


def validate_ocr_source(state, db_path, record):
    if record.source_type != SourceType.OCR or not record.source_sha256:
        raise TypbookError("OCR requires a scanned PDF book.")
    source = Path(record.source_path)
    if not source.is_absolute():
        source = db_path.parent / source
    source = source.resolve()
    allowed = source.is_relative_to(state.workspace) or source.is_relative_to(state.work_dir)
    if state.external_db is not None and db_path == state.external_db:
        # External databases were explicitly opened. Confirm the source digest before dispatch.
        allowed = True
    if not allowed or source.suffix.lower() != ".pdf" or not source.is_file():
        raise TypbookError("The scanned PDF source is unavailable in the workbench.")
    return source


def _publish_ocr(db_path, book):
    with connect(db_path) as db:
        repo = BookRepository(db)
        if not repo.ocr_page_numbers(book.id, OCRPageStatus.DONE):
            return
        parser = MarkdownBookParser()
        try:
            ingest_ocr_to_ir(
                repo, book.id, parse_markdown=lambda raw, book: parser.parse_text(raw, book=book),
                prepare_page=close_page_fence,
            )
        except StorageError:
            raise JobFailure(JobError(
                "ocr_ingest_conflict", "OCR pages were saved. The existing book content was preserved.",
                stage="ocr",
            )) from None


def run_ocr_job(job, source, db_path, record, config, preferences, options):
    style = _ocr_configuration(preferences, options.purpose).api_style
    per_page = options.usd_per_page
    if style == OCRApiStyle.MISTRAL_OCR and per_page is None:
        per_page = Decimal(0)
        job.update(log="Mistral OCR pricing is unset. Set a per-page price to track spending.")
    job.update(stage="ocr")

    def update(report):
        job.update(
            completed=report.processed_pages, total=report.pending_pages, failed=report.failed_pages,
            cost_usd=report.cost_usd, log=f"OCR checkpoint {report.processed_pages} saved",
        )

    def client_factory():
        client = make_ocr_client(config, preferences, job.concurrency, options.purpose)
        return client if hasattr(client, "__enter__") else nullcontext(client)

    report = run_ocr(
        source, db_path, client_factory=client_factory, pages=options.pages, dpi=options.dpi,
        max_cost_usd=options.max_cost_usd, concurrency=job.concurrency, retry_failed=options.retry_failed,
        pricing=OCRPricing(per_page=per_page), progress=update, cancel=job.cancel, activity=job.activity,
        expected_source_sha256=record.source_sha256,
        clean_markdown=lambda raw, page, book: clean_grounding(raw, page=page, book=book)[0],
        redact_error=lambda detail: "OCR page could not be recognized. Check the workbench job status.",
    )
    job.update(completed=report.processed_pages, total=report.pending_pages,
               failed=report.failed_pages, cost_usd=report.cost_usd)
    if report.book:
        try:
            _publish_ocr(db_path, report.book)
        except JobFailure as exc:
            if not (report.fatal_error or report.budget_stopped or job.cancel.is_set()):
                raise
            job.update(log=exc.error.message)
    if report.fatal_error:
        raise _provider_failure(report.fatal_error, "ocr")
    if report.budget_stopped:
        raise _budget_reached("ocr")
    if report.processed_pages and not report.succeeded_pages:
        raise JobFailure(JobError("ocr_pages_failed", "OCR failed on every attempted page.", stage="ocr"))
