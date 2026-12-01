from __future__ import annotations

import hashlib
import html
import importlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import IDENTITY_FIELDS, AxiaConfig, ClientConfig
from .errors import ConfigError
from .models import WorkItem


@dataclass
class Mapped:
    axia_type: str
    fields: dict[str, Any]                 # Axia field ref -> value (without State)
    state: str | None = None               # mapped Axia state, if any
    unmapped_state: str | None = None      # client state with no mapping
    context: dict[str, Any] = field(default_factory=dict)

    def payload_hash(self) -> str:
        payload = {"t": self.axia_type, "f": self.fields, "s": self.state}
        if self.context.get("copy_tags"):                       # a tag added in the client must count as a change
            payload["tags"] = sorted(t.lower() for t in self.context.get("client_tags", []))
        blob = json.dumps(payload, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def desired(self) -> dict[str, Any]:
        out = dict(self.fields)
        if self.state is not None:
            out["System.State"] = self.state
        return out


def norm(value: Any) -> str:
    """Comparison form: whitespace-only differences (common after Azure DevOps re-saves HTML) are not changes."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(str(value).split())


def diff_fields(desired: dict[str, Any], current: dict[str, Any]) -> dict[str, tuple[Any, Any]]:
    return {ref: (current.get(ref), new) for ref, new in desired.items() if norm(current.get(ref)) != norm(new)}


def identity_text(value: Any, fmt: str = "display_name") -> str:
    """A person from the client org, written as plain text. Accepts the API object or the string 'Name <email>'."""
    if value in (None, ""):
        return ""
    if isinstance(value, dict):
        name = str(value.get("displayName") or value.get("display_name") or "")
        email = str(value.get("uniqueName") or value.get("unique_name") or "")
    else:
        text = str(value)
        found = re.match(r"^(.*?)\s*<([^>]*)>\s*$", text)
        name, email = (found.group(1), found.group(2)) if found else (text, "")
    if fmt == "email":
        return email or name
    if fmt == "display_name_email" and email:
        return f"{name} <{email}>"
    return name


def render_template(template: str, values: dict[str, str]) -> str:
    """Replace {placeholders} one by one, so stray braces in the template never raise errors."""
    out = template
    for key, value in values.items():
        out = out.replace("{" + key + "}", value)
    return out


def source_link(cfg: ClientConfig, item: WorkItem, fallback_url: str) -> str:
    """The client item link as the old sync wrote it, when the config says how; otherwise the gateway's link."""
    if cfg.source_url_template:
        return cfg.source_url_template.replace("{id}", str(item.id))
    return fallback_url


def title_with_prefix(title: str, prefix: str) -> str:
    if prefix and not title.startswith(prefix):
        title = prefix + title
    return title[:255]                                       # Azure DevOps rejects longer titles


def load_hook(ref: str | None) -> Callable | None:
    """Resolve "package.module:function". Hooks cover client nuances config cannot express."""
    if not ref:
        return None
    module_name, _, func_name = ref.partition(":")
    try:
        return getattr(importlib.import_module(module_name), func_name)
    except (ImportError, AttributeError) as exc:
        raise ConfigError(f"hook '{ref}' could not be loaded: {exc}") from exc


def map_inbound(item: WorkItem, cfg: ClientConfig, parent_path: list[str], source_url: str) -> Mapped:
    if item.type not in cfg.types:
        raise ConfigError(f"type '{item.type}' is not mapped for {cfg.tenant}")
    fields: dict[str, Any] = {}
    for src, dst in cfg.inbound_fields.items():
        value = item.get(src)
        if src in IDENTITY_FIELDS:                 # a person becomes text; no assignee clears the Axia field
            fields[dst] = identity_text(value, cfg.identity_format)
        elif value is not None:
            fields[dst] = value
    if "System.Title" in fields:
        fields["System.Title"] = title_with_prefix(str(fields["System.Title"]), cfg.title_prefix)
    rendered_prefix = ""
    if cfg.description_prefix:
        rendered_prefix = render_template(cfg.description_prefix, {
            "tenant": html.escape(cfg.tenant),
            "id": str(item.id),
            "type": html.escape(item.type),
            "source_url": html.escape(source_link(cfg, item, source_url), quote=True),
            "parent_path": html.escape(" > ".join(parent_path)),
        })
        fields["System.Description"] = rendered_prefix + str(fields.get("System.Description", ""))

    state_map = cfg.states.get(item.type, {})
    target = state_map.get(item.state) if item.state else None
    mapped = Mapped(
        axia_type=cfg.types[item.type],
        fields=fields,
        state=target,
        unmapped_state=(item.state if item.state and target is None else None),
        context={"description_prefix": rendered_prefix, "client_tags": list(item.tags), "copy_tags": cfg.copy_tags},
    )
    hook = load_hook(cfg.hook)
    if hook:
        mapped = hook(mapped, item, {"tenant": cfg.tenant, "parent_path": parent_path}) or mapped
    return mapped


def map_outbound(axia_item: WorkItem, cfg: ClientConfig) -> dict[str, Any]:
    """Whitelisted Axia values to write back to the client: client field ref -> value."""
    out: dict[str, Any] = {}
    for axia_ref, client_ref in cfg.outbound_fields.items():
        value = axia_item.get(axia_ref)
        if value is not None:
            out[client_ref] = value
    return out


def outbound_hash(values: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def plan_changes(mapped: Mapped, existing: WorkItem, axia_cfg: AxiaConfig, tenant: str, client_id: int,
                 skip_fields: tuple[str, ...] | list[str] = (), copy_tags: bool = False) -> dict[str, tuple[Any, Any]]:
    """Exactly what the sync would change on an existing Axia item. Shared by the engine and the read-only audit.
    skip_fields are set at creation only (for example System.State or Priority) and never compared afterwards."""
    desired = {k: v for k, v in mapped.desired().items() if k not in skip_fields}
    changes = diff_fields(desired, existing.fields)
    wanted = list(existing.tags)
    known = {t.lower() for t in wanted}
    extra = [axia_cfg.tag] + (list(mapped.context.get("client_tags", [])) if copy_tags else [])
    for tag in extra:
        if tag.lower() not in known:
            wanted.append(tag)
            known.add(tag.lower())
    if len(wanted) != len(existing.tags):
        changes["System.Tags"] = (existing.get("System.Tags"), "; ".join(wanted))
    links = {axia_cfg.link_tenant_field: tenant, axia_cfg.link_id_field: client_id}
    for ref, value in links.items():
        if str(existing.get(ref) or "") != str(value):
            changes[ref] = (existing.get(ref), value)
    return changes
