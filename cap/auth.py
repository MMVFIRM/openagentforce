from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import ApiKey, Tenant, get_db
from .settings import load_settings

ROLE_ORDER = {"viewer": 0, "operator": 1, "builder": 2, "admin": 3}


def hash_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Principal:
    name: str
    role: str
    tenant_id: int
    tenant_slug: str
    allowed_environments: frozenset[str]
    production_execute: bool


def ensure_bootstrap(db: Session) -> str:
    settings = load_settings()
    tenant = db.scalar(select(Tenant).where(Tenant.slug == "default"))
    if tenant is None:
        tenant = Tenant(slug="default", name="Default tenant")
        db.add(tenant)
        db.flush()
    row = db.scalar(select(ApiKey).where(ApiKey.name == "bootstrap-admin", ApiKey.tenant_id == tenant.id))
    if row is None:
        db.add(ApiKey(
            tenant_id=tenant.id,
            name="bootstrap-admin",
            key_hash=hash_key(settings.bootstrap_admin_key),
            role="admin",
            allowed_environments_json='["sandbox","production"]',
            production_execute=True,
        ))
        db.commit()
    return settings.bootstrap_admin_key


def create_key(db: Session, tenant_id: int, name: str, role: str, environments: list[str], production_execute: bool) -> str:
    if role not in ROLE_ORDER:
        raise ValueError("invalid role")
    raw = f"cap_{secrets.token_urlsafe(32)}"
    db.add(ApiKey(
        tenant_id=tenant_id,
        name=name,
        key_hash=hash_key(raw),
        role=role,
        allowed_environments_json=json.dumps(sorted(set(environments))),
        production_execute=production_execute,
    ))
    db.flush()
    return raw


def get_principal(x_api_key: str | None = Header(default=None, alias="X-API-Key"), db: Session = Depends(get_db)) -> Principal:
    ensure_bootstrap(db)
    if not x_api_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing X-API-Key")
    row = db.scalar(select(ApiKey).where(ApiKey.key_hash == hash_key(x_api_key), ApiKey.enabled.is_(True)))
    if row is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid API key")
    tenant = db.get(Tenant, row.tenant_id)
    return Principal(
        row.name,
        row.role,
        row.tenant_id,
        tenant.slug if tenant else "unknown",
        frozenset(json.loads(row.allowed_environments_json)),
        row.production_execute,
    )


def require_role(minimum: str):
    def dependency(principal: Principal = Depends(get_principal)) -> Principal:
        if ROLE_ORDER.get(principal.role, -1) < ROLE_ORDER[minimum]:
            raise HTTPException(status_code=403, detail=f"{minimum} role required")
        return principal
    return dependency


def authorize_environment(principal: Principal, environment: str, *, execute: bool, approval_token: str | None) -> None:
    if environment not in principal.allowed_environments:
        raise HTTPException(403, "API key is not scoped to this environment")
    if environment == "production" and execute:
        settings = load_settings()
        if not principal.production_execute:
            raise HTTPException(403, "API key cannot execute in production")
        if not approval_token or not secrets.compare_digest(approval_token, settings.production_approval_token):
            raise HTTPException(403, "production execution approval token required")
