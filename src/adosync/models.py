from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass
class WorkItem:
    id: int
    type: str
    fields: dict[str, Any]
    rev: int = 0
    url: str = ""

    def get(self, ref: str, default: Any = None) -> Any:
        return self.fields.get(ref, default)

    @property
    def state(self) -> str | None:
        return self.fields.get("System.State")

    @property
    def title(self) -> str:
        return self.fields.get("System.Title") or ""

    @property
    def changed(self) -> str | None:
        return self.fields.get("System.ChangedDate")

    @property
    def tags(self) -> list[str]:
        raw = self.fields.get("System.Tags") or ""
        return [t.strip() for t in raw.split(";") if t.strip()]


_FRACTION = re.compile(r"\.(\d+)")


def parse_ts(value: str) -> datetime:
    """Parse an Azure DevOps timestamp (any fractional precision) into aware UTC."""
    text = value.strip().replace("Z", "+00:00")
    text = _FRACTION.sub(lambda m: "." + (m.group(1) + "000000")[:6], text, count=1)
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def fmt_ts(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


@dataclass
class Comment:
    id: int
    text: str                 # HTML (the rendered form when the source comment is markdown)
    author: str
    created: str              # ISO UTC
    modified: str
    version: int = 1
    is_deleted: bool = False


@dataclass
class Action:
    direction: str            # inbound | outbound
    client_id: int | None
    axia_id: int | None
    kind: str                 # create | update | skip | error
    message: str = ""
    changes: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    warning: str = ""
    entity: str = "item"      # item | comment


@dataclass
class RunReport:
    tenant: str
    mode: str
    started: str
    finished: str = ""
    status: str = "ok"        # ok | partial | auth_error | failed | config_error
    message: str = ""
    actions: list[Action] = field(default_factory=list)
    unmapped_states: Counter = field(default_factory=Counter)

    def add(self, action: Action) -> None:
        self.actions.append(action)

    comments_skipped: int = 0     # client comments already copied, so nothing to do

    @property
    def counts(self) -> Counter:
        counter: Counter = Counter(a.kind for a in self.actions if a.entity == "item")
        counter["warnings"] = sum(1 for a in self.actions if a.warning)
        return counter

    @property
    def comment_counts(self) -> Counter:
        counter: Counter = Counter(a.kind for a in self.actions if a.entity == "comment")
        counter["already copied"] = self.comments_skipped
        return counter

    def summary_line(self) -> str:
        c, k = self.counts, self.comment_counts
        line = (f"[{self.tenant}] {self.mode} {self.status}: created={c['create']} updated={c['update']} "
                f"skipped={c['skip']} errors={c['error']} warnings={c['warnings']}")
        if k["create"] or k["update"] or k["already copied"]:
            line += f" | comments copied={k['create']} updated={k['update']} already copied={k['already copied']}"
        return line
