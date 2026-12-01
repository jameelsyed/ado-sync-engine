#!/usr/bin/env python3
"""READ-ONLY audit of one client against Axia. Changes nothing.

What it does: reads both Azure DevOps organizations, then writes an Excel report showing how
items map to each other, which tagged client items are missing in Axia, and what a live sync
would change. It never creates, edits, or deletes a work item, and never starts the sync.

Safety layers: (1) the code only uses read methods, (2) an HTTP guard blocks any request that
is not a read, (3) use tokens limited to the Work Items (Read) scope, so Azure DevOps itself
refuses writes.

Usage:
    python readonly_audit.py --client HMM-USA --preflight-only     # connection and config checks only
    python readonly_audit.py --client HMM-USA                      # full audit and report
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

from adosync.ado_gateway import AzureDevOpsGateway            # noqa: E402
from adosync.audit import run_audit                            # noqa: E402
from adosync.audit_report import summary_lines, write_state_suggestions, write_workbook  # noqa: E402
from adosync.config import load_all                            # noqa: E402
from adosync.errors import AdoSyncError                        # noqa: E402
from adosync.readonly import ReadOnlyGateway, RequestLog, WriteBlocked, install_guard  # noqa: E402
from adosync.secrets import EnvSecretProvider                  # noqa: E402
from adosync.tls import configure_tls, truthy                  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Read-only audit. Changes nothing in either organization.")
    p.add_argument("--client", required=True, help="client tenant, for example HMM-USA")
    p.add_argument("--config", default="config")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--out", default="out")
    p.add_argument("--secret-suffix", default="-readonly",
                   help="appended to the secret names in the config, so the audit uses its own read-only tokens "
                        "(PAT_AXIA_READONLY, PAT_HMM_USA_READONLY). Use '' to reuse the normal names.")
    p.add_argument("--preflight-only", action="store_true", help="check connection, types, fields, states; stop there")
    p.add_argument("--no-title-hints", action="store_true", help="skip the search for possible existing Axia matches")
    p.add_argument("--max-axia-scan", type=int, default=5000, help="cap on unlinked Axia items scanned for title hints")
    p.add_argument("--system-certs", action="store_true",
                   help="verify certificates with the operating system store (needs: pip install truststore)")
    p.add_argument("--relax-x509-strict", action="store_true",
                   help="turn off only the extra strict certificate format check (chain and hostname still verified)")
    args = p.parse_args(argv)

    log = RequestLog()
    uninstall = install_guard(log)                        # installed before any connection exists
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    try:
        axia_cfg, clients = load_all(args.config)
        cfg = next((c for c in clients if c.tenant == args.client), None)
        if cfg is None:
            print(f"ERROR: unknown client '{args.client}'. Known: {[c.tenant for c in clients]}", file=sys.stderr)
            return 1
        secrets = EnvSecretProvider(args.env_file)
        for message in configure_tls(
                system_certs=args.system_certs or truthy(secrets.setting("ADOSYNC_SYSTEM_CERTS")),
                relax_strict=args.relax_x509_strict or truthy(secrets.setting("ADOSYNC_RELAX_X509_STRICT"))):
            print(message)
        axia_pat = secrets.get(axia_cfg.org.pat_secret + args.secret_suffix)
        client_pat = secrets.get(cfg.client.pat_secret + args.secret_suffix)
        axia_gw = ReadOnlyGateway(AzureDevOpsGateway(axia_cfg.org.org_url, axia_cfg.org.project, axia_pat))
        client_gw = ReadOnlyGateway(AzureDevOpsGateway(cfg.client.org_url, cfg.client.project, client_pat))

        result = run_audit(cfg, axia_cfg, client_gw, axia_gw, title_hints=not args.no_title_hints,
                           max_axia_scan=args.max_axia_scan, preflight_only=args.preflight_only)
    except AdoSyncError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except WriteBlocked as exc:
        print(f"SAFETY STOP: {exc}", file=sys.stderr)
        return 3
    finally:
        uninstall()
        log_path = out / "Audit Request Log.txt"
        log.write(log_path)

    for line in summary_lines(result, cfg, log.counts, log.blocked):
        print(line)
    if args.preflight_only:
        for c in result.checks:
            if c.level == "OK":
                print(f"  [OK] {c.area}: {c.message}")
    else:
        report = write_workbook(result, cfg, out, log.counts, log.blocked)
        print(f"\nReport: {report}")
        suggestion = write_state_suggestions(result, cfg, out)
        if suggestion:
            print(f"State mapping suggestion (review only): {suggestion}")
    print(f"Request log (every call made, no credentials): {log_path}")
    return 2 if result.fatal else 0


if __name__ == "__main__":
    sys.exit(main())
