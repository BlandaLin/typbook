"""Compose the optional loopback Web workbench and its packaged assets."""

import secrets
from collections.abc import Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from typbook.domain.errors import TypbookError
from typbook.web import routes_books, routes_config, routes_jobs, routes_memory, routes_proof
from typbook.web.jobs import JobManager
from typbook.web.security import open_session, protect_session
from typbook.web.state import ConfigStore, Workbench

STATIC = Path(__file__).with_name("static")


def create_app(
    workspace: Path | str | None = None,
    db: Path | str | None = None,
    *,
    config_path: Path | str | None = None,
    memory_db: Path | None = None,
    session_token: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> FastAPI:
    workspace = Path(workspace or Path.cwd()).expanduser().resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    external_db = Path(db).expanduser().resolve(strict=True) if db is not None else None
    if external_db is not None and (not external_db.is_file() or external_db.suffix.lower() != ".db"):
        raise ValueError("--db must point to an existing .db file")
    preferences = Path(config_path).expanduser() if config_path is not None else (
        Path.home() / ".typbook" / "config.json"
    )
    scratch = TemporaryDirectory(prefix="typbook-ui-")
    workbench = Workbench(
        workspace, external_db, ConfigStore(preferences, environ), JobManager(), Path(scratch.name),
    )

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            workbench.jobs.shutdown()
            scratch.cleanup()

    app = FastAPI(
        title="typbook Studio", lifespan=lifespan,
        openapi_url=None, docs_url=None, redoc_url=None,
    )
    app.state.workbench = workbench
    app.state.memory_db = memory_db or workbench.config.environ.get("TYPBOOK_MEMORY_DB")
    app.state.session_token = session_token or secrets.token_urlsafe(24)
    app.middleware("http")(protect_session)
    for routes in (routes_books, routes_jobs, routes_proof, routes_config, routes_memory):
        app.include_router(routes.router)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def index(request: Request):
        response = open_session(request)
        return response if response is not None else FileResponse(STATIC / "index.html")

    @app.exception_handler(RequestValidationError)
    async def invalid_payload(request, exc):
        return JSONResponse({"detail": "Invalid request fields"}, status_code=422)

    @app.exception_handler(TypbookError)
    async def operation_failed(request, exc):
        return JSONResponse({"detail": "Could not complete the book operation"}, status_code=422)

    return app
