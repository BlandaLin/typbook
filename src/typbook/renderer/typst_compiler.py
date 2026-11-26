"""Discover the external Typst CLI and publish its PDF after preflight."""

import os
import re
import shutil
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from typbook.domain.errors import RenderError

RETRY_DELAYS = (0, 0.2, 0.5, 1.0)
ACCESS_DENIED = re.compile(r"\bos error 5\b|拒绝访问|access is denied", re.IGNORECASE)


@dataclass(frozen=True)
class CompileResult:
    version: str
    warnings: tuple[str, ...]


def _is_executable(path: Path) -> bool:
    if os.name == "nt" and path.suffix.casefold() not in {".exe", ".com"}:
        return False
    return path.is_file() and os.access(path, os.X_OK)


def find_compiler(typst: str | Path | None = None) -> Path:
    requested = typst if typst is not None else os.environ.get("TYPBOOK_TYPST")
    if requested is not None:
        candidate = Path(requested).expanduser()
        if not candidate.exists():
            found = shutil.which(os.fspath(candidate))
            if found:
                candidate = Path(found)
        if _is_executable(candidate):
            return candidate.resolve()
        raise RenderError(f"指定的 Typst 编译器不存在或不可执行：{requested}")

    found = shutil.which("typst.exe" if os.name == "nt" else "typst")
    if found and _is_executable(Path(found)):
        return Path(found).resolve()
    checkout = Path(__file__).resolve().parents[3]
    for project in dict.fromkeys((checkout, Path.cwd())):
        directory = project / ".tools" / "typst"
        for candidate in sorted(directory.rglob("typst.exe")):
            if _is_executable(candidate):
                return candidate.resolve()
    raise RenderError("找不到 Typst 编译器。请设置 --typst、TYPBOOK_TYPST 或 PATH。")


def resolve_font_paths(font_paths: Sequence[str | Path] = ()) -> tuple[Path, ...]:
    env_paths = os.environ.get("TYPBOOK_FONT_PATH", "").split(os.pathsep)
    paths = font_paths or [path for path in env_paths if path]
    directories = tuple(Path(path).expanduser().resolve() for path in paths)
    for directory in directories:
        if not directory.is_dir():
            raise RenderError(f"字体目录不存在或不是目录：{directory}")
    return directories


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, encoding="utf-8", errors="replace", check=False)


def compile_pdf(
    source: Path,
    output: Path,
    *,
    root: Path,
    compiler: Path,
    font_paths: Sequence[Path] = (),
    strict_fonts: bool = True,
) -> CompileResult:
    source = source.resolve()
    root = root.resolve()
    if not source.is_file() or not source.is_relative_to(root):
        raise RenderError(f"Typst 源文件须位于编译根目录 {root} 内：{source}")
    if source == output.resolve():
        raise RenderError(f"PDF 输出与 Typst 源文件路径相同：{source}")

    command = [str(compiler), "compile", "--root", str(root)]
    for directory in resolve_font_paths(font_paths):
        command.extend(("--font-path", str(directory)))
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        for attempt, delay in enumerate(RETRY_DELAYS, start=1):
            if delay:
                time.sleep(delay)
            can_retry = attempt < len(RETRY_DELAYS)
            # Let Typst create the PDF so Windows never has to overwrite a reserved file.
            temporary = output.with_name(f".{output.stem}.{uuid4().hex}.tmp.pdf")
            try:
                result = _run([*command, str(source), str(temporary)])
                diagnostic = result.stderr.strip()
                missing_font = strict_fonts and "unknown font family" in diagnostic.casefold()
                if result.returncode:
                    if can_retry and not missing_font and ACCESS_DENIED.search(diagnostic):
                        continue
                    detail = diagnostic or result.stdout.strip()
                    raise RenderError(f"Typst 编译失败（退出码 {result.returncode}）\n{detail}")
                if missing_font:
                    raise RenderError(f"Typst 缺少字体\n{diagnostic}")
                if not temporary.is_file() or not temporary.stat().st_size:
                    raise RenderError(f"Typst 未生成非空 PDF\n{diagnostic}".rstrip())

                warnings = [diagnostic] if diagnostic else []
                info = _run([str(compiler), "--version"])
                version = info.stdout.strip() if info.returncode == 0 else ""
                if not version:
                    warnings.append(
                        f"未能读取 Typst 版本（退出码 {info.returncode}）\n{info.stderr}".rstrip()
                    )
                try:
                    os.replace(temporary, output)
                except PermissionError:
                    if can_retry:
                        continue
                    raise
                return CompileResult(version or "未知", tuple(warnings))
            finally:
                temporary.unlink(missing_ok=True)
    except OSError as exc:
        raise RenderError(f"Typst 编译或写入 {output} 失败：{exc}") from exc
