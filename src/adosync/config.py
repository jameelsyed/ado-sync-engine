from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .errors import ConfigError
from .timezones import get_zone

IDENTITY_FIELDS = {"System.AssignedTo", "System.CreatedBy", "System.ChangedBy"}
IDENTITY_FORMATS = ("display_name", "display_name_email", "email")

PLACEMENT_REASON = ("the Axia area path identifies the client and the iteration is owned by sprint planning; "
                    "set them under axia_defaults instead")

IDENTITY_REASON = ("people differ between organizations, so an identity field cannot be written. "
                   "Map the person into a text field instead, for example Custom.ExternalADOWorkItemAssignedTo")

# Never usable as a source or a destination:
FORBIDDEN_FIELDS = {
    "System.AreaPath": PLACEMENT_REASON,
    "System.IterationPath": PLACEMENT_REASON,
}
# Allowed as a SOURCE only (the person is written as text into a custom field), never as a destination or in outbound:
IDENTITY_FORBIDDEN = {ref: IDENTITY_REASON for ref in IDENTITY_FIELDS}


@dataclass
class OrgConfig:
    org_url: str
    project: str
    pat_secret: str


@dataclass
class AxiaConfig:
    org: OrgConfig
    tag: str
    link_tenant_field: str
    link_id_field: str


@dataclass
class ClientConfig:
    tenant: str
    enabled: bool
    mode: str
    client: OrgConfig
    selector_tag: str
    selector_extra_wiql: str
    types: dict[str, str]                       # client type -> Axia type
    states: dict[str, dict[str, str]]           # client type -> {client state: Axia state}
    inbound_fields: dict[str, str]              # client ref -> Axia ref
    title_prefix: str
    description_prefix: str                     # template written before the client description (placeholders below)
    source_url_template: str                    # how the client item link is written, with {id}
    parent_path: bool
    parent_depth: int
    create_skip_states: list[str]
    outbound_enabled: bool
    outbound_fields: dict[str, str]             # Axia ref -> client ref
    hook: str | None
    comments_inbound: bool                      # copy client comments (all history) to Axia. One direction only.
    comments_update_edited: bool                # re-copy a client comment that was edited later
    comment_header: str                         # text before each copied comment ({tenant} {author} {created})
    comments_match_text: bool                   # a comment already in Axia with the same text counts as copied
    comments_style: str                         # adosync (own marker) | legacy (the earlier sync's header, with comment id)
    comments_timezone: str                      # time zone for the date written in the legacy header
    copy_tags: bool                             # copy the client's tags to Axia (additive, never removes a tag)
    identity_format: str                        # how a person is written into a text field
    type_mismatch: str                          # keep | error: linked Axia item of another type than the mapping
    create_only_fields: list[str]               # Axia fields (or System.State) set at creation only
    axia_area_path: str                         # where new Axia items for this client land; identifies the client
    axia_iteration_path: str                    # default iteration for new Axia items for this client
    max_age_hours: float
    overlap_minutes: int
    source_file: str = ""


def norm_path(value) -> str:
    """Azure DevOps paths use backslashes: accept forward slashes, trim stray separators and spaces."""
    text = str(value or "").replace("/", "\\").strip().strip("\\").strip()
    return "\\".join(part.strip() for part in text.split("\\") if part.strip())


def in_area(path: str | None, area: str) -> bool:
    """True when an item's area path is the client area or below it (case-insensitive)."""
    if not area:
        return True
    value = (path or "").lower()
    base = area.lower()
    return value == base or value.startswith(base + "\\")


KNOWN_KEYS = {
    "": {"tenant", "enabled", "mode", "client", "axia_defaults", "selector", "types", "states", "inbound", "outbound",
         "comments", "hook", "health", "overlap_minutes"},
    "client": {"org_url", "project", "pat_secret"},
    "axia_defaults": {"area_path", "iteration_path"},
    "selector": {"tag", "extra_wiql"},
    "inbound": {"fields", "title_prefix", "description_prefix", "source_url_template", "copy_tags", "type_mismatch",
                "create_only_fields", "parent_path", "parent_depth", "create_skip_client_states", "description_footer",
                "identity_format"},
    "outbound": {"enabled", "fields"},
    "comments": {"inbound", "style", "timezone", "update_edited", "skip_if_same_text_exists", "header"},
    "health": {"max_age_hours"},
}


def unknown_keys(data: dict, where: str) -> list[str]:
    """A setting in the wrong place or misspelled must never be ignored silently."""
    homes = {key: section for section, keys in KNOWN_KEYS.items() for key in keys if section}
    problems: list[str] = []
    for section, allowed in KNOWN_KEYS.items():
        block = data if section == "" else data.get(section)
        if not isinstance(block, dict):
            continue
        for key in block:
            if key in allowed:
                continue
            label = f"{section}.{key}" if section else key
            hint = f" It belongs under '{homes[key]}'." if key in homes and homes[key] != section else ""
            problems.append(f"{where}: unknown setting '{label}', so it would be ignored.{hint}")
    return problems


def _need(data: dict, key: str, where: str, problems: list[str]) -> Any:
    if key not in data or data[key] in (None, ""):
        problems.append(f"{where}: missing required key '{key}'")
        return None
    return data[key]


def _org(data: dict, where: str, problems: list[str]) -> OrgConfig:
    return OrgConfig(
        org_url=str(_need(data, "org_url", where, problems) or "").rstrip("/"),
        project=str(_need(data, "project", where, problems) or ""),
        pat_secret=str(_need(data, "pat_secret", where, problems) or ""),
    )


def parse_axia(data: dict) -> AxiaConfig:
    problems: list[str] = []
    links = data.get("link_fields") or {}
    if "defaults" in data:
        raise ConfigError("axia.yaml: placement settings no longer live here. Put area_path and iteration_path under "
                          "axia_defaults in each client file in config/clients/, because they differ per customer.")
    cfg = AxiaConfig(
        org=_org(data, "axia.yaml", problems),
        tag=str(_need(data, "tag", "axia.yaml", problems) or ""),
        link_tenant_field=str(_need(links, "tenant", "axia.yaml link_fields", problems) or ""),
        link_id_field=str(_need(links, "id", "axia.yaml link_fields", problems) or ""),
    )
    if problems:
        raise ConfigError("; ".join(problems))
    return cfg


def parse_client(data: dict, source: str = "") -> ClientConfig:
    where = source or "client config"
    problems: list[str] = unknown_keys(data, where)
    tenant = str(_need(data, "tenant", where, problems) or "")
    mode = str(data.get("mode", "dry_run"))
    if mode not in ("dry_run", "live"):
        problems.append(f"{where}: mode must be dry_run or live (got '{mode}')")

    client = _org(data.get("client") or {}, f"{where} client", problems)
    selector = data.get("selector") or {}
    types = dict(data.get("types") or {})
    if not types:
        problems.append(f"{where}: 'types' must map at least one client type to an Axia type")
    states = {k: dict(v or {}) for k, v in (data.get("states") or {}).items()}
    for t in states:
        if t not in types:
            problems.append(f"{where}: states defined for type '{t}' which is not in 'types'")

    inbound = data.get("inbound") or {}
    inbound_fields = dict(inbound.get("fields") or {})
    if not inbound_fields:
        problems.append(f"{where}: inbound.fields must list at least one field (for example System.Title)")
    for ref in list(inbound_fields) + list(inbound_fields.values()):
        if ref in FORBIDDEN_FIELDS:
            problems.append(f"{where}: field {ref} not allowed ({FORBIDDEN_FIELDS[ref]})")
        if ref == "System.State":
            problems.append(f"{where}: map state through the 'states' section, not inbound.fields")
    for dst in inbound_fields.values():
        if dst in IDENTITY_FORBIDDEN:
            problems.append(f"{where}: field {dst} cannot be a destination ({IDENTITY_REASON})")
    identity_format = str(inbound.get("identity_format", "display_name"))
    if identity_format not in IDENTITY_FORMATS:
        problems.append(f"{where}: inbound.identity_format must be one of {', '.join(IDENTITY_FORMATS)} (got '{identity_format}')")
    if "description_footer" in inbound:
        problems.append(f"{where}: description_footer was replaced by description_prefix (text written BEFORE the "
                        "client description, with {tenant}, {id}, {type}, {source_url}, {parent_path} placeholders)")
    description_prefix = str(inbound.get("description_prefix", "") or "")
    source_url_template = str(inbound.get("source_url_template", "") or "")
    if description_prefix and "System.Description" not in inbound_fields.values():
        problems.append(f"{where}: description_prefix needs System.Description in inbound.fields")
    if source_url_template and "{id}" not in source_url_template:
        problems.append(f"{where}: source_url_template must contain {{id}}")

    outbound = data.get("outbound") or {}
    outbound_fields = dict(outbound.get("fields") or {})
    for ref in list(outbound_fields) + list(outbound_fields.values()):
        if ref in FORBIDDEN_FIELDS or ref in IDENTITY_FORBIDDEN:
            problems.append(f"{where}: field {ref} not allowed ({FORBIDDEN_FIELDS.get(ref) or IDENTITY_REASON})")
        if ref == "System.State":
            problems.append(f"{where}: outbound state is not supported in this version")
    both = set(outbound_fields) & set(inbound_fields.values())
    if both:
        problems.append(f"{where}: field(s) {sorted(both)} are both inbound and outbound (one owner per field)")
    if outbound.get("enabled") and not outbound_fields:
        problems.append(f"{where}: outbound.enabled is true but outbound.fields is empty")

    comments_cfg = data.get("comments") or {}
    style = str(comments_cfg.get("style", "adosync"))
    if style not in ("adosync", "legacy"):
        problems.append(f"{where}: comments.style must be adosync or legacy (got '{style}')")
    if style == "legacy" and comments_cfg.get("update_edited"):
        problems.append(f"{where}: comments.update_edited needs style adosync (the legacy header carries no version)")
    tz_name = str(comments_cfg.get("timezone", "UTC") or "UTC")
    try:
        get_zone(tz_name)
    except ConfigError as exc:
        problems.append(f"{where}: comments.timezone: {exc}")
    mismatch = str(inbound.get("type_mismatch", "keep"))
    if mismatch not in ("keep", "error"):
        problems.append(f"{where}: inbound.type_mismatch must be keep or error (got '{mismatch}')")
    create_only = list(inbound.get("create_only_fields") or [])
    for ref in create_only:
        if ref != "System.State" and ref not in inbound_fields.values():
            problems.append(f"{where}: create_only_fields entry '{ref}' is neither System.State nor an Axia field in inbound.fields")

    if problems:
        raise ConfigError("; ".join(problems))

    return ClientConfig(
        tenant=tenant,
        enabled=bool(data.get("enabled", True)),
        mode=mode,
        client=client,
        selector_tag=str(selector.get("tag", "")),
        selector_extra_wiql=str(selector.get("extra_wiql", "") or ""),
        types=types,
        states=states,
        inbound_fields=inbound_fields,
        title_prefix=str(inbound.get("title_prefix", "") or ""),
        description_prefix=description_prefix,
        source_url_template=source_url_template,
        parent_path=bool(inbound.get("parent_path", False)),
        parent_depth=int(inbound.get("parent_depth", 4)),
        create_skip_states=list(inbound.get("create_skip_client_states") or []),
        outbound_enabled=bool(outbound.get("enabled", False)),
        outbound_fields=outbound_fields,
        hook=data.get("hook"),
        comments_inbound=bool((data.get("comments") or {}).get("inbound", False)),
        comments_update_edited=bool((data.get("comments") or {}).get("update_edited", False)),
        comment_header=str((data.get("comments") or {}).get("header", "") or ""),
        comments_match_text=bool((data.get("comments") or {}).get("skip_if_same_text_exists", True)),
        comments_style=style,
        comments_timezone=tz_name,
        copy_tags=bool(inbound.get("copy_tags", False)),
        identity_format=identity_format,
        type_mismatch=mismatch,
        create_only_fields=create_only,
        axia_area_path=norm_path((data.get("axia_defaults") or {}).get("area_path")),
        axia_iteration_path=norm_path((data.get("axia_defaults") or {}).get("iteration_path")),
        max_age_hours=float((data.get("health") or {}).get("max_age_hours", 6)),
        overlap_minutes=int(data.get("overlap_minutes", 10)),
        source_file=source,
    )


def _read(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as handle:
            return yaml.safe_load(handle) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path.name} is not valid YAML: {exc}. Tip: write Windows paths in single quotes, "
                          f"for example 'Project\\Area'.") from exc


def load_all(config_dir: str | Path) -> tuple[AxiaConfig, list[ClientConfig]]:
    base = Path(config_dir)
    axia_path = base / "axia.yaml"
    if not axia_path.exists():
        raise ConfigError(f"Missing {axia_path}")
    axia = parse_axia(_read(axia_path))
    clients: list[ClientConfig] = []
    problems: list[str] = []
    for path in sorted((base / "clients").glob("*.yaml")):
        if path.name.startswith("_"):
            continue
        try:
            clients.append(parse_client(_read(path), source=path.name))
        except ConfigError as exc:
            problems.append(str(exc))
    seen: set[str] = set()
    areas: dict[str, str] = {}
    for c in clients:
        if c.tenant in seen:
            problems.append(f"duplicate tenant '{c.tenant}' ({c.source_file})")
        seen.add(c.tenant)
        if c.axia_area_path:
            other = areas.get(c.axia_area_path.lower())
            if other:
                problems.append(f"clients '{other}' and '{c.tenant}' share the Axia area path '{c.axia_area_path}'; "
                                "one area path identifies one client")
            areas[c.axia_area_path.lower()] = c.tenant
    if problems:
        raise ConfigError("; ".join(problems))
    return axia, clients
