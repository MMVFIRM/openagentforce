from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import KnowledgeDocument

_TOKEN = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class KnowledgeHit:
    id: int
    title: str
    content: str
    score: float
    metadata: dict
    checksum: str


class KnowledgeService:
    def add(self, db: Session, tenant_id: int, environment_id: int, library: str, title: str, content: str, metadata: dict | None = None):
        checksum = hashlib.sha256(content.encode()).hexdigest()
        row = KnowledgeDocument(tenant_id=tenant_id, environment_id=environment_id, library=library, title=title, content=content, metadata_json=json.dumps(metadata or {}, sort_keys=True), checksum=checksum)
        db.add(row); db.flush(); return row

    def search(self, db: Session, tenant_id: int, environment_id: int, library: str, query: str, limit: int = 5) -> list[KnowledgeHit]:
        q = set(_TOKEN.findall(query.lower()))
        rows = list(db.scalars(select(KnowledgeDocument).where(
            KnowledgeDocument.tenant_id == tenant_id,
            KnowledgeDocument.environment_id == environment_id,
            KnowledgeDocument.library == library,
        )))
        hits = []
        for row in rows:
            doc = set(_TOKEN.findall((row.title + " " + row.content).lower()))
            score = len(q & doc) / max(1, len(q | doc))
            if score > 0 or not q:
                hits.append(KnowledgeHit(row.id, row.title, row.content, score, json.loads(row.metadata_json), row.checksum))
        return sorted(hits, key=lambda x: (-x.score, x.id))[:limit]
