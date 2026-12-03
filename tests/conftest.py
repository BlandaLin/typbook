import os

import pytest

# Keep Rich/Typer CLI output free of ANSI escapes in CI runners (e.g. GitHub Actions).
os.environ.setdefault("_TYPER_FORCE_DISABLE_TERMINAL", "1")
os.environ.setdefault("NO_COLOR", "1")
for _color_var in ("FORCE_COLOR", "PY_COLORS", "CLICOLOR_FORCE"):
    os.environ.pop(_color_var, None)

from typbook.domain.models import BookProfile, BookRecord, ChapterRecord, ParagraphRecord
from typbook.storage.db import connect, init_db
from typbook.storage.repository import BookRepository


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "book.db"
    init_db(path)
    return path


@pytest.fixture
def repo(db_path):
    with connect(db_path) as db:
        yield BookRepository(db)


@pytest.fixture
def book(repo):
    book = BookRecord(id="b", title="Test Book", brief_prepared=True, profile=BookProfile(genre="history"))
    repo.create_book(book)
    repo.add_chapters(
        [
            ChapterRecord(id="c1", book_id="b", position=1, summary="First section."),
            ChapterRecord(id="c2", book_id="b", position=2, summary="Next section."),
        ]
    )
    repo.add_paragraphs(
        [
            ParagraphRecord(id="p1", chapter_id="c1", position=1, source_text="A river ran east."),
            ParagraphRecord(id="p2", chapter_id="c1", position=2, source_text="The rain stopped."),
            ParagraphRecord(
                id="p3", chapter_id="c2", position=1, source_text="They left the city."
            ),
        ]
    )
    return book


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """Block network clients and credential lookup throughout the test suite."""
    import os
    import socket
    from threading import local

    for setting in ("API_KEY", "BASE_URL", "MODEL", "PROVIDER", "REASONING"):
        monkeypatch.delenv(f"TYPBOOK_POLISH_{setting}", raising=False)

    def forbidden(*args, **kwargs):
        raise AssertionError("Tests must use an offline transport")

    original_socketpair = socket.socketpair
    original_connect = socket.socket.connect
    pair_context = local()

    def socketpair(*args, **kwargs):
        # Windows asyncio builds its internal wakeup pipe from an ephemeral loopback pair.
        pair_context.active = True
        try:
            return original_socketpair(*args, **kwargs)
        finally:
            pair_context.active = False

    def connect_pair(sock, address):
        if (
            getattr(pair_context, "active", False)
            and sock.family in (socket.AF_INET, socket.AF_INET6)
            and address[0] in ("127.0.0.1", "::1")
        ):
            return original_connect(sock, address)
        forbidden()

    original = type(os.environ).__getitem__

    def guarded(environ, key):
        if key.upper() in (
            "TYPBOOK_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
            "TYPBOOK_OCR_API_KEY", "SILICONFLOW_API_KEY", "MISTRAL_API_KEY",
            "GEMINI_API_KEY", "GOOGLE_API_KEY",
        ):
            raise AssertionError("Tests must supply synthetic credentials")
        return original(environ, key)

    monkeypatch.setattr(socket, "socketpair", socketpair)
    monkeypatch.setattr(socket.socket, "connect", connect_pair)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(type(os.environ), "__getitem__", guarded)
