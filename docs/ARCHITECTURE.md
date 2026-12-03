# Typbook Architecture

Typbook separates book ingestion, state persistence, LLM translation, quality assurance, and publication into five strictly bounded layers around a single portable SQLite database.

## Layer Map

```mermaid
flowchart TB
    CLI["cli/ & web/ (Orchestration, CLI & Local Web Workbench)"]
    PARSER["parser/ (Native PDF, EPUB 2/3, DOCX, Markdown)"]
    OCR["ocr/ (DeepSeek Tools, Mistral OCR, Vision OCR)"]
    TRANS["translator/ (Prefix Cache, Batcher, Polish, Audit, Consistency, TM)"]
    RENDER["renderer/ (Typst PDF, EPUB 3, Markdown, 3 Themes, 3 Covers)"]
    STORAGE["storage/ (SQLite IR, Schema Migrations, Assets, Series Memory)"]
    DOMAIN["domain/ (Pydantic Models, Errors, Tables, Languages)"]

    CLI --> PARSER & OCR & TRANS & RENDER & STORAGE
    PARSER --> STORAGE & DOMAIN
    OCR --> STORAGE & DOMAIN
    TRANS --> STORAGE & DOMAIN
    RENDER --> STORAGE & DOMAIN
    STORAGE --> DOMAIN
```

Import direction and a **340-line per-module ceiling** are automatically enforced by `tests/test_architecture_boundaries.py` on every CI run.

## 1. Portable SQLite Intermediate Representation (`storage/`)

One `.db` file holds the complete lifecycle of a book:

- `books`: bibliographic metadata, `source_type` (`native_pdf`, `ocr`, `markdown`, `epub`, `docx`), language pair, and style profile.
- `chapters`: ordered hierarchy, original/translated titles, and chapter summaries.
- `paragraphs`: passage text, semantic `role` (`heading_1..4`, `body`, `blockquote`, `footnote`, `endnote`, `reference`, `divider`, `figure`, `table`, `verse`, `verbatim`, `callout`), draft/polished/final translations, status checkpoints, `asset_sha256`, and structured `meta_json`.
- `assets`: deduplicated `(book_id, sha256)` binary image blobs extracted from PDFs, OCR crops, EPUBs, DOCX, or Markdown.
- `glossary_terms`: candidate and approved book-level terminology pairs.
- `translation_runs` & `ocr_pages`: per-batch token accounting (including cache hits/writes and reasoning tokens), USD cost ledgers, and page-level OCR checkpoints.
- `clean_audit_logs`: deterministic record of removed headers, footers, page numbers, DRM watermarks, blank pages, and masked visual text.

Cross-book shared glossaries and lightweight fuzzy translation memory live in a separate local SQLite store (`~/.typbook/memory.db`).

## 2. Full-Element Preservation Pipeline (`parser/` & `ocr/`)

- **Spatial exclusion first (Native PDF)**: Before extracting body spans, `parser/visuals.py` identifies embedded photos, complex vector diagrams (`cluster_drawings`), callout text boxes, and dual-track tables (`find_tables`). Confirmed figures and tables mask out underlying text spans so axis labels and legends never leak into prose.
- **Anti-NFKC physical hygiene**: Only deterministic ligature expansion (`ﬁ -> fi`, etc.) and control-character removal run on source text. Indiscriminate `NFKC` is strictly forbidden to prevent superscript footnote numbers (`1914¹`) from collapsing into corrupted digits (`19141`).
- **Pre-merge cleanup**: Recurring publisher sidebars/DRM download stamps and blank-page notices are stripped *before* cross-page paragraph continuation merges, preserving `blockquote` and `endnote` roles across page breaks.
- **Zero-dependency EPUB & DOCX**: Both container parsers rely strictly on Python's standard library (`zipfile`, `xml.etree.ElementTree`, `html.parser`) with ZIP-slip traversal guards, decompression caps, and DRM content rejection.

## 3. Prefix Caching & Heterogeneous Translation (`translator/`)

- **Byte-frozen static prefixes**: `prefix.py` serializes book rules, source-type guidance, appendix numbering guards, and approved glossary terms in a deterministic order (`book_prefix`), followed by `chapter_prefix`. Estimate and execution share the exact same prefix builder.
- **Native protocol support**: OpenAI Chat Completions (DeepSeek, OpenAI, Gemini, OpenRouter, Ollama loopback) and native Anthropic Messages (`/v1/messages` with explicit `cache_control: {"type": "ephemeral"}` breakpoints) are implemented directly over `httpx`.
- **Heterogeneous polish slots**: The `literary` preset can route drafting to a fast/economical model while routing role-aware polishing (`body` vs `blockquote` vs `verse`, skipping `endnote`/`reference` by default) to a distinct provider and model.
- **Fail-fast circuit breakers**: HTTP `401`/`403`/`404` responses trip an immediate circuit breaker across both serial and concurrent workers without retrying, saving in-flight completions and surfacing redacted diagnostics.

## 4. Zero-AI Quality Assurance (`translator/audit.py` & `consistency.py`)

- Deterministic checks detect source-language leaks (script-aware for Latin, Cyrillic, Japanese Kana, and Han), note-marker mismatches (`[^n]`), numeric/year omissions, fused OCR years, table dimension drift, and approved glossary drift.
- Cross-chapter consistency scanning detects unapproved proper-noun translation splits and supports atomic lock-and-replace or lock-and-requeue remediation.

## 5. Multi-Theme Publication & Zero-Build Workbench (`renderer/` & `web/`)

- **Synchronized Typst & EPUB 3 rendering**: Three publication themes (`academic-a5`, `editorial-b5`, `bilingual-spread`) and three cover designs (`classic`, `swiss`, `illustrated`) render identically styled figures, academic three-line tables, verse, verbatim blocks, callouts, TOC note stripping, bidirectional endnotes, and localized colophons.
- **Local Web Workbench**: FastAPI backend (strictly optional `[ui]` extra) serving zero-build vanilla HTML/CSS/JS with SSE live job telemetry, SQLite image streaming, live Typst PDF page previews, and loopback session security.
