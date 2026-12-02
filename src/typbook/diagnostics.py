"""Offline health report shared by the CLI and the workbench."""

import os
import platform
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path

from typbook.local_paths import local_path
from typbook.storage.health import storage_health

_PACKAGES = {
    "core": {
        "pydantic": ("pydantic",), "typer": ("typer",), "rich": ("rich",),
        "pymupdf": ("pymupdf", "fitz"), "httpx": ("httpx",),
    },
    "ui": {
        "fastapi": ("fastapi",), "uvicorn": ("uvicorn",),
        "python-multipart": ("python_multipart", "multipart"),
    },
}
_FONT_FAMILIES = {
    "思源宋体": ("Source Han Serif", "Source Han Serif SC", "Source Han Serif TC", "思源宋体"),
    "思源黑体": ("Source Han Sans", "Source Han Sans SC", "Source Han Sans TC", "思源黑体"),
    "霞鹜文楷": ("LXGW WenKai", "LXGW WenKai GB", "LXGW WenKai TC", "霞鹜文楷"),
    "Noto 宋体": ("Noto Serif CJK SC", "Noto Serif CJK TC"),
    "Noto 黑体": ("Noto Sans CJK SC", "Noto Sans CJK TC"),
}
_KEY_NAMES = (
    "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "MISTRAL_API_KEY",
    "SILICONFLOW_API_KEY", "TYPBOOK_OCR_API_KEY", "TYPBOOK_API_KEY", "TYPBOOK_POLISH_API_KEY",
)


def _package(name, modules):
    try:
        version = metadata.version(name)
    except metadata.PackageNotFoundError:
        return {"status": "missing", "version": None}
    try:
        available = any(find_spec(module) is not None for module in modules)
    except (ImportError, ValueError):
        available = False
    return {"status": "ok" if available else "unavailable", "version": version}


def _compiler(requested, search_dirs):
    name = requested or ("typst.exe" if os.name == "nt" else "typst")
    filename = Path(name)
    if not re.fullmatch(r"typst(?:-[\w.-]+)?(?:\.exe|\.com)?", filename.name, re.IGNORECASE):
        return None
    if os.name == "nt" and filename.suffix.casefold() not in {".exe", ".com"}:
        filename = filename.with_name(filename.name + ".exe")
    candidate = local_path(filename)
    if candidate is None:
        return None
    if requested and candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    if Path(name).name != name:
        return None
    for directory in search_dirs:
        executable = local_path(directory / candidate.name)
        if executable is not None and executable.is_file() and os.access(executable, os.X_OK):
            return executable
    if requested:
        return None
    for root in dict.fromkeys((Path(__file__).parents[2], Path.cwd())):
        bundled = local_path(root / ".tools" / "typst")
        if bundled:
            for folder, children, files in os.walk(bundled, followlinks=False):
                children[:] = [child for child in children if local_path(Path(folder) / child)]
                if candidate.name in files:
                    executable = local_path(Path(folder) / candidate.name)
                    if executable and executable.is_file() and os.access(executable, os.X_OK):
                        return executable
    return None


def _probe(compiler, env, *args):
    try:
        process = subprocess.run(
            [str(compiler), *args], stdin=subprocess.DEVNULL, capture_output=True, env=env,
            cwd=compiler.parent,
            encoding="utf-8", errors="replace", timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return process.stdout if process.returncode == 0 else None


def _typesetting(typst, font_paths, search_path):
    directories = [
        path for raw in search_path.split(os.pathsep) if raw
        and (path := local_path(raw.strip('"'))) is not None
    ]
    compiler = _compiler(typst, directories)
    unavailable = {"status": "unavailable", "families": {}}
    if compiler is None:
        return {"status": "missing", "path": None, "version": None}, unavailable
    # The fonts command inherits no credentials or implicit remote font search paths.
    env = {"PATH": os.pathsep.join(str(path) for path in directories)}
    for name in ("SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
                 "PROGRAMDATA", "TMP", "TEMP", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        value = os.environ.get(name)
        if value and local_path(value) is not None:
            env[name] = value

    # Only publish the version token from a successful probe, never arbitrary process output.
    match = re.match(r"^typst\s+(\d+\.\d+\.\d+)\b", _probe(compiler, env, "--version") or "")
    info = {
        "status": "ok" if match else "error", "path": str(compiler),
        "version": match[1] if match else None,
    }
    if not match:
        return info, unavailable
    args = []
    for value in font_paths:
        path = local_path(value)
        if path is None or not path.is_dir():
            return info, {"status": "error", "families": {}}
        args.extend(("--font-path", str(path)))
    listing = _probe(compiler, env, "fonts", *args)
    if listing is None:
        return info, {"status": "error", "families": {}}
    faces = {line.strip().casefold() for line in listing.splitlines()}
    families = {
        label: [name for name in names if name.casefold() in faces]
        for label, names in _FONT_FAMILIES.items()
    }
    return info, {"status": "ok" if all(families.values()) else "missing", "families": families}


def doctor_report(
    workspace: Path, *, environ: Mapping[str, str], memory_db: str | Path | None = None,
    typst_path: str | None = None, font_paths: Sequence[str] = (),
) -> dict:
    typst, fonts = _typesetting(
        typst_path or environ.get("TYPBOOK_TYPST"),
        font_paths or [p for p in environ.get("TYPBOOK_FONT_PATH", "").split(os.pathsep) if p],
        environ.get("PATH", os.environ.get("PATH", "")),
    )
    memory, library = storage_health(
        workspace, Path(memory_db or environ.get("TYPBOOK_MEMORY_DB") or "~/.typbook/memory.db"),
    )
    return {
        "python": {"status": "ok" if sys.version_info >= (3, 11) else "unsupported",
                   "version": platform.python_version()},
        "packages": {
            group: {name: _package(name, modules) for name, modules in packages.items()}
            for group, packages in _PACKAGES.items()
        },
        "typst": typst, "fonts": fonts,
        "api_keys": {name: "configured" if environ.get(name, "").strip() else "unset" for name in _KEY_NAMES},
        "memory": memory, "workspace": library,
    }
