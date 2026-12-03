# Contributing to Typbook

Thank you for your interest in contributing to Typbook! This guide outlines our architecture principles, development workflow, and quality gates.

## Development Setup

Typbook requires **Python 3.11+** and uses [`uv`](https://docs.astral.sh/uv/) for dependency management.

```sh
git clone https://github.com/BlandaLin/typbook.git
cd typbook
uv sync --dev --extra ui
```

Verify your environment:

```sh
uv run typbook doctor
uv run ruff check src tests
uv run pytest -q
```

## Architecture Principles

Typbook is intentionally minimal, local-first, and strictly layered. All pull requests must pass the automated AST architecture boundary tests in `tests/test_architecture_boundaries.py`:

1. **Five-layer dependency direction**:
   - `domain` must not import `storage`, `parser`, `ocr`, `translator`, `renderer`, `cli`, or `web`.
   - `parser` must not import `ocr`, `translator`, `renderer`, `cli`, `web`, or HTTP/LLM SDKs (`httpx`, `openai`, `anthropic`).
   - `ocr` must not import `parser`, `translator`, `renderer`, `cli`, `web`, or `mistralai`.
   - `translator` must not import `parser`, `ocr`, `renderer`, `cli`, `web`, `fitz`/`pymupdf`, or `anthropic`.
   - `renderer` must not import `parser`, `ocr`, `translator`, `web`, `fitz`/`pymupdf`, `httpx`, or `openai`.
   - `cli` may only lazily import `typbook.web` inside the `typbook ui` command.
2. **Module line budget (`<= 340` lines)**:
   - Every Python module under `src/typbook/` must remain `<= 340` lines (`test_module_line_budget`). Split complex logic into cohesive, well-named helper modules instead of growing monolithic files.
3. **Minimal dependency footprint**:
   - Core runtime dependencies stay strictly lean (`pydantic`, `typer`, `rich`, `pymupdf<2`, `httpx`).
   - Optional Web UI dependencies live under `[project.optional-dependencies] ui`.
   - The Web Workbench (`src/typbook/web/static/`) is zero-build vanilla HTML/CSS/JS — do not introduce `node_modules` or frontend bundlers.
4. **Cross-book generality**:
   - Never add heuristics hardcoded to a single book title, author, or publisher name.
   - Never apply indiscriminate `unicodedata.normalize("NFKC", ...)` to book body text (it corrupts Unicode superscript note markers like `1914¹` into `19141`).

## Testing & Verification Checklist

Before opening a pull request, please ensure all checks pass locally:

```sh
uv lock --check
uv run ruff check src tests
uv run pytest -q
uv build
uv run python .github/scripts/check_wheel.py
```

- All tests must run **100% offline** (use `httpx.MockTransport` or in-memory fakes; never make live paid API calls in tests).
- Never commit API keys, personal file paths, or copyrighted source books. Use small synthetic fixtures generated at test time.
- Remember to remove the temporary `dist/` directory after verifying `uv build` if not already ignored.

## Pull Request Process

1. Create a focused branch for one logical change or bug fix.
2. Add or update unit/integration tests covering your changes.
3. Update `README.md` / `README.zh-CN.md` if CLI flags, API endpoints, or user-facing behavior changed.
4. Keep commits clear and descriptive (Conventional Commits style: `feat:`, `fix:`, `docs:`, `refactor:`, `test:`).
