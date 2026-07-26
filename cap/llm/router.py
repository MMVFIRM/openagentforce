from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import Principal, authorize_environment, get_principal, require_role
from ..crypto import put_secret
from ..db import AuditLog, Environment, LlmProvider, get_db, utcnow
from .gateway import LlmError, LlmGateway
from .providers import validate_base_url

router = APIRouter(prefix="/api/llm", tags=["llm"])


class ProviderCreate(BaseModel):
    environment: str = "sandbox"
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    kind: str = Field(pattern=r"^(openai|anthropic|azure_openai|openai_compatible|ollama)$")
    model: str
    base_url: str | None = None
    api_key: str | None = None
    enabled: bool = True
    config: dict = Field(default_factory=dict)


class ProviderTest(BaseModel):
    environment: str = "sandbox"
    prompt: str = "Reply with exactly HEISENBERG_OK."


def _env(db: Session, tenant_id: int, name: str) -> Environment:
    row = db.scalar(select(Environment).where(Environment.tenant_id == tenant_id, Environment.name == name))
    if row is None: raise HTTPException(404, "environment not found")
    return row


def _default_base(kind: str) -> str:
    return {
        "openai": "https://api.openai.com/v1",
        "anthropic": "https://api.anthropic.com",
        "ollama": "http://127.0.0.1:11434/v1",
    }.get(kind, "")


@router.get("/providers")
def list_providers(environment: str = "sandbox", db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    authorize_environment(p, environment, execute=False, approval_token=None); env = _env(db, p.tenant_id, environment)
    rows = db.scalars(select(LlmProvider).where(LlmProvider.tenant_id == p.tenant_id, LlmProvider.environment_id == env.id).order_by(LlmProvider.name))
    return [{"id": x.id, "name": x.name, "kind": x.kind, "model": x.model, "base_url": x.base_url, "enabled": x.enabled, "status": x.status, "last_error": x.last_error, "config": json.loads(x.config_json or "{}")} for x in rows]


@router.post("/providers")
def create_provider(payload: ProviderCreate, db: Session = Depends(get_db), p: Principal = Depends(require_role("admin"))):
    authorize_environment(p, payload.environment, execute=False, approval_token=None); env = _env(db, p.tenant_id, payload.environment)
    base_url = payload.base_url or _default_base(payload.kind)
    if not base_url: raise HTTPException(422, "base_url is required for this provider kind")
    try: base_url = validate_base_url(payload.kind, base_url)
    except LlmError as exc: raise HTTPException(422, str(exc)) from exc
    secret_name = None
    if payload.api_key:
        secret_name = f"llm:{payload.name}:api_key"
        put_secret(db, p.tenant_id, env.id, secret_name, payload.api_key)
    row = db.scalar(select(LlmProvider).where(LlmProvider.tenant_id == p.tenant_id, LlmProvider.environment_id == env.id, LlmProvider.name == payload.name))
    if row is None:
        row = LlmProvider(tenant_id=p.tenant_id, environment_id=env.id, name=payload.name, kind=payload.kind, model=payload.model, base_url=base_url, api_key_secret=secret_name, config_json=json.dumps(payload.config, sort_keys=True), enabled=payload.enabled)
        db.add(row)
    else:
        row.kind=payload.kind; row.model=payload.model; row.base_url=base_url; row.enabled=payload.enabled; row.config_json=json.dumps(payload.config, sort_keys=True); row.updated_at=utcnow()
        if secret_name: row.api_key_secret=secret_name
        row.status="untested"; row.last_error=""
    db.add(AuditLog(tenant_id=p.tenant_id, environment_id=env.id, actor=p.name, action="llm.provider.upsert", target_type="llm_provider", target_id=payload.name, details_json=json.dumps({"kind": payload.kind, "model": payload.model, "enabled": payload.enabled}, sort_keys=True)))
    db.commit(); db.refresh(row)
    return {"id": row.id, "name": row.name, "kind": row.kind, "model": row.model, "base_url": row.base_url, "enabled": row.enabled}


@router.delete("/providers/{name}")
def delete_provider(name: str, environment: str = "sandbox", db: Session = Depends(get_db), p: Principal = Depends(require_role("admin"))):
    authorize_environment(p, environment, execute=False, approval_token=None); env=_env(db,p.tenant_id,environment)
    row=db.scalar(select(LlmProvider).where(LlmProvider.tenant_id==p.tenant_id,LlmProvider.environment_id==env.id,LlmProvider.name==name))
    if row is None: raise HTTPException(404,"LLM provider not found")
    db.add(AuditLog(tenant_id=p.tenant_id, environment_id=env.id, actor=p.name, action="llm.provider.delete", target_type="llm_provider", target_id=name, details_json="{}"))
    db.delete(row); db.commit(); return {"deleted": True, "name": name}


@router.post("/providers/{name}/test")
def test_provider(name: str, payload: ProviderTest, db: Session = Depends(get_db), p: Principal = Depends(require_role("operator"))):
    authorize_environment(p,payload.environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,payload.environment)
    row=db.scalar(select(LlmProvider).where(LlmProvider.tenant_id==p.tenant_id,LlmProvider.environment_id==env.id,LlmProvider.name==name))
    if row is None: raise HTTPException(404,"LLM provider not found")
    try:
        result=LlmGateway().run(db,row,system="Return a short connectivity response. Do not call tools.",prompt=payload.prompt,history=[],tools=[],execute=lambda _: {},max_steps=1)
        row.status="connected"; row.last_error=""; row.updated_at=utcnow()
        db.add(AuditLog(tenant_id=p.tenant_id, environment_id=env.id, actor=p.name, action="llm.provider.test", target_type="llm_provider", target_id=name, details_json=json.dumps({"connected": True}, sort_keys=True))); db.commit()
        return {"connected":True,"text":result.text,"usage":result.usage}
    except Exception as exc:
        row.status="error"; row.last_error=str(exc); row.updated_at=utcnow()
        db.add(AuditLog(tenant_id=p.tenant_id, environment_id=env.id, actor=p.name, action="llm.provider.test", target_type="llm_provider", target_id=name, details_json=json.dumps({"connected": False, "error_type": type(exc).__name__}, sort_keys=True))); db.commit()
        raise HTTPException(502,str(exc)) from exc
