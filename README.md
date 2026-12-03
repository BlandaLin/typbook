<div align="center">

<img src="docs/assets/banner.svg" alt="Typbook — Local-first scholarly book translation and typesetting" width="100%"/>

<br/>

[![CI](https://github.com/BlandaLin/typbook/actions/workflows/ci.yml/badge.svg)](https://github.com/BlandaLin/typbook/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-141414?style=flat-square&labelColor=F2F0E8)](pyproject.toml)
[![Version 1.0.0](https://img.shields.io/badge/release-v1.0.0-C84B31?style=flat-square&labelColor=F2F0E8)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-141414?style=flat-square&labelColor=F2F0E8)](LICENSE)
[![Core Deps: 5](https://img.shields.io/badge/core%20deps-5-141414?style=flat-square&labelColor=F2F0E8)](pyproject.toml)
[![Outputs: Typst PDF & EPUB 3](https://img.shields.io/badge/publish-Typst%20PDF%20%7C%20EPUB%203-141414?style=flat-square&labelColor=F2F0E8)](#publication-themes-and-covers)
[![Web UI: Zero-Build](https://img.shields.io/badge/workbench-zero--build%20UI-C84B31?style=flat-square&labelColor=F2F0E8)](#swiss-editorial-web-workbench)

**English** · [简体中文](README.zh-CN.md)

[Quick Start](#30-second-quick-start) · [Highlights](#why-typbook) · [Inputs & Languages](#inputs-and-languages) · [Providers](#provider-and-model-matrix) · [CLI Reference](#command-reference) · [Architecture](docs/ARCHITECTURE.md)

</div>

---

**Typbook** translates, proofreads, and typesets complete scholarly books through **one portable local SQLite database**. Import a native PDF, scanned PDF (via OCR), EPUB 2/3, DOCX, or Markdown; review terms and translations by chapter or paragraph with resumable checkpoints; and publish print-ready **Typst PDF**, **EPUB 3**, or **Markdown** editions.

## Why Typbook

| Capability | What it does |
| --- | --- |
| **One `.db` = One Book** | Source text, translations, notes, approved glossary terms, cost ledgers, and embedded image `BLOB`s live in a single resumable SQLite file. |
| **Full-Element Preservation** | Extracts photos, vector chart snapshots, structured three-line tables, verse line breaks, verbatim code/math, callouts, quotations, and linked endnotes. |
| **Prefix Caching + Split Polish** | Byte-frozen book/chapter prefixes maximize DeepSeek, OpenAI, and native Anthropic cache hits; `literary` mode can draft on a fast model and polish on another provider. |
| **5-Track Input & Multilingual** | Reads native PDF, scanned OCR, EPUB 2/3, DOCX, and Markdown across `en`/`fr`/`de`/`ru`/`ja`/`zh`, publishing to Simplified Chinese, Traditional Chinese, or English. |
| **Zero-AI Audit & Series Memory** | Deterministic checks catch source leaks, missing note markers (`[^n]`), fused OCR years, and cross-chapter terminology splits — plus cross-book shared glossaries and fuzzy TM. |
| **Swiss Editorial Workbench** | Optional local `typbook ui` (zero `node_modules`, loopback-only token auth, zero-disk API keys) with SSE telemetry, asset inspection, keyboard proofreading, and live Typst PDF previews. |

## 30-second quick start

Requires **Python 3.11+** and [`uv`](https://docs.astral.sh/uv/). Run against the sample PDF included in the repository:

```sh
uv sync --extra ui
uv run typbook parse tests/fixtures/continuation.pdf --db work/book.db
uv run typbook estimate work/book.db
uv run typbook render work/book.db --format epub --allow-partial --output work/proof.epub
uv run typbook doctor
uv run typbook ui --workspace work --db work/book.db
```

- Open `work/proof.epub` in any EPUB reader (`--allow-partial` falls back to source text for untranslated paragraphs).
- The final command opens the local Swiss Editorial Web Workbench at a session-tokenized `127.0.0.1` URL. Press `Ctrl+C` to stop.

<details>
<summary>Air-gapped / offline environment installation</summary>

If your `uv` cache is already populated from the lockfile, add `--locked --offline` to `uv sync` and `--no-sync --offline` to `uv run`:

```sh
uv sync --locked --offline --extra ui
uv run --no-sync --offline typbook doctor
```

</details>

## Architecture at a glance

```mermaid
flowchart TD
    A["CLI & Swiss Editorial Web Workbench"] --> B["Import · Native PDF, OCR, EPUB 2/3, DOCX, Markdown"]
    B --> C[("Local SQLite IR · Chapters, Passages, Notes, Assets, Terms, Usage")]
    C <--> D["Translation & QA · Prepare, Draft, Polish, Audit, Consistency, TM"]
    C --> E["Publication · Typst PDF, EPUB 3, Markdown (3 Themes × 3 Covers)"]
```

Every Python module under `src/typbook/` is capped at `<= 340` lines and guarded by automated AST layer-boundary tests. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full design.

## Inputs and languages

| Input | What the importer preserves |
| --- | --- |
| **Native PDF** | PyMuPDF geometry extraction, pre-merge DRM watermark & blank-page removal, cross-page joins, spatial masking for figures/vector charts, and dual-track table extraction. |
| **Scanned PDF** | Page-by-page rasterization and checkpointed OCR (DeepSeek Tools, Mistral OCR, or OpenAI-compatible vision) with main-thread figure cropping and Unicode superscript normalization. |
| **EPUB 2 / 3** | Zero-dependency stdlib container parser reading OPF spine order, `nav.xhtml`/`toc.ncx`, inline emphasis, footnotes/endnotes, tables, and embedded images (with ZIP-slip & DRM checks). |
| **DOCX** | Zero-dependency stdlib OOXML parser reading core metadata, heading styles, emphasis, `footnotes.xml`/`endnotes.xml`, tables, and embedded media. |
| **Markdown** | UTF-8 manuscripts and OCR transcripts retaining headings, tables, verse, fenced code/math, callouts, local images, and optional `<!-- typbook:page 12 -->` anchors. |

- **`--source-lang`**: `en`, `fr`, `de`, `ru`, `ja`, `zh`, `zh-Hans`, `zh-Hant` (auto-detected from EPUB/DOCX metadata when available).
- **`--target-lang`**: `zh-Hans` (default), `zh-Hant` (Traditional Chinese typography & quotes), or `en` (reverse scholarly English edition).

```sh
typbook parse source.docx --db work/english.db --source-lang zh --target-lang en
typbook parse source.epub --db work/traditional.db --source-lang ru --target-lang zh-Hant
typbook ocr scan.pdf --db work/scan.db --pages 1-5 --api-style deepseek-tools --dry-run
```

## Provider and model matrix

Translation supports `--provider auto`, `openai` (Chat Completions), and `anthropic` (native `/v1/messages`). Unknown or local models run without hardcoded pricing walls (reported as `$0.00` unless overridden via `--pricing`).

| Service | Route / Base URL | Example Model / Setting | Credential |
| --- | --- | --- | --- |
| **DeepSeek** | `https://api.deepseek.com` (default) | `deepseek-chat`, `deepseek-reasoner`, `deepseek-flash` | `DEEPSEEK_API_KEY` |
| **Anthropic** | Native `--provider anthropic`, `https://api.anthropic.com` | `claude-sonnet-4-5`, `claude-opus-4-5`, `claude-haiku-4-5` (ephemeral cache breakpoint) | `ANTHROPIC_API_KEY` |
| **OpenAI** | `https://api.openai.com/v1` | `gpt-4o-mini`, `gpt-4o` | `OPENAI_API_KEY` |
| **Gemini** | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-2.5-flash`, `gemini-2.5-pro` | `TYPBOOK_API_KEY` (UI also reads `GEMINI_API_KEY`) |
| **OpenRouter** | `https://openrouter.ai/api/v1` | e.g. `openai/gpt-4o-mini`, `anthropic/claude-sonnet-4-5` | `TYPBOOK_API_KEY` |
| **Ollama / LM Studio / vLLM** | `http://localhost:11434/v1` | Any local model, e.g. `qwen2.5:14b` (`<think>` auto-stripped) | Optional on loopback |
| **DeepSeek Tools OCR** | `--api-style deepseek-tools`, `https://api.deepseek.com/v1/tools/ocr` | `--purpose rich_layout_recognition` | `DEEPSEEK_API_KEY` |
| **Mistral OCR** | `--api-style mistral-ocr`, `https://api.mistral.ai/v1/ocr` | `mistral-ocr-latest` | `MISTRAL_API_KEY` |
| **Vision OCR** | `--api-style openai-vision`, e.g. `https://api.siliconflow.cn/v1` | `deepseek-ai/DeepSeek-OCR` or compatible vision model | `TYPBOOK_OCR_API_KEY` (optional on loopback) |

### Presets, caching, and heterogeneous polish

| Preset | Pipeline |
| --- | --- |
| `eco` | Direct fast-model drafting with a compact prompt. |
| `balanced` *(default)* | Book style brief + candidate terms + chapter summaries + batched drafting. |
| `literary` | Adds a role-aware editorial polish pass (`body` vs `blockquote` vs `verse`; skips `endnote`/`reference` by default) using an optional independent polish provider. |

Preview a cross-provider run (DeepSeek draft + Anthropic native-cached polish) offline before spending a cent:

```sh
typbook translate work/book.db \
  --preset literary \
  --provider openai --fast-model deepseek-chat \
  --polish-provider anthropic --polish-model claude-sonnet-4-5 \
  --max-cost-usd 5 --dry-run
```

## Command reference

| Command | Purpose | Example |
| --- | --- | --- |
| `parse` | Import PDF, EPUB, DOCX, or Markdown into SQLite IR | `typbook parse book.epub --db work/book.db` |
| `ocr` | Checkpointed page OCR for scanned PDFs | `typbook ocr scan.pdf --db work/scan.db --pages 1-10 --dry-run` |
| `estimate` | `$0` offline token & cost estimate across presets | `typbook estimate work/book.db --preset literary` |
| `translate` | Resumable draft & polish with concurrency and USD fuse | `typbook translate work/book.db --chapters 1-3 --max-cost-usd 3` |
| `glossary` | High-freq term clustering, CSV/JSON exchange, drift & unify | `typbook glossary consistency work/book.db` |
| `memory` | Share glossaries & fuzzy translation memory across a series | `typbook memory push work/vol1.db --series history --include-tm` |
| `audit` | Zero-AI QA & rule-scoped requeuing (`--requeue-code`) | `typbook audit work/book.db --json-out work/audit.json` |
| `render` | Publish Typst PDF, EPUB 3, Typst source, or Markdown | `typbook render work/book.db --format epub --colophon` |
| `ui` | Launch the local Swiss Editorial Web Workbench | `typbook ui --workspace work --db work/book.db` |
| `doctor` | Check Python, deps, Typst, CJK fonts, credentials, and DBs | `typbook doctor` |

Use `typbook chapters work/book.db` to view chapter ranges and paragraph IDs, and `typbook status work/book.db` to inspect progress and cache hit rates.

## Swiss Editorial Web Workbench

```sh
typbook ui --workspace work --db work/book.db
```

1. **01 Ingest & Budget** — Upload or pick PDF/EPUB/DOCX/Markdown, auto-skip front/back matter, inspect preserved figures/tables, and compare offline budgets.
2. **02 Translate & Terms** — Scan high-frequency terms, import/export CSV/JSON, attach shared series glossaries, configure independent polish slots, and stream live SSE job telemetry (`W1..Wn` channels, cache hit rate, USD spent).
3. **03 Proof & Publish** — Filter zero-AI audit alerts and cross-chapter term splits, search across chapters, edit side-by-side with `Ctrl+Enter` / `Cmd+Enter` (save & next) and `Alt+↑/↓`, preview real Typst PDF pages, and download PDF / EPUB 3 / Typst / Markdown.

API keys entered in the settings drawer stay strictly in process memory and are never written to disk. See [SECURITY.md](SECURITY.md) for the full local security model.

## Publication themes and covers

| Theme (`--theme`) | Style |
| --- | --- |
| `academic-a5` *(default)* | Compact A5 scholarly monograph with classic centered chapter openers and three-line tables. |
| `editorial-b5` | Spacious B5 humanities layout with left-aligned chapter openings and generous margins for figures/tables. |
| `bilingual-spread` | Side-by-side two-column bilingual layout (`--mode bilingual`) in B5 PDF and wide EPUB screens, stacking cleanly on mobile readers. |

Pair any theme with `--cover-style classic | swiss | illustrated` (`--cover-image`, `--subtitle`, `--translator`, `--series-name`) plus `--toc`, `--recto` (odd-page chapter starts), `--latin-font`, and `--colophon`:

```sh
typbook render work/book.db --format epub --theme bilingual-spread --mode bilingual --cover-style swiss --colophon --output work/parallel.epub
typbook render work/book.db --format pdf --theme academic-a5 --font-path fonts --toc --recto --colophon --output work/book.pdf
```

## Contributing, security, and license

- Read [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, coding standards, and the `<= 340`-line / AST layer gates.
- Read [SECURITY.md](SECURITY.md) for the local workbench security model and vulnerability reporting.
- See [CHANGELOG.md](CHANGELOG.md) for the full `v0.1.0` – `v1.0.0` release history.
- Released under the [MIT License](LICENSE).
