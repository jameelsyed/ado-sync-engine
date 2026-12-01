"""Read-only audit: compares a client org with the Axia org and reports how items map.

This module only reads. It never writes to either organization, never touches the sync state
database, and never runs the sync engine. It reuses the same mapping code the sync uses
(map_inbound and plan_changes), so the report predicts exactly what a live sync would do.
"""
from __future__ import annotations

import difflib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from . import wiql
import html as _html

from .comments import LEGACY_DATE, classify, legacy_copies, plain
from .config import IDENTITY_FIELDS, AxiaConfig, ClientConfig, in_area
from .errors import AdoError, AuthError, ConfigError, WriteBlocked
from .timezones import get_zone
from .mapping import map_inbound, plan_changes
from .models import WorkItem, fmt_ts, parse_ts

EXTRA_FIELDS = ["System.AreaPath", "System.TeamProject", "System.CreatedDate"]


@dataclass
class Check:
    level: str          # OK | WARN | FAIL
    area: str
    message: str
    ctype: str | None = None    # client type this check is about; a FAIL here blocks only that type
    blocks_analysis: bool = True   # False: a FAIL that matters for creating items, not for reading them


@dataclass
class MatchRow:
    hino: WorkItem
    axia: WorkItem
    hino_url: str
    axia_url: str
    expected_type: str | None
    type_ok: bool
    state_target: str | None
    state_status: str          # same | differs | unmapped | no mapping configured
    title_same: bool
    changes: dict[str, tuple[Any, Any]]
    error: str = ""
    axia_area: str = ""
    axia_iteration: str = ""
    in_client_area: bool | None = None      # None when the client has no area path configured
    client_tags: str = ""
    axia_tags: str = ""
    tag_check: str = ""                     # same | Axia has extra | client has extra | differs
    description_check: str = ""             # same | Axia has more | differs | "" (description not mapped)


@dataclass
class MissingRow:
    hino: WorkItem
    hino_url: str
    axia_type: str
    mapped_state: str | None
    unmapped_state: str | None
    parent_path: list[str]
    skip_reason: str
    hints: list[tuple[WorkItem, float, str]] = field(default_factory=list)   # (axia item, score, axia url)
    land_area: str = ""
    land_iteration: str = ""
    comment_count: int = 0


@dataclass
class ConventionRow:
    hino_id: int
    axia_id: int
    expected_title: str
    actual_title: str
    title_ok: bool
    expected_description_prefix: str
    actual_description_start: str
    description_prefix_ok: bool


@dataclass
class CommentRow:
    hino_id: int
    axia_id: int
    hino_total: int
    axia_total: int
    by_marker: int          # already copied by this tool
    by_legacy: int          # already copied by the earlier sync (found by its comment id)
    by_text: int            # already in Axia with the same text (an earlier copy by another tool)
    to_copy: int            # a live sync would copy these
    sample_axia_start: str  # start of an Axia comment that matched by text, to show the earlier format


@dataclass
class OrphanRow:
    axia: WorkItem
    axia_url: str
    hino_id: int
    reason: str


@dataclass
class AuditResult:
    tenant: str
    started: str
    finished: str = ""
    checks: list[Check] = field(default_factory=list)
    fatal: bool = False
    hino_total: int = 0
    hino_by_type: Counter = field(default_factory=Counter)
    matched: list[MatchRow] = field(default_factory=list)
    missing: list[MissingRow] = field(default_factory=list)
    unmapped_type: list[tuple[WorkItem, str, str]] = field(default_factory=list)   # (item, url, note)
    orphans: list[OrphanRow] = field(default_factory=list)
    duplicates: dict[int, list[WorkItem]] = field(default_factory=dict)
    bad_links: list[WorkItem] = field(default_factory=list)
    axia_tagged_unlinked: list[tuple[WorkItem, str]] = field(default_factory=list)
    axia_linked_total: int = 0
    state_inventory: Counter = field(default_factory=Counter)   # (hino type, hino state) -> n
    state_pairs: Counter = field(default_factory=Counter)       # (hino type, hino state, axia state) -> n
    notes: list[str] = field(default_factory=list)
    blocked_types: dict[str, list[str]] = field(default_factory=dict)   # client type -> reasons it was excluded
    preflight_only: bool = False
    area_path: str = ""
    iteration_path: str = ""
    outside_area: list[tuple[WorkItem, str]] = field(default_factory=list)   # linked Axia items outside the client area
    convention: list[ConventionRow] = field(default_factory=list)            # title and description prefix checks
    observed_title_prefixes: Counter = field(default_factory=Counter)        # prefix seen on matched Axia titles
    looks_synced_unlinked: list[tuple[WorkItem, str]] = field(default_factory=list)   # title prefix present, no link
    comment_rows: list[CommentRow] = field(default_factory=list)
    comments_checked: bool = False
    comments_on_missing: int = 0
    legacy_pairs: int = 0                                       # earlier copies matched to a client comment by id
    legacy_author_matches: int = 0
    legacy_date_votes: Counter = field(default_factory=Counter)  # time zone -> earlier copies whose date matches in it
    skipped_zones: list[str] = field(default_factory=list)       # zones that could not be loaded (tzdata missing)


# ---- preflight ----------------------------------------------------------------------------------
def preflight(cfg: ClientConfig, axia_cfg: AxiaConfig, client_gw, axia_gw) -> list[Check]:
    checks: list[Check] = []
    mapped_axia_types = sorted(set(cfg.types.values()))
    client_desc = client_gw.describe(only=list(cfg.types))
    axia_desc = axia_gw.describe(only=mapped_axia_types)
    checks.append(Check("OK", "Connection", f"Client org readable ({len(client_desc)} work item types visible)"))
    checks.append(Check("OK", "Connection", f"Axia org readable ({len(axia_desc)} work item types visible)"))
    axia_meta = axia_gw.field_info() if any(src in IDENTITY_FIELDS for src in cfg.inbound_fields) else {}

    for ctype, atype in cfg.types.items():
        c = client_desc.get(ctype)
        a = axia_desc.get(atype)
        if c is None:
            checks.append(Check("FAIL", "Types", f"Client has no work item type '{ctype}'", ctype))
        if a is None:
            checks.append(Check("FAIL", "Types", f"Axia has no work item type '{atype}'", ctype))
        if c is None or a is None:
            continue
        for src, dst in cfg.inbound_fields.items():
            if src not in c["fields"]:
                checks.append(Check("FAIL", "Fields", f"Client type '{ctype}' has no field '{src}'", ctype))
            if dst not in a["fields"]:
                checks.append(Check("FAIL", "Fields", f"Axia type '{atype}' has no field '{dst}'", ctype))
        for ref in (axia_cfg.link_tenant_field, axia_cfg.link_id_field):
            if ref not in a["fields"]:
                checks.append(Check("FAIL", "Link fields", f"Axia type '{atype}' has no link field '{ref}'", ctype))
        for src, dst in cfg.inbound_fields.items():
            if src in IDENTITY_FIELDS:
                meta = axia_meta.get(dst)
                if meta and (meta.get("is_identity") or meta.get("type") == "identity"):
                    checks.append(Check("FAIL", "Fields", f"Axia field '{dst}' is an identity field. A person from the client org "
                                        "cannot be written into it. Use a text field.", ctype))
                elif meta is None and dst in a["fields"]:
                    checks.append(Check("WARN", "Fields", f"Could not read the type of Axia field '{dst}'; make sure it is a text field.", ctype))
        state_map = cfg.states.get(ctype, {})
        if not state_map:
            checks.append(Check("WARN", "States", f"No state mapping configured for '{ctype}'; every state will show as unmapped", ctype))
        for client_state, target in state_map.items():
            if target not in a["states"]:
                checks.append(Check("FAIL", "States", f"'{ctype}' state '{client_state}' maps to '{target}', "
                                    f"which Axia '{atype}' does not have (has: {', '.join(a['states'])})", ctype))
    checks.extend(_placement_checks(cfg, axia_cfg, axia_gw))
    if cfg.outbound_enabled:
        checks.append(Check("WARN", "Outbound", "Outbound write-back is enabled in config. The audit never uses it."))
    if not any(c.level == "FAIL" for c in checks):
        checks.append(Check("OK", "Preflight", "All configured types, fields, link fields, and state targets exist"))
    return checks


def _placement_checks(cfg: ClientConfig, axia_cfg: AxiaConfig, axia_gw) -> list[Check]:
    area = cfg.axia_area_path
    iteration = cfg.axia_iteration_path
    checks: list[Check] = []
    if not area:
        checks.append(Check("WARN", "Placement", "No axia_defaults.area_path for this client. The area path identifies the "
                            "client in Axia, so a live sync refuses to create items until one is set, and the audit "
                            "cannot limit its searches to this client."))
    if not iteration:
        checks.append(Check("WARN", "Placement", "No axia_defaults.iteration_path for this client. "
                            "New Axia items would land in the project's default iteration."))
    if not (area or iteration):
        return checks
    paths = axia_gw.classification_paths()
    for label, value, known in (("area", area, paths["areas"]), ("iteration", iteration, paths["iterations"])):
        if not value:
            continue
        if value.lower() in {p.lower() for p in known}:
            checks.append(Check("OK", "Placement", f"Axia {label} path exists: {value}"))
        else:
            near = difflib.get_close_matches(value, sorted(known), n=3, cutoff=0.5)
            hint = f" Closest existing paths: {'; '.join(near)}." if near else ""
            checks.append(Check("FAIL", "Placement", f"Axia {label} path '{value}' does not exist, so creating items would be "
                                f"rejected.{hint}", blocks_analysis=False))
    return checks


# ---- helpers ------------------------------------------------------------------------------------
class ParentResolver:
    def __init__(self, gateway, depth: int):
        self.gw, self.depth, self.cache = gateway, depth, {}

    def path(self, item: WorkItem) -> list[str]:
        out: list[str] = []
        parent_id, hops = item.get("System.Parent"), 0
        while parent_id and hops < self.depth:
            if parent_id not in self.cache:
                found = self.gw.get_items([parent_id], ["System.Title", "System.Parent"])
                self.cache[parent_id] = found[0] if found else None
            parent = self.cache[parent_id]
            if parent is None:
                break
            out.append(f"{parent.type}: {parent.title}")
            parent_id, hops = parent.get("System.Parent"), hops + 1
        return list(reversed(out))


def _norm_title(title: str, prefix: str = "") -> str:
    if prefix and (title or "").startswith(prefix.strip()):
        title = title[len(prefix.strip()):]
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", title or "").lower()).strip()


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _description_check(cfg: ClientConfig, hino: WorkItem, axia: WorkItem, mapped) -> str:
    """Would the sync lose content? Compares the client description with the Axia one, ignoring our prefix."""
    dst = next((d for src, d in cfg.inbound_fields.items() if src == "System.Description"), None)
    if dst is None:
        return ""
    prefix = plain(mapped.context.get("description_prefix", ""))
    axia_text = plain(str(axia.get(dst) or ""))
    if prefix and axia_text.startswith(prefix):
        axia_text = axia_text[len(prefix):].strip()
    client_text = plain(str(hino.get("System.Description") or ""))
    if axia_text == client_text:
        return "same"
    return "Axia has more" if client_text and client_text in axia_text else "differs"


def _tag_check(client_tags: list[str], axia_tags: list[str]) -> str:
    c = {t.lower() for t in client_tags}
    a = {t.lower() for t in axia_tags}
    if c == a:
        return "same"
    if c < a:
        return "Axia has extra"
    if a < c:
        return "client has extra"
    return "differs"


def _state_status(cfg: ClientConfig, hino: WorkItem, axia: WorkItem) -> tuple[str | None, str]:
    mapping = cfg.states.get(hino.type, {})
    if not mapping:
        return None, "no mapping configured"
    target = mapping.get(hino.state)
    if target is None:
        return None, "unmapped"
    return target, "same" if target == axia.state else "differs"


# ---- main ---------------------------------------------------------------------------------------
def run_audit(cfg: ClientConfig, axia_cfg: AxiaConfig, client_gw, axia_gw, title_hints: bool = True,
              max_axia_scan: int = 5000, preflight_only: bool = False, check_comments: bool = True) -> AuditResult:
    result = AuditResult(tenant=cfg.tenant, started=fmt_ts(datetime.now(timezone.utc)), preflight_only=preflight_only)
    try:
        result.checks = preflight(cfg, axia_cfg, client_gw, axia_gw)
    except AuthError as exc:
        result.checks.append(Check("FAIL", "Connection", f"Access refused. Check the token and its scope. {exc}"))
    except AdoError as exc:
        result.checks.append(Check("FAIL", "Connection", f"Could not read from Azure DevOps. {exc}"))
    failures = [c for c in result.checks if c.level == "FAIL"]
    for c in failures:
        if c.ctype:
            result.blocked_types.setdefault(c.ctype, []).append(c.message)
    global_failure = any(not c.ctype and c.blocks_analysis for c in failures)
    result.fatal = global_failure or bool(cfg.types and set(cfg.types) <= set(result.blocked_types))
    if result.fatal or preflight_only:
        result.finished = fmt_ts(datetime.now(timezone.utc))
        return result
    effective = replace(cfg, types={k: v for k, v in cfg.types.items() if k not in result.blocked_types})
    if result.blocked_types:
        result.notes.append("Excluded from the analysis because of FAIL checks: " + ", ".join(sorted(result.blocked_types)))
    try:
        _analyze(result, effective, axia_cfg, client_gw, axia_gw, title_hints, max_axia_scan, check_comments)
    except (AuthError, AdoError) as exc:
        result.fatal = True
        result.checks.append(Check("FAIL", "Analysis", f"Stopped while reading: {exc}"))
    result.finished = fmt_ts(datetime.now(timezone.utc))
    return result


def _analyze(r: AuditResult, cfg: ClientConfig, axia_cfg: AxiaConfig, client_gw, axia_gw,
             title_hints: bool, max_axia_scan: int, check_comments: bool = True) -> None:
    # 1. Everything in the client org that carries the sync tag (all types, all states).
    ids = client_gw.find_changed([], cfg.selector_tag, None, cfg.selector_extra_wiql)
    client_fields = list(dict.fromkeys(list(cfg.inbound_fields) + EXTRA_FIELDS))
    hino_items = client_gw.get_items(ids, client_fields)
    r.hino_total = len(hino_items)
    r.hino_by_type = Counter(i.type for i in hino_items)
    hino_by_id = {i.id: i for i in hino_items}
    for i in hino_items:
        r.state_inventory[(i.type, i.state or "")] += 1

    # 2. Everything in Axia that is linked to this client.
    axia_ids = axia_gw.find_linked(axia_cfg.link_tenant_field, cfg.tenant, [], None)
    area = cfg.axia_area_path
    r.area_path = area
    r.iteration_path = cfg.axia_iteration_path
    axia_fields = list(dict.fromkeys(list(cfg.inbound_fields.values()) +
                                     [axia_cfg.link_tenant_field, axia_cfg.link_id_field,
                                      "System.AreaPath", "System.IterationPath"]))
    axia_items = axia_gw.get_items(axia_ids, axia_fields)
    r.axia_linked_total = len(axia_items)
    links: dict[int, list[WorkItem]] = defaultdict(list)
    for a in axia_items:
        raw = a.get(axia_cfg.link_id_field)
        try:
            links[int(raw)].append(a)
        except (TypeError, ValueError):
            r.bad_links.append(a)
    r.duplicates = {k: v for k, v in links.items() if len(v) > 1}
    if area:
        r.outside_area = [(a, axia_gw.item_url(a.id)) for a in axia_items
                          if not in_area(a.get("System.AreaPath"), area)]

    resolver = ParentResolver(client_gw, cfg.parent_depth)
    missing_rows: list[MissingRow] = []

    # 3. Classify each tagged client item.
    for h in sorted(hino_items, key=lambda x: x.id):
        hurl = client_gw.item_url(h.id)
        if h.type not in cfg.types:
            linked = " (an Axia item is linked to it)" if h.id in links else ""
            if h.type in r.blocked_types:
                why = f"type '{h.type}' is excluded because a preflight check failed: {r.blocked_types[h.type][0]}"
            else:
                why = f"type '{h.type}' is not in the type mapping, so it is never synced"
            r.unmapped_type.append((h, hurl, why + linked))
            continue
        path = resolver.path(h) if cfg.parent_path else []
        mapped = map_inbound(h, cfg, path, hurl)
        found = links.get(h.id, [])
        if not found:
            skip = f"state '{h.state}' is in create_skip_client_states" if h.state in cfg.create_skip_states else ""
            missing_rows.append(MissingRow(h, hurl, mapped.axia_type, mapped.state, mapped.unmapped_state,
                                           resolver.path(h) if not cfg.parent_path else path, skip,
                                           land_area=area, land_iteration=r.iteration_path))
            continue
        a = found[0]
        target, status = _state_status(cfg, h, a)
        type_ok = a.type == mapped.axia_type
        r.matched.append(MatchRow(
            hino=h, axia=a, hino_url=hurl, axia_url=axia_gw.item_url(a.id), expected_type=mapped.axia_type,
            type_ok=type_ok, state_target=target, state_status=status,
            title_same=(a.title.strip() == str(mapped.fields.get("System.Title", "")).strip()),
            changes=plan_changes(mapped, a, axia_cfg, cfg.tenant, h.id, cfg.create_only_fields, cfg.copy_tags),
            error="" if type_ok else (
                f"Axia item is a '{a.type}' but the mapping says '{mapped.axia_type}'. The sync keeps the existing type."
                if cfg.type_mismatch == "keep" else
                f"Axia item is a '{a.type}', the sync expects '{mapped.axia_type}' and would stop on this item"),
            axia_area=a.get("System.AreaPath") or "", axia_iteration=a.get("System.IterationPath") or "",
            in_client_area=(in_area(a.get("System.AreaPath"), area) if area else None),
            client_tags="; ".join(h.tags), axia_tags="; ".join(a.tags), tag_check=_tag_check(h.tags, a.tags),
            description_check=_description_check(cfg, h, a, mapped)))
        r.state_pairs[(h.type, h.state or "", a.state or "")] += 1
        _check_convention(r, h, a, mapped)
    r.missing = missing_rows

    if check_comments:
        try:
            _compare_comments(r, cfg, client_gw, axia_gw)
        except WriteBlocked:
            raise
        except Exception as exc:                                  # noqa: BLE001 (optional step: never stop the audit)
            r.comments_checked, r.comment_rows, r.comments_on_missing = False, [], 0
            for row in r.missing:
                row.comment_count = 0
            r.notes.append(f"The comment comparison could not finish ({type(exc).__name__}: {exc}). "
                           "Everything else in this report is complete. Re-run with --no-comments to skip that step.")

    # 4. Axia items that point at a client item that is not in the tagged set.
    stray_ids = sorted(set(links) - set(hino_by_id))
    looked_up: dict[int, WorkItem] = {}
    for chunk in _chunks(stray_ids, 200):
        for item in client_gw.get_items(chunk, ["System.TeamProject"]):
            looked_up[item.id] = item
    for hid in stray_ids:
        found_item = looked_up.get(hid)
        if found_item is None:
            reason = "client item not found (deleted, wrong id, or no access)"
        elif found_item.get("System.TeamProject") and found_item.get("System.TeamProject") != cfg.client.project:
            reason = f"client item is in another project ('{found_item.get('System.TeamProject')}')"
        elif cfg.selector_tag.lower() not in [t.lower() for t in found_item.tags]:
            reason = f"client item exists but no longer has the tag '{cfg.selector_tag}'"
        else:
            reason = "client item exists but was not selected by the selector (check extra_wiql)"
        for a in links[hid]:
            r.orphans.append(OrphanRow(a, axia_gw.item_url(a.id), hid, reason))

    # 5. Axia items carrying the sync tag but no client link at all.
    tagged_ids = axia_gw.find_changed([], axia_cfg.tag, None, wiql.under_area(area) if area else "")
    for a in axia_gw.get_items(tagged_ids, [axia_cfg.link_tenant_field, axia_cfg.link_id_field]):
        if not a.get(axia_cfg.link_tenant_field) and not a.get(axia_cfg.link_id_field):
            r.axia_tagged_unlinked.append((a, axia_gw.item_url(a.id)))

    # 6. Possible existing Axia matches for the missing items (title similarity, hints only).
    if title_hints and (missing_rows or cfg.title_prefix):
        _add_title_hints(r, cfg, axia_cfg, axia_gw, missing_rows, max_axia_scan, area)


ZONES = ["UTC", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles"]


def _compare_comments(r: AuditResult, cfg: ClientConfig, client_gw, axia_gw) -> None:
    """Read-only: how many client comments exist, and how many are already in Axia (marker, earlier sync, or text)."""
    r.comments_checked = True
    for m in r.matched:
        source = client_gw.get_comments(m.hino.id)
        existing = axia_gw.get_comments(m.axia.id)
        rows = classify(cfg.tenant, m.hino.id, source, existing, cfg.comments_match_text)
        sample = next((a for _, st, a in rows if st == "text" and a is not None), None)
        r.comment_rows.append(CommentRow(
            hino_id=m.hino.id, axia_id=m.axia.id, hino_total=len(rows), axia_total=len([c for c in existing if not c.is_deleted]),
            by_marker=sum(1 for _, st, _ in rows if st == "marker"), by_legacy=sum(1 for _, st, _ in rows if st == "legacy"),
            by_text=sum(1 for _, st, _ in rows if st == "text"), to_copy=sum(1 for _, st, _ in rows if st == "new"),
            sample_axia_start=(sample.text[:300] if sample else "")))
        _check_legacy_dates(r, rows)
    for row in r.missing:
        if row.skip_reason:
            continue
        row.comment_count = len([c for c in client_gw.get_comments(row.hino.id) if not c.is_deleted and plain(c.text)])
        r.comments_on_missing += row.comment_count


def _check_legacy_dates(r: AuditResult, rows) -> None:
    """For copies made by the earlier sync, learn which time zone its header dates were written in."""
    for comment, status, axia in rows:
        if status != "legacy" or axia is None or not comment.created:
            continue
        found = LEGACY_DATE.search(_html.unescape(axia.text or ""))
        if not found:
            continue
        r.legacy_pairs += 1
        if found.group("author").strip() == (comment.author or "").strip():
            r.legacy_author_matches += 1
        for zone in ZONES:
            try:
                local = parse_ts(comment.created).astimezone(get_zone(zone))
            except ConfigError:
                if zone not in r.skipped_zones:
                    r.skipped_zones.append(zone)
                continue
            if local.strftime("%m/%d/%Y %H:%M:%S") == found.group("when"):
                r.legacy_date_votes[zone] += 1


def _add_title_hints(r: AuditResult, cfg: ClientConfig, axia_cfg: AxiaConfig, axia_gw,
                     rows: list[MissingRow], cap: int, area: str = "") -> None:
    axia_types = sorted(set(cfg.types.values()))
    cand_ids = axia_gw.find_unlinked(axia_cfg.link_tenant_field, axia_types, cap, area or None)
    r.notes.append(f"Title hints searched unlinked Axia items {'under area path ' + area if area else 'in the whole project (no client area path set)'}.")
    if len(cand_ids) >= cap:
        r.notes.append(f"Title hints looked at the first {cap} unlinked Axia items only (raise --max-axia-scan to see more).")
    candidates: list[WorkItem] = []
    for chunk in _chunks(cand_ids, 200):
        candidates.extend(axia_gw.get_items(chunk, ["System.Title"]))
    marker = cfg.title_prefix.strip()
    if marker:
        r.looks_synced_unlinked = [(c, axia_gw.item_url(c.id)) for c in candidates if c.title.startswith(marker)]
    by_norm: dict[str, list[WorkItem]] = defaultdict(list)
    for c in candidates:
        by_norm[_norm_title(c.title, cfg.title_prefix)].append(c)
    norms = [n for n in by_norm if n]
    for row in rows:
        want = _norm_title(row.hino.title, cfg.title_prefix)
        if not want:
            continue
        close = difflib.get_close_matches(want, norms, n=3, cutoff=0.8)
        for n in close:
            score = difflib.SequenceMatcher(None, want, n).ratio()
            for c in by_norm[n][:2]:
                row.hints.append((c, round(score, 2), axia_gw.item_url(c.id)))
        row.hints.sort(key=lambda h: -h[1])
        row.hints = row.hints[:3]


def _ws(text: str) -> str:
    return " ".join((text or "").split())


def _check_convention(r: AuditResult, hino: WorkItem, axia: WorkItem, mapped) -> None:
    """Compare an existing Axia item with what this config would write, and note the prefix actually in use."""
    expected_title = str(mapped.fields.get("System.Title", ""))
    prefix = mapped.context.get("description_prefix", "")
    actual_desc = str(axia.get("System.Description") or "")
    hino_title = hino.title.strip()
    if hino_title and axia.title.strip().endswith(hino_title):
        r.observed_title_prefixes[axia.title.strip()[: len(axia.title.strip()) - len(hino_title)]] += 1
    else:
        r.observed_title_prefixes["(Axia title does not end with the client title)"] += 1
    r.convention.append(ConventionRow(
        hino_id=hino.id, axia_id=axia.id,
        expected_title=expected_title, actual_title=axia.title,
        title_ok=_ws(axia.title) == _ws(expected_title),
        expected_description_prefix=prefix, actual_description_start=actual_desc[: max(len(prefix), 200) + 60],
        description_prefix_ok=(not prefix) or _ws(actual_desc).startswith(_ws(prefix))))


# ---- derived views ------------------------------------------------------------------------------
def suggest_states(r: AuditResult, cfg: ClientConfig) -> dict[str, dict[str, tuple[str, int, bool]]]:
    """Observed client state to Axia state pairs among matched items: {type: {client state: (axia state, n, ambiguous)}}."""
    grouped: dict[tuple[str, str], Counter] = defaultdict(Counter)
    for (ctype, cstate, astate), n in r.state_pairs.items():
        grouped[(ctype, cstate)][astate] += n
    out: dict[str, dict[str, tuple[str, int, bool]]] = defaultdict(dict)
    for (ctype, cstate), counter in sorted(grouped.items()):
        ranked = counter.most_common()
        top_state, top_n = ranked[0]
        ambiguous = len(ranked) > 1 and ranked[1][1] >= max(1, 0.25 * sum(counter.values()))
        out[ctype][cstate] = (top_state, top_n, ambiguous)
    return out
