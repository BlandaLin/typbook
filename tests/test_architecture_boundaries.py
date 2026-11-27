import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "typbook"
FORBIDDEN = {
    "domain": {"storage", "parser", "ocr", "translator", "renderer", "cli"},
    "parser": {"ocr", "translator", "renderer", "cli", "httpx", "openai", "anthropic"},
    "ocr": {"translator", "renderer", "cli", "parser", "mistralai"},
    "translator": {"parser", "ocr", "renderer", "cli", "fitz", "pymupdf", "anthropic"},
    "renderer": {"parser", "ocr", "translator", "fitz", "pymupdf", "httpx", "openai"},
}


def imports(source, package):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield node.lineno, f"{base}.{alias.name}"


def test_import_graph():
    violations = []
    for file in sorted(PACKAGE.rglob("*.py")):
        relative = file.relative_to(PACKAGE)
        package = ".".join(("typbook", *relative.parts[:-1]))
        forbidden = FORBIDDEN.get(relative.parts[0], set())
        for line, name in imports(file.read_text(encoding="utf-8"), package):
            dependency = name.removeprefix("typbook.").split(".")[0]
            if dependency in forbidden:
                violations.append(f"{relative}:{line} imports {name}")
    assert not violations, "\n".join(violations)


@pytest.mark.parametrize(
    "statement",
    [
        "import typbook.translator.prefix as prefix",
        "from typbook import translator as tr",
        "from ..translator import prefix",
        "from .. import translator",
    ],
)
def test_import_walker_resolves_aliases(statement):
    _, name = next(imports(statement, "typbook.parser"))
    assert name.split(".")[:2] == ["typbook", "translator"]
