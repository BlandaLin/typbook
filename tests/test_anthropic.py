import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from functools import partial
from threading import Barrier, Event
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.models import ModelPricing, ModelSlotConfig
from typbook.translator.anthropic_client import AnthropicClient
from typbook.translator.client import ChatMessage, FatalLLMError, LLMResponse, resolve_route
from typbook.translator.pricing import DEFAULT_PRICING, _Budget, charge, estimate_book, price_for
from typbook.translator.prompts import OCR_SOURCE_CONTEXT
from typbook.translator.scheduler import translate_book

MODEL = "claude-sonnet-4-5"
KEY = "synthetic-anthropic-key"
MESSAGES = (ChatMessage("system", "Static instructions\n中文\n"), ChatMessage("user", "Evidence"))
USAGE = {
    "input_tokens": 20,
    "output_tokens": 4,
    "cache_read_input_tokens": 30,
    "cache_creation_input_tokens": 100,
}


@pytest.mark.parametrize("base_url", [
    None, "https://api.anthropic.com/", "https://api.anthropic.com/v1/",
    "https://api.anthropic.com/v1/messages/",
])
def test_native_request_cache_control_and_usage(base_url, monkeypatch):
    monkeypatch.delenv("TYPBOOK_BASE_URL", raising=False)

    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert request.headers["x-api-key"] == KEY
        assert request.headers["anthropic-version"] == "2023-06-01"
        assert request.headers["content-type"] == "application/json"
        assert "authorization" not in request.headers
        assert request.extensions["timeout"]["read"] == 35
        assert json.loads(request.content) == {
            "model": MODEL,
            "max_tokens": 900,
            "system": [{
                "type": "text", "text": MESSAGES[0].content,
                "cache_control": {"type": "ephemeral"},
            }],
            "messages": [{"role": "user", "content": "Evidence"}],
        }
        return httpx.Response(200, json={
            "content": [
                {"type": "thinking", "thinking": "Ignore native reasoning"},
                {"type": "text", "text": "<think>Ignore embedded"},
                {"type": "text", "text": " reasoning</think>译文。"},
            ],
            "model": MODEL + "-20250929",
            "usage": USAGE,
        })

    with AnthropicClient(
        base_url=base_url, api_key=KEY, transport=httpx.MockTransport(handle),
        max_tokens=900, timeout=35,
    ) as client:
        result = client.chat(MESSAGES, model=MODEL)
    assert result == LLMResponse("译文。", MODEL + "-20250929", 150, 30, 20, 4, cache_write_tokens=100)


def test_credential_precedence_and_loopback_bypass(monkeypatch):
    env = {"TYPBOOK_API_KEY": "synthetic-typbook", "ANTHROPIC_API_KEY": "synthetic-native"}
    monkeypatch.setattr("typbook.translator.client.os", SimpleNamespace(getenv=env.get))
    keys = []

    def handle(request):
        keys.append(request.headers.get("x-api-key"))
        assert json.loads(request.content)["max_tokens"] == 8192
        return httpx.Response(200, json={"content": [{"type": "text", "text": "OK"}]})

    transport = httpx.MockTransport(handle)
    with AnthropicClient(api_key=KEY, transport=transport) as client:
        client.chat(MESSAGES, model=MODEL)
    with AnthropicClient(transport=transport) as client:
        client.chat(MESSAGES, model=MODEL)
    del env["TYPBOOK_API_KEY"]
    with AnthropicClient(transport=transport) as client:
        client.chat(MESSAGES, model=MODEL)
    with AnthropicClient(base_url="http://localhost:11434", transport=transport) as client:
        client.chat(MESSAGES, model=MODEL)
    assert keys == [KEY, "synthetic-typbook", "synthetic-native", None]


@pytest.mark.parametrize("status", [401, 403, 404])
def test_fatal_response_is_sanitized_and_latched(status):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(status, json={"error": {"message": f"Refused {KEY}"}})

    with AnthropicClient(
        base_url="https://api.anthropic.com", api_key=KEY,
        transport=httpx.MockTransport(handle), sleep=pytest.fail,
    ) as client:
        for _ in range(2):
            with pytest.raises(FatalLLMError, match=r"Refused \[redacted\]") as exc:
                client.chat(MESSAGES, model=MODEL)
            assert exc.value.status_code == status and KEY not in str(exc.value)
    assert len(requests) == 1


def test_concurrent_fatal_response_cancels_retry():
    in_flight = Barrier(2, timeout=5)
    fatal_seen = Event()
    starts = []

    def handle(request):
        model = json.loads(request.content)["model"]
        starts.append(model)
        in_flight.wait()
        return httpx.Response(401 if model == "fatal" else 429)

    def sleep(delay):
        assert delay == 0.5 and fatal_seen.wait(timeout=5)

    with AnthropicClient(
        base_url="http://localhost", transport=httpx.MockTransport(handle), sleep=sleep,
    ) as client, ThreadPoolExecutor(max_workers=2) as pool:
        retrying = pool.submit(client.chat, MESSAGES, model="retrying")
        fatal = pool.submit(client.chat, MESSAGES, model="fatal")
        try:
            with pytest.raises(FatalLLMError) as exc:
                fatal.result(timeout=5)
            assert exc.value.status_code == 401
        finally:
            fatal_seen.set()
        with pytest.raises(FatalLLMError) as exc:
            retrying.result(timeout=5)
        assert exc.value.status_code == 401
    assert sorted(starts) == ["fatal", "retrying"]


@pytest.mark.parametrize("statuses", [(429, 529, 200), (500, 503, 200)])
def test_retryable_responses_backoff(statuses):
    pending = iter(statuses)
    waits = []

    def handle(_request):
        return httpx.Response(next(pending), json={"content": [{"type": "text", "text": "OK"}]})

    with AnthropicClient(
        base_url="http://localhost", transport=httpx.MockTransport(handle), sleep=waits.append,
    ) as client:
        assert client.chat(MESSAGES, model=MODEL).content == "OK"
    assert waits == [0.5, 1.0]


@pytest.mark.parametrize(("provider", "base_url", "env_url", "model_slot", "want"), [
    ("auto", None, None, "fast_model", ("anthropic", "https://api.anthropic.com/v1/messages")),
    ("auto", None, None, "smart_model", ("anthropic", "https://api.anthropic.com/v1/messages")),
    ("auto", None, "https://api.anthropic.com/v1", "fast_model",
     ("anthropic", "https://api.anthropic.com/v1/messages")),
    ("auto", "https://openrouter.ai/api/v1", None, "fast_model",
     ("openai", "https://openrouter.ai/api/v1/chat/completions")),
    ("auto", None, "http://localhost:11434", "fast_model",
     ("openai", "http://localhost:11434/v1/chat/completions")),
    ("anthropic", "http://localhost:11434", None, "fast_model",
     ("anthropic", "http://localhost:11434/v1/messages")),
    ("openai", None, None, "fast_model", ("openai", "https://api.deepseek.com/chat/completions")),
])
def test_provider_routing(provider, base_url, env_url, model_slot, want, monkeypatch):
    monkeypatch.delenv("TYPBOOK_BASE_URL", raising=False)
    if env_url:
        monkeypatch.setenv("TYPBOOK_BASE_URL", env_url)
    active_provider, endpoint = resolve_route(provider=provider, base_url=base_url, **{model_slot: MODEL})
    assert (active_provider, str(endpoint)) == want


def test_dry_run_and_estimate_report_native_route_without_credentials(db_path, book, monkeypatch):
    monkeypatch.delenv("TYPBOOK_BASE_URL", raising=False)
    monkeypatch.setenv("TYPBOOK_PROVIDER", "anthropic")
    runner = CliRunner()
    flags = [str(db_path), "--fast-model", MODEL, "--smart-model", MODEL]

    dry = runner.invoke(app, ["translate", *flags, "--dry-run"])
    assert dry.exit_code == 0, repr(dry.exception)
    assert "Provider anthropic | endpoint=https://api.anthropic.com/v1/messages" in dry.output
    assert "cache write " in dry.output
    estimate = runner.invoke(app, ["estimate", *flags])
    assert estimate.exit_code == 0, repr(estimate.exception)
    assert "In write" in estimate.output

    gateway = runner.invoke(app, [
        "translate", *flags, "--provider", "auto", "--base-url", "https://openrouter.ai/api/v1",
        "--dry-run",
    ])
    assert gateway.exit_code == 0, repr(gateway.exception)
    assert "Provider openai | endpoint=https://openrouter.ai/api/v1/chat/completions" in gateway.output


def test_translate_uses_native_route_and_aborts_on_unauthorized(db_path, book, monkeypatch):
    monkeypatch.delenv("TYPBOOK_BASE_URL", raising=False)
    requests = []

    def handle(request):
        requests.append(request)
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert request.headers["x-api-key"] == KEY
        assert json.loads(request.content)["max_tokens"] == 1200
        return httpx.Response(401, json={"error": {"message": f"Invalid key {KEY}"}})

    monkeypatch.setattr(
        "typbook.cli.translation.AnthropicClient",
        partial(AnthropicClient, transport=httpx.MockTransport(handle), sleep=pytest.fail),
    )
    result = CliRunner().invoke(app, [
        "translate", str(db_path), "--provider", "auto", "--preset", "eco",
        "--fast-model", MODEL, "--api-key", KEY, "--max-tokens", "1200", "--concurrency", "3",
    ])
    assert result.exit_code == 1 and len(requests) == 1
    assert "HTTP 401 during draft" in result.output
    assert "Invalid key [redacted]" in result.output and KEY not in result.output


def test_cache_write_pricing_and_actual_accounting(repo, book, monkeypatch):
    with repo.atomic():
        repo.db.execute("UPDATE books SET source_type='ocr' WHERE id=?", (book.id,))
    cached_systems = []
    real_system_cache = _Budget.system_cache

    def capture_system(budget, rate, system):
        cached_systems.append(system)
        return real_system_cache(budget, rate, system)

    monkeypatch.setattr(_Budget, "system_cache", capture_system)
    slots = ModelSlotConfig(fast_model=MODEL, smart_model=MODEL)
    settings = {"preset": "eco", "slots": slots, "max_batch_items": 1}
    (budget,) = estimate_book(repo, book.id, anthropic_cache=True, **settings)
    rate = DEFAULT_PRICING[MODEL]
    assert budget.input_cache_write_tokens > 0 and budget.input_cache_hit_tokens > 0
    assert budget.cost_usd == charge(
        rate, budget.input_cache_hit_tokens, budget.input_cache_miss_tokens,
        budget.output_tokens, budget.input_cache_write_tokens,
    )

    systems = []

    def handle(request):
        systems.append(json.loads(request.content)["system"][0]["text"].encode())
        return httpx.Response(200, json={
            "content": [{"type": "text", "text": "译文。"}], "usage": USAGE,
        })

    with AnthropicClient(base_url="http://localhost", transport=httpx.MockTransport(handle)) as client:
        result = translate_book(repo, book.id, client, concurrency=1, **settings)
    assert result.requests == len(cached_systems) == len(systems) == 3
    assert cached_systems == systems
    assert all(OCR_SOURCE_CONTEXT.encode() in system for system in systems)
    assert result.drafted == 3
    usage = repo.usage(book.id)
    assert usage.input_cache_hit_tokens == 90
    assert usage.input_cache_miss_tokens == 60
    assert usage.input_cache_write_tokens == 300
    assert usage.total_tokens == 462
    assert usage.cache_hit_rate == result.cache_hit_rate == 0.2
    assert usage.cost_usd == result.cost_usd == Decimal("0.001512")

    dated = price_for(DEFAULT_PRICING, MODEL + "-20250929")
    assert (dated.model, dated.cache_write_per_m) == (MODEL + "-20250929", Decimal("3.75"))
    override = ModelPricing(model=MODEL, input_cache_hit_per_1m=1, input_cache_miss_per_1m=2, output_per_1m=3)
    assert charge(override, hit=30, miss=20, output=4, write=100) == Decimal("0.000282")
