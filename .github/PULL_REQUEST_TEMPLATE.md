## Summary

<!-- Briefly describe what this PR changes and why. -->

## Type of Change

- [ ] Bug fix
- [ ] New feature
- [ ] Refactor / modularity improvement
- [ ] Documentation / packaging

## Verification Checklist

- [ ] `uv lock --check` passes
- [ ] `uv run ruff check src tests` passes with zero warnings
- [ ] `uv run pytest -q` passes (100% offline, including AST boundaries & `<= 340`-line module budget)
- [ ] `uv build` + `uv run python .github/scripts/check_wheel.py` passes
- [ ] No hardcoded book/publisher-specific hacks, no local paths, and no API keys committed
- [ ] Updated `README.md` / `README.zh-CN.md` / `CHANGELOG.md` where user-facing behavior changed
