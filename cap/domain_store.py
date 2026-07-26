from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .settings import load_settings

_SAFE = re.compile(r"^[a-zA-Z0-9_-]+$")


class DomainStore:
    """A physically separated SQLite data plane per tenant and environment."""

    def __init__(self, tenant_slug: str, environment: str):
        if not _SAFE.match(tenant_slug) or not _SAFE.match(environment):
            raise ValueError("unsafe tenant or environment name")
        root = load_settings().data_root
        path = root / tenant_slug / f"{environment}.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._init()

    def connect(self):
        con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def _init(self):
        with self.connect() as con:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS records (
                system TEXT NOT NULL,
                record_type TEXT NOT NULL,
                external_id TEXT NOT NULL,
                data_json TEXT NOT NULL,
                version INTEGER NOT NULL,
                PRIMARY KEY(system, record_type, external_id)
            );
            """)

    def get(self, system: str, record_type: str, external_id: str) -> dict[str, Any] | None:
        with self.connect() as con:
            row = con.execute(
                "SELECT * FROM records WHERE system=? AND record_type=? AND external_id=?",
                (system, record_type, external_id),
            ).fetchone()
            if row is None:
                return None
            return {"system": row["system"], "record_type": row["record_type"], "external_id": row["external_id"], "data": json.loads(row["data_json"]), "version": row["version"]}

    def upsert(self, system: str, record_type: str, external_id: str, data: dict[str, Any]) -> dict[str, Any]:
        with self.connect() as con:
            row = con.execute(
                "SELECT data_json, version FROM records WHERE system=? AND record_type=? AND external_id=?",
                (system, record_type, external_id),
            ).fetchone()
            if row is None:
                merged, version = dict(data), 1
                con.execute("INSERT INTO records VALUES(?,?,?,?,?)", (system, record_type, external_id, json.dumps(merged, sort_keys=True), version))
            else:
                merged = json.loads(row["data_json"]); merged.update(data); version = int(row["version"]) + 1
                con.execute("UPDATE records SET data_json=?, version=? WHERE system=? AND record_type=? AND external_id=?", (json.dumps(merged, sort_keys=True), version, system, record_type, external_id))
            return {"system": system, "record_type": record_type, "external_id": external_id, "data": merged, "version": version}

    def delete(self, system: str, record_type: str, external_id: str) -> bool:
        with self.connect() as con:
            cur = con.execute("DELETE FROM records WHERE system=? AND record_type=? AND external_id=?", (system, record_type, external_id))
            return cur.rowcount > 0
