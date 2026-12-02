# Changelog

## v1.0.0

First open-source release. The CLI, workbench and SQLite book format carry forward from v0.9.2.

- Split OCR routing and provider clients while preserving imports from `typbook.ocr.client`. Architecture tests enforce a 340-line limit on every Python module under `src/typbook`.
- Added offline EPUB 3 structure and link checks for all three layout themes, cover designs and publication languages. The tests follow the container, package, navigation, spine, image and note references inside each archive.
- Added Linux, Windows and macOS CI checks for the lockfile, lint, tests, source and wheel builds, packaged assets and privacy-sensitive strings.
- Added English and Simplified Chinese documentation with a runnable first export, provider configuration and command references.

## v0.9 · Manuscripts, languages and series

| Version | Change | Commit |
| --- | --- | --- |
| v0.9.2 | Imported Word manuscripts through a standard-library DOCX parser. Added classic, Swiss and illustrated covers, and local environment checks with `typbook doctor`. | `d173d41` |
| v0.9.1 | Added multilingual source handling, Traditional Chinese typography and Chinese-to-English scholarly editions. Localized front matter, translation prompts and audit rules. | `2d57fa7` |
| v0.9.0 | Added named series glossaries and local translation memory with lookup and optional exact reuse across books. | `d1d2650` |

## v0.8 · EPUB input, layout and proofreading

| Version | Change | Commit |
| --- | --- | --- |
| v0.8.2 | Added offline cross-chapter terminology checks, atomic term replacement or requeuing, and search and keyboard navigation in the proofreader. | `0fc30d4` |
| v0.8.1 | Introduced the `academic-a5`, `editorial-b5` and `bilingual-spread` themes and a workbench preview compiled by the local Typst executable. | `4ba7831` |
| v0.8.0 | Added native EPUB 2 and 3 input, reading the spine, notes, structured elements and image assets with the Python standard library. | `522cc52` |

## v0.7 · Editorial processing

| Version | Change | Commit |
| --- | --- | --- |
| v0.7.1 | Made the literary polish provider independently configurable. Added book-wide term clustering, CSV/JSON glossary exchange and role-aware polish. | `2ab0569` |
| v0.7.0 | Removed recurring watermarks before joining page text, merged empty chapter shells, and preserved note sections with links between references and endnotes. | `38976e8` |

## v0.6 · Local workbench

| Version | Change | Commit |
| --- | --- | --- |
| v0.6.1 | Improved library scan latency, header and selector layout, and the first-run experience. | `3f0f9c7` |
| v0.6.0 | Introduced the Swiss Editorial Web Workbench with `typbook ui` and previews of assets stored in the book database. | `6c30924` |

## v0.5 · Input quality and element preservation

| Version | Change | Commit |
| --- | --- | --- |
| v0.5.2 | Preserved figures, vector snapshots, structured and image-backed tables, verse, verbatim passages and callouts. Stored book assets in SQLite. | `774a84d` |
| v0.5.1 | Improved OCR block and subtitle boundaries, Unicode superscripts and inline emphasis. Added rule-specific audit requeuing. | `1ba02d3` |
| v0.5.0 | Added import cleanup, source-aware translation and audit checks, native Anthropic prefix caching, and Mistral OCR. | `85ed11e` |

## v0.4 · Concurrent processing and EPUB export

| Version | Change | Commit |
| --- | --- | --- |
| v0.4.3 | Corrected DeepSeek OCR payload handling and full-width grounding tags. Extended compatible chat routing to third-party gateways and local servers. | `93246c7` |
| v0.4.2 | Added native DeepSeek Tools OCR, stopped dispatch after fatal OCR errors, and surfaced the failed endpoint and reason. | `43bfc11` |
| v0.4.1 | Improved cross-page paragraph joins, part and chapter hierarchy, bibliography and note parsing, divider handling and audit rules. | `b4f63be` |
| v0.4.0 | Added bounded concurrent translation and OCR, and EPUB 3 export without an additional packaging dependency. | `f501a8f` |

## v0.3 · Print editions and audit

| Version | Change | Commit |
| --- | --- | --- |
| v0.3.1 | Added Typst contents pages and Latin font selection, and an offline `typbook audit` command. | `84320fe` |
| v0.3.0 | Refined Typst book typography, inline superscripts and bibliography handling. | `119a48d` |

## v0.2 · Scanned books

| Version | Change | Commit |
| --- | --- | --- |
| v0.2.1 | Corrected batch planning, reasoning-model cost estimates, parser heuristics and Typst footnotes. | `7099fa2` |
| v0.2.0 | Added Markdown transcript import and page-by-page cloud OCR as two routes for scanned books. | `f6712d0` |

## v0.1 · First book pipeline

| Version | Change | Commit |
| --- | --- | --- |
| v0.1.0 | Established the native PDF to SQLite pipeline, chapter-scoped translation, glossary and usage records, and Typst PDF and Markdown export. | `ea1ff7d` |
