from __future__ import annotations

import csv
import json
from pathlib import Path

from .models import RunReport


def write_report(report: RunReport, out_dir: str | Path) -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = report.started.replace(":", "").replace("-", "")
    stem = f"{report.tenant}-{report.mode}-{stamp}"
    json_path, csv_path = out / f"{stem}.json", out / f"{stem}.csv"
    json_path.write_text(json.dumps({
        "tenant": report.tenant, "mode": report.mode, "status": report.status, "message": report.message,
        "started": report.started, "finished": report.finished, "counts": dict(report.counts),
        "unmapped_states": dict(report.unmapped_states),
        "comments": dict(report.comment_counts),
        "actions": [{"entity": a.entity, "direction": a.direction, "client_id": a.client_id, "axia_id": a.axia_id, "kind": a.kind,
                     "message": a.message, "warning": a.warning,
                     "changes": {k: {"old": o, "new": n} for k, (o, n) in a.changes.items()}}
                    for a in report.actions]}, indent=2, default=str), encoding="utf-8")
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["entity", "direction", "client_id", "axia_id", "action", "field", "old", "new", "message", "warning"])
        for a in report.actions:
            if a.changes:
                for field_ref, (old, new) in a.changes.items():
                    writer.writerow([a.entity, a.direction, a.client_id, a.axia_id, a.kind, field_ref, old, new, a.message, a.warning])
            else:
                writer.writerow([a.entity, a.direction, a.client_id, a.axia_id, a.kind, "", "", "", a.message, a.warning])
    return json_path, csv_path
