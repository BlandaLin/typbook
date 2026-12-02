"""Display the local publishing environment and database health."""

import json
from os import environ
from pathlib import Path

from typbook.diagnostics import doctor_report


def _rows(report):
    yield "Python", report["python"]["status"], report["python"]["version"]
    for group, packages in report["packages"].items():
        for name, item in packages.items():
            yield f"{group} / {name}", item["status"], item["version"] or ""
    compiler = report["typst"]
    yield "Typst", compiler["status"], " · ".join(filter(None, (compiler["version"], compiler["path"])))
    fonts = report["fonts"]
    if fonts["families"]:
        for label, matches in fonts["families"].items():
            yield label, "ok" if matches else "missing", ", ".join(matches) or "请安装字体或配置字体目录"
    else:
        yield "中文字体", fonts["status"], "请检查本机 Typst 与字体目录"
    for name, state in report["api_keys"].items():
        yield name, state, ""
    memory, workspace = report["memory"], report["workspace"]
    yield "共享记忆库", memory["status"], memory["path"]
    yield "工作区", workspace["status"], f"{workspace['database_count']} 个数据库，{workspace['book_count']} 本书"
    for database in workspace["databases"]:
        yield database["path"], database["status"], ""


def print_report(*, as_json: bool) -> None:
    """Check the local Python, Typst, fonts, credentials, and SQLite databases offline."""
    report = doctor_report(Path.cwd(), environ=environ)
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    title = "typbook doctor · 环境体检"
    try:
        from rich.console import Console
        from rich.table import Table
        from rich.text import Text
    except ImportError:
        print(title)
        print("Check\tStatus\tDetails")
        for row in _rows(report):
            print(*row, sep="\t")
        return
    table = Table("Check", "Status", "Details", title=title)
    for row in _rows(report):
        table.add_row(*(Text(cell) for cell in row))
    Console().print(table)
