"""Hard read-only guarantees for the audit tool.

Layer 1: ReadOnlyGateway exposes only read methods. Write methods do not exist on it.
Layer 2: an HTTP guard on every outgoing request. Only GET, HEAD, OPTIONS, and the POST that
         carries a WIQL query (a SELECT statement) are allowed. Anything else is blocked before
         it leaves the machine. Every request is logged (method and path, never credentials).
Layer 3 (recommended, outside this code): use tokens with only the Work Items (Read) scope, so
         Azure DevOps itself refuses a write even if everything above failed.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlparse

import requests

from .errors import WriteBlocked  # noqa: F401  (re-exported)
from .models import Comment, WorkItem

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
WIQL_PATH = re.compile(r"/_apis/wit/wiql(/|$)", re.IGNORECASE)


def is_allowed(method: str, url: str, body: Any = None) -> bool:
    verb = (method or "").upper()
    if verb in SAFE_METHODS:
        return True
    if verb == "POST" and WIQL_PATH.search(urlparse(url).path):
        try:
            text = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else str(body or "")
            query = json.loads(text).get("query", "")
        except (ValueError, AttributeError):
            return False
        return isinstance(query, str) and query.lstrip().upper().startswith("SELECT")
    return False


class RequestLog:
    def __init__(self) -> None:
        self.entries: list[tuple[str, str, str, bool]] = []     # (utc, method, path, allowed)

    def add(self, method: str, url: str, allowed: bool) -> None:
        parsed = urlparse(url)
        path = parsed.path + (("?" + parsed.query[:120]) if parsed.query else "")
        self.entries.append((datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), method.upper(), path, allowed))

    @property
    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for _, method, path, allowed in self.entries:
            key = method if allowed else f"{method} (BLOCKED)"
            if method == "POST" and allowed:
                key = "POST (WIQL query)"
            out[key] = out.get(key, 0) + 1
        return out

    @property
    def blocked(self) -> int:
        return sum(1 for e in self.entries if not e[3])

    def write(self, path: str | Path) -> None:
        lines = [f"{ts}  {'ALLOWED' if ok else 'BLOCKED'}  {method}  {where}" for ts, method, where, ok in self.entries]
        Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def install_guard(log: RequestLog):
    """Wrap requests.Session.send. Returns a function that removes the guard."""
    original = requests.Session.send

    def guarded(self, request, **kwargs):
        allowed = is_allowed(request.method, request.url, request.body)
        log.add(request.method, request.url, allowed)
        if not allowed:
            raise WriteBlocked(f"blocked {request.method} {urlparse(request.url).path}: the audit is read-only")
        return original(self, request, **kwargs)

    requests.Session.send = guarded

    def uninstall() -> None:
        requests.Session.send = original
    return uninstall


class ReadOnlyGateway:
    """Wraps a gateway and exposes reads only."""

    def __init__(self, inner) -> None:
        self._inner = inner

    def find_changed(self, types: Sequence[str], tag: str, since: str | None, extra: str = "") -> list[int]:
        return self._inner.find_changed(types, tag, since, extra)

    def find_by_link(self, tenant_field, id_field, tenant, client_id) -> list[int]:
        return self._inner.find_by_link(tenant_field, id_field, tenant, client_id)

    def find_linked(self, tenant_field, tenant, types, since) -> list[int]:
        return self._inner.find_linked(tenant_field, tenant, types, since)

    def find_unlinked(self, tenant_field, types, top=None, area_path=None) -> list[int]:
        return self._inner.find_unlinked(tenant_field, types, top, area_path)

    def field_info(self) -> dict:
        return self._inner.field_info()

    def classification_paths(self) -> dict:
        return self._inner.classification_paths()

    def get_items(self, ids: Sequence[int], fields: Sequence[str]) -> list[WorkItem]:
        return self._inner.get_items(ids, fields)

    def get_comments(self, item_id: int) -> list[Comment]:
        return self._inner.get_comments(item_id)

    def item_url(self, item_id: int) -> str:
        return self._inner.item_url(item_id)

    def describe(self, only=None):
        return self._inner.describe(only)
