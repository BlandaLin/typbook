"""Validated language settings shared by import requests and workbench preferences."""

from pydantic import AliasChoices, BaseModel, Field, field_validator

from typbook.domain.languages import normalize_source_language, normalize_target_language


class ImportLanguages(BaseModel):
    source_language: str | None = Field(
        default=None, validation_alias=AliasChoices("source_language", "source_lang"),
    )
    target_language: str = Field(
        default="zh-Hans", validation_alias=AliasChoices("target_language", "target_lang"),
    )

    @field_validator("source_language")
    @classmethod
    def source(cls, value):
        # Empty form fields select automatic EPUB metadata detection.
        return normalize_source_language(value) if value and value.strip() else None

    @field_validator("target_language")
    @classmethod
    def target(cls, value):
        return normalize_target_language(value)
