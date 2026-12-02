import builtins
import json
import re
import sys
from contextlib import nullcontext
from hashlib import sha256
from io import BytesIO
from threading import Event
from xml.etree import ElementTree as ET
from zipfile import ZIP_STORED, ZipFile

import pymupdf
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from typbook.cli.main import app as cli
from typbook.domain.models import BookRecord
from typbook.ocr.client import OCRPageResult
from typbook.renderer.base import RenderResult
from typbook.storage.db import connect, init_db
from typbook.storage.repository import BookRepository
from typbook.translator.client import FatalLLMError, LLMResponse
from typbook.web import book_catalog, book_export, job_workers
from typbook.web.app import create_app

TOKEN = "local-test-session"
AUTH = {"X-Typbook-Token": TOKEN}
ENV_KEY = "test-key-001"
SESSION_KEY = "dummy-token-xyz"
OCR_KEY = "dummy-ocr-token"


@pytest.fixture
def workbench(tmp_path):
    workspace = tmp_path / "workspace"
    config_path = tmp_path / "preferences.json"
    environ = {"DEEPSEEK_API_KEY": ENV_KEY}
    app = create_app(
        workspace=workspace, config_path=config_path, session_token=TOKEN, environ=environ,
        memory_db=tmp_path / "memory.db",
    )
    with TestClient(app) as client:
        yield client, workspace, config_path


def test_web_authorization_and_session_only_keys(workbench):
    client, workspace, config_path = workbench
    assert client.get("/api/books").status_code == 403
    for headers in (
        {"Host": "untrusted.example"},
        {"Origin": "https://untrusted.example"},
        {"Host": "localhost:8765", "Origin": "http://localhost:8766"},
    ):
        assert client.get("/api/books", headers=AUTH | headers).status_code == 403
    same_origin = {"Host": "localhost:8765", "Origin": "http://localhost:8765"}
    assert client.get("/api/books", headers=AUTH | same_origin).status_code == 200

    initial = client.get("/api/config", headers=AUTH).json()
    assert initial["key_sources"]["DEEPSEEK_API_KEY"] == "env"
    assert initial["translation_requires_key"]
    assert initial["theme"] == "academic-a5"
    response = client.patch("/api/config", headers=AUTH, json={
        "provider": "deepseek", "concurrency": 2, "typst_path": "typst", "theme": "editorial-b5",
        "api_key": SESSION_KEY, "ocr_api_key": OCR_KEY,
    })
    assert response.status_code == 200, response.text
    configured = client.get("/api/config", headers=AUTH)
    assert configured.json()["api_key_source"] == configured.json()["ocr_api_key_source"] == "session"
    assert configured.json()["concurrency"] == 2
    saved = config_path.read_text(encoding="utf-8")
    assert json.loads(saved)["typst_path"] == "typst"
    for secret in (ENV_KEY, SESSION_KEY, OCR_KEY):
        assert all(secret not in data for data in (json.dumps(initial), response.text, configured.text, saved))
    assert "api_key" not in saved

    restarted = create_app(workspace=workspace, config_path=config_path, session_token=TOKEN, environ={})
    with TestClient(restarted) as fresh:
        stored = fresh.get("/api/config", headers=AUTH).json()
        assert stored["concurrency"] == 2
        assert stored["theme"] == "editorial-b5"
        assert stored["api_key_source"] == stored["ocr_api_key_source"] == "unset"
        local = fresh.patch("/api/config", headers=AUTH, json={
            "provider": "ollama", "base_url": "http://localhost:1234/v1",
        }).json()
        assert local["api_key_source"] == "unset" and not local["translation_requires_key"]


def test_web_static_resources_and_cookie_bootstrap(workbench):
    client, _, _ = workbench
    denied = client.get("/?token=incorrect")
    assert denied.status_code == 403
    activated = client.get("/", params={"token": TOKEN})
    assert activated.status_code == 200, activated.text
    cookie = next(
        response.headers["set-cookie"]
        for response in [*activated.history, activated]
        if "set-cookie" in response.headers
    )
    assert "httponly" in cookie.lower() and "samesite=strict" in cookie.lower()
    assert client.get("/").status_code == client.get("/api/config").status_code == 200
    html = activated.text
    for label in (
        "建书与预算", "翻译与术语", "校样与出书", "SYSTEM CONFIG", "奇数页起章", "附中文译例版权页",
        "丛书词库", "挂载词库", "回写词库与记忆", "复用精确匹配译文",
    ):
        assert label in html
    for resource in ("styles.css", "app.js"):
        path = f"/static/{resource}"
        assert path in html
        asset = client.get(path)
        assert asset.status_code == 200 and len(asset.content) > 200
    css = client.get("/static/styles.css").text
    for token in ("tabular-nums", ".leak-highlight", "color-mix(", "prefers-reduced-motion"):
        assert token in css
    nav = re.search(r"#desktopNav, \.step-tab[^{}]*\{([^}]+)\}", css)[1]
    assert "white-space: nowrap" in nav and "flex-shrink: 0" in nav
    for token in ("[data-theme=\"dark\"] .preset-active", "--primary-foreground", "panelSettle", "pressSweep"):
        assert token in css
    script = client.get("/static/app.js").text
    assert "const AUDIT_PAGE_SIZE = 30" in script
    assert ".slice(start, start + AUDIT_PAGE_SIZE)" in script and "加载更多（剩余" in script
    assert "default_book_id" in script and "typbook-theme" in script
    assert 'accept=".pdf,.epub,.docx,.md,.markdown"' in html
    assert 'epub: "EPUB"' in script and "EPUB 原版电子书" in html
    assert "生成书前目录页" in html
    for theme, label in (
        ("academic-a5", "经典学术 A5"), ("editorial-b5", "现代人文 B5"),
        ("bilingual-spread", "左右双语对照"),
    ):
        assert f'value="{theme}"' in html and label in html
    for label in ("版式主题", "模拟版面", "真实 PDF 样张", "刷新样张", "上一页", "下一页"):
        assert label in html
    for label in ("规则校样", "译名一致性", "全书段落检索"):
        assert label in html
    for element in ("proofConsistency", "proofSearch", "proofRole", "proofStatus"):
        assert f'id="{element}"' in html
    for token in (
        "已锁漂移", "跨章分裂", "锁定并精准替换", "锁定并重排待译", "/consistency/unify",
        "scheduleProofSearch", "Ctrl+Enter 保存并下一条", "event.ctrlKey", "event.metaKey",
        'event.key === "Enter"', "event.altKey", '"ArrowDown"', '"ArrowUp"',
    ):
        assert token in script
    static = f"{html}\n{css}\n{script}"
    assert not re.search(r"[(（]\s*--toc\s*[)）]", static)
    assert not re.search(r"(?<![A-Za-z])[A-Za-z]:[\\/]|s[k]-[A-Za-z0-9]", static)
    assert not re.search(r"\b(?:mockBooks|mockAudits|demoBooks|demoData|Test Book|Sample Cartographer)\b", static)


def test_web_series_memory_authentication_and_cross_book_reuse(workbench, monkeypatch):
    client, workspace, _ = workbench
    source = "The archive preserves the original catalogue of the coastal survey."
    target = "档案馆保存着海岸调查的原始目录。"
    series = {"series": "coastal-surveys"}

    def post(path, body):
        response = client.post(path, headers=AUTH, json=body)
        assert response.is_success, response.text
        return response.json()

    def import_quote(name, suffix):
        file = workspace / name
        file.write_text(f"> {source}\n{suffix}", encoding="utf-8")
        result = post("/api/books/ingest", {"path": name})
        return "/api/books/" + result["book_id"]

    first, second = import_quote("first.md", ""), import_quote("second.md", "\n")
    assert first != second
    catalog = "/api/memory/series"
    assert client.get(catalog).status_code == 403
    for path, body in (
        (catalog, {"name": series["series"]}),
        (first + "/memory/push", series),
        (second + "/memory/pull", series),
        (second + "/memory/search", {**series, "query": source}),
    ):
        assert client.post(path, json=body).status_code == 403
    assert client.get(catalog, headers=AUTH).json()["series"] == []
    created = post(catalog, {"name": series["series"], "description": "海岸调查系列"})
    assert created["name"] == series["series"]

    post(first + "/glossary", {"term_src": "catalogue", "term_tgt": "目录", "approved": True})
    post(first + "/glossary", {"term_src": "archive", "term_tgt": "文库", "approved": True})
    post(first + "/glossary", {"term_src": "survey", "term_tgt": "调查", "approved": False})
    post(second + "/glossary", {"term_src": "archive", "term_tgt": "档案馆", "approved": True})
    paragraph, = client.get(first + "/paragraphs", headers=AUTH).json()["paragraphs"]
    edited = client.patch(
        first + "/paragraphs/" + paragraph["id"], headers=AUTH, json={"translation": target},
    )
    assert edited.is_success, edited.text
    pushed = post(first + "/memory/push", {**series, "include_tm": True})
    assert pushed == {"term_count": 2, "tm_count": 1}
    entry, = client.get(catalog, headers=AUTH).json()["series"]
    assert (entry["term_count"], entry["tm_count"]) == (2, 1)
    assert client.post(second + "/estimate", headers=AUTH, json={
        "series": "unknown-collection",
    }).status_code == 422
    assert post(second + "/memory/pull", series)["term_count"] == 1
    terms = client.get(second + "/glossary", headers=AUTH).json()["terms"]
    assert {t["term_src"]: t["term_tgt"] for t in terms if t["approved"]} == {
        "catalogue": "目录", "archive": "档案馆",
    }
    match, = post(second + "/memory/search", {**series, "query": source, "limit": 1})["matches"]
    assert match["exact"] and match["score"] == 1 and match["target_text"] == target
    assert client.post(second + "/memory/push", headers=AUTH, json={
        **series, "memory_db": "untrusted.db",
    }).status_code == 422

    book_id = second.rsplit("/", 1)[-1]
    with connect(workspace / ".typbook/books" / f"{book_id}.db") as db:
        repo = BookRepository(db)
        chapter, = repo.chapters(book_id)
        repo.save_chapter_title(chapter.id, "正文", previous_title=chapter.title_tgt)

    configured = client.patch("/api/config", headers=AUTH, json={"provider": "ollama"})
    assert configured.is_success and not configured.json()["fast_model"]
    options = {**series, "preset": "eco", "tm_reuse_exact": True}
    estimate, = post(second + "/estimate", options)["estimates"]
    assert estimate["requests"] == 0 and estimate["tm_reused_paragraphs"] == 1

    def unexpected_client(*args):
        raise AssertionError("Exact reuse should finish before creating a model client")

    monkeypatch.setattr(job_workers, "make_translation_client", unexpected_client)
    gated = post(second + "/translate", {**options, "require_approved_glossary": True})
    review = data_frames(client.get(f"/api/jobs/{gated['job_id']}/events", headers=AUTH))[-1]
    assert review["error"]["code"] == "glossary_unprepared"
    job = post(second + "/translate", {**options, "require_approved_glossary": False})
    events = client.get(f"/api/jobs/{job['job_id']}/events", headers=AUTH)
    report = data_frames(events)[-1]
    assert report["state"] == "succeeded", report
    assert report["tm_reused_paragraphs"] == 1 and report["progress"]["completed"] == 0
    saved, = client.get(second + "/paragraphs", headers=AUTH).json()["paragraphs"]
    assert saved["target_excerpt"] == target


def _catalog_db(path, book_id, title):
    path.parent.mkdir(parents=True, exist_ok=True)
    init_db(path)
    with connect(path) as db:
        BookRepository(db).create_book(BookRecord(id=book_id, title=title))
    return path.resolve()


def test_web_catalog_whitelist_default_index_and_single_db_invalidation(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    managed = _catalog_db(workspace / ".typbook/books/real.db", "shared", "Managed")
    external = _catalog_db(tmp_path / "outside.db", "shared", "Explicit")
    top = _catalog_db(workspace / "root.db", "root", "Workspace")
    for directory in (".pytest_cache", ".venv", "nested", ".typbook/books/archive"):
        _catalog_db(workspace / directory / "fake.db", directory, "Outside discovery scope")

    discovered, opened = [], []
    databases = book_catalog._databases
    open_catalog_db = book_catalog.connect

    def track_discovery(root):
        discovered.append(root)
        return databases(root)

    def track_connections(path, **kwargs):
        opened.append(path)
        return open_catalog_db(path, **kwargs)

    monkeypatch.setattr(book_catalog, "_databases", track_discovery)
    monkeypatch.setattr(book_catalog, "connect", track_connections)
    app = create_app(workspace, external, config_path=tmp_path / "prefs.json",
                     session_token=TOKEN, environ={})
    state = app.state.workbench
    with TestClient(app) as client:
        library = client.get("/api/books", headers=AUTH).json()
        assert library["default_book_id"] == library["books"][0]["id"] == "shared"
        assert [item["title"] for item in library["books"]] == ["Explicit", "Managed", "Workspace"]
        managed_id = library["books"][1]["id"]
        assert managed_id != "shared"
        assert discovered == [workspace] and opened == [external, managed, top]
        opened.clear()
        assert client.get("/api/books", headers=AUTH).json() == library
        assert not opened and discovered == [workspace]

        def no_file_access(path):
            pytest.fail(f"Indexed lookup unexpectedly checked {path}")

        with monkeypatch.context() as patch:
            patch.setattr(book_catalog, "_fingerprint", no_file_access)
            assert book_catalog.find_book(state, "shared")[0] == external
            assert book_catalog.find_book(state, managed_id)[0] == managed
            assert client.get(f"/api/books/{managed_id}/chapters", headers=AUTH).is_success
            assert client.get(f"/api/books/{managed_id}/status", headers=AUTH).is_success
        assert not opened

        path = f"/api/books/{managed_id}"
        response = client.patch(path, headers=AUTH, json={"title": "Revised"})
        assert response.is_success
        assert book_catalog.find_book(state, managed_id)[1].title == "Revised"
        books = client.get("/api/books", headers=AUTH).json()["books"]
        assert books[1]["id"] == managed_id and books[1]["title"] == "Revised"
        assert opened == [managed] and discovered == [workspace]

        added = _catalog_db(workspace / "new.db", "added", "Added later")
        opened.clear()
        assert len(client.get("/api/books", headers=AUTH).json()["books"]) == 3
        refreshed = client.get("/api/books?refresh=true", headers=AUTH).json()
        assert any(book["id"] == "added" for book in refreshed["books"])
        assert opened == [added] and discovered == [workspace, workspace]

        opened.clear()
        with connect(top) as db:
            BookRepository(db).update_book_metadata("root", title="Changed outside the UI")
            refreshed = client.get("/api/books", headers=AUTH).json()["books"]
            assert any(book["title"] == "Changed outside the UI" for book in refreshed)
            assert opened == [top]


@pytest.mark.parametrize("source_type", ["markdown", "native_pdf"])
def test_web_ingest_auto_skips_matter_and_persists_edited_metadata(workbench, source_type):
    client, workspace, _ = workbench
    matter = (
        ("Copyright Page", "All rights reserved. Reproduction requires written permission."),
        ("Contents", "The first chapter documents survey work along the eastern coast."),
        ("Half Title", "The Field Journal presents a record of regional expeditions."),
        ("Chapter 1", "Surveyors mapped the coastline with reference to tidal landmarks."),
        ("References", "M. River, Coastal Survey. Inland Archive Press, 1968."),
        ("Notes", "The field chart remained incomplete at the end of the campaign."),
        ("Index", "Coast, eastern bays and outer peninsula, pages 1 through 42."),
    )
    if source_type == "native_pdf":
        with pymupdf.open() as document:
            for title, paragraph in matter:
                page = document.new_page()
                page.insert_text((48, 100), title, fontname="hebo", fontsize=18)
                page.insert_text((48, 150), paragraph, fontsize=11)
            document.set_toc([[1, title, n] for n, (title, _) in enumerate(matter, 1)])
            upload_file = ("journal.pdf", document.tobytes(), "application/pdf")
    else:
        source = "\n".join(f"# {title}\n\n{paragraph}\n" for title, paragraph in matter)
        upload_file = ("journal.md", source.encode(), "text/markdown")

    def upload():
        response = client.post("/api/books/ingest", headers=AUTH, files={"file": upload_file})
        assert response.is_success, response.text
        return response.json()

    assert client.get("/api/books", headers=AUTH).json()["books"] == []
    imported = upload()
    assert imported["source_type"] == source_type
    assert imported["auto_skipped_count"] == 4
    book_id = imported["book_id"]
    assert client.get("/api/books", headers=AUTH).json()["books"] == [imported["book"]]
    url = f"/api/books/{book_id}"
    chapters = client.get(url + "/chapters", headers=AUTH).json()["chapters"]
    assert {ch["title_src"] for ch in chapters if ch["skipped"]} == {
        "Copyright Page", "Contents", "Half Title", "Index",
    }
    chapter, = [ch for ch in chapters if ch["title_src"] == "Chapter 1"]
    assert chapter["translatable_count"] > 0
    references, = [ch for ch in chapters if ch["title_src"] == "References"]
    assert references["reference_chapter"] and not references["skipped"]
    response = client.post(url + "/chapters/skip", headers=AUTH, json={"chapters": [1], "skipped": False})
    assert response.is_success and not response.json()["chapters"][0]["skipped"]
    assert upload()["auto_skipped_count"] == 0
    assert not client.get(url + "/chapters", headers=AUTH).json()["chapters"][0]["skipped"]

    response = client.patch(url, headers=AUTH, json={"title": "  Field Journal  ", "author": "M. River"})
    assert response.is_success, response.text
    assert response.json()["book"]["title"] == "Field Journal"
    assert client.patch(url, headers=AUTH, json={"title": " "}).status_code == 422
    with connect(workspace / ".typbook/books" / f"{book_id}.db", read_only=True) as db:
        saved = BookRepository(db).get_book(book_id)
        assert (saved.title, saved.author) == ("Field Journal", "M. River")


@pytest.fixture
def illustrated_book(workbench):
    client, _, _ = workbench
    pixels = bytes(channel for y in range(48) for x in range(90) for channel in (2 * x, 5 * y, 130))
    photo = pymupdf.Pixmap(pymupdf.csRGB, 90, 48, pixels, False)
    with pymupdf.open() as document:
        document.set_metadata({"title": "Coastal Survey", "author": "Sample Cartographer"})
        for index, title in enumerate(("Chapter 1. Estuary", "Chapter 2. Breakwater"), 1):
            page = document.new_page(width=460, height=680)
            page.insert_text((42, 70), title, fontsize=19, fontname="hebo")
            page.insert_text((42, 108), "The coastal survey was conducted in 1964.", fontsize=12)
            page.insert_text(
                (42, 130), f"Field team {index} recorded current directions from a moored boat.",
                fontsize=12,
            )
            if index == 1:
                page.insert_image(pymupdf.Rect(77, 160, 347, 304), pixmap=photo)
                page.insert_text((90, 325), "Figure 1. Estuary at low tide in 1964.", fontsize=10)
                page.insert_text((93, 388), "Table 1. Tide readings.", fontsize=10)
                draw_table(page)
        pdf = document.tobytes()
    response = client.post(
        "/api/books/ingest", headers=AUTH, files={"file": ("survey.pdf", pdf, "application/pdf")},
    )
    assert response.is_success, response.text
    result = response.json()
    assert result["source_type"] == "native_pdf"
    return f"/api/books/{result['book_id']}"


def draw_table(page):
    x, y, width, height = 91, 395, 56, 26
    for index in range(4):
        page.draw_line((x, y + index * height), (x + 3 * width, y + index * height), width=0.5)
        page.draw_line((x + index * width, y), (x + index * width, y + 3 * height), width=0.5)
    cells = (("Harbor", "Morning", "Night"), ("North", "45", "78"), ("South", "50", "81"))
    for row_index, row in enumerate(cells):
        for column, value in enumerate(row):
            page.insert_text((x + column * width + 4, y + row_index * height + 18), value, fontsize=9)


def data_frames(response):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return [json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: ")]


class FakeTranslator:
    def __init__(self, entered, release, *, block_title=True):
        self.entered = entered
        self.release = release
        self.block_title = block_title

    @staticmethod
    def translation(source):
        if source.startswith("Figure 1."):
            return "河口低潮照片。"
        if source.startswith("The coastal survey"):
            return "1964年测量了 estuary 的水流。"
        return "河口调查"

    def chat(self, messages, *, model):
        prompt = messages[-1].content
        if self.block_title or "<p id=" in prompt or "\n原文\n" in prompt:
            self.entered.set()
            assert self.release.wait(10), "The test never released the offline translation worker"
        if "输入单元格\n" in prompt:
            nodes = ET.fromstring("<grid>" + prompt.split("输入单元格\n", 1)[1] + "</grid>")
            for cell in nodes:
                cell.text = "测量"
        elif "<p id=" in prompt:
            nodes = ET.fromstring("<batch>" + prompt[prompt.index("<p id="):] + "</batch>")
            for paragraph in nodes:
                paragraph.text = self.translation(paragraph.text)
        else:
            source = prompt.split("\n原文\n", 1)[-1]
            return LLMResponse(self.translation(source), model, 20, 8, 12, 6)
        content = "\n".join(ET.tostring(node, encoding="unicode") for node in nodes)
        return LLMResponse(content, model, 20, 8, 12, 6)


def _epub_for_ingest(image):
    html_start = '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
    source = BytesIO()
    with ZipFile(source, "w") as book:
        book.writestr("mimetype", "application/epub+zip", compress_type=ZIP_STORED)
        book.writestr(
            "META-INF/container.xml",
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OPS/package.opf" media-type="application/oebps-package+xml"/>'
            '</rootfiles></container>',
        )
        book.writestr(
            "OPS/package.opf",
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="id">urn:example:survey</dc:identifier>'
            '<dc:title>Field Survey</dc:title><dc:creator>A. Reed</dc:creator><dc:language>fr</dc:language>'
            '<meta property="dcterms:modified">2020-01-01T00:00:00Z</meta></metadata>'
            '<manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="front" href="front.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="main" href="main.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="photo" href="images/coast.png" media-type="image/png"/></manifest>'
            '<spine><itemref idref="front"/><itemref idref="main"/></spine></package>',
        )
        book.writestr(
            "OPS/nav.xhtml", html_start + '<head><title>Contents</title></head><body><nav epub:type="toc"><ol>'
            '<li><a href="front.xhtml">Copyright Page</a></li><li><a href="main.xhtml">Chapter 1</a></li>'
            '</ol></nav></body></html>',
        )
        book.writestr(
            "OPS/front.xhtml", html_start + '<head><title>Copyright Page</title></head><body>'
            '<h1>Copyright Page</h1><p>All rights reserved.</p></body></html>',
        )
        book.writestr(
            "OPS/main.xhtml", html_start + '<head><title>Chapter 1</title></head><body>'
            '<h1>Chapter 1</h1><p>The coastal survey was conducted in 1964.</p>'
            '<figure><img src="images/coast.png" alt="Coast"/>'
            '<figcaption>Figure 1. Estuary at low tide.</figcaption></figure></body></html>',
        )
        book.writestr("OPS/images/coast.png", image)
    return source.getvalue()


def test_language_preferences_and_separate_web_editions(workbench):
    client, workspace, config_path = workbench
    response = client.patch("/api/config", headers=AUTH, json={"source_lang": "RU-ru", "target_lang": "zh-HK"})
    assert response.is_success, response.text
    prefs = json.loads(config_path.read_text(encoding="utf-8"))
    assert (prefs["source_language"], prefs["target_language"]) == ("ru", "zh-Hant")
    source = workspace / "study.md"
    source.write_text("# 史料\n\n資料彙編。", encoding="utf-8")
    imported = client.post("/api/books/ingest", headers=AUTH, json={"path": source.name})
    assert imported.is_success, imported.text
    first = imported.json()["book"]
    assert (first["source_language"], first["target_language"]) == ("ru", "zh-Hant")
    reverse = client.post(
        "/api/books/ingest", headers=AUTH, files={"file": (source.name, source.read_bytes())},
        data={"source_language": "zh-TW", "target_language": "En"},
    )
    assert reverse.is_success, reverse.text
    second = reverse.json()["book"]
    assert second["id"] != first["id"]
    assert (second["source_language"], second["target_language"]) == ("zh-Hant", "en")
    books = client.get("/api/books", headers=AUTH).json()["books"]
    assert {book["id"] for book in books} == {first["id"], second["id"]}
    resumed = client.post("/api/books/ingest", headers=AUTH, json={
        "path": source.name, "source_lang": "zh-HK", "target_lang": "en-US",
    })
    assert resumed.is_success and resumed.json()["book_id"] == second["id"]


@pytest.mark.parametrize("source_mode", ["upload", "local"])
def test_web_ingests_epub_with_assets_and_translates_offline(workbench, monkeypatch, source_mode):
    client, workspace, _ = workbench
    photo = pymupdf.Pixmap(pymupdf.csRGB, 80, 48, bytes((20, 60, 120)) * 80 * 48, False)
    image = photo.tobytes("png")
    epub = _epub_for_ingest(image)
    name = "survey.EPUB"
    if source_mode == "upload":
        response = client.post(
            "/api/books/ingest", headers=AUTH, files={"file": (name, epub, "application/epub+zip")},
        )
        expected_language = "fr"
    else:
        (workspace / name).write_bytes(epub)
        response = client.post(
            "/api/books/ingest", headers=AUTH, json={"path": name, "source_language": "de"},
        )
        expected_language = "de"
    assert response.is_success, response.text
    imported = response.json()
    assert imported["source_type"] == "epub" and imported["auto_skipped_count"] == 1
    summary = imported["book"]
    assert summary["title"] == "Field Survey" and summary["author"] == "A. Reed"
    assert summary["source_language"] == expected_language
    assert summary["assets_count"] == summary["figures"] == 1
    book_id = imported["book_id"]
    book_url = f"/api/books/{book_id}"
    front, main = client.get(book_url + "/chapters", headers=AUTH).json()["chapters"]
    assert front["title_src"] == "Copyright Page" and front["skipped"]
    assert main["title_src"] == "Chapter 1" and not main["skipped"]
    figures = client.get(book_url + "/paragraphs", headers=AUTH, params={"role": "figure"}).json()
    figure, = figures["paragraphs"]
    assert figure["source_excerpt"] == "Figure 1. Estuary at low tide."
    assert figure["asset_sha256"] == sha256(image).hexdigest()
    asset = client.get(f"{book_url}/assets/{figure['asset_sha256']}", headers=AUTH)
    assert asset.is_success and asset.headers["content-type"] == "image/png"
    assert asset.content == image

    entered, release = Event(), Event()
    release.set()
    fake = FakeTranslator(entered, release)
    monkeypatch.setattr(job_workers, "make_translation_client", lambda *args: nullcontext(fake))
    job = client.post(book_url + "/translate", headers=AUTH, json={"preset": "eco"})
    assert job.is_success, job.text
    job_url = f"/api/jobs/{job.json()['job_id']}"
    events = data_frames(client.get(job_url + "/events", params={"token": TOKEN}))
    assert events[-1]["state"] == "succeeded", events[-1]
    translated = client.get(f"{book_url}/paragraphs/{figure['id']}", headers=AUTH).json()
    assert translated["translation"] == "河口低潮照片。"


def test_web_native_assets_budget_translation_and_proof(workbench, illustrated_book, monkeypatch):
    client, _, _ = workbench
    book_url = illustrated_book

    def get(suffix):
        response = client.get(book_url + suffix, headers=AUTH)
        assert response.is_success, response.text
        return response.json()

    def post(suffix, payload):
        response = client.post(book_url + suffix, headers=AUTH, json=payload)
        assert response.is_success, response.text
        return response.json()

    library, = client.get("/api/books", headers=AUTH).json()["books"]
    assert library["title"] == "Coastal Survey" and library["author"] == "Sample Cartographer"
    chapters = get("/chapters")
    assert (chapters["assets"]["figures"], chapters["assets"]["tables"]) == (1, 1)
    first, second = chapters["chapters"]
    assert first["figure"] == first["table"] == 1 and first["para_ids"]
    rows = get(f"/paragraphs?chapter={first['seq_index']}")["paragraphs"]
    figure, = (row for row in rows if row["role"] == "figure")
    table, = (row for row in rows if row["role"] == "table")
    body, = (row for row in rows if row["role"] == "body")

    image_url = f"{book_url}/assets/{figure['asset_sha256']}"
    assert client.get(image_url).status_code == 403
    asset = client.get(image_url, params={"token": TOKEN})
    assert asset.status_code == 200
    assert asset.headers["content-type"] in {"image/jpeg", "image/png"}
    assert asset.headers["cache-control"] == "private, max-age=3600"
    assert sha256(asset.content).hexdigest() == figure["asset_sha256"]
    assert pymupdf.Pixmap(asset.content).width > 0
    assert client.get(f"{book_url}/assets/{'0' * 64}", headers=AUTH).status_code == 404

    initial_budget = post("/estimate", {"preset": "eco"})
    assert initial_budget["offline"]
    skipped = post("/chapters/skip", {"chapters": [second["seq_index"]], "skipped": True})
    assert skipped["chapters"][1]["skipped"]
    reduced_budget = post("/estimate", {"preset": "eco"})
    assert 0 < float(reduced_budget["estimates"][0]["cost_usd"]) < float(
        initial_budget["estimates"][0]["cost_usd"]
    )
    presets = post("/estimate", {})
    assert {entry["preset"] for entry in presets["estimates"]} == {"eco", "balanced", "literary"}
    unpriced = post("/estimate", {"preset": "eco", "fast_model": "offline-model"})
    assert unpriced["unpriced_models"] == ["offline-model"]

    term = post("/glossary", {"term_src": "breakwater", "term_tgt": "堤坝"})
    revised = client.patch(
        f"{book_url}/glossary/{term['id']}", headers=AUTH, json={"term_tgt": "防波堤"},
    )
    assert revised.is_success and revised.json()["term_tgt"] == "防波堤"
    assert post("/glossary/approve-all", {})["approved_count"] == 1
    assert get("/glossary")["terms"][0]["approved"]

    entered, release = Event(), Event()
    monkeypatch.setattr(
        job_workers, "make_translation_client", lambda *args: nullcontext(FakeTranslator(entered, release)),
    )
    job = post("/translate", {"preset": "eco", "concurrency": 2})
    job_url = f"/api/jobs/{job['job_id']}"
    try:
        assert entered.wait(10)
        running = client.get(job_url, headers=AUTH).json()
        assert running["state"] == "running"
        assert [lane["id"] for lane in running["lanes"]] == ["W1", "W2"]
        assert any(lane["active"] for lane in running["lanes"])
        assert client.post(book_url + "/translate", headers=AUTH, json={"preset": "eco"}).status_code == 409
    finally:
        release.set()
    events = data_frames(client.get(job_url + "/events", params={"token": TOKEN}))
    assert events[-1]["state"] == "succeeded", events[-1]
    finished = client.get(job_url, headers=AUTH).json()
    assert finished["progress"]["completed"] == finished["progress"]["total"] > 0
    assert finished["cache_hit_rate"] == pytest.approx(0.4)
    assert float(finished["cost_usd"]) > 0
    assert get("/status")["translated_count"] >= 3

    report = get("/audit")
    leak = "untranslated_or_english_leak"
    mismatch = "number_year_mismatch"
    assert {issue["paragraph_id"] for issue in report["by_code"][leak]} == {body["id"]}
    assert {issue["paragraph_id"] for issue in report["by_code"][mismatch]} == {figure["id"]}
    assert report["by_code"][mismatch][0]["asset_sha256"] == figure["asset_sha256"]

    figure_url = f"/paragraphs/{figure['id']}"
    edited = client.patch(book_url + figure_url, headers=AUTH, json={"translation": "改订河口低潮图。"})
    assert edited.is_success, edited.text
    assert get(figure_url)["text_final"] == "改订河口低潮图。"
    table_url = f"/paragraphs/{table['id']}"
    table_patch = {
        "caption": "潮汐读数", "headers": ["港口", "清晨", "夜间"],
        "rows": [["北部", "45", "78"], ["南部", "50", "81"]],
    }
    table_edit = client.patch(book_url + table_url, headers=AUTH, json={"table": table_patch})
    assert table_edit.is_success, table_edit.text
    assert json.loads(get(table_url)["meta_json"])["translated"] == table_patch
    assert post("/requeue", {"codes": [leak]})["paragraph_ids"] == [body["id"]]
    assert get(f"/paragraphs/{body['id']}")["status"] == "pending"
    assert get(figure_url)["text_final"] == "改订河口低潮图。"

    epub = post("/render", {"format": "epub", "allow_partial": True, "toc": True})
    download = client.get(epub["download_url"], headers=AUTH)
    assert download.is_success, download.text
    with ZipFile(BytesIO(download.content)) as archive:
        first_file = archive.infolist()[0]
        assert first_file.filename == "mimetype" and first_file.compress_type == ZIP_STORED
        assert archive.read("mimetype") == b"application/epub+zip"
        documents = [name for name in archive.namelist() if name.endswith((".xhtml", ".xml", ".opf"))]
        assert len(documents) >= 4
        for name in documents:
            ET.fromstring(archive.read(name))
        assert any(name.endswith((".jpg", ".png", ".jpeg")) for name in archive.namelist())

    typst = post("/render", {"format": "typst", "allow_partial": True})
    download = client.get(typst["download_url"], headers=AUTH)
    assert download.is_success, download.text
    with ZipFile(BytesIO(download.content)) as archive:
        sources = [name for name in archive.namelist() if name.endswith(".typ")]
        assert len(sources) >= 2
        assert any("改订河口低潮图" in archive.read(name).decode() for name in sources)


@pytest.mark.parametrize(
    ("format", "options", "expected"),
    [
        ("pdf", {"recto": True, "colophon": True}, (True, True, "editorial-b5")),
        ("epub", {"colophon": True, "theme": "bilingual-spread"}, (False, True, "bilingual-spread")),
        ("pdf", {}, (False, False, "editorial-b5")),
    ],
)
def test_web_export_passes_layout_options(
    workbench, illustrated_book, monkeypatch, format, options, expected,
):
    client, _, _ = workbench
    rendered = []
    assert client.patch("/api/config", headers=AUTH, json={"theme": "editorial-b5"}).is_success

    def render(self, repository, book_id, output, *, recto, colophon, theme, **kwargs):
        rendered.append((recto, colophon, theme))
        output.write_bytes(b"rendered book")
        return RenderResult(output, ())

    monkeypatch.setattr(book_export.TypstRenderer, "render", render)
    response = client.post(
        illustrated_book + "/render", headers=AUTH, json={"format": format, **options},
    )
    assert response.is_success, response.text
    assert rendered == [expected]


def test_web_cancel_saves_inflight_translation(workbench, illustrated_book, monkeypatch):
    client, _, _ = workbench
    entered, release = Event(), Event()
    translator = FakeTranslator(entered, release, block_title=False)
    monkeypatch.setattr(job_workers, "make_translation_client", lambda *args: nullcontext(translator))
    response = client.post(
        illustrated_book + "/translate", headers=AUTH, json={"preset": "eco", "concurrency": 1},
    )
    assert response.status_code == 202, response.text
    url = f"/api/jobs/{response.json()['job_id']}"
    try:
        assert entered.wait(10)
        cancelled = client.post(url + "/cancel", headers=AUTH)
        assert cancelled.is_success and cancelled.json()["cancel_requested"]
    finally:
        release.set()
    result = data_frames(client.get(url + "/events", headers=AUTH))[-1]
    assert result["state"] == "cancelled" and result["progress"]["completed"] > 0
    assert not any(lane["active"] for lane in result["lanes"])
    status = client.get(illustrated_book + "/status", headers=AUTH).json()
    assert status["translated_count"] > 0 and status["counts"]["pending"] > 0


def test_web_auth_failure_summary_omits_provider_detail(workbench, illustrated_book, monkeypatch):
    client, _, _ = workbench

    class Rejected:
        def chat(self, messages, *, model):
            raise FatalLLMError(401, "https://provider.example/v1", f"Rejected {ENV_KEY}")

    monkeypatch.setattr(job_workers, "make_translation_client", lambda *args: nullcontext(Rejected()))
    response = client.post(illustrated_book + "/translate", headers=AUTH, json={"preset": "eco"})
    assert response.status_code == 202, response.text
    events = client.get(f"/api/jobs/{response.json()['job_id']}/events", headers=AUTH)
    state = data_frames(events)[-1]
    assert state["state"] == "failed" and state["error"]["status"] == 401
    assert ENV_KEY not in events.text and "provider.example" not in events.text


def test_web_prep_exposes_candidates_before_approval_gated_translation(
    workbench, illustrated_book, monkeypatch,
):
    client, _, _ = workbench
    prompts = []

    class PreparatoryModel:
        def chat(self, messages, *, model):
            prompts.append(messages[-1].content)
            payload = {
                "translated_title": "海岸调查",
                "profile": {"genre": "field survey"},
                "terms": [{"term_src": "estuary", "term_tgt": "河口"}],
            }
            return LLMResponse(json.dumps(payload), model, 20, 0, 20, 6)

    monkeypatch.setattr(job_workers, "make_translation_client", lambda *args: PreparatoryModel())

    def complete(action, options):
        response = client.post(illustrated_book + action, headers=AUTH, json=options)
        assert response.status_code == 202, response.text
        return data_frames(client.get(f"/api/jobs/{response.json()['job_id']}/events", headers=AUTH))[-1]

    prepared = complete("/prep", {})
    assert prepared["state"] == "succeeded" and len(prompts) == 1
    status = client.get(illustrated_book + "/status", headers=AUTH).json()
    assert status["prepared"] and status["translated_count"] == 0
    term, = client.get(illustrated_book + "/glossary", headers=AUTH).json()["terms"]
    assert term["term_tgt"] == "河口" and not term["approved"]
    gated = complete("/translate", {"preset": "balanced", "require_approved_glossary": True})
    assert gated["state"] == "failed" and gated["error"]["code"] == "glossary_unapproved"
    assert len(prompts) == 1


def test_web_scanned_pdf_promotes_to_ocr_book(workbench, monkeypatch):
    client, _, _ = workbench

    class OfflineOCR:
        def recognize(self, jpeg):
            assert jpeg.startswith(b"\xff\xd8")
            return OCRPageResult("# Reading rooms\n\nThe archive reopens on Tuesdays.", "offline-ocr", 12, 4)

    monkeypatch.setattr(job_workers, "make_ocr_client", lambda *args: nullcontext(OfflineOCR()))
    pixels = bytes((60, 100, 150)) * 16
    bitmap = pymupdf.Pixmap(pymupdf.csRGB, 4, 4, pixels, False)
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_image(page.rect, pixmap=bitmap, keep_proportion=False)
        response = client.post(
            "/api/books/ingest", headers=AUTH,
            files={"file": ("archive.pdf", document.tobytes(), "application/pdf")},
        )
    assert response.is_success, response.text
    scan = response.json()
    assert scan["source_type"] == "scanned_pdf" and scan["ocr_suggestion"]["pages"] == [1, 1]
    # Job completion must invalidate the summary even if the file signature is unchanged.
    monkeypatch.setattr(book_catalog, "_fingerprint", lambda path: path)
    assert client.get("/api/books", headers=AUTH).json()["books"][0]["source_type"] == "scanned_pdf"
    url = f"/api/books/{scan['book_id']}"
    started = client.post(url + "/ocr", headers=AUTH, json={"pages": [1, 1]})
    assert started.status_code == 202, started.text
    result = client.get(f"/api/jobs/{started.json()['job_id']}/events", headers=AUTH)
    state = data_frames(result)[-1]
    assert state["state"] == "succeeded", state
    chapters = client.get(url + "/chapters", headers=AUTH).json()
    assert chapters["book"]["source_type"] == "ocr" and chapters["chapters"][0]["paragraph_count"] > 0
    assert client.get("/api/books", headers=AUTH).json()["books"][0]["source_type"] == "ocr"


def test_web_workspace_paths_existing_database_and_protected_markdown(workbench, tmp_path, db_path, book):
    client, workspace, config_path = workbench
    (tmp_path / "outside.md").write_text("Outside the workspace.", encoding="utf-8")
    response = client.post("/api/books/ingest", headers=AUTH, json={"path": "../outside.md"})
    assert response.status_code in {400, 403}

    (workspace / "notebook.md").write_text(
        "# Field notes\n\nDawn falls  \nThe road bends  \nLights fade\n\n"
        "> [!NOTE] Read the margin.\n\n$$\ny = x^2\n$$\n",
        encoding="utf-8",
    )
    response = client.post("/api/books/ingest", headers=AUTH, json={"path": "notebook.md"})
    assert response.is_success, response.text
    result = response.json()
    assert result["source_type"] == "markdown"
    assets = result["book"]["assets"]
    assert (assets["verses"], assets["verbatims"], assets["callouts"]) == (1, 1, 1)
    url = f"/api/books/{result['book_id']}/paragraphs"
    rows = client.get(url, headers=AUTH).json()["paragraphs"]
    verse, = (row for row in rows if row["role"] == "verse")
    paragraph_url = url + f"/{verse['id']}"
    detail = client.get(paragraph_url, headers=AUTH).json()
    assert detail["source_text"].splitlines() == ["Dawn falls", "The road bends", "Lights fade"]
    corrected = "晨曦降临\n道路转弯\n灯光暗去"
    response = client.patch(paragraph_url, headers=AUTH, json={"translation": corrected})
    assert response.is_success and response.json()["text_final"] == corrected

    reopened = create_app(
        workspace=workspace, db=db_path, config_path=config_path, session_token=TOKEN, environ={},
    )
    with TestClient(reopened) as other:
        library = other.get("/api/books", headers=AUTH).json()["books"]
        assert {entry["title"] for entry in library} == {result["book"]["title"], book.title}


def test_ui_help_and_missing_extra_do_not_eagerly_import_web(monkeypatch):
    original_import = builtins.__import__

    def missing_extra(name, *args, **kwargs):
        if name == "uvicorn":
            raise ModuleNotFoundError("No module named 'uvicorn'", name="uvicorn")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_extra)
    monkeypatch.delitem(sys.modules, "typbook.web.server", raising=False)
    result = CliRunner().invoke(cli, ["ui", "--help"])
    assert result.exit_code == 0, result.output
    for option in ("--host", "--port", "--workspace", "--db", "--no-browser"):
        assert option in result.output
    assert "typbook.web.server" not in sys.modules

    result = CliRunner().invoke(cli, ["ui", "--no-browser"])
    assert result.exit_code != 0
    assert 'pip install "typbook[ui]"' in result.output and "uv sync --extra ui" in result.output


def test_ui_cli_forwards_startup_options_and_rejects_nonlocal_hosts(tmp_path, db_path, monkeypatch):
    from typbook.web import server

    launches = []

    def fake_serve(**options):
        launches.append(options)
        options["announce"]("Workbench ready")

    monkeypatch.setattr(server, "serve", fake_serve)
    runner = CliRunner()
    rejected = runner.invoke(cli, ["ui", "--host", "0.0.0.0"])
    assert rejected.exit_code != 0 and not launches

    result = runner.invoke(cli, [
        "ui", "--host", "localhost", "--port", "8123",
        "--workspace", str(tmp_path), "--db", str(db_path), "--no-browser",
    ])
    assert result.exit_code == 0 and "Workbench ready" in result.output
    options, = launches
    assert options["host"] == "localhost" and options["port"] == 8123
    assert options["workspace"] == tmp_path and options["db"] == db_path
    assert not options["open_browser"]
