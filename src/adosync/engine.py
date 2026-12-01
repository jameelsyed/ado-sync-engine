from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .config import AxiaConfig, ClientConfig
from .errors import AdoError, AuthError
from .interfaces import AdoGateway, StateStore
from .mapping import Mapped, diff_fields, map_inbound, map_outbound, outbound_hash, plan_changes
from .comments import plan_copies, plain
from .models import Action, RunReport, WorkItem, fmt_ts, parse_ts

log = logging.getLogger("adosync.engine")


def state_warning_present(warning: str, type_note: str) -> bool:
    """A type note alone is informational. Anything else in the warning means a state was not applied: retry next run."""
    return bool(warning) and warning != type_note


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SyncEngine:
    """Syncs one client. Knows nothing about any specific client: everything comes from config."""

    def __init__(self, axia_cfg: AxiaConfig, cfg: ClientConfig, client_gw: AdoGateway, axia_gw: AdoGateway,
                 store: StateStore, now: Callable[[], datetime] = _utcnow):
        self.axia = axia_cfg
        self.cfg = cfg
        self.client_gw = client_gw
        self.axia_gw = axia_gw
        self.store = store
        self.now = now
        self.full_rescan = False
        self._parent_cache: dict[int, WorkItem | None] = {}

    # ---- public ---------------------------------------------------------------------------
    def run(self, mode: str | None = None, direction: str = "both", full_rescan: bool = False) -> RunReport:
        mode = mode or self.cfg.mode
        self.full_rescan = full_rescan
        live = mode == "live"
        report = RunReport(tenant=self.cfg.tenant, mode=mode, started=fmt_ts(self.now()))
        try:
            if direction in ("inbound", "both"):
                self._inbound(report, live)
            if direction in ("outbound", "both") and self.cfg.outbound_enabled:
                self._outbound(report, live)
            report.status = "ok" if report.counts["error"] == 0 else "partial"
        except AuthError as exc:
            report.status, report.message = "auth_error", str(exc)
        except AdoError as exc:
            report.status, report.message = "failed", str(exc)
        report.finished = fmt_ts(self.now())
        self.store.record_run(report)
        return report

    # ---- inbound: client -> Axia ------------------------------------------------------------
    def _client_fields(self) -> list[str]:
        refs = list(self.cfg.inbound_fields) + list(self.cfg.outbound_fields.values())
        return list(dict.fromkeys(refs))

    def _since(self, direction: str) -> str | None:
        if self.full_rescan:
            return None                       # look at every tagged item; the content hash prevents needless writes
        raw = self.store.get_watermark(self.cfg.tenant, direction)
        if not raw:
            return None
        return fmt_ts(parse_ts(raw) - timedelta(minutes=self.cfg.overlap_minutes))

    def _inbound(self, report: RunReport, live: bool) -> None:
        cfg = self.cfg
        ids = self.client_gw.find_changed(list(cfg.types), cfg.selector_tag, self._since("inbound"),
                                          cfg.selector_extra_wiql)
        items = self.client_gw.get_items(ids, self._client_fields())
        failed = False
        newest: str | None = None
        for item in items:
            try:
                self._inbound_one(item, report, live)
            except AuthError:
                raise
            except Exception as exc:                              # noqa: BLE001 (one bad item must not stop the run)
                log.exception("inbound item %s failed", item.id)
                report.add(Action("inbound", item.id, None, "error", message=str(exc)))
                failed = True
            if item.changed and (newest is None or parse_ts(item.changed) > parse_ts(newest)):
                newest = item.changed
        if live and not failed and newest:
            self.store.set_watermark(cfg.tenant, "inbound", newest)

    def _parent_path(self, item: WorkItem) -> list[str]:
        path: list[str] = []
        parent_id = item.get("System.Parent")
        depth = 0
        while parent_id and depth < self.cfg.parent_depth:
            if parent_id not in self._parent_cache:
                found = self.client_gw.get_items([parent_id], ["System.Title", "System.Parent"])
                self._parent_cache[parent_id] = found[0] if found else None
            parent = self._parent_cache[parent_id]
            if parent is None:
                break
            path.append(f"{parent.type}: {parent.title}")
            parent_id = parent.get("System.Parent")
            depth += 1
        return list(reversed(path))

    def _find_axia_id(self, client_id: int) -> int | None:
        link = self.store.get_link(self.cfg.tenant, client_id)
        if link:
            return link.axia_id
        found = self.axia_gw.find_by_link(self.axia.link_tenant_field, self.axia.link_id_field,
                                          self.cfg.tenant, client_id)
        if len(found) > 1:
            raise AdoError(f"{len(found)} Axia items claim client item {client_id}: {found}. Fix the duplicate links first.")
        return found[0] if found else None

    def _link_fields(self, client_id: int) -> dict[str, Any]:
        return {self.axia.link_tenant_field: self.cfg.tenant, self.axia.link_id_field: client_id}

    def _inbound_one(self, item: WorkItem, report: RunReport, live: bool) -> None:
        cfg = self.cfg
        path = self._parent_path(item) if cfg.parent_path else []
        mapped = map_inbound(item, cfg, path, self.client_gw.item_url(item.id))
        if mapped.unmapped_state:
            report.unmapped_states[f"{item.type}|{mapped.unmapped_state}"] += 1
        digest = mapped.payload_hash()

        link = self.store.get_link(cfg.tenant, item.id)
        if link and link.inbound_hash == digest:
            report.add(Action("inbound", item.id, link.axia_id, "skip", "unchanged since last sync"))
            self._sync_comments(item, link.axia_id, report, live)
            return

        axia_id = link.axia_id if link else self._find_axia_id(item.id)
        if axia_id is None:
            created_id, proceed = self._create(item, mapped, digest, report, live)
            if proceed:
                self._sync_comments(item, created_id, report, live)
        else:
            self._update(item, mapped, digest, axia_id, report, live)
            self._sync_comments(item, axia_id, report, live)

    def _create(self, item: WorkItem, mapped: Mapped, digest: str, report: RunReport,
                live: bool) -> tuple[int | None, bool]:
        """Returns (new Axia id, whether to go on and copy comments)."""
        cfg = self.cfg
        if item.state in cfg.create_skip_states:
            report.add(Action("inbound", item.id, None, "skip", f"not creating new Axia item for state '{item.state}'"))
            return None, False
        area = cfg.axia_area_path
        iteration = cfg.axia_iteration_path
        if live and not area:
            raise AdoError("no axia_defaults.area_path is configured for this client, so the new Axia item would not "
                           "be identified with the client. Nothing was created for this item.")
        fields = dict(mapped.fields)
        fields.update(self._link_fields(item.id))
        tags = [self.axia.tag]
        if cfg.copy_tags:
            tags += [t for t in item.tags if t.lower() != self.axia.tag.lower()]
        fields["System.Tags"] = "; ".join(tags)
        if area:
            fields["System.AreaPath"] = area
        if iteration:
            fields["System.IterationPath"] = iteration
        changes = {ref: (None, value) for ref, value in fields.items()}
        if mapped.state is not None:
            changes["System.State"] = (None, mapped.state)
        if not live:
            report.add(Action("inbound", item.id, None, "create", "would create", changes))
            return None, True
        created = self.axia_gw.create_item(mapped.axia_type, fields)
        warning = self._apply_state(created.id, mapped.state, created.state)
        self.store.put_link(cfg.tenant, item.id, created.id, None if warning else digest, item.rev)
        report.add(Action("inbound", item.id, created.id, "create", "created", changes, warning))
        return created.id, True

    def _update(self, item: WorkItem, mapped: Mapped, digest: str, axia_id: int,
                report: RunReport, live: bool) -> None:
        cfg = self.cfg
        existing_list = self.axia_gw.get_items([axia_id], list(mapped.fields) + list(self._link_fields(item.id)))
        if not existing_list:
            raise AdoError(f"Axia item {axia_id} (linked to client item {item.id}) was not found")
        existing = existing_list[0]
        type_note = ""
        if existing.type != mapped.axia_type:
            if cfg.type_mismatch == "error":
                raise AdoError(f"Axia item {axia_id} is a '{existing.type}', expected '{mapped.axia_type}'")
            type_note = f"linked Axia item is a '{existing.type}' (mapping says '{mapped.axia_type}'); its type is kept"

        changes = plan_changes(mapped, existing, self.axia, cfg.tenant, item.id, cfg.create_only_fields, cfg.copy_tags)
        if not changes:
            if live:
                self.store.put_link(cfg.tenant, item.id, axia_id, digest, item.rev)
            report.add(Action("inbound", item.id, axia_id, "skip", "already in sync", warning=type_note))
            return
        if not live:
            report.add(Action("inbound", item.id, axia_id, "update", "would update", changes, warning=type_note))
            return

        state_change = changes.pop("System.State", None)
        warning = type_note
        if changes:
            self.axia_gw.update_item(axia_id, {ref: new for ref, (_, new) in changes.items()})
        if state_change:
            state_warning = self._apply_state(axia_id, state_change[1], existing.state)
            warning = "; ".join(w for w in (warning, state_warning) if w)
            changes["System.State"] = state_change
        self.store.put_link(cfg.tenant, item.id, axia_id, None if state_warning_present(warning, type_note) else digest, item.rev)
        report.add(Action("inbound", item.id, axia_id, "update", "updated", changes, warning))

    def _sync_comments(self, item: WorkItem, axia_id: int | None, report: RunReport, live: bool) -> None:
        """Copy the client item's comments to Axia, oldest first. One direction only: nothing is ever written to the client."""
        cfg = self.cfg
        if not cfg.comments_inbound:
            return
        source = self.client_gw.get_comments(item.id)
        existing = self.axia_gw.get_comments(axia_id) if axia_id is not None else []
        plans, already = plan_copies(cfg.tenant, item.id, source, existing, cfg.comments_update_edited,
                                     cfg.comment_header, cfg.comments_match_text, cfg.comments_style,
                                     cfg.comments_timezone)
        report.comments_skipped += already
        for plan in plans:
            preview = plain(plan.source.text)[:120]
            what = f"comment #{plan.source.id} by {plan.source.author}"
            if not live:
                report.add(Action("inbound", item.id, axia_id, "create" if plan.kind == "add" else "update",
                                  f"would {'copy' if plan.kind == 'add' else 'update'} {what}",
                                  {"comment": (None, preview)}, entity="comment"))
                continue
            if plan.kind == "add":
                self.axia_gw.add_comment(axia_id, plan.html)
            else:
                self.axia_gw.update_comment(axia_id, plan.axia_comment_id, plan.html)
            report.add(Action("inbound", item.id, axia_id, "create" if plan.kind == "add" else "update",
                              f"{'copied' if plan.kind == 'add' else 'updated'} {what}",
                              {"comment": (None, preview)}, entity="comment"))

    def _apply_state(self, axia_id: int, state: str | None, current: str | None) -> str:
        """Set the state in its own call, so an invalid transition never blocks the other fields."""
        if state is None or state == current:
            return ""
        try:
            self.axia_gw.update_item(axia_id, {"System.State": state})
            return ""
        except AuthError:
            raise
        except AdoError as exc:
            return f"state '{state}' not applied: {exc}"

    # ---- outbound: Axia -> client (whitelisted fields only) ---------------------------------
    def _outbound(self, report: RunReport, live: bool) -> None:
        cfg = self.cfg
        axia_types = list(dict.fromkeys(cfg.types.values()))
        ids = self.axia_gw.find_linked(self.axia.link_tenant_field, cfg.tenant, axia_types, self._since("outbound"))
        wanted = list(cfg.outbound_fields) + [self.axia.link_tenant_field, self.axia.link_id_field]
        failed = False
        newest: str | None = None
        for axia_item in self.axia_gw.get_items(ids, wanted):
            try:
                self._outbound_one(axia_item, report, live)
            except AuthError:
                raise
            except Exception as exc:                              # noqa: BLE001
                log.exception("outbound item %s failed", axia_item.id)
                report.add(Action("outbound", None, axia_item.id, "error", message=str(exc)))
                failed = True
            if axia_item.changed and (newest is None or parse_ts(axia_item.changed) > parse_ts(newest)):
                newest = axia_item.changed
        if live and not failed and newest:
            self.store.set_watermark(cfg.tenant, "outbound", newest)

    def _outbound_one(self, axia_item: WorkItem, report: RunReport, live: bool) -> None:
        cfg = self.cfg
        raw_id = axia_item.get(self.axia.link_id_field)
        if raw_id in (None, ""):
            report.add(Action("outbound", None, axia_item.id, "skip", "no client id on the Axia item"))
            return
        client_id = int(raw_id)
        desired = map_outbound(axia_item, cfg)
        if not desired:
            report.add(Action("outbound", client_id, axia_item.id, "skip", "no whitelisted values to send"))
            return
        digest = outbound_hash(desired)
        link = self.store.get_link(cfg.tenant, client_id)
        if link and link.outbound_hash == digest:
            report.add(Action("outbound", client_id, axia_item.id, "skip", "unchanged since last sync"))
            return
        current = self.client_gw.get_items([client_id], list(desired))
        if not current:
            raise AdoError(f"client item {client_id} not found (linked from Axia item {axia_item.id})")
        changes = diff_fields(desired, current[0].fields)
        if not changes:
            if live:
                self.store.set_outbound_hash(cfg.tenant, client_id, axia_item.id, digest)
            report.add(Action("outbound", client_id, axia_item.id, "skip", "already in sync"))
            return
        if not live:
            report.add(Action("outbound", client_id, axia_item.id, "update", "would update client", changes))
            return
        self.client_gw.update_item(client_id, {ref: new for ref, (_, new) in changes.items()})
        self.store.set_outbound_hash(cfg.tenant, client_id, axia_item.id, digest)
        report.add(Action("outbound", client_id, axia_item.id, "update", "updated client", changes))
