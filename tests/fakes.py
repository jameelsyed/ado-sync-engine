from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from typing import Any

from adosync.errors import AdoError
from adosync.models import Comment, WorkItem, fmt_ts, parse_ts

BASE = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)


def _under(path, area):
    value = (path or "").lower()
    return value == area.lower() or value.startswith(area.lower() + "\\")


class FakeGateway:
    """In-memory stand-in for AzureDevOpsGateway. Records every write."""

    def __init__(self, label: str, start_id: int = 1000):
        self.label = label
        self.items: dict[int, WorkItem] = {}
        self.writes: list[tuple[str, int, dict[str, Any]]] = []
        self.fail_state_for: set[str] = set()
        self.raise_on_find: Exception | None = None
        self.desc: dict[str, dict] = {}
        self.paths: dict[str, set] | None = None
        self.comments: dict[int, list[Comment]] = {}
        self.fail_comment_add = False
        self.field_meta: dict[str, dict] = {}
        self._next = start_id
        self._tick = 0

    def stamp(self) -> str:
        self._tick += 1
        return fmt_ts(BASE + timedelta(minutes=self._tick))

    def add(self, item_id: int, item_type: str, **fields: Any) -> WorkItem:
        fields.setdefault("System.State", "New")
        fields.setdefault("System.ChangedDate", self.stamp())
        fields["System.WorkItemType"] = item_type
        item = WorkItem(id=item_id, type=item_type, fields=fields, rev=1)
        self.items[item_id] = item
        return item

    def touch(self, item_id: int, **fields: Any) -> None:
        item = self.items[item_id]
        item.fields.update(fields)
        item.fields["System.ChangedDate"] = self.stamp()
        item.rev += 1

    # ---- gateway interface ----------------------------------------------------------------
    def item_url(self, item_id: int) -> str:
        return f"https://example/{self.label}/_workitems/edit/{item_id}"

    def find_changed(self, types, tag, since, extra=""):
        if self.raise_on_find:
            raise self.raise_on_find
        out = []
        area = None
        if "UNDER" in (extra or ""):
            area = extra.split("UNDER", 1)[1].strip().strip("()").strip("'")
        for item in self.items.values():
            if area and not _under(item.get("System.AreaPath"), area):
                continue
            if (types and item.type not in types) or tag.lower() not in [t.lower() for t in item.tags]:
                continue
            if since and parse_ts(item.changed) <= parse_ts(since):
                continue
            out.append(item)
        return [i.id for i in sorted(out, key=lambda i: parse_ts(i.changed))]

    def find_by_link(self, tenant_field, id_field, tenant, client_id):
        return [i.id for i in self.items.values()
                if i.get(tenant_field) == tenant and i.get(id_field) == client_id]

    def find_linked(self, tenant_field, tenant, types, since):
        out = [i for i in self.items.values() if i.get(tenant_field) == tenant and (not types or i.type in types)
               and not (since and parse_ts(i.changed) <= parse_ts(since))]
        return [i.id for i in sorted(out, key=lambda i: parse_ts(i.changed))]

    def find_unlinked(self, tenant_field, types, top=None, area_path=None):
        ids = [i.id for i in self.items.values() if (not types or i.type in types) and not i.get(tenant_field)
               and (not area_path or _under(i.get("System.AreaPath"), area_path))]
        return sorted(ids)[:top] if top else sorted(ids)

    def get_items(self, ids, fields):
        return [copy.deepcopy(self.items[i]) for i in ids if i in self.items]

    def create_item(self, work_item_type, fields):
        self._next += 1
        item = self.add(self._next, work_item_type, **copy.deepcopy(fields))
        self.writes.append(("create", item.id, dict(fields)))
        return copy.deepcopy(item)

    def update_item(self, item_id, fields):
        if "System.State" in fields and fields["System.State"] in self.fail_state_for:
            raise AdoError(f"invalid transition to {fields['System.State']}")
        self.touch(item_id, **fields)
        self.writes.append(("update", item_id, dict(fields)))
        return copy.deepcopy(self.items[item_id])

    def describe(self, only=None):
        return {k: v for k, v in self.desc.items() if only is None or k in only}

    def classification_paths(self):
        return self.paths if self.paths is not None else {"areas": set(), "iterations": set()}

    # ---- comments ----
    def put_comment(self, item_id, cid, text, author="Shun", version=1, deleted=False):
        self.comments.setdefault(item_id, []).append(
            Comment(id=cid, text=text, author=author, created=self.stamp(), modified=self.stamp(),
                    version=version, is_deleted=deleted))

    def get_comments(self, item_id):
        return [copy.deepcopy(c) for c in self.comments.get(item_id, [])]

    def add_comment(self, item_id, html):
        if self.fail_comment_add:
            raise AdoError("comment rejected")
        cid = 9000 + sum(len(v) for v in self.comments.values()) + 1
        c = Comment(id=cid, text=html, author="svc", created=self.stamp(), modified=self.stamp())
        self.comments.setdefault(item_id, []).append(c)
        self.writes.append(("comment", item_id, {"text": html}))
        return copy.deepcopy(c)

    def update_comment(self, item_id, comment_id, html):
        for c in self.comments.get(item_id, []):
            if c.id == comment_id:
                c.text, c.version = html, c.version + 1
                self.writes.append(("comment-update", item_id, {"text": html}))
                return copy.deepcopy(c)
        raise AdoError("comment not found")

    def field_info(self):
        return self.field_meta
