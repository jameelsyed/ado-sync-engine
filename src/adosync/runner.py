"""run_all is the single entry point used by both the command line and (later) an Azure Function."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Callable, Sequence

from .config import AxiaConfig, ClientConfig, OrgConfig
from .engine import SyncEngine
from .errors import ConfigError, LiveLocked, SecretMissing
from .interfaces import AdoGateway, SecretProvider, StateStore
from .models import RunReport, fmt_ts

log = logging.getLogger("adosync.runner")


def default_gateway_factory(org: OrgConfig, secrets: SecretProvider) -> AdoGateway:
    from .ado_gateway import AzureDevOpsGateway
    return AzureDevOpsGateway(org.org_url, org.project, secrets.get(org.pat_secret))


def run_all(axia: AxiaConfig, clients: Sequence[ClientConfig], secrets: SecretProvider, store: StateStore,
            mode: str | None = None, direction: str = "both", only: Sequence[str] | None = None,
            full_rescan: bool = False,
            gateway_factory: Callable[[OrgConfig, SecretProvider], AdoGateway] = default_gateway_factory,
            ) -> list[RunReport]:
    """Run every enabled client. One client failing never stops the others."""
    reports: list[RunReport] = []
    wants_live = any((mode or c.mode) == "live" for c in clients if c.enabled and (not only or c.tenant in only))
    if wants_live and os.environ.get("ADOSYNC_ALLOW_LIVE", "").lower() != "yes":
        raise LiveLocked("Live mode is locked. Nothing was changed. To allow writes on purpose, set the "
                         "environment variable ADOSYNC_ALLOW_LIVE=yes for this run.")
    for cfg in clients:
        if only and cfg.tenant not in only:
            continue
        if not cfg.enabled:
            log.info("skipping disabled client %s", cfg.tenant)
            continue
        try:
            axia_gw = gateway_factory(axia.org, secrets)
            client_gw = gateway_factory(cfg.client, secrets)
            report = SyncEngine(axia, cfg, client_gw, axia_gw, store).run(mode=mode, direction=direction,
                                                                           full_rescan=full_rescan)
        except Exception as exc:                                  # noqa: BLE001 (isolation: never stop other clients)
            if not isinstance(exc, (ConfigError, SecretMissing)):
                log.exception("client %s failed unexpectedly", cfg.tenant)
            now = fmt_ts(datetime.now(timezone.utc))
            report = RunReport(tenant=cfg.tenant, mode=mode or cfg.mode, started=now, finished=now,
                               status="config_error" if isinstance(exc, (ConfigError, SecretMissing)) else "failed",
                               message=str(exc))
            store.record_run(report)
        log.info(report.summary_line())
        reports.append(report)
    return reports
