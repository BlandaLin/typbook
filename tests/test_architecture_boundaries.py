import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "typbook"
WEB_DEPENDENCIES = {"web", "fastapi", "starlette", "uvicorn"}
FORBIDDEN = {
    "domain": {"storage", "parser", "ocr", "translator", "renderer", "cli"},
    "storage": set(),
    "parser": {"ocr", "translator", "renderer", "cli", "httpx", "openai", "anthropic"},
    "ocr": {"translator", "renderer", "cli", "parser", "mistralai"},
    "translator": {"parser", "ocr", "renderer", "cli", "fitz", "pymupdf", "anthropic"},
    "renderer": {"parser", "ocr", "translator", "fitz", "pymupdf", "httpx", "openai"},
}


def imports(source, package):
    for node, name in import_nodes(ast.parse(source), package):
        yield node.lineno, name


def import_nodes(tree, package):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node, alias.name
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield node, f"{base}.{alias.name}"


def command_imports(tree, relative):
    if relative.parts != ("cli", "main.py"):
        return set()
    for func in tree.body:
        if isinstance(func, ast.FunctionDef) and func.name == "ui" and any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr == "command"
            and isinstance(decorator.func.value, ast.Name)
            and decorator.func.value.id == "app"
            for decorator in func.decorator_list
        ):
            return {node for statement in func.body for node in ast.walk(statement)}
    return set()


def test_import_graph():
    violations = []
    for file in sorted(PACKAGE.rglob("*.py")):
        relative = file.relative_to(PACKAGE)
        package = ".".join(("typbook", *relative.parts[:-1]))
        area = relative.parts[0]
        tree = ast.parse(file.read_text(encoding="utf-8"))
        forbidden = FORBIDDEN.get(area, set())
        if area in FORBIDDEN or area == "cli":
            forbidden = forbidden | WEB_DEPENDENCIES
        delayed = command_imports(tree, relative)
        for node, name in import_nodes(tree, package):
            dependency = name.removeprefix("typbook.").split(".")[0]
            if dependency not in forbidden:
                continue
            if name.startswith("typbook.web") and dependency == "web" and node in delayed:
                continue
            violations.append(f"{relative}:{node.lineno} imports {name}")
    assert not violations, "\n".join(violations)


def test_module_line_budget():
    violations = []
    for module in sorted(PACKAGE.rglob("*.py")):
        with module.open(encoding="utf-8") as source:
            line_count = sum(1 for _ in source)
        if line_count > 340:
            violations.append(f"{module.relative_to(PACKAGE)} has {line_count} lines (limit 340)")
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
