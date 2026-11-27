import json
import socket
from dataclasses import FrozenInstanceError
from decimal import Decimal
from hashlib import sha256
from math import ceil

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.domain.errors import PrefixInvariantError
from typbook.domain.models import (
    BookRecord,
    GlossaryTerm,
    ModelPricing,
    ModelSlotConfig,
    ParagraphStatus,
    PresetName,
    TranslationRunRecord,
)
from typbook.translator.prefix import build_book_prefix, build_chapter_prefix, build_dynamic_suffix
from typbook.translator.pricing import DEFAULT_PRICING, estimate_book, estimate_tokens


def test_same_book_different_requests(repo, book):
    p1, p2 = repo.paragraphs("c1")
    term = GlossaryTerm(book_id="b", term_src="river", term_tgt="河流")
    local = term.model_copy(update={"approved": True, "local_context": "in a poem"})
    book_a = build_book_prefix(book, [])
    book_b = build_book_prefix(book, [term, local])
    chapter_a = build_chapter_prefix(book_a, "概要")
    chapter_b = build_chapter_prefix(book_b, "概要")
    moved = p2.model_copy(update={"page_start": 42, "batch_id": "batch-9"})
    a = chapter_a.chapter_prefix + build_dynamic_suffix([p1])
    b = chapter_b.chapter_prefix + build_dynamic_suffix([moved], [local], "short anchor")
    assert a != b
    assert a[: len(book_a.book_prefix)] == b[: len(book_b.book_prefix)] == book_a.book_prefix
    assert (
        book_a.book_prefix_sha256
        == book_b.book_prefix_sha256
        == sha256(book_a.book_prefix).hexdigest()
    )
    assert chapter_a.chapter_prefix == chapter_b.chapter_prefix
    assert chapter_a.chapter_prefix_sha256 == sha256(chapter_b.chapter_prefix).hexdigest()
    assert p1.source_text.encode() not in book_a.book_prefix
    assert json.loads(build_dynamic_suffix([moved]))["source"][0]["text"] == p2.source_text
    frozen = {
        "book_prefix_sha256": book_a.book_prefix_sha256,
        "chapter_prefix_sha256": chapter_a.chapter_prefix_sha256,
    }
    chapter_b.verify(**frozen)
    with pytest.raises(PrefixInvariantError, match="chapter"):
        build_chapter_prefix(book_a, "revised").verify(**frozen)
    repo.save_term(term.model_copy(update={"approved": True}))
    updated = build_book_prefix(book, repo.approved_terms("b"))
    assert updated.book_prefix_sha256 != book_a.book_prefix_sha256
    with pytest.raises(PrefixInvariantError, match="book"):
        build_chapter_prefix(updated, "概要").verify(**frozen)
    with pytest.raises(FrozenInstanceError):
        book_a.book_prefix = b"modified"


def test_book_prefix_wire_format_snapshot(book):
    snapshot = build_chapter_prefix(build_book_prefix(book, []), "概要")
    snapshot.verify(
        book_prefix_sha256="50c407a4a6fcdb038cff122e40c253f50a8253bc6e448e0d6b12de78bdef5084",
        chapter_prefix_sha256="d570ae88fca9b068ae05586f1947b5eea79f2d218d4e534d1ae120236e897b9d",
    )


def test_tsv_order_and_lossless_escapes(book):
    def term(src, tgt, key):
        return GlossaryTerm(book_id="b", term_src=src, term_tgt=tgt, sort_key=key, approved=True)

    a = term("a\tb", "c\r\nd\\n", "2")
    b = term("z", "尾", "1")
    c = term("a\\tb", "literal", "2")
    prefix = build_book_prefix(book, [a, c, b])
    assert prefix == build_book_prefix(book, [b, c, a])
    assert prefix.book_prefix.endswith("z\t尾\na\\tb\tc\\r\\nd\\\\n\na\\\\tb\tliteral\n".encode())
    assert b"\r" not in prefix.book_prefix
    with pytest.raises(PrefixInvariantError):
        build_book_prefix(book, [a, a])
    with pytest.raises(PrefixInvariantError):
        build_book_prefix(book, [b.model_copy(update={"book_id": "other"})])


def test_cost_formula_and_model_routing(repo, book):
    eco, balanced, literary = estimate_book(repo, "b")
    assert [eco.preset, balanced.preset, literary.preset] == list(PresetName)
    assert 0 < eco.cost_usd < balanced.cost_usd < literary.cost_usd
    assert eco.input_cache_hit_tokens > 0 and eco.input_cache_miss_tokens > 0
    assert balanced.output_tokens == eco.output_tokens < literary.output_tokens
    rate = DEFAULT_PRICING["deepseek-chat"]
    assert ModelSlotConfig().fast_model == ModelSlotConfig().smart_model == rate.model
    assert rate.reasoning_output_multiplier == 1
    for item in (eco, balanced, literary):
        assert item.cost_usd == (
            item.input_cache_hit_tokens * rate.input_cache_hit_per_1m
            + item.input_cache_miss_tokens * rate.input_cache_miss_per_1m
            + item.output_tokens * rate.output_per_1m
        ) / 1_000_000
    assert eco.draft_batches == balanced.draft_batches == literary.draft_batches == 2
    assert literary.polish_batches == 2 and balanced.polish_batches == 0
    separate = estimate_book(repo, "b", max_batch_items=1)
    assert all(item.draft_batches == 3 for item in separate)


def test_reasoning_multiplier_scales_output_and_cost(repo, book, db_path, tmp_path):
    repo.save_draft_result("p3", "样本", "样本")
    scope = {"preset": "literary", "chapter_seq_indices": [2]}
    (chat,) = estimate_book(repo, book.id, **scope)
    rate = DEFAULT_PRICING["deepseek-reasoner"]
    slots = ModelSlotConfig(smart_model=rate.model)
    (reasoner,) = estimate_book(repo, book.id, slots=slots, **scope)
    assert chat.requests == reasoner.requests == 1
    assert reasoner.output_tokens == 5 * chat.output_tokens
    assert reasoner.input_cache_miss_tokens == chat.input_cache_miss_tokens
    assert reasoner.cost_usd == (
        reasoner.input_cache_miss_tokens * rate.input_cache_miss_per_1m
        + reasoner.output_tokens * rate.output_per_1m
    ) / 1_000_000
    assert reasoner.cost_usd > chat.cost_usd

    legacy = rate.model_dump(exclude={"reasoning_output_multiplier"})
    legacy["output_per_1m"] = Decimal(3)
    (legacy_rates,) = estimate_book(
        repo, book.id, slots=slots, pricing={rate.model: ModelPricing(**legacy)}, **scope,
    )
    assert legacy_rates.output_tokens == reasoner.output_tokens
    assert legacy_rates.cost_usd > reasoner.cost_usd

    override = rate.model_copy(update={"reasoning_output_multiplier": Decimal("2.5")})
    (custom,) = estimate_book(repo, book.id, slots=slots, pricing={rate.model: override}, **scope)
    assert custom.output_tokens == ceil(Decimal("2.5") * chat.output_tokens)
    assert chat.cost_usd < custom.cost_usd < reasoner.cost_usd

    pricing_path = tmp_path / "pricing.json"
    pricing_path.write_text(json.dumps([override.model_dump(mode="json")]), encoding="utf-8")
    dry = CliRunner().invoke(
        app,
        [
            "translate", str(db_path), "--dry-run", "--preset", "literary", "--chapters", "2",
            "--smart-model", rate.model, "--pricing", str(pricing_path),
        ],
    )
    assert dry.exit_code == 0, dry.output
    assert f"output {custom.output_tokens} | estimated USD {custom.cost_usd:.9f}" in dry.output


@pytest.mark.parametrize("multiplier", ["0.99", "NaN", "Infinity"])
def test_reasoning_multiplier_must_be_at_least_one_and_finite(multiplier):
    fields = DEFAULT_PRICING["deepseek-chat"].model_dump()
    fields["reasoning_output_multiplier"] = multiplier
    with pytest.raises(ValidationError):
        ModelPricing.model_validate(fields)


def test_cold_single_request_and_empty_books(repo, book):
    assert estimate_tokens("English  中文!\n") == 5
    for pid in ("p1", "p2"):
        repo.update_translation(pid, "", ParagraphStatus.SKIPPED)
    eco = estimate_book(repo, "b")[0]
    assert eco.input_cache_hit_tokens == 0 and eco.input_cache_miss_tokens > 0
    repo.create_book(BookRecord(id="empty", title="Empty"))
    assert [e.total_tokens for e in estimate_book(repo, "empty")] == [0, 0, 0]
    assert all(e.cost_usd == 0 for e in estimate_book(repo, "empty"))


def test_cli_smoke_and_offline_pricing(tmp_path, db_path, repo, book, monkeypatch):
    def network_forbidden(*args, **kwargs):
        raise AssertionError("Dry-run attempted network access")

    monkeypatch.setattr(socket.socket, "connect", network_forbidden)
    runner = CliRunner()
    assert runner.invoke(app, ["init", str(db_path)]).exit_code == 0
    repo.record_run(
        TranslationRunRecord(
            book_id="b",
            stage="draft",
            preset="eco",
            model="fast",
            input_cache_hit_tokens=3,
            input_cache_miss_tokens=1,
            output_tokens=4,
            cost_usd=Decimal("0.007"),
        )
    )
    result = runner.invoke(app, ["status", str(db_path)])
    assert result.exit_code == 0, result.output
    assert all(
        label in result.output
        for label in (
            "Test Book",
            "pending",
            "75.00%",
            "0.007000000",
            "Approved terms",
            "Total tokens",
        )
    )
    dry = runner.invoke(app, ["estimate", str(db_path)])
    assert dry.exit_code == 0, dry.output
    assert all(
        label in dry.output for label in ("Eco", "Balanced", "Literary", "In hit", "In miss")
    )
    assert repo.usage("b").total_tokens == 8
    override = tmp_path / "pricing.json"
    override.write_text(
        json.dumps(
            [
                {
                    "model": "deepseek-chat",
                    "input_cache_hit_per_1m": 0,
                    "input_cache_miss_per_1m": 0,
                    "output_per_1m": 0,
                }
            ]
        )
    )
    zero = runner.invoke(app, ["estimate", str(db_path), "--pricing", str(override)])
    assert zero.exit_code == 0 and "0.00000000" in zero.output
    assert repo.usage("b").total_tokens == 8


@pytest.mark.parametrize("name, option", [("parse", "--db"), ("render", "--format")])
def test_cli_help_for_book_commands(name, option):
    result = CliRunner().invoke(app, [name, "--help"])
    assert result.exit_code == 0 and option in result.output
    result = CliRunner().invoke(app, [name])
    assert result.exit_code != 0


def test_read_commands_do_not_create_missing_db(tmp_path):
    path = tmp_path / "missing.db"
    for command in ("status", "estimate", "render"):
        assert CliRunner().invoke(app, [command, str(path)]).exit_code != 0
    assert not path.exists()
