"""Pure WIQL builders (no network), so the query text is unit-testable."""
from __future__ import annotations

from typing import Sequence


def q(value: str) -> str:
    """Quote a string literal for WIQL (single quotes doubled)."""
    return "'" + str(value).replace("'", "''") + "'"


def changed_items(project: str, types: Sequence[str], tag: str, since: str | None, extra: str = "") -> str:
    clauses = [f"[System.TeamProject] = {q(project)}"]
    if types:
        clauses.append("[System.WorkItemType] IN (" + ", ".join(q(t) for t in types) + ")")
    if tag:
        clauses.append(f"[System.Tags] CONTAINS {q(tag)}")
    if since:
        clauses.append(f"[System.ChangedDate] > {q(since)}")
    if extra.strip():
        clauses.append(f"({extra.strip()})")
    return "SELECT [System.Id] FROM WorkItems WHERE " + " AND ".join(clauses) + " ORDER BY [System.ChangedDate] ASC"


def by_link(tenant_field: str, id_field: str, tenant: str, client_id: int) -> str:
    return (f"SELECT [System.Id] FROM WorkItems WHERE [{tenant_field}] = {q(tenant)} "
            f"AND [{id_field}] = {int(client_id)}")


def linked_items(tenant_field: str, tenant: str, types: Sequence[str], since: str | None) -> str:
    clauses = [f"[{tenant_field}] = {q(tenant)}"]
    if types:
        clauses.append("[System.WorkItemType] IN (" + ", ".join(q(t) for t in types) + ")")
    if since:
        clauses.append(f"[System.ChangedDate] > {q(since)}")
    return "SELECT [System.Id] FROM WorkItems WHERE " + " AND ".join(clauses) + " ORDER BY [System.ChangedDate] ASC"


def under_area(area_path: str) -> str:
    return f"[System.AreaPath] UNDER {q(area_path)}"


def unlinked_items(project: str, tenant_field: str, types: Sequence[str], area_path: str | None = None) -> str:
    """Axia items of the given types that carry no client link (used only for read-only title hints)."""
    clauses = [f"[System.TeamProject] = {q(project)}", f"[{tenant_field}] = ''"]
    if types:
        clauses.append("[System.WorkItemType] IN (" + ", ".join(q(t) for t in types) + ")")
    if area_path:
        clauses.append(under_area(area_path))
    return "SELECT [System.Id] FROM WorkItems WHERE " + " AND ".join(clauses) + " ORDER BY [System.Id] ASC"
