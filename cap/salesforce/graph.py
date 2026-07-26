from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from .cdc import SalesforceChangeEvent
from .schema import SalesforceSchemaCatalog


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class GraphNode:
    node_id: str
    object_name: str
    record_id: str
    values: dict[str, Any]
    updated_at: str


@dataclass(frozen=True)
class GraphEdge:
    source: str
    target: str
    relationship: str
    field_name: str
    active: bool = True


class SalesforceGraphStore:
    """Persistent record graph derived from Salesforce lookup/master-detail relationships."""

    def __init__(self, path: str | Path, schema: SalesforceSchemaCatalog):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.schema = schema
        self._init()

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _init(self) -> None:
        with self._connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS nodes(
              node_id TEXT PRIMARY KEY, object_name TEXT NOT NULL, record_id TEXT NOT NULL,
              values_json TEXT NOT NULL, updated_at TEXT NOT NULL,
              UNIQUE(object_name, record_id)
            );
            CREATE INDEX IF NOT EXISTS ix_nodes_object ON nodes(object_name);
            CREATE TABLE IF NOT EXISTS edges(
              source TEXT NOT NULL, target TEXT NOT NULL, relationship TEXT NOT NULL,
              field_name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
              updated_at TEXT NOT NULL,
              PRIMARY KEY(source, target, relationship, field_name)
            );
            CREATE INDEX IF NOT EXISTS ix_edges_source ON edges(source, active);
            CREATE INDEX IF NOT EXISTS ix_edges_target ON edges(target, active);
            CREATE TABLE IF NOT EXISTS changes(
              id INTEGER PRIMARY KEY AUTOINCREMENT, object_name TEXT NOT NULL, record_id TEXT NOT NULL,
              change_type TEXT NOT NULL, changed_fields_json TEXT NOT NULL, payload_json TEXT NOT NULL,
              transaction_key TEXT, sequence_number INTEGER, commit_at TEXT, replay_id_b64 TEXT,
              received_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_changes_record ON changes(object_name, record_id, id);
            CREATE TABLE IF NOT EXISTS cursors(
              topic TEXT PRIMARY KEY, replay_id_b64 TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            """)

    @staticmethod
    def node_id(object_name: str, record_id: str) -> str:
        return f"sf:{object_name}:{record_id}"

    def upsert_record(self, object_name: str, record: Mapping[str, Any]) -> GraphNode:
        record_id = str(record.get("Id") or "")
        if not record_id:
            raise ValueError("Salesforce graph records require Id")
        clean = {k: v for k, v in record.items() if k != "attributes"}
        nid = self.node_id(object_name, record_id)
        updated = _now()
        relationship_fields = self.schema.relationship_fields(object_name)
        with self._connect() as db:
            db.execute(
                "INSERT INTO nodes(node_id,object_name,record_id,values_json,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(node_id) DO UPDATE SET values_json=excluded.values_json,updated_at=excluded.updated_at",
                (nid, object_name, record_id, json.dumps(clean, sort_keys=True, default=str), updated),
            )
            # Replace only edges owned by this source's relationship fields.
            owned_fields = [f.name for f in relationship_fields]
            if owned_fields:
                q = ",".join("?" for _ in owned_fields)
                db.execute(f"UPDATE edges SET active=0, updated_at=? WHERE source=? AND field_name IN ({q})", [updated, nid, *owned_fields])
            for field in relationship_fields:
                target_id = clean.get(field.name)
                if not target_id:
                    continue
                target_object = field.reference_to[0] if len(field.reference_to) == 1 else self.schema.object_from_record_id(str(target_id),candidates=field.reference_to)
                target_object = target_object or "Polymorphic"
                target = self.node_id(target_object, str(target_id))
                relationship = field.relationship_name or field.name.removesuffix("Id")
                db.execute(
                    "INSERT INTO edges(source,target,relationship,field_name,active,updated_at) VALUES(?,?,?,?,1,?) "
                    "ON CONFLICT(source,target,relationship,field_name) DO UPDATE SET active=1,updated_at=excluded.updated_at",
                    (nid, target, relationship, field.name, updated),
                )
        return GraphNode(nid, object_name, record_id, clean, updated)

    def delete_record(self, object_name: str, record_id: str) -> None:
        nid = self.node_id(object_name, record_id)
        with self._connect() as db:
            db.execute("DELETE FROM edges WHERE source=? OR target=?", (nid, nid))
            db.execute("DELETE FROM nodes WHERE node_id=?", (nid,))

    def apply_change(self, event: SalesforceChangeEvent, *, fetched_records: Iterable[Mapping[str, Any]] = ()) -> None:
        records = {str(r.get("Id")): r for r in fetched_records if r.get("Id")}
        with self._connect() as db:
            for record_id in event.record_ids:
                db.execute(
                    "INSERT INTO changes(object_name,record_id,change_type,changed_fields_json,payload_json,transaction_key,sequence_number,commit_at,replay_id_b64,received_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (event.object_name, record_id, event.change_type, json.dumps(event.changed_fields), json.dumps(event.payload, sort_keys=True, default=str), event.transaction_key, event.sequence_number, event.commit_timestamp.isoformat() if event.commit_timestamp else None, event.replay_id_b64, _now()),
                )
        if event.change_type in {"DELETE", "UNDELETE"} and event.change_type == "DELETE":
            for record_id in event.record_ids: self.delete_record(event.object_name, record_id)
        else:
            for record_id in event.record_ids:
                record = records.get(record_id)
                if record:
                    self.upsert_record(event.object_name, record)


    def list_nodes(self, *, limit: int = 1000) -> list[GraphNode]:
        with self._connect() as db:
            rows=db.execute("SELECT * FROM nodes ORDER BY updated_at DESC LIMIT ?",(limit,)).fetchall()
        return [GraphNode(r["node_id"],r["object_name"],r["record_id"],json.loads(r["values_json"]),r["updated_at"]) for r in rows]

    def list_node_ids(self) -> list[str]:
        with self._connect() as db: return [r[0] for r in db.execute("SELECT node_id FROM nodes").fetchall()]

    def list_edges(self) -> list[GraphEdge]:
        with self._connect() as db:
            rows=db.execute("SELECT source,target,relationship,field_name,active FROM edges WHERE active=1").fetchall()
        return [GraphEdge(r[0],r[1],r[2],r[3],bool(r[4])) for r in rows]

    def recent_changes(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows=db.execute("SELECT * FROM changes ORDER BY id DESC LIMIT ?",(limit,)).fetchall()
        return [{"id":r["id"],"object_name":r["object_name"],"record_id":r["record_id"],"change_type":r["change_type"],"changed_fields":json.loads(r["changed_fields_json"]),"payload":json.loads(r["payload_json"]),"transaction_key":r["transaction_key"],"sequence_number":r["sequence_number"],"commit_at":r["commit_at"],"replay_id_b64":r["replay_id_b64"]} for r in rows]

    def node(self, node_id: str) -> GraphNode | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM nodes WHERE node_id=?", (node_id,)).fetchone()
        if not row: return None
        return GraphNode(row["node_id"], row["object_name"], row["record_id"], json.loads(row["values_json"]), row["updated_at"])

    def neighbors(self, node_id: str, *, direction: str = "both") -> list[GraphEdge]:
        clauses = []
        params: list[Any] = []
        if direction in {"out", "both"}: clauses.append("source=?"); params.append(node_id)
        if direction in {"in", "both"}: clauses.append("target=?"); params.append(node_id)
        if not clauses: raise ValueError("direction must be in, out, or both")
        with self._connect() as db:
            rows = db.execute(f"SELECT source,target,relationship,field_name,active FROM edges WHERE active=1 AND ({' OR '.join(clauses)})", params).fetchall()
        return [GraphEdge(r[0], r[1], r[2], r[3], bool(r[4])) for r in rows]

    def shortest_path(self, source: str, target: str, *, max_depth: int = 8) -> list[str]:
        if source == target: return [source]
        queue = deque([(source, [source])]); seen = {source}
        while queue:
            current, path = queue.popleft()
            if len(path) > max_depth: continue
            for edge in self.neighbors(current):
                nxt = edge.target if edge.source == current else edge.source
                if nxt == target: return path + [nxt]
                if nxt not in seen:
                    seen.add(nxt); queue.append((nxt, path + [nxt]))
        return []

    def impact_radius(self, node_id: str, *, max_depth: int = 3) -> list[dict[str, Any]]:
        queue = deque([(node_id, 0)]); seen = {node_id}; result = []
        while queue:
            current, depth = queue.popleft()
            node = self.node(current)
            if node: result.append({"node": asdict(node), "distance": depth})
            if depth >= max_depth: continue
            for edge in self.neighbors(current):
                nxt = edge.target if edge.source == current else edge.source
                if nxt not in seen:
                    seen.add(nxt); queue.append((nxt, depth + 1))
        return result

    def rank_root_causes(self, target_node_id: str, *, lookback_changes: int = 100, max_depth: int = 5) -> list[dict[str, Any]]:
        """Rank changed upstream nodes by graph distance, recency, and changed-field density."""
        with self._connect() as db:
            rows = db.execute("SELECT * FROM changes ORDER BY id DESC LIMIT ?", (lookback_changes,)).fetchall()
        ranked: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for idx, row in enumerate(rows):
            key = (row["object_name"], row["record_id"])
            if key in seen: continue
            seen.add(key)
            candidate = self.node_id(*key)
            path = self.shortest_path(candidate, target_node_id, max_depth=max_depth)
            if not path: continue
            fields = json.loads(row["changed_fields_json"])
            recency = math.exp(-idx / 20.0)
            score = recency * (1.0 + min(len(fields), 8) / 8.0) / max(1, len(path) - 1)
            ranked.append({"node_id": candidate, "object_name": key[0], "record_id": key[1], "score": score, "path": path, "change_type": row["change_type"], "changed_fields": fields})
        ranked.sort(key=lambda x: (-x["score"], x["node_id"]))
        return ranked


    def get_cursor(self, topic: str) -> str | None:
        with self._connect() as db:
            row=db.execute("SELECT replay_id_b64 FROM cursors WHERE topic=?",(topic,)).fetchone()
        return row[0] if row else None

    def set_cursor(self, topic: str, replay_id_b64: str) -> None:
        with self._connect() as db:
            db.execute("INSERT INTO cursors(topic,replay_id_b64,updated_at) VALUES(?,?,?) ON CONFLICT(topic) DO UPDATE SET replay_id_b64=excluded.replay_id_b64,updated_at=excluded.updated_at",(topic,replay_id_b64,_now()))

    def stats(self) -> dict[str, int]:
        with self._connect() as db:
            return {
                "nodes": db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0],
                "edges": db.execute("SELECT COUNT(*) FROM edges WHERE active=1").fetchone()[0],
                "changes": db.execute("SELECT COUNT(*) FROM changes").fetchone()[0],
            }
