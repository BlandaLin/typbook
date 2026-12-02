"""Verify the installed resource paths and contents in a freshly built wheel."""

from pathlib import Path
from zipfile import ZipFile

RESOURCES = (
    "typbook/storage/schema.sql",
    "typbook/renderer/assets/zh-book-v1.typ",
    "typbook/web/static/index.html",
    "typbook/web/static/styles.css",
    "typbook/web/static/app.js",
)


def main():
    wheels = list(Path("dist").glob("typbook-*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"Expected one Typbook wheel in dist/, found {len(wheels)}")
    with ZipFile(wheels[0]) as archive:
        entries = archive.namelist()
        for name in RESOURCES:
            if entries.count(name) != 1:
                raise SystemExit(f"Missing or duplicate wheel resource: {name}")
            data = archive.read(name)
            if not data or data != (Path("src") / name).read_bytes():
                raise SystemExit(f"Wheel resource differs from source or is empty: {name}")
    print(f"Verified {len(RESOURCES)} resources in {wheels[0].name}")


if __name__ == "__main__":
    main()
