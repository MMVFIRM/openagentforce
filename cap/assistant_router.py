from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .assistant_tools import AssistantToolExecutor, SYSTEM_PROMPT, tool_definitions
from .auth import Principal, authorize_environment, require_role
from .db import Agent, AgentVersion, AssistantMessage, AuditLog, DecisionTrace, Deployment, Environment, LlmProvider, RuntimeSession, get_db
from .llm import LlmError, LlmGateway
from .branding import PRODUCT_NAME, ASSISTANT_NAME

router=APIRouter(prefix="/api/heisenberg",tags=["heisenberg"])
legacy_router=APIRouter(prefix="/api/assistant",tags=["compatibility"])


class AssistantRequest(BaseModel):
    environment:str="sandbox"
    provider:str
    connector:str="salesforce-main"
    prompt:str=Field(min_length=1,max_length=20000)
    session_id:str|None=None
    execute:bool=False
    idempotency_key:str|None=None
    max_steps:int=Field(default=6,ge=1,le=12)


def _env(db:Session,tenant_id:int,name:str)->Environment:
    row=db.scalar(select(Environment).where(Environment.tenant_id==tenant_id,Environment.name==name))
    if row is None: raise HTTPException(404,"environment not found")
    return row


def _session(db:Session,p:Principal,env:Environment,session_id:str|None)->RuntimeSession:
    if session_id:
        row=db.scalar(select(RuntimeSession).where(RuntimeSession.id==session_id,RuntimeSession.tenant_id==p.tenant_id,RuntimeSession.environment_id==env.id))
        if row is None: raise HTTPException(404,f"{ASSISTANT_NAME} session not found")
        return row
    found=db.execute(select(AgentVersion).join(Deployment,Deployment.agent_version_id==AgentVersion.id).join(Agent,AgentVersion.agent_id==Agent.id).where(Deployment.environment_id==env.id,Deployment.active.is_(True),Agent.tenant_id==p.tenant_id).order_by(Deployment.deployed_at.desc()).limit(1)).scalar_one_or_none()
    if found is None: raise HTTPException(409,"no active agent deployment")
    row=RuntimeSession(id=uuid.uuid4().hex,tenant_id=p.tenant_id,environment_id=env.id,agent_version_id=found.id,state_json="{}")
    db.add(row); db.commit(); return row


@router.get("/sessions/{session_id}/messages")
def messages(session_id:str,db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    session=db.scalar(select(RuntimeSession).where(RuntimeSession.id==session_id,RuntimeSession.tenant_id==p.tenant_id))
    if session is None: raise HTTPException(404,"session not found")
    env=db.get(Environment,session.environment_id)
    if env is None: raise HTTPException(404,"environment not found")
    authorize_environment(p,env.name,execute=False,approval_token=None)
    rows=db.scalars(select(AssistantMessage).where(AssistantMessage.session_id==session_id).order_by(AssistantMessage.id))
    return [{"id":x.id,"role":x.role,"content":json.loads(x.content_json),"created_at":x.created_at} for x in rows]


@router.post("/run")
def run_assistant(payload:AssistantRequest,x_execution_approval:str|None=Header(default=None,alias="X-Execution-Approval"),db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,payload.environment,execute=payload.execute,approval_token=x_execution_approval); env=_env(db,p.tenant_id,payload.environment)
    provider=db.scalar(select(LlmProvider).where(LlmProvider.tenant_id==p.tenant_id,LlmProvider.environment_id==env.id,LlmProvider.name==payload.provider,LlmProvider.enabled.is_(True)))
    if provider is None: raise HTTPException(404,"enabled LLM provider not found")
    session=_session(db,p,env,payload.session_id)
    config=json.loads(provider.config_json or "{}")
    history_rows=list(db.scalars(select(AssistantMessage).where(AssistantMessage.session_id==session.id,AssistantMessage.role.in_(["user","assistant"])).order_by(AssistantMessage.id.desc()).limit(12)))
    history=[{"role":x.role,"content":str(json.loads(x.content_json).get("text") or "")} for x in reversed(history_rows)]
    trace_id=uuid.uuid4().hex
    request_doc=payload.model_dump()
    trace=DecisionTrace(id=trace_id,tenant_id=p.tenant_id,environment_id=env.id,session_id=session.id,request_json=json.dumps(request_doc,sort_keys=True),request_fingerprint=hashlib.sha256(json.dumps(request_doc,sort_keys=True).encode()).hexdigest(),decision_json="{}",trace_json="{}",snapshot_json=json.dumps({"provider":provider.name,"model":provider.model,"history":history},sort_keys=True),status="llm_running",duration_ms=0)
    db.add(trace); db.add(AssistantMessage(tenant_id=p.tenant_id,environment_id=env.id,session_id=session.id,provider_id=provider.id,role="user",content_json=json.dumps({"text":payload.prompt},sort_keys=True))); db.commit()
    allowed_objects=set(config.get("allowed_write_objects") or []) or None
    allowed_ops=set(config.get("allowed_operations") or []) or None
    allowed_agents=set(config.get("allowed_agents") or []) or None
    executor=AssistantToolExecutor(db,tenant_id=p.tenant_id,tenant_slug=p.tenant_slug,environment=env,connector=payload.connector,session=session,trace=trace,actor=p.name,execute_writes=payload.execute,idempotency_key=payload.idempotency_key,allowed_write_objects=allowed_objects,allowed_operations=allowed_ops,allowed_agents=allowed_agents)
    started=time.perf_counter()
    try:
        result=LlmGateway().run(db,provider,system=SYSTEM_PROMPT,prompt=payload.prompt,history=history,tools=tool_definitions(include_writes=True),execute=executor,max_steps=payload.max_steps)
    except Exception as exc:
        trace.status="failed"; trace.decision_json=json.dumps({"error":str(exc),"error_type":type(exc).__name__},sort_keys=True); trace.duration_ms=(time.perf_counter()-started)*1000
        db.add(AuditLog(tenant_id=p.tenant_id,environment_id=env.id,actor=p.name,action="heisenberg.failed",target_type="decision_trace",target_id=trace.id,details_json=json.dumps({"provider":provider.name,"error_type":type(exc).__name__},sort_keys=True))); db.commit()
        status=422 if isinstance(exc,(LlmError,ValueError)) else 502
        raise HTTPException(status,str(exc)) from exc
    tool_rows=[{"tool_call_id":x.tool_call_id,"name":x.name,"result":x.result} for x in result.tool_results]
    executed=[x for x in tool_rows if x["result"].get("executed")]
    response={"product":PRODUCT_NAME,"assistant":ASSISTANT_NAME,"session_id":session.id,"trace_id":trace.id,"provider":provider.name,"model":provider.model,"text":result.text,"tool_results":tool_rows,"executed_actions":executed,"usage":result.usage,"llm_calls":len(result.raw_steps),"governance":{"writes_requested":any((x["name"].startswith("salesforce_") and x["name"].endswith("_record")) or x["name"] == "platform_invoke_agent" for x in tool_rows),"execute_enabled":payload.execute,"production_approval_checked":payload.environment=="production" and payload.execute}}
    trace.status="completed"; trace.decision_json=json.dumps(response,sort_keys=True,default=str); trace.trace_json=json.dumps({"tools":tool_rows,"provider_steps":len(result.raw_steps)},sort_keys=True,default=str); trace.duration_ms=(time.perf_counter()-started)*1000
    db.add(AssistantMessage(tenant_id=p.tenant_id,environment_id=env.id,session_id=session.id,provider_id=provider.id,role="assistant",content_json=json.dumps({"text":result.text,"tools":tool_rows},sort_keys=True,default=str)))
    db.add(AuditLog(tenant_id=p.tenant_id,environment_id=env.id,actor=p.name,action="heisenberg.completed",target_type="decision_trace",target_id=trace.id,details_json=json.dumps({"provider":provider.name,"model":provider.model,"tool_calls":len(tool_rows),"executed_actions":len(executed)},sort_keys=True))); db.commit()
    return response


# Backward-compatible aliases retained for v0.5 clients. New integrations should use /api/heisenberg.
legacy_router.add_api_route("/sessions/{session_id}/messages", messages, methods=["GET"], deprecated=True, name="legacy_assistant_messages")
legacy_router.add_api_route("/run", run_assistant, methods=["POST"], deprecated=True, name="legacy_assistant_run")
