"""Shared IR values. Record IDs are allocated before insertion for bulk imports."""

import os
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, model_validator

Money = Annotated[Decimal, Field(ge=0, decimal_places=9, max_digits=18)]
Name = Annotated[str, Field(min_length=1)]


class ParagraphRole(StrEnum):
    HEADING_1 = "heading_1"
    HEADING_2 = "heading_2"
    HEADING_3 = "heading_3"
    HEADING_4 = "heading_4"
    BODY = "body"
    BLOCKQUOTE = "blockquote"
    CAPTION = "caption"
    FOOTNOTE = "footnote"
    ENDNOTE = "endnote"
    INSET = "inset"
    REFERENCE = "reference"
    DIVIDER = "divider"
    FIGURE = "figure"
    TABLE = "table"
    VERSE = "verse"
    VERBATIM = "verbatim"
    CALLOUT = "callout"


class ParagraphStatus(StrEnum):
    PENDING = "pending"
    DRAFTED = "drafted"
    POLISHED = "polished"
    FAILED = "failed"
    SKIPPED = "skipped"


class SourceType(StrEnum):
    NATIVE_PDF = "native_pdf"
    OCR = "ocr"
    MARKDOWN = "markdown"
    EPUB = "epub"
    DOCX = "docx"


class OCRPageStatus(StrEnum):
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"


class PresetName(StrEnum):
    ECO = "eco"
    BALANCED = "balanced"
    LITERARY = "literary"


class RunStage(StrEnum):
    GLOSSARY = "glossary"
    SUMMARY = "summary"
    DRAFT = "draft"
    POLISH = "polish"


class Value(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BookProfile(Value):
    genre: str = ""
    era: str = ""
    syntax: str = ""
    extra_notes: str = ""


class ModelSlotConfig(Value):
    fast_model: Name = "deepseek-chat"
    smart_model: Name = "deepseek-chat"
    polish_model: Name | None = None

    @property
    def effective_polish_model(self) -> str:
        return self.polish_model or self.smart_model

    @classmethod
    def from_env(
        cls, *, fast_model: str | None = None, smart_model: str | None = None,
        polish_model: str | None = None,
    ) -> "ModelSlotConfig":
        values = {
            "fast_model": os.getenv("TYPBOOK_FAST_MODEL") if fast_model is None else fast_model,
            "smart_model": os.getenv("TYPBOOK_SMART_MODEL") if smart_model is None else smart_model,
            "polish_model": os.getenv("TYPBOOK_POLISH_MODEL") if polish_model is None else polish_model,
        }
        return cls(**{field: value for field, value in values.items() if value is not None})


class ModelPricing(Value):
    model: Name
    input_cache_hit_per_1m: Money
    input_cache_miss_per_1m: Money
    output_per_1m: Money
    cache_write_per_m: Money | None = None
    reasoning_output_multiplier: Decimal = Field(default=Decimal("1.0"), ge=1, allow_inf_nan=False)
    is_unpriced: bool = False

    @classmethod
    def unpriced(cls, model: str) -> "ModelPricing":
        return cls(
            model=model, input_cache_hit_per_1m=0, input_cache_miss_per_1m=0,
            output_per_1m=0, is_unpriced=True,
        )


class Record(Value):
    id: Name = Field(default_factory=lambda: uuid4().hex)


class BookRecord(Record):
    title: Name
    author: str = ""
    source_path: str = ""
    source_sha256: str = ""
    source_type: SourceType = SourceType.NATIVE_PDF
    approved_title: str = ""
    source_language: Name = "en"
    target_language: Name = "zh-Hans"
    brief_prepared: bool = False
    profile: BookProfile = Field(default_factory=BookProfile)


class ChapterRecord(Record):
    book_id: Name
    position: NonNegativeInt
    title: str = ""
    title_tgt: str = ""
    summary: str = ""

    @property
    def title_src(self) -> str:
        return self.title

    @property
    def needs_title_translation(self) -> bool:
        return bool(self.title_src.strip()) and not self.title_tgt.strip()


class OCRPageRecord(Record):
    book_id: Name
    page_num: PositiveInt
    image_sha256: str = ""
    raw_markdown: str = ""
    cleaned_markdown: str = ""
    asset_markdown: str | None = None
    status: OCRPageStatus = OCRPageStatus.PENDING
    model: str = ""
    input_tokens: NonNegativeInt = 0
    output_tokens: NonNegativeInt = 0
    cost_usd: Money = Decimal(0)
    error_message: str = ""
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class OCRProgress(Value):
    done: NonNegativeInt = 0
    failed: NonNegativeInt = 0
    pending: NonNegativeInt = 0
    input_tokens: NonNegativeInt = 0
    output_tokens: NonNegativeInt = 0
    cost_usd: Money = Decimal(0)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class AssetRecord(Value):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    book_id: Name
    mime_type: Name
    width: PositiveInt
    height: PositiveInt
    data: bytes = Field(min_length=1)
    source_page: PositiveInt | None = None
    bbox_json: str = "[]"


class ParagraphRecord(Record):
    chapter_id: Name
    position: NonNegativeInt
    source_text: str
    role: ParagraphRole = ParagraphRole.BODY
    page_start: PositiveInt | None = None
    page_end: PositiveInt | None = None
    bboxes_json: str = "[]"
    note_refs_json: str = "[]"
    asset_sha256: str | None = None
    meta_json: str | None = None
    continues_from_prev: bool = False
    batch_id: str | None = None
    translation: str = ""
    text_draft: str = ""
    text_polished: str = ""
    text_final: str = ""
    error_message: str = ""
    status: ParagraphStatus = ParagraphStatus.PENDING
    preset: PresetName = PresetName.ECO


    @property
    def translation_exempt(self) -> bool:
        return self.role in {ParagraphRole.DIVIDER, ParagraphRole.VERBATIM} or (
            self.role == ParagraphRole.FIGURE and not self.source_text.strip()
        )

    @model_validator(mode="after")
    def validate_source_text(self):
        if not self.source_text and self.role != ParagraphRole.FIGURE:
            raise ValueError("Only figures can have empty source text")
        return self

    @model_validator(mode="before")
    @classmethod
    def translation_fields(cls, values):
        values = dict(values)
        versions = ("text_final", "text_polished", "text_draft", "translation")
        candidates = (values.get(field) for field in versions)
        final = next((value for value in candidates if isinstance(value, str) and value.strip()), "")
        if final:
            values.update(translation=final, text_final=final)
            if values.get("status") == ParagraphStatus.DRAFTED:
                values.setdefault("text_draft", final)
            elif values.get("status") == ParagraphStatus.POLISHED:
                values.setdefault("text_polished", final)
        return values


class ChapterStats(Value):
    seq_index: PositiveInt
    chapter_id: Name
    title_src: str
    page_start: PositiveInt | None
    page_end: PositiveInt | None
    paragraph_count: NonNegativeInt
    char_count: NonNegativeInt
    pending: NonNegativeInt
    drafted: NonNegativeInt
    polished: NonNegativeInt
    failed: NonNegativeInt
    skipped: NonNegativeInt


class GlossaryTerm(Record):
    book_id: Name
    term_src: Name
    term_tgt: str
    sort_key: str = ""
    approved: bool = False
    local_context: str = ""
    category: str = ""
    note: str = ""

    @model_validator(mode="after")
    def approved_translation(self) -> "GlossaryTerm":
        if self.approved and not self.term_tgt:
            raise ValueError("An approved term requires a translation")
        return self


class TokenUsage(Value):
    input_cache_hit_tokens: NonNegativeInt = 0
    input_cache_miss_tokens: NonNegativeInt = 0
    input_cache_write_tokens: NonNegativeInt = 0
    output_tokens: NonNegativeInt = 0

    @property
    def total_tokens(self) -> int:
        return (
            self.input_cache_hit_tokens + self.input_cache_miss_tokens
            + self.input_cache_write_tokens + self.output_tokens
        )

    @property
    def cache_hit_rate(self) -> float:
        inputs = (
            self.input_cache_hit_tokens + self.input_cache_miss_tokens + self.input_cache_write_tokens
        )
        return self.input_cache_hit_tokens / inputs if inputs else 0.0


class BookUsage(TokenUsage):
    cost_usd: Money = Decimal(0)


class TranslationRunRecord(Record, BookUsage):
    reasoning_tokens: NonNegativeInt = 0
    book_id: Name
    stage: RunStage
    model: Name
    unpriced_model: Name | None = None
    preset: PresetName
    book_prefix_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    chapter_prefix_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class CleanAuditRecord(Record):
    book_id: Name
    rule: Name
    before_text: str
    after_text: str
    page: PositiveInt | None = None
    evidence_json: str = "{}"


class DryRunEstimate(TokenUsage):
    paragraphs: int = 0
    tm_reused_paragraphs: int = 0
    draft_batches: int = 0
    polish_batches: int = 0
    prep_requests: int = 0
    unpriced_models: tuple[str, ...] = ()

    @property
    def requests(self) -> int:
        return self.draft_batches + self.polish_batches + self.prep_requests

    preset: PresetName
    cost_usd: Decimal = Field(ge=0)
