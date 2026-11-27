"""Loopback authority, same-origin checks, and workbench session authentication."""

import re
import secrets
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

COOKIE_NAME = "typbook_session"
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "testserver"})
_AUTHORITY = re.compile(r"([a-z0-9.]+)(?::([0-9]{1,5}))?", re.IGNORECASE | re.ASCII)
_DEFAULT_PORT = {"http": 80, "https": 443}
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def _local_authority(authority: str, scheme: str) -> tuple[str, int] | None:
    match = _AUTHORITY.fullmatch(authority)
    if match is None or scheme not in _DEFAULT_PORT:
        return None
    name, port_text = match.groups()
    port = int(port_text) if port_text else _DEFAULT_PORT[scheme]
    if name.lower() in LOCAL_HOSTS and 0 < port <= 65535:
        return name.lower(), port
    return None


def _is_local_request(request: Request) -> bool:
    hosts = request.headers.getlist("host")
    scheme = request.scope["scheme"]
    host = _local_authority(hosts[0], scheme) if len(hosts) == 1 else None
    if host is None:
        return False
    origins = request.headers.getlist("origin")
    if not origins:
        return True
    if len(origins) != 1 or any(char.isspace() for char in origins[0]):
        return False
    try:
        origin = urlsplit(origins[0])
    except ValueError:
        return False
    return (
        origin.scheme == scheme
        and not (origin.path or "?" in origins[0] or "#" in origins[0])
        and _local_authority(origin.netloc, scheme) == host
    )


def matches_token(candidate: str | None, session_token: str) -> bool:
    return bool(candidate) and secrets.compare_digest(candidate.encode(), session_token.encode())


async def protect_session(request: Request, call_next):
    path = request.scope["path"]
    api = path == "/api" or path.startswith("/api/")
    token = request.app.state.session_token
    allowed = _is_local_request(request) and (not api or any(
        matches_token(value, token) for value in (
            request.headers.get("x-typbook-token"), request.cookies.get(COOKIE_NAME),
            request.query_params.get("token"),
        )
    ))
    response = await call_next(request) if allowed else JSONResponse(
        {"detail": "Local workbench authorization required"}, status_code=403,
    )
    if api or path == "/":
        response.headers.setdefault("Cache-Control", "no-store")
    response.headers.update(_SECURITY_HEADERS)
    return response


def open_session(request: Request):
    token = request.query_params.get("token")
    if token is not None and matches_token(token, request.app.state.session_token):
        response = RedirectResponse("/", status_code=302)
        response.set_cookie(
            COOKIE_NAME, token, httponly=True, samesite="strict", path="/",
            secure=request.scope["scheme"] == "https",
        )
        return response
    if token is not None or not matches_token(
        request.cookies.get(COOKIE_NAME), request.app.state.session_token,
    ):
        return HTMLResponse(
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
            "<title>typbook Studio</title><h1>需要工作台会话</h1>"
            "<p>请打开 typbook ui 启动时在终端显示的会话链接。</p></html>",
            status_code=403,
        )
    return None
