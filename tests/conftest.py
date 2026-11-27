import pytest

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
    """Refuse real sockets and credential lookup throughout the test suite."""
    import os
    import socket

    def forbidden(*args, **kwargs):
        raise AssertionError("Tests must use an offline transport")

    original = type(os.environ).__getitem__

    def guarded(environ, key):
        if key.upper() in (
            "TYPBOOK_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
            "TYPBOOK_OCR_API_KEY", "SILICONFLOW_API_KEY", "MISTRAL_API_KEY",
        ):
            raise AssertionError("Tests must supply synthetic credentials")
        return original(environ, key)

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(type(os.environ), "__getitem__", guarded)
