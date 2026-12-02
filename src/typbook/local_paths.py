"""Qualify filesystem paths before offline diagnostics touch the filesystem."""

import os
import stat
from pathlib import Path, PureWindowsPath


def local_path(value: str | Path) -> Path | None:
    """Exclude network/device paths, Windows remote drives and remote-capable reparse points."""
    spelling = str(value).replace("\\", "/")
    if spelling.startswith(("//", "/??/")) or "://" in spelling or "\x00" in spelling:
        return None
    try:
        path = Path(os.path.abspath(Path(value).expanduser()))
        if path.as_posix().startswith(("//", "/??/")):
            return None
        if os.name == "nt":
            import ctypes

            isreserved = getattr(os.path, "isreserved", None)
            reserved = isreserved(path) if isreserved else PureWindowsPath(path).is_reserved()
            if reserved:
                return None
            if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) not in {2, 3, 5, 6}:
                return None
            for part in (*reversed(path.parents), path):
                try:
                    attributes = part.lstat().st_file_attributes
                except FileNotFoundError:
                    break
                if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    return None
        return path
    except (OSError, RuntimeError, ValueError):
        return None
