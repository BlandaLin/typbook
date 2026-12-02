"""Offline publication workflows, including Word input and environment diagnostics."""

import json
import os
import posixpath
import re
import sqlite3
import struct
import subprocess
import sys
import zlib
from hashlib import sha256
from importlib.resources import files
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from typbook.cli.main import app
from typbook.diagnostics import doctor_report
from typbook.domain.errors import TypbookError
from typbook.parser.docx_parser import DocxBookParser
from typbook.storage.db import connect
from typbook.storage.memory import MemoryStore
from typbook.web.app import create_app

OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006"
WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
DRAW = "http://schemas.openxmlformats.org/drawingml/2006"
PKG = "http://schemas.openxmlformats.org/package/2006"
DC = "http://purl.org/dc/elements/1.1/"
DOC_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml"
SESSION = {"X-Typbook-Token": "local-session"}


def png(width=8, height=6):
    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data)))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = (b"\0" + b"\x22\x55\x88" * width) * height
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


def paragraph(text, style=None):
    props = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{props}<w:r><w:t>{text}</w:t></w:r></w:p>"


def make_docx(path, *, extra_member=None, image_target="media/fig1.png"):
    def rel(name, target, kind):
        return f'<Relationship Id="{name}" Type="{kind}" Target="{target}"/>'

    def rels(items):
        return f'<Relationships xmlns="{PKG}/relationships">{"".join(items)}</Relationships>'

    table = "".join("<w:tr>" + "".join(f"<w:tc>{paragraph(value)}</w:tc>" for value in row)
                    + "</w:tr>" for row in (("River", "Depth"), ("North", "2"), ("South", "4")))
    drawing = f"""<w:p><w:r><w:drawing><wp:inline xmlns:wp="{DRAW}/wordprocessingDrawing">
        <wp:extent cx="76200" cy="57150"/><wp:docPr id="1" name="River"/>
        <a:graphic><a:graphicData uri="{DRAW}/picture"><pic:pic xmlns:pic="{DRAW}/picture">
        <pic:nvPicPr><pic:cNvPr id="0" name="River"/><pic:cNvPicPr/></pic:nvPicPr>
        <pic:blipFill><a:blip r:embed="img"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>
        <pic:spPr><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>
        </pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"""
    body = "".join((
        paragraph("River valley", "Heading1"), paragraph("Banks", "标题 2"),
        ('<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>Strong</w:t></w:r>'
         '<w:r><w:t xml:space="preserve"> and </w:t></w:r>'
         '<w:r><w:rPr><w:i/></w:rPr><w:t>quiet</w:t></w:r>'
         '<w:r><w:footnoteReference w:id="1"/></w:r><w:r><w:endnoteReference w:id="2"/></w:r></w:p>'),
        paragraph("Still waters.", "Quote"), paragraph("print(1)", "Code"),
        '<w:p><w:pPr><w:outlineLvl w:val="2"/></w:pPr><w:r><w:t>Tributaries</w:t></w:r></w:p>',
        paragraph("Streams", "Heading4"),
        f'<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid>{table}</w:tbl>',
        drawing, paragraph("Figure 1. River banks.", "Caption"),
        paragraph("References", "Heading1"), paragraph("Smith (2024). Rivers."),
    ))
    main = f'<w:document xmlns:w="{WORD}" xmlns:a="{DRAW}/main" xmlns:r="{OFFICE}/relationships">'
    core = (f'<cp:coreProperties xmlns:cp="{PKG}/metadata/core-properties" xmlns:dc="{DC}">'
            '<dc:title>River Atlas</dc:title><dc:creator>A. Reed</dc:creator>'
            '<dc:language>fr</dc:language></cp:coreProperties>')
    parts = {
        "document": "document.main", "footnotes": "footnotes", "endnotes": "endnotes", "styles": "styles",
    }
    types = "".join(f'<Override PartName="/word/{name}.xml" ContentType="{DOC_TYPE}.{kind}+xml"/>'
                    for name, kind in parts.items())
    styles = "".join(
        f'<w:style w:type="paragraph" w:styleId="{name}"><w:name w:val="{name}"/></w:style>'
        for name in ("Heading1", "标题 2", "Quote", "Code", "Heading4", "Caption")
    )
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", f'<Types xmlns="{PKG}/content-types">'
                         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                         '<Default Extension="png" ContentType="image/png"/>'
                         '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
                         f"{types}</Types>")
        archive.writestr("_rels/.rels", rels((
            rel("main", "word/document.xml", f"{OFFICE}/relationships/officeDocument"),
            rel("props", "docProps/core.xml", f"{PKG}/relationships/metadata/core-properties"),
        )))
        archive.writestr("docProps/core.xml", core)
        archive.writestr("word/document.xml", main + f"<w:body>{body}</w:body></w:document>")
        archive.writestr("word/styles.xml", f'<w:styles xmlns:w="{WORD}">{styles}</w:styles>')
        links = [rel("img", image_target, f"{OFFICE}/relationships/image")]
        for name in ("footnotes", "endnotes", "styles"):
            links.append(rel(name, f"{name}.xml", f"{OFFICE}/relationships/{name}"))
        archive.writestr("word/_rels/document.xml.rels", rels(links))
        for name, number, value in (("footnote", 1, "River note."), ("endnote", 2, "Closing note.")):
            archive.writestr(f"word/{name}s.xml", f'<w:{name}s xmlns:w="{WORD}">'
                             f'<w:{name} w:id="{number}">{paragraph(value)}</w:{name}></w:{name}s>')
        archive.writestr("word/media/fig1.png", png())
        if extra_member:
            archive.writestr(extra_member, "unused")


def invoke(args):
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output + repr(result.exception)
    return result.output


def test_docx_cli_preserves_structure_assets_and_existing_book(tmp_path):
    source, db = tmp_path / "river.docx", tmp_path / "library.db"
    make_docx(source)
    # Recreate the v0.9.1 CHECK constraint with dependent IR rows already in use.
    with sqlite3.connect(db) as old:
        schema = files("typbook.storage").joinpath("schema.sql").read_text(encoding="utf-8")
        old.executescript(schema.replace(",'docx'", ""))
        old.execute("INSERT INTO books(id,title,approved_title,source_language,target_language,profile)"
                    " VALUES ('old','Legacy','Legacy','en','en','{}')")
        old.execute("INSERT INTO chapters(id,book_id,position,title,summary) VALUES ('c','old',1,'One','')")
        old.execute("INSERT INTO paragraphs(id,chapter_id,position,source_text,role,translation,status,preset)"
                    " VALUES ('p','c',1,'Hello','body','Completed','drafted','eco')")
    invoke(["parse", str(source), str(db)])
    with connect(db, read_only=True) as conn:
        record = conn.execute("SELECT id,title,author,source_language FROM books WHERE source_type='docx'").fetchone()
        assert tuple(record)[1:] == ("River Atlas", "A. Reed", "fr")
        chapters = conn.execute("SELECT title FROM chapters WHERE book_id=? ORDER BY position", [record[0]])
        assert [row[0] for row in chapters] == ["River valley", "References"]
        assert conn.execute("SELECT translation FROM paragraphs WHERE id='p'").fetchone()[0] == "Completed"
        assert not list(conn.execute("PRAGMA foreign_key_check"))
        rows = conn.execute("SELECT * FROM paragraphs JOIN chapters ON chapters.id=paragraphs.chapter_id"
                            " WHERE chapters.book_id=? ORDER BY chapters.position, paragraphs.position", [record[0]])
        by_role = {}
        for row in rows:
            by_role.setdefault(row["role"], []).append(row)
        assert {"heading_1", "heading_2", "heading_3", "heading_4", "body", "blockquote",
                "verbatim", "figure", "table", "footnote", "endnote", "reference"} <= by_role.keys()
        body = by_role["body"][0]
        assert body["source_text"] == "**Strong** and *quiet*[^1][^2]"
        refs = json.loads(body["note_refs_json"])
        assert [(ref["label"], ref["offset"]) for ref in refs] == [
            (label, body["source_text"].index(f"[^{label}]")) for label in ("1", "2")
        ]
        for role, value in (("blockquote", "Still waters."), ("verbatim", "print(1)"),
                            ("reference", "Smith (2024). Rivers."), ("figure", "Figure 1. River banks.")):
            assert by_role[role][0]["source_text"] == value
        assert "River note." in by_role["footnote"][0]["source_text"]
        assert "Closing note." in by_role["endnote"][0]["source_text"]
        grid = by_role["table"][0]
        assert json.loads(grid["meta_json"]) == {
            "headers": ["River", "Depth"], "rows": [["North", "2"], ["South", "4"]], "caption": "",
        }
        assert "| River | Depth |\n| --- | --- |\n| North | 2 |\n| South | 4 |" in grid["source_text"]
        digest = sha256(png()).hexdigest()
        assert by_role["figure"][0]["asset_sha256"] == digest
        asset, = conn.execute("SELECT sha256,mime_type,width,height,data FROM assets")
        assert tuple(asset) == (digest, "image/png", 8, 6, png())
    output = tmp_path / "river.typ"
    invoke(["render", str(db), "--book", record[0], "--format", "typst", "--allow-partial",
            "--output", str(output)])
    markup = output.read_text(encoding="utf-8")
    assert markup.count("#fn[River note.]") == 1 and markup.count("Closing note.") == 1


def test_docx_member_size_limit_applies_before_parsing(tmp_path, monkeypatch):
    source = tmp_path / "oversized.docx"
    make_docx(source)
    monkeypatch.setattr("typbook.parser.docx_parser.MAX_ENTRY_BYTES", 256)
    with pytest.raises(TypbookError, match="size limit"):
        DocxBookParser().parse(source)


@pytest.mark.parametrize("overrides", [
    {"extra_member": "../outside"}, {"image_target": "../../outside.png"},
])
def test_docx_rejects_archive_traversal(tmp_path, overrides):
    source = tmp_path / "unsafe.docx"
    make_docx(source, **overrides)
    with pytest.raises(TypbookError):
        DocxBookParser().parse(source)


def test_web_ingest_docx_upload(tmp_path):
    source = tmp_path / "river.docx"
    make_docx(source)
    with TestClient(create_app(tmp_path, config_path=tmp_path / "prefs.json",
                               session_token="local-session", environ={})) as client:
        response = client.post("/api/books/ingest", headers=SESSION, files={"file": (
            source.name, source.read_bytes(), f"{DOC_TYPE}.document",
        )})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["source_type"] == "docx" and result["book"]["title"] == "River Atlas"
        assert result["book"]["source_language"] == "fr"
        with connect(result["book"]["db_path"], read_only=True) as db:
            assert db.execute("SELECT count(*) FROM chapters").fetchone()[0] == 2
            assert db.execute("SELECT data FROM assets").fetchone()[0] == png()


@pytest.mark.parametrize(("style", "with_image", "effective"), [
    ("classic", False, "classic"), ("swiss", False, "swiss"),
    ("illustrated", True, "illustrated"), ("illustrated", False, "swiss"),
])
def test_cover_cli_typst_and_epub(db_path, book, tmp_path, style, with_image, effective):
    output = tmp_path / "exports"
    output.mkdir()
    artwork = tmp_path / "cover #1.png"
    artwork.write_bytes(png())
    args = ["render", str(db_path), "--allow-partial", "--cover-style", style,
            "--subtitle", 'A & B <Atlas>', "--translator", "River Team", "--series-name", "Geography"]
    if with_image:
        args += ["--cover-image", str(artwork)]
    source = output / "book.typ"
    invoke([*args, "--format", "typst", "--output", str(source)])
    markup = source.read_text(encoding="utf-8")
    assert f'cover-style: "{effective}"' in markup
    assert all(text in markup for text in ("A & B <Atlas>", "River Team", "Geography"))
    image = re.search(r'cover-image: "([^"]+)"', markup)
    assert bool(image) == with_image
    if image:
        assert image[1].startswith("assets/") and (output / image[1]).read_bytes() == png()
    epub = output / "book.epub"
    invoke([*args, "--format", "epub", "--output", str(epub)])
    with ZipFile(epub) as archive:
        docs = {name: ET.fromstring(archive.read(name)) for name in archive.namelist()
                if name.endswith((".xhtml", ".opf", ".xml"))}
        package = docs["OEBPS/content.opf"]
        items = {item.get("id"): item for item in package.findall("{*}manifest/{*}item")}
        first = package.find("{*}spine/{*}itemref").get("idref")
        page = items[first].get("href")
        assert posixpath.basename(page) == "cover.xhtml"
        section = docs["OEBPS/" + page].find(".//{*}section")
        assert f"cover-{effective}" in section.get("class").split()
        visible = "".join(section.itertext())
        assert all(text in visible for text in ("Test Book", "A & B <Atlas>", "River Team", "Geography"))
        images = [item for item in items.values() if "cover-image" in item.get("properties", "").split()]
        illustration = section.find(".//{*}img")
        assert bool(images) == (illustration is not None) == with_image
        if with_image:
            image_item, = images
            member = posixpath.normpath(posixpath.join(posixpath.dirname(page), illustration.get("src")))
            assert image_item.get("media-type") == "image/png" and image_item.get("href") == member
            assert archive.read("OEBPS/" + member) == png()


def test_web_cover_image_is_portable_and_workspace_scoped(tmp_path, book, db_path):
    (tmp_path / "art.png").write_bytes(png())
    options = {"format": "typst", "cover_style": "illustrated", "cover_image": "art.png",
               "subtitle": "Delta", "translator": "Lee", "series_name": "Field guides", "allow_partial": True}
    with TestClient(create_app(tmp_path, db_path, config_path=tmp_path / "prefs.json",
                               session_token="local-session", environ={})) as client:
        url = f"/api/books/{book.id}/render"
        assert client.post(url, headers=SESSION, json=options | {"cover_image": "../art.png"}).status_code == 400
        response = client.post(url, headers=SESSION, json=options)
        assert response.is_success, response.text
        download = client.get(response.json()["download_url"], headers=SESSION)
        with ZipFile(BytesIO(download.content)) as archive:
            markup = archive.read("book.typ").decode()
            assert all(text in markup for text in ("illustrated", "Delta", "Lee", "Field guides"))
            member = re.search(r'cover-image: "([^"]+)"', markup)[1]
            assert archive.read(member) == png()


def test_doctor_cli_and_authenticated_web_report(db_path, book, tmp_path, monkeypatch):
    memory = tmp_path / "shared" / "memory.db"
    with MemoryStore(memory):
        pass
    (tmp_path / "damaged.db").write_bytes(b"unreadable database")
    secret = "synthetic-doctor-credential"
    environ = {"OPENAI_API_KEY": secret, "TYPBOOK_MEMORY_DB": str(memory)}
    monkeypatch.setattr("typbook.cli.doctor.environ", environ)
    monkeypatch.chdir(tmp_path)
    raw = invoke(["doctor", "--json"])
    rich = invoke(["doctor"])
    assert secret not in raw + rich
    assert "typbook doctor" in rich and "configured" in rich and "OPENAI_API_KEY" in rich
    report = json.loads(raw)
    assert report["python"]["status"] == "ok"
    assert set(report["packages"]["core"]) == {"pydantic", "rich", "pymupdf", "typer", "httpx"}
    assert set(report["packages"]["ui"]) == {"fastapi", "uvicorn", "python-multipart"}
    assert report["api_keys"]["OPENAI_API_KEY"] == "configured"
    assert report["api_keys"]["TYPBOOK_OCR_API_KEY"] == "unset"
    assert set(report["api_keys"].values()) == {"configured", "unset"}
    assert report["memory"]["status"] == "ok"
    workspace = report["workspace"]
    assert (workspace["database_count"], workspace["book_count"]) == (2, 1)
    assert {db["path"]: db["status"] for db in workspace["databases"]} == {
        "book.db": "ok", "damaged.db": "error",
    }
    with TestClient(create_app(tmp_path, config_path=tmp_path / "prefs.json", environ=environ,
                               session_token="local-session")) as client:
        assert client.get("/api/doctor").status_code == 403
        response = client.get("/api/doctor", headers=SESSION)
        assert response.status_code == 200 and secret not in response.text
        assert response.json() == report


def test_doctor_skips_remote_paths(tmp_path, monkeypatch):
    def unexpected_probe(*args, **kwargs):
        pytest.fail("Only a local Typst executable may be probed")

    monkeypatch.setattr("typbook.diagnostics._probe", unexpected_probe)
    report = doctor_report(tmp_path, environ={
        "PATH": "//offline.invalid/share", "TYPBOOK_TYPST": "//offline.invalid/share/typst.exe",
        "TYPBOOK_MEMORY_DB": "//offline.invalid/share/memory.db",
    })
    assert report["typst"]["status"] == "missing"
    assert report["memory"]["status"] == "unavailable"


def test_doctor_local_typst_version_and_font_probes(tmp_path, monkeypatch):
    compiler = tmp_path / "typst.exe"
    compiler.touch(mode=0o755)
    commands = []

    def run(args, **kwargs):
        assert args[0] == str(compiler) and not kwargs.get("shell")
        assert "OPENAI_API_KEY" not in kwargs["env"]
        commands.append(args[1:])
        listing = "typst 0.15.1" if args[1] == "--version" else "Source Han Serif SC\nLXGW WenKai\n"
        return subprocess.CompletedProcess(args, 0, listing, "")

    monkeypatch.setattr(subprocess, "run", run)
    report = doctor_report(tmp_path, environ={"OPENAI_API_KEY": "test-value", "PATH": ""},
                           typst_path=str(compiler), font_paths=[str(tmp_path)],
                           memory_db=tmp_path / "missing.db")
    assert commands == [["--version"], ["fonts", "--font-path", str(tmp_path)]]
    assert report["typst"] == {"status": "ok", "path": str(compiler), "version": "0.15.1"}
    assert report["fonts"]["families"]["思源宋体"] == ["Source Han Serif SC"]
    assert report["fonts"]["families"]["思源黑体"] == []
    assert report["fonts"]["families"]["霞鹜文楷"] == ["LXGW WenKai"]


def test_doctor_reports_missing_core_packages_without_site_packages(tmp_path):
    # Start exactly the packaged entry point with only the stdlib and our source tree.
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    env.update(PYTHONPATH=str(files("typbook").parent), PYTHONIOENCODING="utf-8",
               TYPBOOK_MEMORY_DB=str(tmp_path / "memory.db"),
               HOME=str(tmp_path), USERPROFILE=str(tmp_path), PATH="")
    command = [sys.executable, "-S", "-c", "from typbook.cli import entrypoint; entrypoint()", "doctor"]
    raw = subprocess.run([*command, "--json"], cwd=tmp_path, env=env, capture_output=True,
                         encoding="utf-8", timeout=15, check=True)
    report = json.loads(raw.stdout)
    assert all(item["status"] == "missing" for item in report["packages"]["core"].values())
    plain = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True,
                           encoding="utf-8", timeout=15, check=True)
    assert "missing" in plain.stdout and "pymupdf" in plain.stdout
