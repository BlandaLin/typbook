"""Exercise the three export layouts and session-bound PNG previews offline."""

import re
import subprocess
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from typbook.cli.main import app as cli
from typbook.domain.errors import RenderError
from typbook.domain.models import ParagraphRecord
from typbook.renderer.base import RenderResult, RenderTheme
from typbook.renderer.typst_compiler import find_compiler, resolve_font_paths
from typbook.renderer.typst_renderer import TypstRenderer
from typbook.web import book_preview
from typbook.web.app import create_app

NS = {"x": "http://www.w3.org/1999/xhtml"}
TOKEN = "preview-test-session"
AUTH = {"X-Typbook-Token": TOKEN}


@pytest.fixture
def parallel_book(repo, book):
    repo.update_translation("p1", "河水向东流。", "drafted")
    repo.add_paragraphs([
        ParagraphRecord(
            chapter_id="c1", position=3, role="heading_2", source_text="The banks",
            text_final="两岸", status="drafted",
        ),
        ParagraphRecord(
            chapter_id="c1", position=4, role="endnote", source_text="1. The river is tidal.",
            text_final="1. 河水受潮汐影响。", status="drafted",
        ),
    ])
    return book


@pytest.mark.parametrize("theme", list(RenderTheme))
def test_themes_in_typst_source_and_epub_xhtml(repo, parallel_book, tmp_path, theme):
    renderer = TypstRenderer()
    source = tmp_path / "edition.typ"
    epub = tmp_path / "edition.epub"
    options = {"theme": theme.value, "mode": "bilingual", "allow_partial": True}
    renderer.render(repo, parallel_book.id, source, format="typst", **options)
    renderer.render(repo, parallel_book.id, epub, format="epub", **options)

    markup = source.read_text(encoding="utf-8")
    assert f'theme: "{theme.value}"' in markup
    assert "#bilingual-pair[A river ran east.][河水向东流。]" in markup
    template = (tmp_path / "zh-book-v1.typ").read_text(encoding="utf-8")
    assert 'theme: "academic-a5"' in template
    assert all(f'"{paper}"' in template for paper in ("a5", "iso-b5"))
    assert re.search(
        r"grid\(\s*columns:\s*\(0\.92fr, 1\.08fr\),\s*column-gutter:\s*1\.4em",
        template,
    )
    assert "9.5pt" in template and "11pt" in template

    with ZipFile(epub) as archive:
        documents = {
            name: ET.fromstring(archive.read(name))
            for name in archive.namelist() if name.endswith((".xhtml", ".xml", ".opf"))
        }
        css = archive.read("OEBPS/styles/book.css").decode()
    for name, document in documents.items():
        if name.endswith(".xhtml"):
            body = document.find("./x:body", NS)
            assert f"theme-{theme.value}" in body.get("class", "").split()
    assert ".theme-editorial-b5" in css and ".theme-bilingual-spread .bilingual-pair" in css
    assert re.search(r"@media[^{}]*\{[^}]*\.bilingual-pair\s*\{[^}]*display:\s*grid", css)

    chapter = documents["OEBPS/text/ch001.xhtml"]
    body = chapter.find("x:body", NS)
    pairs = body.findall('.//x:div[@class="bilingual-pair"]', NS)
    if theme == RenderTheme.BILINGUAL_SPREAD:
        pair, = pairs
        assert ["".join(node.itertext()) for node in pair] == ["A river ran east.", "河水向东流。"]
        assert pair[0].get("lang") == "en"
        assert body.find("x:h2", NS) is not None
        assert body.find('x:section[@class="footnotes"]', NS) is not None
    else:
        assert not pairs


def test_local_typst_compiles_b5_as_parallel_columns(repo, parallel_book, tmp_path):
    try:
        compiler = find_compiler()
        fonts = resolve_font_paths()
    except RenderError as error:
        pytest.skip(str(error))
    command = [str(compiler), "fonts"]
    for directory in fonts:
        command.extend(("--font-path", str(directory)))
    families = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", check=True,
                              timeout=30).stdout.splitlines()
    required = {"Source Han Serif SC", "Source Han Sans SC", "Noto Serif CJK SC", "Noto Sans CJK SC"}
    if not required.issubset(families):
        pytest.skip("Typst proof fonts unavailable")

    renderer = TypstRenderer()
    for theme in (RenderTheme.EDITORIAL_B5, RenderTheme.BILINGUAL_SPREAD):
        output = tmp_path / f"{theme}.pdf"
        result = renderer.render(
            repo, parallel_book.id, output, theme=theme, mode="bilingual",
            typst=compiler, font_paths=fonts, allow_partial=True,
        )
        assert result.diagnostics == ()
        with fitz.open(output) as edition:
            chapter = edition[1]
            assert chapter.rect.width == pytest.approx(176 * 72 / 25.4, abs=0.02)
            assert chapter.rect.height == pytest.approx(250 * 72 / 25.4, abs=0.02)
            original, = chapter.search_for("A river ran east.")
            translation, = chapter.search_for("河水向东流。")
            if theme == RenderTheme.BILINGUAL_SPREAD:
                assert original.x1 < translation.x0 and abs(original.y0 - translation.y0) < 5
            else:
                assert original.y1 < translation.y0


@pytest.mark.parametrize("theme", ["editorial-b5", "bilingual-spread"])
@pytest.mark.parametrize(("format", "suffix"), [("typst", "typ"), ("epub", "epub")])
def test_cli_exposes_themes(db_path, parallel_book, tmp_path, theme, format, suffix):
    output = tmp_path / f"edition.{suffix}"
    result = CliRunner().invoke(cli, [
        "render", str(db_path), "--book", parallel_book.id, "--format", format,
        "--theme", theme, "--allow-partial", "--output", str(output),
    ])
    assert result.exit_code == 0, result.output + repr(result.exception)
    if format == "typst":
        assert f'theme: "{theme}"' in output.read_text(encoding="utf-8")
    else:
        with ZipFile(output) as archive:
            chapter = ET.fromstring(archive.read("OEBPS/text/ch001.xhtml"))
        assert f"theme-{theme}" in chapter.find("x:body", NS).get("class", "").split()


@pytest.fixture
def preview_client(tmp_path, db_path, repo, book):
    repo.set_chapter_skipped(book.id, [1])
    app = create_app(
        tmp_path, db_path, config_path=tmp_path / "preferences.json",
        session_token=TOKEN, environ={},
    )
    with TestClient(app) as client:
        yield client, f"/api/books/{book.id}/preview"


def test_preview_rasterizes_pdf_and_protects_pngs(preview_client, tmp_path, monkeypatch):
    client, url = preview_client
    compiler = tmp_path / "typst.exe"
    compiler.touch()
    monkeypatch.setattr(book_preview.shutil, "which", lambda name: str(compiler))
    renders = []

    def render(self, repository, book_id, output, **options):
        renders.append(options)
        with fitz.open() as pdf:
            for label in ("Original text", "Translated page"):
                page = pdf.new_page(width=200, height=300)
                page.insert_text((24, 48), label)
            pdf.save(output)
        return RenderResult(output, ("Local font substitution",))

    monkeypatch.setattr(book_preview.TypstRenderer, "render", render)
    assert client.post(url).status_code == 403
    assert client.post(url, headers=AUTH | {"Origin": "https://example.invalid"}).status_code == 403
    response = client.post(url, headers=AUTH, json={"theme": "bilingual-spread", "mode": "bilingual"})
    assert response.status_code == 200, response.text
    proof = response.json()
    assert (proof["status"], proof["theme"], proof["mode"], proof["total_pages"]) == (
        "ok", "bilingual-spread", "bilingual", 2,
    )
    assert proof["diagnostics"] == ["Local font substitution"]
    render_options, = renders
    assert render_options["theme"] == "bilingual-spread"
    assert render_options["mode"] == "bilingual"
    assert render_options["typst"] == compiler
    assert list(render_options["chapter_seq_indices"]) == [2]
    assert render_options["strict_fonts"] is False and render_options["allow_partial"] is True

    base = f'/api/previews/{proof["preview_id"]}'
    assert [(page["page"], page["url"]) for page in proof["pages"]] == [(1, base + "/1"), (2, base + "/2")]
    assert client.get(base + "/1").status_code == 403
    for page in proof["pages"]:
        png = client.get(page["url"], headers=AUTH)
        assert png.status_code == 200
        assert png.headers["content-type"] == "image/png"
        assert png.headers["cache-control"] == "private, max-age=300"
        assert png.content.startswith(b"\x89PNG")
        pixmap = fitz.Pixmap(png.content)
        assert (pixmap.width, pixmap.height) == (page["width"], page["height"])
    for page in (0, 3):
        assert client.get(f"{base}/{page}", headers=AUTH).status_code == 404
    assert client.get("/", params={"token": TOKEN}).is_success
    assert client.get(base + "/1").is_success

    for _ in range(6):
        next_proof = client.post(url, headers=AUTH, json={"max_pages": 0, "dpi": 0}).json()
        assert next_proof["status"] == "ok" and next_proof["total_pages"] == 2
        page, = next_proof["pages"]
        assert (page["width"], page["height"]) == (200, 300)
    assert client.get(base + "/1", headers=AUTH).status_code == 404
    assert client.get(page["url"]).is_success


def test_preview_request_options_override_preferences(preview_client, tmp_path, monkeypatch):
    client, url = preview_client
    preferred = tmp_path / "typst-preferred.exe"
    explicit = tmp_path / "typst-requested.exe"
    for path in (preferred, explicit):
        path.touch(mode=0o755)
    assert client.patch("/api/config", headers=AUTH, json={
        "theme": "editorial-b5", "typst_path": str(preferred), "toc": True, "latin_font": "Local Serif",
    }).is_success
    renders = []

    def render(self, repository, book_id, output, **options):
        renders.append(options)
        with fitz.open() as pdf:
            for _ in range(7):
                pdf.new_page(width=72, height=144)
            pdf.save(output)
        return RenderResult(output, ())

    monkeypatch.setattr(book_preview.TypstRenderer, "render", render)
    response = client.post(url, headers=AUTH, json={
        "chapters": [2], "typst_path": str(explicit), "toc": False, "latin_font": "Requested Serif",
        "recto": True, "colophon": True, "allow_partial": False, "font_paths": [str(tmp_path)],
        "max_pages": 20, "dpi": 400, "cover_style": "illustrated", "cover_image": "art.png",
        "series_name": "River Studies", "translator": "Editorial Team", "subtitle": "Field Atlas",
    })
    assert response.is_success, response.text
    proof = response.json()
    assert proof["theme"] == "editorial-b5"
    assert proof["total_pages"] == 7 and len(proof["pages"]) == 6
    assert (proof["pages"][0]["width"], proof["pages"][0]["height"]) == (220, 440)
    options, = renders
    assert options["typst"] == explicit and options["theme"] == "editorial-b5"
    assert options["show_toc"] is False and options["latin_font"] == "Requested Serif"
    assert options["recto"] and options["colophon"] and not options["allow_partial"]
    assert options["cover_style"] == "illustrated" and options["cover_image"] == tmp_path / "art.png"
    assert (options["series_name"], options["translator"], options["subtitle"]) == (
        "River Studies", "Editorial Team", "Field Atlas",
    )
    assert list(options["font_paths"]) == [str(tmp_path)]
    assert list(options["chapter_seq_indices"]) == [2]


def test_preview_unavailable_without_local_typst(preview_client, monkeypatch):
    client, url = preview_client
    monkeypatch.setattr(book_preview.shutil, "which", lambda name: None)
    response = client.post(url, headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {
        "status": "unavailable",
        "reason": "typst_not_found",
        "message": "未探测到本机 Typst 编译器，可先使用右侧模拟版面或直接导出 EPUB 3 / Markdown。",
    }
