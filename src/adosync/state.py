from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS links(
  tenant TEXT NOT NULL, client_id INTEGER NOT NULL, axia_id INTEGER NOT NULL,
  inbound_hash TEXT, outbound_hash TEXT, client_rev INTEGER, updated_utc TEXT,
  PRIMARY KEY (tenant, client_id));
CREATE TABLE IF NOT EXISTS watermarks(
  tenant TEXT NOT NULL, direction TEXT NOT NULL, value TEXT,
  PRIMARY KEY (tenant, direction));
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT, mode TEXT, status TEXT,
  started_utc TEXT, finished_utc TEXT, created INTEGER, updated INTEGER,
  skipped INTEGER, errors INTEGER, message TEXT, unmapped TEXT);
"""


@dataclass
class Link:
    axia_id: int
    inbound_hash: str | None
    outbound_hash: str | None
    client_rev: int | None


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SqliteStateStore:
    """Local state (laptop). The Azure version implements the same methods on Table Storage."""

    def __init__(self, path: str | Path = "adosync-state.db"):
        self._db = sqlite3.connect(str(path))
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    def get_link(self, tenant: str, client_id: int) -> Link | None:
        row = self._db.execute(
            "SELECT axia_id, inbound_hash, outbound_hash, client_rev FROM links WHERE tenant=? AND client_id=?",
            (tenant, client_id)).fetchone()
        return Link(*tuple(row)) if row else None

    def put_link(self, tenant, client_id, axia_id, inbound_hash, client_rev) -> None:
        self._db.execute(
            """INSERT INTO links(tenant, client_id, axia_id, inbound_hash, client_rev, updated_utc)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(tenant, client_id) DO UPDATE SET axia_id=excluded.axia_id,
                 inbound_hash=excluded.inbound_hash, client_rev=excluded.client_rev,
                 updated_utc=excluded.updated_utc""",
            (tenant, client_id, axia_id, inbound_hash, client_rev, _now()))
        self._db.commit()

    def set_outbound_hash(self, tenant, client_id, axia_id, outbound_hash) -> None:
        self._db.execute(
            """INSERT INTO links(tenant, client_id, axia_id, outbound_hash, updated_utc)
               VALUES(?,?,?,?,?)
               ON CONFLICT(tenant, client_id) DO UPDATE SET outbound_hash=excluded.outbound_hash,
                 updated_utc=excluded.updated_utc""",
            (tenant, client_id, axia_id, outbound_hash, _now()))
        self._db.commit()

    def get_watermark(self, tenant: str, direction: str) -> str | None:
        row = self._db.execute(
            "SELECT value FROM watermarks WHERE tenant=? AND direction=?", (tenant, direction)).fetchone()
        return row["value"] if row else None

    def set_watermark(self, tenant: str, direction: str, value: str) -> None:
        self._db.execute(
            """INSERT INTO watermarks(tenant, direction, value) VALUES(?,?,?)
               ON CONFLICT(tenant, direction) DO UPDATE SET value=excluded.value""",
            (tenant, direction, value))
        self._db.commit()

    def record_run(self, report) -> None:
        c = report.counts
        self._db.execute(
            """INSERT INTO runs(tenant, mode, status, started_utc, finished_utc, created, updated,
                                skipped, errors, message, unmapped) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (report.tenant, report.mode, report.status, report.started, report.finished,
             c["create"], c["update"], c["skip"], c["error"], report.message,
             json.dumps(dict(report.unmapped_states))))
        self._db.commit()

    def last_run(self, tenant: str) -> dict | None:
        row = self._db.execute(
            "SELECT * FROM runs WHERE tenant=? ORDER BY id DESC LIMIT 1", (tenant,)).fetchone()
        return dict(row) if row else None

    def link_count(self, tenant: str) -> int:
        return self._db.execute("SELECT COUNT(*) FROM links WHERE tenant=?", (tenant,)).fetchone()[0]
