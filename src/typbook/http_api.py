"""Shared response and credential handling for the HTTP clients."""

import json
from urllib.parse import quote


def is_loopback(host: str) -> bool:
    return host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def token_count(usage: object, *names: str) -> int | None:
    if isinstance(usage, dict):
        for name in names:
            value = usage.get(name)
            if type(value) is int and value >= 0:
                return value
            if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) < 20:
                return int(value)
    return None


class Redactor:
    def __init__(self, key: str | None):
        self.secrets = (
            sorted({key, json.dumps(key)[1:-1], quote(key, safe="")}, key=len, reverse=True)
            if key else []
        )

    def text(self, value: str) -> str:
        for secret in self.secrets:
            value = value.replace(secret, "[redacted]")
        return " ".join("".join(c if c.isprintable() else " " for c in value).split())

    def response_detail(self, response) -> str:
        detail = response.text
        try:
            data = response.json()
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(data, dict):
                for item in (data.get("error"), data):
                    message = (
                        item.get("message") or item.get("detail") or item.get("msg")
                        if isinstance(item, dict) else item
                    )
                    if isinstance(message, str) and message.strip():
                        detail = message
                        break
        summary = self.text(detail)
        return (summary[:300] + ("…" if len(summary) > 300 else "")) or "No response body"
