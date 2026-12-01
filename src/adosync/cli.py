from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .config import load_all
from .errors import AdoSyncError
from .health import evaluate
from .report import write_report
from .runner import default_gateway_factory, run_all
from .secrets import EnvSecretProvider
from .state import SqliteStateStore
from .tls import configure_tls, truthy


def _setup_logging(log_dir: str) -> None:
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(Path(log_dir) / "adosync.log", encoding="utf-8")])


def _pick(clients, tenant):
    chosen = [c for c in clients if c.tenant == tenant]
    if not chosen:
        raise AdoSyncError(f"unknown client '{tenant}'. Known: {[c.tenant for c in clients]}")
    return chosen[0]


def cmd_validate(args, axia, clients, secrets, store) -> int:
    ok = True
    print(f"Axia org: {axia.org.org_url} / {axia.org.project}")
    for cfg in clients:
        problems = []
        for org in (axia.org, cfg.client):
            try:
                secrets.get(org.pat_secret)
            except AdoSyncError as exc:
                problems.append(str(exc))
        if args.connect and not problems:
            for label, org in (("axia", axia.org), ("client", cfg.client)):
                try:
                    types = default_gateway_factory(org, secrets).describe()
                    print(f"  {cfg.tenant} {label}: connected, {len(types)} work item types")
                except AdoSyncError as exc:
                    problems.append(f"{label} connection failed: {exc}")
        status = "OK" if not problems else "PROBLEM"
        ok = ok and not problems
        print(f"[{status}] {cfg.tenant} (mode {cfg.mode}, enabled {cfg.enabled})")
        for p in problems:
            print(f"    - {p}")
    return 0 if ok else 2


def cmd_run(args, axia, clients, secrets, store) -> int:
    only = [args.client] if args.client else None
    if args.client:
        _pick(clients, args.client)
    reports = run_all(axia, clients, secrets, store, mode=args.mode, direction=args.direction, only=only,
                      full_rescan=args.full_rescan)
    exit_code = 0
    for report in reports:
        print(report.summary_line())
        if report.message:
            print(f"    {report.message}")
        if report.unmapped_states:
            print("    unmapped client states (add them to the states section):")
            for key, count in sorted(report.unmapped_states.items()):
                print(f"      {key}  x{count}")
        json_path, csv_path = write_report(report, args.out)
        print(f"    report: {csv_path}")
        if report.status != "ok":
            exit_code = 2
    return exit_code


def cmd_seed(args, axia, clients, secrets, store) -> int:
    cfg = _pick(clients, args.client)
    gw = default_gateway_factory(axia.org, secrets)
    types = list(dict.fromkeys(cfg.types.values()))
    ids = gw.find_linked(axia.link_tenant_field, cfg.tenant, types, None)
    items = gw.get_items(ids, [axia.link_tenant_field, axia.link_id_field])
    added = 0
    for item in items:
        raw = item.get(axia.link_id_field)
        if raw in (None, "") or store.get_link(cfg.tenant, int(raw)):
            continue
        store.put_link(cfg.tenant, int(raw), item.id, None, 0)
        added += 1
    print(f"{cfg.tenant}: {len(items)} Axia items carry a link; {added} added to local state")
    return 0


def cmd_health(args, axia, clients, secrets, store) -> int:
    bad = 0
    for cfg in clients:
        if not cfg.enabled:
            continue
        healthy, reason = evaluate(cfg, store.last_run(cfg.tenant))
        print(f"[{'OK' if healthy else 'ALERT'}] {cfg.tenant}: {reason}")
        bad += 0 if healthy else 1
    return 2 if bad else 0


def cmd_discover(args, axia, clients, secrets, store) -> int:
    if args.side == "axia":
        org = axia.org
    else:
        org = _pick(clients, args.client).client
    gateway = default_gateway_factory(org, secrets)
    described = gateway.describe()
    if args.side == "axia":
        paths = gateway.classification_paths()
        info = gateway.field_info()
        described = {"area_paths": sorted(paths["areas"]), "iteration_paths": sorted(paths["iterations"]),
                     "custom_field_types": {ref: ("identity" if v["is_identity"] else v["type"])
                                            for ref, v in sorted(info.items()) if ref.startswith("Custom.")},
                     "work_item_types": described}
    print(json.dumps(described, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="adosync", description="Multi-client Azure DevOps sync")
    p.add_argument("--config", default="config", help="config directory (default: config)")
    p.add_argument("--db", default="adosync-state.db", help="local state file")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--log-dir", default="logs")
    p.add_argument("--system-certs", action="store_true", help="verify certificates with the operating system store")
    p.add_argument("--relax-x509-strict", action="store_true", help="relax only the strict certificate format check")
    sub = p.add_subparsers(dest="command", required=True)

    v = sub.add_parser("validate", help="check configs and secrets (and connections with --connect)")
    v.add_argument("--connect", action="store_true")
    v.set_defaults(func=cmd_validate)

    r = sub.add_parser("run", help="sync one client or all enabled clients")
    r.add_argument("--client")
    r.add_argument("--mode", choices=["dry_run", "live"], help="overrides the mode in the client config")
    r.add_argument("--direction", choices=["inbound", "outbound", "both"], default="both")
    r.add_argument("--full-rescan", action="store_true",
                   help="ignore the saved position and re-check every tagged item (safe: unchanged items are not rewritten)")
    r.add_argument("--out", default="out", help="report directory")
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("seed", help="load existing Axia links into local state (no ADO writes)")
    s.add_argument("--client", required=True)
    s.set_defaults(func=cmd_seed)

    h = sub.add_parser("health", help="alert if a client has not synced recently (exit code 2)")
    h.set_defaults(func=cmd_health)

    d = sub.add_parser("discover", help="list work item types, states, custom fields of an org")
    d.add_argument("--side", choices=["client", "axia"], required=True)
    d.add_argument("--client", help="client tenant (needed for --side client)")
    d.set_defaults(func=cmd_discover)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.log_dir)
    try:
        axia, clients = load_all(args.config)
        secrets = EnvSecretProvider(args.env_file)
        for message in configure_tls(
                system_certs=args.system_certs or truthy(secrets.setting("ADOSYNC_SYSTEM_CERTS")),
                relax_strict=args.relax_x509_strict or truthy(secrets.setting("ADOSYNC_RELAX_X509_STRICT"))):
            print(message)
        return args.func(args, axia, clients, secrets, SqliteStateStore(args.db))
    except AdoSyncError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
