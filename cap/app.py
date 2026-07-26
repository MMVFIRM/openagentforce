from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .actions import ActionContext, ActionError, IdempotencyConflict
from .auth import Principal, authorize_environment, create_key, ensure_bootstrap, get_principal, require_role
from .crypto import put_secret, sign_bundle, verify_bundle
from .db import (
    ActionExecution, Agent, AgentVersion, ApiKey, AuditLog, AssistantMessage, Connector, DecisionTrace, Deployment,
    Environment, KnowledgeDocument, LlmProvider, RuntimeEvent, RuntimeSession, Tenant, get_db, init_db, session_scope, utcnow,
)
from .engine import PlatformEngine
from .knowledge import KnowledgeService
from .schemas import (
    AgentCreate, ApiKeyCreate, CompensationRequest, DeploymentCreate, EventBatchIn, InvocationRequest,
    ConnectorCreate, KnowledgeCreate, KnowledgeQuery, ReconcileRequest, SecretCreate, SessionCreate, TestingRunRequest, VersionCreate,
)
from .settings import ConfigurationError, load_settings
from .app_state import set_engine_service
from .spec import SpecError, checksum_spec, validate_spec
from .branding import PRODUCT_NAME, PRODUCT_VERSION, ASSISTANT_NAME, PLATFORM_NAME, COGNITIVE_ENGINE_NAME

PACKAGE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_ROOT.parent
STATIC = PACKAGE_ROOT / "static"
if not STATIC.exists():
    STATIC = PROJECT_ROOT / "static"
SPEC_ROOT = PACKAGE_ROOT / "specs"
if not SPEC_ROOT.exists():
    SPEC_ROOT = PROJECT_ROOT / "specs"
SPEC_FILES = [SPEC_ROOT / "default_agent.json", SPEC_ROOT / "recovery_agent.json", SPEC_ROOT / "orchestrator_agent.json"]
ENGINE_SERVICE = PlatformEngine()
set_engine_service(ENGINE_SERVICE)


def _env(db: Session, tenant_id: int, name: str) -> Environment:
    row = db.scalar(select(Environment).where(Environment.tenant_id == tenant_id, Environment.name == name))
    if row is None: raise HTTPException(404, "environment not found")
    return row


def _audit(db: Session, principal: Principal, action: str, target_type: str, target_id: str, environment_id: int | None = None, details: dict | None = None):
    db.add(AuditLog(tenant_id=principal.tenant_id, environment_id=environment_id, actor=principal.name, action=action, target_type=target_type, target_id=target_id, details_json=json.dumps(details or {}, sort_keys=True)))


def bootstrap() -> None:
    init_db()
    with session_scope() as db:
        ensure_bootstrap(db)
        tenant = db.scalar(select(Tenant).where(Tenant.slug == "default"))
        for name in ("sandbox", "production"):
            if db.scalar(select(Environment).where(Environment.tenant_id == tenant.id, Environment.name == name)) is None:
                db.add(Environment(tenant_id=tenant.id, name=name, mode=name))
        db.flush()
        envs = list(db.scalars(select(Environment).where(Environment.tenant_id == tenant.id)))
        for env in envs:
            for system in ("crm", "contracts", "billing", "payments", "support", "account_admin"):
                if db.scalar(select(Connector).where(Connector.tenant_id == tenant.id, Connector.environment_id == env.id, Connector.name == system)) is None:
                    db.add(Connector(tenant_id=tenant.id, environment_id=env.id, name=system, kind="local", system=system, config_json="{}", enabled=True))
        db.flush()
        for path in SPEC_FILES:
            spec = json.loads(path.read_text())
            spec["engine"] = "deterministic" if spec.get("engine") == "cognitive" else spec.get("engine")
            agent = db.scalar(select(Agent).where(Agent.tenant_id == tenant.id, Agent.name == spec["name"]))
            if agent is None:
                agent = Agent(tenant_id=tenant.id, name=spec["name"], description=spec.get("description", "")); db.add(agent); db.flush()
            version = db.scalar(select(AgentVersion).where(AgentVersion.agent_id == agent.id, AgentVersion.version == 1))
            if version is None:
                validate_spec(spec)
                version = AgentVersion(agent_id=agent.id, version=1, status="committed", spec_json=json.dumps(spec, sort_keys=True), checksum=checksum_spec(spec), committed_at=utcnow()); db.add(version); db.flush()
            for env in envs:
                if db.scalar(select(Deployment).where(Deployment.environment_id == env.id, Deployment.agent_version_id == version.id, Deployment.active.is_(True))) is None:
                    db.add(Deployment(environment_id=env.id, agent_version_id=version.id, active=True, deployed_by="bootstrap"))
        knowledge = KnowledgeService()
        for env in envs:
            if db.scalar(select(func.count()).select_from(KnowledgeDocument).where(KnowledgeDocument.tenant_id == tenant.id, KnowledgeDocument.environment_id == env.id)) == 0:
                for title, content in [
                    ("Credit policy", "Credits require verified identity and must remain below the account credit limit."),
                    ("Provisioning policy", "Provisioning requires a signed contract, verified identity, and acceptable fraud score."),
                    ("Unknown outcomes", "Never compensate a remote action until its outcome has been reconciled."),
                ]:
                    knowledge.add(db, tenant.id, env.id, "enterprise-policies", title, content, {"version": 1})


@asynccontextmanager
async def lifespan(app: FastAPI):
    bootstrap(); yield


app = FastAPI(title=f"{PRODUCT_NAME} — Salesforce Native", version=PRODUCT_VERSION, lifespan=lifespan, description=f"{PRODUCT_NAME} is the Salesforce-native agent product inside the larger {PLATFORM_NAME}, powered by {COGNITIVE_ENGINE_NAME}. Its optional assistant is {ASSISTANT_NAME}.")
app.mount("/static", StaticFiles(directory=STATIC), name="static")

from .salesforce.router import router as salesforce_router
from .llm.router import router as llm_router
from .assistant_router import router as heisenberg_router, legacy_router as assistant_compat_router
app.include_router(salesforce_router)
app.include_router(llm_router)
app.include_router(heisenberg_router)
app.include_router(assistant_compat_router)


@app.get("/")
def index(): return FileResponse(STATIC / "index.html")

@app.get("/setup")
def setup_page(): return FileResponse(STATIC / "setup.html")


@app.get("/api/status")
def status(db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    return {"status": "ok", "product": PRODUCT_NAME, "version": PRODUCT_VERSION, "platform": PLATFORM_NAME, "cognitive_engine": COGNITIVE_ENGINE_NAME, "assistant": ASSISTANT_NAME, "tenant": p.tenant_slug, "llm_calls": db.scalar(select(func.count()).select_from(AssistantMessage).where(AssistantMessage.tenant_id == p.tenant_id, AssistantMessage.role == "assistant")), "llm_providers": db.scalar(select(func.count()).select_from(LlmProvider).where(LlmProvider.tenant_id == p.tenant_id, LlmProvider.enabled.is_(True))), "salesforce_connections": db.scalar(select(func.count()).select_from(Connector).where(Connector.tenant_id == p.tenant_id, Connector.kind == "salesforce", Connector.enabled.is_(True))), "security_mode": "fail-closed", "agents": db.scalar(select(func.count()).select_from(Agent).where(Agent.tenant_id == p.tenant_id))}


@app.post("/api/api-keys")
def api_key_create(payload: ApiKeyCreate, db: Session = Depends(get_db), p: Principal = Depends(require_role("admin"))):
    raw = create_key(db, p.tenant_id, payload.name, payload.role, payload.environments, payload.production_execute); _audit(db, p, "api_key.create", "api_key", payload.name, details={"role": payload.role}); db.commit(); return {"api_key": raw, **payload.model_dump()}


@app.post("/api/secrets")
def secret_create(payload: SecretCreate, db: Session = Depends(get_db), p: Principal = Depends(require_role("admin"))):
    authorize_environment(p, payload.environment, execute=False, approval_token=None); env = _env(db, p.tenant_id, payload.environment); row = put_secret(db, p.tenant_id, env.id, payload.name, payload.value); _audit(db, p, "secret.put", "secret", str(row.id), env.id); db.commit(); return {"id": row.id, "name": row.name, "environment": payload.environment}


@app.get("/api/agents")
def agents(db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    return [{"id": x.id, "name": x.name, "description": x.description} for x in db.scalars(select(Agent).where(Agent.tenant_id == p.tenant_id).order_by(Agent.name))]


@app.post("/api/agents")
def agent_create(payload: AgentCreate, db: Session = Depends(get_db), p: Principal = Depends(require_role("builder"))):
    row = Agent(tenant_id=p.tenant_id, name=payload.name, description=payload.description); db.add(row)
    try: db.flush()
    except IntegrityError as exc: raise HTTPException(409, "agent name already exists") from exc
    _audit(db, p, "agent.create", "agent", str(row.id)); db.commit(); return {"id": row.id, "name": row.name}


@app.post("/api/agents/{agent_id}/versions")
def version_create(agent_id: int, payload: VersionCreate, db: Session = Depends(get_db), p: Principal = Depends(require_role("builder"))):
    agent = db.scalar(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == p.tenant_id))
    if agent is None: raise HTTPException(404, "agent not found")
    try: validate_spec(payload.spec)
    except SpecError as exc: raise HTTPException(422, str(exc)) from exc
    highest = db.scalar(select(func.max(AgentVersion.version)).where(AgentVersion.agent_id == agent_id)) or 0
    row = AgentVersion(agent_id=agent_id, version=highest + 1, status="draft", spec_json=json.dumps(payload.spec, sort_keys=True), checksum=checksum_spec(payload.spec)); db.add(row); db.flush(); _audit(db, p, "version.create", "agent_version", str(row.id)); db.commit(); return {"id": row.id, "version": row.version, "status": row.status}


@app.put("/api/versions/{version_id}")
def version_update(version_id: int, payload: VersionCreate, db: Session = Depends(get_db), p: Principal = Depends(require_role("builder"))):
    row = db.scalar(select(AgentVersion).join(Agent).where(AgentVersion.id == version_id, Agent.tenant_id == p.tenant_id))
    if row is None: raise HTTPException(404, "version not found")
    if row.status != "draft": raise HTTPException(409, "committed versions are immutable")
    validate_spec(payload.spec); row.spec_json = json.dumps(payload.spec, sort_keys=True); row.checksum = checksum_spec(payload.spec); _audit(db, p, "version.update", "agent_version", str(row.id)); db.commit(); return {"id": row.id, "checksum": row.checksum}


@app.post("/api/versions/{version_id}/commit")
def version_commit(version_id: int, db: Session = Depends(get_db), p: Principal = Depends(require_role("builder"))):
    row = db.scalar(select(AgentVersion).join(Agent).where(AgentVersion.id == version_id, Agent.tenant_id == p.tenant_id))
    if row is None: raise HTTPException(404, "version not found")
    if row.status != "draft": raise HTTPException(409, "only reviewed draft versions may be committed")
    validate_spec(json.loads(row.spec_json)); row.status = "committed"; row.committed_at = utcnow(); _audit(db, p, "version.commit", "agent_version", str(row.id)); db.commit(); return {"id": row.id, "status": row.status}


@app.post("/api/deployments")
def deployment_create(payload: DeploymentCreate, db: Session = Depends(get_db), p: Principal = Depends(require_role("builder"))):
    authorize_environment(p, payload.environment, execute=False, approval_token=None); env = _env(db, p.tenant_id, payload.environment)
    version = db.scalar(select(AgentVersion).join(Agent).where(AgentVersion.id == payload.version_id, Agent.tenant_id == p.tenant_id))
    if version is None or version.status != "committed": raise HTTPException(409, "committed version required")
    ids = select(AgentVersion.id).where(AgentVersion.agent_id == version.agent_id); db.execute(update(Deployment).where(Deployment.environment_id == env.id, Deployment.agent_version_id.in_(ids), Deployment.active.is_(True)).values(active=False))
    row = Deployment(environment_id=env.id, agent_version_id=version.id, active=True, deployed_by=p.name); db.add(row); db.flush(); _audit(db, p, "deployment.create", "deployment", str(row.id), env.id); db.commit(); return {"id": row.id, "environment": env.name, "version_id": version.id}


@app.get("/api/agents/{agent_id}/export")
def export_agent(agent_id: int, db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    agent = db.scalar(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == p.tenant_id))
    if agent is None: raise HTTPException(404, "agent not found")
    versions = list(db.scalars(select(AgentVersion).where(AgentVersion.agent_id == agent.id).order_by(AgentVersion.version)))
    payload = {"agent": {"name": agent.name, "description": agent.description}, "versions": [{"version": x.version, "status": x.status, "checksum": x.checksum, "spec": json.loads(x.spec_json)} for x in versions]}
    return sign_bundle(payload)


@app.post("/api/agents/import")
def import_agent(envelope: dict[str, Any], db: Session = Depends(get_db), p: Principal = Depends(require_role("builder"))):
    try: payload = verify_bundle(envelope)
    except ValueError as exc: raise HTTPException(422, str(exc)) from exc
    meta = payload["agent"]; name = meta["name"]
    if db.scalar(select(Agent).where(Agent.tenant_id == p.tenant_id, Agent.name == name)): name += f" ({uuid.uuid4().hex[:6]})"
    agent = Agent(tenant_id=p.tenant_id, name=name, description=meta.get("description", "")); db.add(agent); db.flush()
    for item in payload.get("versions", []):
        spec = item["spec"]; validate_spec(spec)
        if checksum_spec(spec) != item["checksum"]: raise HTTPException(422, "version checksum mismatch")
        db.add(AgentVersion(agent_id=agent.id, version=int(item["version"]), status="imported", spec_json=json.dumps(spec, sort_keys=True), checksum=item["checksum"], origin_signature=envelope["signature"], origin_key_id=envelope["key_id"]))
    _audit(db, p, "agent.import", "agent", str(agent.id), details={"trusted": False}); db.commit(); return {"id": agent.id, "name": agent.name, "status": "imported-untrusted", "note": "imported versions require explicit review and commit before deployment"}


def _resolve_deployment(db: Session, tenant_id: int, environment: str, agent_name: str):
    row = db.execute(select(Deployment, Environment, AgentVersion, Agent).join(Environment, Deployment.environment_id == Environment.id).join(AgentVersion, Deployment.agent_version_id == AgentVersion.id).join(Agent, AgentVersion.agent_id == Agent.id).where(Environment.tenant_id == tenant_id, Environment.name == environment, Agent.name == agent_name, Deployment.active.is_(True))).first()
    if row is None: raise HTTPException(404, "active deployment not found")
    return row



@app.get("/api/environments")
def environments(db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    return [{"id": x.id, "name": x.name, "mode": x.mode} for x in db.scalars(select(Environment).where(Environment.tenant_id == p.tenant_id).order_by(Environment.name))]


@app.get("/api/connectors")
def connectors(environment: str = "sandbox", db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    authorize_environment(p, environment, execute=False, approval_token=None); env = _env(db, p.tenant_id, environment)
    return [{"id": x.id, "name": x.name, "kind": x.kind, "system": x.system, "config": json.loads(x.config_json), "schema_version": x.schema_version, "enabled": x.enabled} for x in db.scalars(select(Connector).where(Connector.tenant_id == p.tenant_id, Connector.environment_id == env.id).order_by(Connector.name))]


@app.post("/api/connectors")
def connector_create(payload: ConnectorCreate, db: Session = Depends(get_db), p: Principal = Depends(require_role("builder"))):
    authorize_environment(p, payload.environment, execute=False, approval_token=None); env = _env(db, p.tenant_id, payload.environment)
    row = Connector(tenant_id=p.tenant_id, environment_id=env.id, name=payload.name, kind=payload.kind, system=payload.system, config_json=json.dumps(payload.config, sort_keys=True), schema_version=payload.schema_version, enabled=True); db.add(row)
    try: db.flush()
    except IntegrityError as exc: raise HTTPException(409, "connector name already exists in this environment") from exc
    _audit(db, p, "connector.create", "connector", str(row.id), env.id); db.commit(); return {"id": row.id, "name": row.name, "environment": payload.environment}

@app.post("/api/sessions")
def session_create(payload: SessionCreate, db: Session = Depends(get_db), p: Principal = Depends(require_role("operator"))):
    authorize_environment(p, payload.environment, execute=False, approval_token=None); dep, env, version, agent = _resolve_deployment(db, p.tenant_id, payload.environment, payload.agent_name)
    row = RuntimeSession(id=uuid.uuid4().hex, tenant_id=p.tenant_id, environment_id=env.id, agent_version_id=version.id, state_json=json.dumps(payload.initial_state, sort_keys=True)); db.add(row); _audit(db, p, "session.create", "session", row.id, env.id); db.commit(); return {"id": row.id, "environment": env.name, "agent": agent.name, "version": version.version}


@app.post("/api/sessions/{session_id}/events")
def events_ingest(session_id: str, payload: EventBatchIn, db: Session = Depends(get_db), p: Principal = Depends(require_role("operator"))):
    session = db.scalar(select(RuntimeSession).where(RuntimeSession.id == session_id, RuntimeSession.tenant_id == p.tenant_id))
    if session is None: raise HTTPException(404, "session not found")
    existing = set(db.scalars(select(RuntimeEvent.event_id).where(RuntimeEvent.session_id == session.id))); accepted = 0; deduped = 0
    for event in payload.events:
        if event.event_id in existing: deduped += 1; continue
        db.add(RuntimeEvent(tenant_id=p.tenant_id, environment_id=session.environment_id, session_id=session.id, event_id=event.event_id, system=event.system, payload_json=json.dumps(event.payload, sort_keys=True), provenance_json=json.dumps(event.provenance, sort_keys=True), effective_at=event.effective_at)); existing.add(event.event_id); accepted += 1
    _audit(db, p, "event.ingest", "session", session.id, session.environment_id, {"accepted": accepted, "deduplicated": deduped}); db.commit(); return {"accepted": accepted, "deduplicated": deduped}


@app.post("/api/sessions/{session_id}/invoke")
def invoke(session_id: str, payload: InvocationRequest, x_execution_approval: str | None = Header(default=None, alias="X-Execution-Approval"), db: Session = Depends(get_db), p: Principal = Depends(require_role("operator"))):
    session = db.scalar(select(RuntimeSession).where(RuntimeSession.id == session_id, RuntimeSession.tenant_id == p.tenant_id))
    if session is None: raise HTTPException(404, "session not found")
    env = db.get(Environment, session.environment_id); authorize_environment(p, env.name, execute=payload.execute, approval_token=x_execution_approval)
    version = db.get(AgentVersion, session.agent_version_id)
    try: return ENGINE_SERVICE.invoke(db, session, json.loads(version.spec_json), payload.model_dump(), actor=p.name, tenant_slug=p.tenant_slug, environment=env.name)
    except IdempotencyConflict as exc: raise HTTPException(409, str(exc)) from exc
    except (ValueError, ActionError) as exc: raise HTTPException(422, str(exc)) from exc


@app.get("/api/traces/{trace_id}")
def trace_get(trace_id: str, db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    row = db.scalar(select(DecisionTrace).where(DecisionTrace.id == trace_id, DecisionTrace.tenant_id == p.tenant_id))
    if row is None: raise HTTPException(404, "trace not found")
    return {"id": row.id, "request_fingerprint": row.request_fingerprint, "request": json.loads(row.request_json), "decision": json.loads(row.decision_json), "trace": json.loads(row.trace_json), "status": row.status, "duration_ms": row.duration_ms}


@app.post("/api/traces/{trace_id}/replay")
def replay(trace_id: str, db: Session = Depends(get_db), p: Principal = Depends(require_role("operator"))):
    row = db.scalar(select(DecisionTrace).where(DecisionTrace.id == trace_id, DecisionTrace.tenant_id == p.tenant_id))
    if row is None: raise HTTPException(404, "trace not found")
    return ENGINE_SERVICE.replay(db, row)


@app.post("/api/executions/{execution_id}/reconcile")
def reconcile(execution_id: int, payload: ReconcileRequest, db: Session = Depends(get_db), p: Principal = Depends(require_role("admin"))):
    row = db.scalar(select(ActionExecution).where(ActionExecution.id == execution_id, ActionExecution.tenant_id == p.tenant_id))
    if row is None: raise HTTPException(404, "execution not found")
    try: result = ENGINE_SERVICE.actions.reconcile(db, row, outcome=payload.outcome, result=payload.result, actor=p.name, remote_reference=payload.remote_reference, evidence_digest=payload.evidence_digest)
    except ActionError as exc: raise HTTPException(409, str(exc)) from exc
    _audit(db, p, "execution.reconcile", "action_execution", str(row.id), row.environment_id, {"outcome": payload.outcome}); db.commit(); return result.__dict__


@app.post("/api/executions/{execution_id}/compensate")
def compensate(execution_id: int, payload: CompensationRequest, x_execution_approval: str | None = Header(default=None, alias="X-Execution-Approval"), db: Session = Depends(get_db), p: Principal = Depends(require_role("operator"))):
    row = db.scalar(select(ActionExecution).where(ActionExecution.id == execution_id, ActionExecution.tenant_id == p.tenant_id))
    if row is None: raise HTTPException(404, "execution not found")
    env = db.get(Environment, row.environment_id); authorize_environment(p, env.name, execute=True, approval_token=x_execution_approval)
    session = db.get(RuntimeSession, row.session_id)
    ctx = ActionContext(p.tenant_id, p.tenant_slug, env.id, env.name, row.session_id, row.trace_id, p.name, True, payload.idempotency_key)
    try: result = ENGINE_SERVICE.actions.compensate(db, row, payload.action_spec, payload.arguments, ctx)
    except ActionError as exc: raise HTTPException(409, str(exc)) from exc
    _audit(db, p, "execution.compensate", "action_execution", str(row.id), env.id, {"compensation_execution": result.execution_id}); db.commit(); return result.__dict__


@app.post("/api/knowledge")
def knowledge_add(payload: KnowledgeCreate, db: Session = Depends(get_db), p: Principal = Depends(require_role("builder"))):
    authorize_environment(p, payload.environment, execute=False, approval_token=None); env = _env(db, p.tenant_id, payload.environment); row = KnowledgeService().add(db, p.tenant_id, env.id, payload.library, payload.title, payload.content, payload.metadata); _audit(db, p, "knowledge.add", "knowledge", str(row.id), env.id); db.commit(); return {"id": row.id, "checksum": row.checksum}


@app.post("/api/knowledge/search")
def knowledge_search(payload: KnowledgeQuery, db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    authorize_environment(p, payload.environment, execute=False, approval_token=None); env = _env(db, p.tenant_id, payload.environment); return [x.__dict__ for x in KnowledgeService().search(db, p.tenant_id, env.id, payload.library, payload.query, payload.limit)]


@app.post("/api/testing/run")
def testing_run(payload: TestingRunRequest, db: Session = Depends(get_db), p: Principal = Depends(require_role("builder"))):
    results = []
    for case in payload.cases:
        env = case.session.environment; authorize_environment(p, env, execute=False, approval_token=None); _, env_row, version, _ = _resolve_deployment(db, p.tenant_id, env, case.session.agent_name)
        events = [x.model_dump(mode="json") for x in case.events]
        decision = ENGINE_SERVICE.decide_snapshot(json.loads(version.spec_json), case.invocation.model_dump(), events, case.session.initial_state)
        expected = case.expected; passed = all(decision.get(k) == v for k, v in expected.items()); results.append({"name": case.name, "passed": passed, "actual": decision, "expected": expected})
    return {"passed": sum(x["passed"] for x in results), "total": len(results), "results": results}


@app.get("/api/observability/metrics")
def metrics(db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    traces = list(db.scalars(select(DecisionTrace).where(DecisionTrace.tenant_id == p.tenant_id))); executions = list(db.scalars(select(ActionExecution).where(ActionExecution.tenant_id == p.tenant_id)))
    statuses: dict[str, int] = {}
    for row in executions: statuses[row.status] = statuses.get(row.status, 0) + 1
    return {"traces": len(traces), "executions": len(executions), "execution_statuses": statuses, "unknown_outcomes": statuses.get("outcome_unknown", 0), "llm_calls": db.scalar(select(func.count()).select_from(AssistantMessage).where(AssistantMessage.tenant_id == p.tenant_id, AssistantMessage.role == "assistant")), "mean_trace_ms": sum(x.duration_ms for x in traces)/max(1,len(traces))}


@app.get("/api/traces")
def trace_list(limit: int = 100, db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    limit=max(1,min(limit,500)); rows=list(db.scalars(select(DecisionTrace).where(DecisionTrace.tenant_id == p.tenant_id).order_by(DecisionTrace.created_at.desc()).limit(limit)))
    return [{"id": x.id, "session_id": x.session_id, "environment_id": x.environment_id, "status": x.status, "duration_ms": x.duration_ms, "created_at": x.created_at} for x in rows]


@app.get("/api/executions")
def execution_list(limit: int = 100, db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    limit=max(1,min(limit,500)); rows=list(db.scalars(select(ActionExecution).where(ActionExecution.tenant_id == p.tenant_id).order_by(ActionExecution.created_at.desc()).limit(limit)))
    return [{"id": x.id, "action": x.action, "connector": x.connector, "status": x.status, "idempotency_key": x.idempotency_key, "created_at": x.created_at, "updated_at": x.updated_at} for x in rows]


@app.get("/api/audit")
def audit_list(limit: int = 100, db: Session = Depends(get_db), p: Principal = Depends(require_role("admin"))):
    limit=max(1,min(limit,500)); rows=list(db.scalars(select(AuditLog).where(AuditLog.tenant_id == p.tenant_id).order_by(AuditLog.created_at.desc()).limit(limit)))
    return [{"id": x.id, "actor": x.actor, "action": x.action, "target_type": x.target_type, "target_id": x.target_id, "details": json.loads(x.details_json), "created_at": x.created_at} for x in rows]

@app.get("/api/agents/{agent_id}/versions")
def version_list(agent_id: int, db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    agent = db.scalar(select(Agent).where(Agent.id == agent_id, Agent.tenant_id == p.tenant_id))
    if agent is None: raise HTTPException(404, "agent not found")
    rows = list(db.scalars(select(AgentVersion).where(AgentVersion.agent_id == agent_id).order_by(AgentVersion.version.desc())))
    return [{"id": x.id, "version": x.version, "status": x.status, "checksum": x.checksum, "created_at": x.created_at, "committed_at": x.committed_at} for x in rows]


@app.get("/api/deployments")
def deployment_list(db: Session = Depends(get_db), p: Principal = Depends(get_principal)):
    rows = db.execute(select(Deployment, Environment, AgentVersion, Agent).join(Environment, Deployment.environment_id == Environment.id).join(AgentVersion, Deployment.agent_version_id == AgentVersion.id).join(Agent, AgentVersion.agent_id == Agent.id).where(Environment.tenant_id == p.tenant_id).order_by(Deployment.deployed_at.desc())).all()
    return [{"id": d.id, "environment": e.name, "agent": a.name, "version": v.version, "active": d.active, "deployed_at": d.deployed_at, "deployed_by": d.deployed_by} for d,e,v,a in rows]


@app.post("/mcp")
def mcp_endpoint(payload: dict[str, Any], x_execution_approval: str | None = Header(default=None, alias="X-Execution-Approval"), db: Session = Depends(get_db), p: Principal = Depends(require_role("operator"))):
    rpc_id = payload.get("id"); method = payload.get("method")
    def ok(result): return {"jsonrpc":"2.0","id":rpc_id,"result":result}
    def err(code,message): return {"jsonrpc":"2.0","id":rpc_id,"error":{"code":code,"message":message}}
    if method == "initialize":
        return ok({"protocolVersion":"2025-06-18","capabilities":{"tools":{"listChanged":False}},"serverInfo":{"name":"openagentforce","version":PRODUCT_VERSION,"assistant":ASSISTANT_NAME,"platform":PLATFORM_NAME}})
    if method == "tools/list":
        rows = db.execute(select(Deployment, Environment, AgentVersion, Agent).join(Environment, Deployment.environment_id == Environment.id).join(AgentVersion, Deployment.agent_version_id == AgentVersion.id).join(Agent, AgentVersion.agent_id == Agent.id).where(Environment.tenant_id == p.tenant_id, Deployment.active.is_(True), Environment.name.in_(list(p.allowed_environments)))).all()
        tools=[]
        for _,env,_,agent in rows:
            tools.append({"name":"agent__"+agent.name.lower().replace(" ","_"),"description":agent.description,"inputSchema":{"type":"object","properties":{"environment":{"type":"string","default":env.name},"action":{"type":"string"},"operation":{"type":"string"},"entity_id":{},"amount":{"type":"number"},"variables":{"type":"object"},"execute":{"type":"boolean"},"idempotency_key":{"type":"string"}},"additionalProperties":False}})
        return ok({"tools":tools})
    if method == "tools/call":
        params=payload.get("params") or {}; tool=str(params.get("name", "")); args=dict(params.get("arguments") or {})
        if not tool.startswith("agent__"): return err(-32602,"unknown tool")
        target=tool.removeprefix("agent__").replace("_"," ")
        agent=db.scalar(select(Agent).where(Agent.tenant_id == p.tenant_id, func.lower(Agent.name) == target.lower()))
        if agent is None: return err(-32602,"agent not found")
        environment=str(args.pop("environment", "sandbox")); execute=bool(args.get("execute",False)); authorize_environment(p,environment,execute=execute,approval_token=x_execution_approval)
        _,env,version,_=_resolve_deployment(db,p.tenant_id,environment,agent.name)
        session=RuntimeSession(id=uuid.uuid4().hex,tenant_id=p.tenant_id,environment_id=env.id,agent_version_id=version.id,state_json="{}")
        db.add(session); db.commit()
        try:
            result=ENGINE_SERVICE.invoke(db,session,json.loads(version.spec_json),args,actor=p.name,tenant_slug=p.tenant_slug,environment=environment)
        except Exception as exc:
            return err(-32000,str(exc))
        return ok({"content":[{"type":"text","text":json.dumps(result,sort_keys=True,default=str)}],"structuredContent":result})
    return err(-32601,"method not found")
