"""Azure DevOps access through the azure-devops Python library (thin REST wrapper).

All library calls live in this one file, so replacing the library (for example with plain
REST calls) never touches the engine.
"""
from __future__ import annotations

import html
import logging
import time
from typing import Any, Sequence
from urllib.parse import quote

from . import wiql
from .errors import AdoError, AuthError, WriteBlocked
from .models import Comment, WorkItem, fmt_ts

log = logging.getLogger("adosync.gateway")

BASE_FIELDS = ["System.Id", "System.WorkItemType", "System.State", "System.Title",
               "System.ChangedDate", "System.Rev", "System.Tags", "System.Parent"]
BATCH = 200


def _blocked_cause(exc: BaseException | None) -> WriteBlocked | None:
    seen = 0
    while exc is not None and seen < 10:
        if isinstance(exc, WriteBlocked):
            return exc
        exc, seen = (exc.__cause__ or exc.__context__), seen + 1
    return None


def classify(exc: Exception) -> str:
    """Return 'auth', 'transient', or 'other' for an exception raised by the library."""
    text = f"{type(exc).__name__} {exc}"
    name = type(exc).__name__
    if "Authentication" in name or "TF400813" in text or "401" in text or "Unauthorized" in text:
        return "auth"
    if "403" in text or "TF401019" in text:
        return "auth"
    if any(s in text for s in ("429", "503", "502", "504", "Too Many Requests", "ConnectionError", "Timeout", "timed out")):
        return "transient"
    return "other"


class AzureDevOpsGateway:
    def __init__(self, org_url: str, project: str, pat: str, sleep=time.sleep):
        from azure.devops.connection import Connection          # lazy: tests never import this
        from msrest.authentication import BasicAuthentication

        self.org_url = org_url.rstrip("/")
        self.project = project
        self._sleep = sleep
        self._connection = Connection(base_url=self.org_url, creds=BasicAuthentication("", pat))
        self._client = None

    @property
    def _wit(self):
        """Created on first use, inside _call, so network and token problems surface as AdoError or AuthError."""
        if self._client is None:
            self._client = self._call(self._connection.clients.get_work_item_tracking_client)
        return self._client

    def _method(self, *names: str):
        """First of these library methods that this client version offers. Versions name some calls differently."""
        for name in names:
            method = getattr(self._wit, name, None)
            if method is not None:
                return method
        raise AdoError(f"The installed azure-devops library ({type(self._wit).__module__}) offers none of: {', '.join(names)}. "
                       "Run: pip install --upgrade azure-devops")

    def _models(self):
        """Model classes from the same API version as the client, so requests are built the way that client expects.
        Found from the library's own client factory, so no network call is needed."""
        if getattr(self, "_models_cache", None) is None:
            import importlib
            import inspect
            import re
            from azure.devops.released.client_factory import ClientFactory
            path = re.search(r"get_client\('([^']+)'\)", inspect.getsource(ClientFactory.get_work_item_tracking_client)).group(1)
            self._models_cache = importlib.import_module(path.rsplit(".", 2)[0] + ".models")
        return self._models_cache

    # ---- plumbing -------------------------------------------------------------------------
    def _call(self, fn, *args, **kwargs):
        delay = 2.0
        for attempt in range(4):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:                              # noqa: BLE001
                blocked = _blocked_cause(exc)
                if blocked is not None:
                    raise blocked                                 # a safety stop must never be swallowed or retried
                kind = classify(exc)
                if kind == "auth":
                    raise AuthError(f"{self.org_url}: {exc}") from exc
                if kind == "transient" and attempt < 3:
                    log.warning("transient error, retrying in %.0fs: %s", delay, exc)
                    self._sleep(delay)
                    delay *= 2
                    continue
                raise AdoError(f"{self.org_url}: {exc}") from exc

    def item_url(self, item_id: int) -> str:
        return f"{self.org_url}/{quote(self.project)}/_workitems/edit/{item_id}"

    # ---- queries --------------------------------------------------------------------------
    def _query(self, text: str, top: int | None = None) -> list[int]:
        result = self._call(self._wit.query_by_wiql, self._models().Wiql(query=text), time_precision=True, top=top)
        return [w.id for w in (result.work_items or [])]

    def find_changed(self, types, tag, since, extra=""):
        return self._query(wiql.changed_items(self.project, types, tag, since, extra))

    def find_by_link(self, tenant_field, id_field, tenant, client_id):
        return self._query(wiql.by_link(tenant_field, id_field, tenant, client_id))

    def find_linked(self, tenant_field, tenant, types, since):
        return self._query(wiql.linked_items(tenant_field, tenant, types, since))

    def find_unlinked(self, tenant_field, types, top=None, area_path=None):
        return self._query(wiql.unlinked_items(self.project, tenant_field, types, area_path), top=top)

    # ---- reads and writes -----------------------------------------------------------------
    def get_items(self, ids: Sequence[int], fields: Sequence[str]) -> list[WorkItem]:
        wanted = list(dict.fromkeys(list(BASE_FIELDS) + list(fields)))
        out: list[WorkItem] = []
        ids = list(ids)
        for start in range(0, len(ids), BATCH):
            chunk = ids[start:start + BATCH]
            rows = self._call(self._wit.get_work_items, chunk, fields=wanted, error_policy="omit")
            for row in rows or []:
                if row is not None:
                    out.append(WorkItem(id=row.id, type=row.fields.get("System.WorkItemType", ""),
                                        fields=dict(row.fields), rev=row.rev or 0, url=row.url or ""))
        return out

    def _document(self, fields: dict[str, Any]):
        patch = self._models().JsonPatchOperation
        return [patch(op="add", path=f"/fields/{ref}", value=value) for ref, value in fields.items() if value is not None]

    def create_item(self, work_item_type: str, fields: dict[str, Any]) -> WorkItem:
        row = self._call(self._wit.create_work_item, self._document(fields), self.project, work_item_type)
        return WorkItem(id=row.id, type=work_item_type, fields=dict(row.fields), rev=row.rev or 0, url=row.url or "")

    def update_item(self, item_id: int, fields: dict[str, Any]) -> WorkItem:
        row = self._call(self._wit.update_work_item, self._document(fields), item_id)
        return WorkItem(id=row.id, type=row.fields.get("System.WorkItemType", ""), fields=dict(row.fields),
                        rev=row.rev or 0, url=row.url or "")

    def classification_paths(self) -> dict[str, set[str]]:
        """All area and iteration paths of the project, written the way work items show them (read-only)."""
        roots = self._call(self._wit.get_root_nodes, self.project, depth=12) or []
        out: dict[str, set[str]] = {"areas": set(), "iterations": set()}

        def walk(node, prefix: str, bucket: set[str]) -> None:
            full = f"{prefix}\\{node.name}" if prefix else node.name
            bucket.add(full)
            for child in node.children or []:
                walk(child, full, bucket)

        for root in roots:
            kind = str(getattr(root, "structure_type", "")).lower()
            walk(root, "", out["areas"] if kind == "area" else out["iterations"])
        return out

    # ---- comments -------------------------------------------------------------------------
    @staticmethod
    def _comment(row) -> Comment:
        """Read a comment from the library object. Every field is optional, because library versions differ."""
        def get(name, default=None):
            return getattr(row, name, default)

        def iso(value):
            return fmt_ts(value) if hasattr(value, "astimezone") else (value or "")

        rendered = get("rendered_text") or get("renderedText")
        text = rendered or get("text") or ""
        if not rendered and "markdown" in str(get("format") or "").lower():
            text = html.escape(text).replace("\n", "<br>")      # best effort when no rendered HTML was supplied
        author = getattr(get("created_by"), "display_name", "") or ""
        return Comment(id=get("id"), text=text, author=author, created=iso(get("created_date")),
                       modified=iso(get("modified_date")), version=get("version") or 1,
                       is_deleted=bool(get("is_deleted")))

    def get_comments(self, item_id: int) -> list[Comment]:
        """All comments of a work item, oldest first (read-only)."""
        out: list[Comment] = []
        token = None
        while True:
            page = self._call(self._wit.get_comments, self.project, item_id, top=200, continuation_token=token,
                              include_deleted=False, expand="renderedText", order="asc")
            out.extend(self._comment(c) for c in (getattr(page, "comments", None) or []))
            token = getattr(page, "continuation_token", None)
            if not token:
                return out

    def add_comment(self, item_id: int, html: str) -> Comment:
        request = self._models().CommentCreate(text=html)
        if hasattr(self._wit, "add_work_item_comment"):          # newer API versions can state the format
            row = self._call(self._wit.add_work_item_comment, request, self.project, item_id, "Html")
        else:                                                      # 7.0: comments are HTML
            row = self._call(self._method("add_comment"), request, self.project, item_id)
        return self._comment(row)

    def update_comment(self, item_id: int, comment_id: int, html: str) -> Comment:
        request = self._models().CommentUpdate(text=html)
        row = self._call(self._method("update_comment"), request, self.project, item_id, comment_id)
        return self._comment(row)

    def field_info(self) -> dict[str, dict]:
        """Type of every field in the project: {reference name: {type, is_identity, read_only}} (read-only)."""
        out: dict[str, dict] = {}
        for f in self._call(self._method("get_fields", "get_work_item_fields"), self.project) or []:
            ref = getattr(f, "reference_name", None)
            if ref:
                out[ref] = {"type": str(getattr(f, "type", "") or "").lower(),
                            "is_identity": bool(getattr(f, "is_identity", False)),
                            "read_only": bool(getattr(f, "read_only", False))}
        return out

    # ---- discovery ------------------------------------------------------------------------
    def describe(self, only: Sequence[str] | None = None) -> dict[str, dict[str, list[str]]]:
        """Work item types with states, custom fields, and all field references (read-only)."""
        out: dict[str, dict[str, list[str]]] = {}
        for t in self._call(self._wit.get_work_item_types, self.project):
            if only is not None and t.name not in only:
                out[t.name] = {"states": [], "custom_fields": [], "fields": []}
                continue
            states = [s.name for s in (self._call(self._wit.get_work_item_type_states, self.project, t.name) or [])]
            refs = sorted(f.reference_name for f in
                          (self._call(self._wit.get_work_item_type_fields_with_references, self.project, t.name) or []))
            out[t.name] = {"states": states, "custom_fields": [r for r in refs if r.startswith("Custom.")],
                           "fields": refs}
        return out
