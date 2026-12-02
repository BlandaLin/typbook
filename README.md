# Typbook

English · [简体中文](README.zh-CN.md)

Translate and typeset scholarly books from one local SQLite database. Import a native PDF, a scanned PDF through OCR, EPUB, DOCX or Markdown. Each chapter keeps its source, translations, approved terms, notes and image assets together. Resume a draft by chapter or paragraph, then publish it as an EPUB 3, print PDF, portable Typst manuscript or Markdown proof.

Typbook carries figures, tables, verse, code, callouts, quotations and notes through to the edition. Stable prompt prefixes support provider caching, and the literary preset can use different providers for drafting and polishing. The CLI and the Swiss Editorial Web Workbench use the same book data and offer three publishing themes.

## 30-second quick start

From a source checkout with Python 3.11+ and uv, import the small PDF included in the test suite. The offline install uses a populated uv cache. On a fresh connected development machine, omit `--offline` from the sync command to install the locked packages.

```sh
uv sync --locked --offline --extra ui
uv run --no-sync --offline typbook parse tests/fixtures/continuation.pdf --db work/book.db
uv run --no-sync --offline typbook estimate work/book.db
uv run --no-sync --offline typbook render work/book.db --format epub --allow-partial --output work/proof.epub
uv run --no-sync --offline typbook doctor
uv run --no-sync --offline typbook ui --workspace work --db work/book.db
```

Open `work/proof.epub` in an EPUB reader. The proof uses the source text for untranslated passages. The last command opens the same book in the browser at a session-specific loopback URL. Press Ctrl+C in the terminal to stop the workbench. For the examples below, run `typbook` in the activated project environment or prefix it with `uv run --no-sync --offline`.

## Five layers

```mermaid
flowchart TD
    A["CLI and Web Workbench"] --> B["Import · native PDF, OCR, EPUB, DOCX, Markdown"]
    B --> C[("Local SQLite IR · chapters, passages, notes, assets, terms, usage")]
    C <--> D["Translation and review · prepare, draft, polish, audit"]
    C --> E["Publication · EPUB 3, Typst / PDF, Markdown"]
```

## Inputs and editions

| Input | What the importer reads |
| --- | --- |
| Native PDF | PyMuPDF extracts text and page geometry. The parser joins page continuations and can preserve diagrams and complex tables as image snapshots. |
| Scanned PDF | `ocr` rasterizes selected pages, saves each successful response and imports the recognized Markdown. Existing transcripts can go straight to `parse`. |
| EPUB 2 / 3 | The parser reads unencrypted content in spine order, along with navigation, notes, tables and embedded images. |
| DOCX | The parser reads document properties, styled headings, inline emphasis, footnotes, endnotes, regular tables and embedded figures. |
| Markdown | UTF-8 manuscripts and OCR transcripts retain heading hierarchy, recognized block roles, local images and optional `<!-- typbook:page 12 -->` page markers. |

Choose `--source-lang` from `en`, `fr`, `de`, `ru`, `ja`, `zh`, `zh-Hans` and `zh-Hant`. EPUB and DOCX supply a source language when their metadata is usable. Choose `zh-Hans` (default), `zh-Hant` or `en` for `--target-lang`. The target determines translation conventions, font preferences and labels for the contents, notes and colophon. Use a separate database for each language edition.

```sh
typbook parse source.docx --db work/english.db --source-lang zh --target-lang en
typbook parse source.epub --db work/traditional.db --target-lang zh-Hant
typbook ocr scan.pdf --db work/scan.db --pages 1-5 --api-style mistral-ocr --dry-run
```

## Provider and model matrix

Translation accepts `--provider auto`, `openai` (Chat Completions protocol) or `anthropic` (native Messages). Use `--base-url` and `--fast-model` for the draft endpoint and model. Model IDs below are examples understood by the corresponding route. Configure a model available on your endpoint and supply credentials for that service through the named environment variable.

| Service | Route / base URL | Model or OCR setting | Credential |
| --- | --- | --- | --- |
| DeepSeek | Chat Completions, `https://api.deepseek.com` (default base) | `deepseek-chat`, `deepseek-reasoner`, `deepseek-flash`, `deepseek-v4-pro` | `DEEPSEEK_API_KEY` |
| Anthropic | Native `--provider anthropic`, `https://api.anthropic.com` | `claude-haiku-4-5`, `claude-sonnet-4-5`, `claude-opus-4-5`. The system block marks an ephemeral cache breakpoint. | `ANTHROPIC_API_KEY` |
| OpenAI | Chat Completions, `https://api.openai.com/v1` | `gpt-4o-mini`, `gpt-4o` | `OPENAI_API_KEY` |
| Gemini | OpenAI-compatible, `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-2.5-flash`, `gemini-2.5-pro` | CLI: `TYPBOOK_API_KEY`. Workbench also accepts `GEMINI_API_KEY` or `GOOGLE_API_KEY`. |
| OpenRouter | OpenAI-compatible, `https://openrouter.ai/api/v1` | A routed model ID such as `openai/gpt-4o-mini` | `TYPBOOK_API_KEY` |
| Ollama | Local OpenAI-compatible, `http://localhost:11434/v1` | An installed model such as `qwen2.5:14b` | Optional on loopback |
| DeepSeek Tools OCR | `--api-style deepseek-tools`, `https://api.deepseek.com/v1/tools/ocr` | `--purpose rich_layout_recognition` | `DEEPSEEK_API_KEY` |
| Mistral OCR | `--api-style mistral-ocr`, `https://api.mistral.ai/v1/ocr` | `mistral-ocr-latest` | `MISTRAL_API_KEY` |
| Compatible vision OCR | `--api-style openai-vision`, e.g. `https://api.siliconflow.cn/v1` | `deepseek-ai/DeepSeek-OCR` or a compatible vision model | `TYPBOOK_OCR_API_KEY`, optional on loopback |

Parsing, estimation, audit and export run locally. A live translation sends passages and context to your configured model service. Cloud OCR sends selected page images. The `--dry-run` option on `translate` and `ocr` previews a run offline. With a running loopback model server and an installed model, translation can also run entirely on the machine.

### Draft, polish and caching

| Preset | Processing |
| --- | --- |
| `eco` | Draft with a short prompt and the fast model. |
| `balanced` (default) | Prepare book style, candidate terms and chapter summaries, then draft against the book and chapter context. |
| `literary` | Add a role-aware polish pass. The polish model can use its own endpoint and credentials. |

Within each stage, book rules and approved terms form a stable prefix, followed by the chapter summary and batch-specific text. Cache reuse depends on the provider. Anthropic reports cache reads and writes separately. `estimate` uses local reference rates. For an unpriced model, supply a local JSON rate file with `--pricing` to include its cost in estimates and run budgets.

Inspect a DeepSeek draft and Anthropic polish route before running it. Provide `DEEPSEEK_API_KEY` and `TYPBOOK_POLISH_API_KEY` in the execution environment for a live run, then remove `--dry-run`.

```sh
typbook translate work/book.db --preset literary --provider openai --fast-model deepseek-chat --polish-provider anthropic --polish-model claude-sonnet-4-5 --max-cost-usd 5 --dry-run
```

`--polish-model` takes precedence over `--smart-model`. `--polish-base-url` also accepts a compatible gateway or local server. To resume, rerun the same command against the book database. `--chapters` and `--paragraphs` restrict the scope. A budget stops new dispatches once reached. In-flight requests still finish and can take the final cost over the threshold.

## Command reference

| Command | When to use it | Example |
| --- | --- | --- |
| `parse` | Build the book IR from a text PDF, EPUB, DOCX or Markdown. | `typbook parse manuscript.md --db work/book.db` |
| `ocr` | Recognize PDF pages. Resume saved work or export a transcript for review. | `typbook ocr scan.pdf --db work/scan.db --pages 1-5 --dry-run` |
| `estimate` | Compare the three presets or inspect one offline budget. | `typbook estimate work/book.db --preset literary` |
| `translate` | Draft or polish selected passages and resume from checkpoints. | `typbook translate work/book.db --chapters 1 --dry-run` |
| `glossary` | Scan terms, approve or exchange CSV/JSON, detect drift and unify variants. | `typbook glossary consistency work/book.db` |
| `memory` | Share approved terms and past translations between books in a named series. | `typbook memory push work/book.db --series sample --include-tm` |
| `audit` | Locate untranslated text, altered note markers, missing numbers and terminology drift. | `typbook audit work/book.db --json-out work/audit.json` |
| `render` | Export EPUB, PDF, Typst source or Markdown. | `typbook render work/book.db --format epub --colophon --output work/book.epub` |
| `ui` | Open the local Swiss Editorial Web Workbench. | `typbook ui --workspace work --db work/book.db` |
| `doctor` | Inspect Python packages, Typst, fonts, credential presence and SQLite health. | `typbook doctor --json` |

Use `typbook chapters work/book.db` to find chapter numbers and global paragraph IDs. `typbook status work/book.db` shows translation progress and recorded usage. Each command has a `--help` page.

## From proof to publication

1. **Review terms.** Run `glossary scan` before translation, edit the exported candidate list, then run `glossary import` with `--approve`. After drafting, `glossary consistency` shows terms whose translations vary across chapters. `glossary unify` locks a preferred translation and can replace named variants or requeue affected passages.
2. **Reuse a series.** `memory push --include-tm` saves approved terms and eligible translations in a named series. Use `--series` on the next book to bring in matching language-pair terms. Add `--tm-reuse-exact` to reuse eligible exact matches with matching note markers. Preview the request count with `translate --dry-run`.
3. **Proofread.** The workbench moves from import and estimates to glossary review and translation, then to side-by-side proofreading and export. Browse images, search across chapters, and save an edit with Ctrl+Enter or Cmd+Enter. A local Typst installation enables PDF page previews. Session keys entered in the workbench stay in process memory.
4. **Select a layout.** `academic-a5` uses a compact scholarly page. `editorial-b5` uses a wider page and left-aligned chapter openings. `bilingual-spread` with `--mode bilingual` places source and translation side by side, stacking them on narrow EPUB screens. Select a separate `--cover-style` of `classic`, `swiss` or `illustrated`. Supply local artwork with `--cover-image` for the illustrated cover.

```sh
typbook render work/book.db --format epub --theme bilingual-spread --mode bilingual --cover-style swiss --colophon --output work/parallel.epub
typbook render work/book.db --format typst --theme editorial-b5 --toc --output work/book.typ
typbook render work/book.db --format markdown --mode bilingual --output work/proof.md
```

EPUB embeds images, navigation and linked notes. Typst source ships with a companion template and any referenced assets. PDF export invokes a local Typst executable and checks fonts. Use `--typst` to select the executable and repeat `--font-path` to add font directories. Run `typbook doctor` from the book workspace to inspect your setup.

## Development and license

```sh
uv sync --offline --dev --extra ui
uv lock --offline --check
uv run --offline ruff check src tests
uv run --offline pytest -q
uv build --offline
```

The test suite checks module boundaries and line counts, EPUB package structure and internal references. CI builds the source archive and wheel on Linux, Windows and macOS and checks that the SQL schema, Typst template and workbench assets are packaged. See the [release history](CHANGELOG.md) and [MIT license](LICENSE).
