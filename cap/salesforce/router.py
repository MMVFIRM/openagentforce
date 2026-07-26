from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..actions import ActionContext, ActionError, IdempotencyConflict
from ..app_state import get_engine_service
from ..auth import Principal, authorize_environment, get_principal, require_role
from ..crypto import put_secret
from ..db import Agent, AgentVersion, Connector, DecisionTrace, Deployment, Environment, RuntimeSession, get_db
from .auth import SalesforceAuthError, SalesforceTokenManager
from .factory import SalesforceConnectionError, build_client, clear_client_cache
from .soql import Condition, SelectQuery
from .oauth import start_oauth, complete_oauth

router=APIRouter(prefix="/api/salesforce",tags=["salesforce"])


def _env(db:Session,tenant_id:int,name:str)->Environment:
    row=db.scalar(select(Environment).where(Environment.tenant_id==tenant_id,Environment.name==name))
    if row is None: raise HTTPException(404,"environment not found")
    return row


class ConnectionCreate(BaseModel):
    environment:str="sandbox"
    name:str=Field(default="salesforce-main",pattern="^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    auth_flow:str=Field(default="jwt_bearer",pattern="^(jwt_bearer|refresh_token|client_credentials|static)$")
    login_url:str="https://login.salesforce.com"
    api_version:str="67.0"
    client_id:str|None=None
    username:str|None=None
    instance_url:str|None=None
    org_id:str|None=None
    private_key_pem:str|None=None
    client_secret:str|None=None
    refresh_token:str|None=None
    access_token:str|None=None
    schema_ttl_seconds:int=900


class OAuthStartRequest(BaseModel):
    environment:str="sandbox"
    name:str=Field(default="salesforce-main",pattern="^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    login_url:str="https://login.salesforce.com"
    client_id:str
    client_secret:str|None=None
    redirect_uri:str|None=None
    scope:str="api refresh_token"
    api_version:str="67.0"


class QueryRequest(BaseModel):
    environment:str="sandbox"; connector:str="salesforce-main"; object_name:str
    fields:list[str]; conditions:list[dict[str,Any]]=Field(default_factory=list)
    order_by:list[tuple[str,str]]=Field(default_factory=list); limit:int=Field(default=200,ge=1,le=50000)
    include_deleted:bool=False


class SyncRequest(BaseModel):
    environment:str="sandbox"; connector:str="salesforce-main"; object_names:list[str]
    per_object_limit:int=Field(default=2000,ge=1,le=50000)


class ActionRequest(BaseModel):
    environment:str="sandbox"; connector:str="salesforce-main"; operation:str
    arguments:dict[str,Any]; idempotency_key:str; session_id:str|None=None


class GraphRequest(BaseModel):
    environment:str="sandbox"; connector:str="salesforce-main"; node_id:str; max_depth:int=Field(default=3,ge=1,le=10)


class SearchRequest(BaseModel):
    environment:str="sandbox"; connector:str="salesforce-main"; sosl:str


class BulkIngestCreateRequest(BaseModel):
    environment:str="sandbox"; connector:str="salesforce-main"; object_name:str
    operation:str=Field(pattern="^(insert|update|upsert|delete|hardDelete)$")
    external_id_field:str|None=None; line_ending:str=Field(default="LF",pattern="^(LF|CRLF)$")
    idempotency_key:str; session_id:str|None=None


class BulkUploadRequest(BaseModel):
    environment:str="sandbox"; connector:str="salesforce-main"; records:list[dict[str,Any]]
    idempotency_key:str; session_id:str|None=None


class BulkQueryCreateRequest(BaseModel):
    environment:str="sandbox"; connector:str="salesforce-main"; soql:str


@router.get("/oauth/callback", include_in_schema=False)
def oauth_callback(state:str,code:str|None=None,error:str|None=None,error_description:str|None=None,db:Session=Depends(get_db)):
    if error or not code:
        detail=(error_description or error or "Salesforce authorization was not completed")
        return RedirectResponse(url="/setup?" + urlencode({"oauth": "error", "detail": detail}), status_code=302)
    try:
        row=complete_oauth(db,state=state,code=code)
    except Exception as exc:
        return RedirectResponse(url="/setup?" + urlencode({"oauth": "error", "detail": str(exc)}), status_code=302)
    return RedirectResponse(url="/setup?" + urlencode({"oauth": "connected", "connector": row.name}), status_code=302)


@router.post("/oauth/start")
def oauth_start(payload:OAuthStartRequest,request:Request,db:Session=Depends(get_db),p:Principal=Depends(require_role("admin"))):
    authorize_environment(p,payload.environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,payload.environment)
    redirect_uri=payload.redirect_uri or str(request.url_for("oauth_callback"))
    parsed=__import__("urllib.parse",fromlist=["urlsplit"]).urlsplit(redirect_uri)
    if parsed.scheme not in {"https","http"} or not parsed.hostname:
        raise HTTPException(422,"redirect_uri must be an absolute HTTP(S) URL")
    if parsed.scheme=="http" and parsed.hostname not in {"localhost","127.0.0.1","::1"}:
        raise HTTPException(422,"non-local OAuth callbacks must use HTTPS")
    try:
        result=start_oauth(db,tenant_id=p.tenant_id,environment=env,connector_name=payload.name,login_url=payload.login_url,client_id=payload.client_id,client_secret=payload.client_secret,redirect_uri=redirect_uri,scope=payload.scope,api_version=payload.api_version,actor=p.name)
    except Exception as exc: raise HTTPException(422,str(exc)) from exc
    return result.__dict__


@router.post("/connections")
def create_connection(payload:ConnectionCreate,db:Session=Depends(get_db),p:Principal=Depends(require_role("admin"))):
    try:
        SalesforceTokenManager._normalize_login(payload.login_url)
        if payload.instance_url: SalesforceTokenManager._normalize_login(payload.instance_url)
    except SalesforceAuthError as exc: raise HTTPException(422,str(exc)) from exc
    required={
        "jwt_bearer":(payload.client_id,payload.username,payload.private_key_pem),
        "refresh_token":(payload.client_id,payload.client_secret,payload.refresh_token),
        "client_credentials":(payload.client_id,payload.client_secret),
        "static":(payload.access_token,payload.instance_url),
    }[payload.auth_flow]
    if not all(required): raise HTTPException(422,f"incomplete credentials for {payload.auth_flow}")
    authorize_environment(p,payload.environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,payload.environment)
    secret_fields={
        "private_key_secret":payload.private_key_pem,
        "client_secret_secret":payload.client_secret,
        "refresh_token_secret":payload.refresh_token,
        "access_token_secret":payload.access_token,
    }
    config=payload.model_dump(exclude={"private_key_pem","client_secret","refresh_token","access_token","environment","name"})
    for key,value in secret_fields.items():
        if value is not None:
            secret_name=f"salesforce:{payload.name}:{key}"
            put_secret(db,p.tenant_id,env.id,secret_name,value); config[key]=secret_name
    row=db.scalar(select(Connector).where(Connector.tenant_id==p.tenant_id,Connector.environment_id==env.id,Connector.name==payload.name))
    if row is None:
        row=Connector(tenant_id=p.tenant_id,environment_id=env.id,name=payload.name,kind="salesforce",system="salesforce",config_json=json.dumps(config,sort_keys=True),enabled=True)
        db.add(row)
    else:
        row.kind="salesforce"; row.system="salesforce"; row.config_json=json.dumps(config,sort_keys=True); row.enabled=True; row.schema_version+=1
    db.commit(); db.refresh(row); clear_client_cache(row.id)
    return {"id":row.id,"name":row.name,"environment":payload.environment,"auth_flow":payload.auth_flow,"api_version":payload.api_version}


@router.get("/connections")
def list_connections(environment:str="sandbox",db:Session=Depends(get_db),p:Principal=Depends(get_principal)):
    authorize_environment(p,environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,environment)
    rows=db.scalars(select(Connector).where(Connector.tenant_id==p.tenant_id,Connector.environment_id==env.id,Connector.kind=="salesforce"))
    out=[]
    for row in rows:
        cfg=json.loads(row.config_json); out.append({"id":row.id,"name":row.name,"enabled":row.enabled,"api_version":cfg.get("api_version"),"login_url":cfg.get("login_url"),"auth_flow":cfg.get("auth_flow"),"instance_url":cfg.get("instance_url"),"org_id":cfg.get("org_id")})
    return out


@router.post("/connections/{name}/test")
def test_connection(name:str,environment:str="sandbox",db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,environment)
    try:
        client,schema,graph=build_client(db,p.tenant_id,env.id,name)
        global_desc=schema.global_describe(); limits=client.limits()
    except Exception as exc: raise HTTPException(502,str(exc)) from exc
    return {"connected":True,"objects":len(global_desc.get("sobjects",[])),"limits":limits,"api_usage":client.last_api_usage.__dict__,"graph":graph.stats()}


@router.get("/connections/{name}/objects")
def objects(name:str,environment:str="sandbox",db:Session=Depends(get_db),p:Principal=Depends(get_principal)):
    authorize_environment(p,environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,environment)
    _,schema,_=build_client(db,p.tenant_id,env.id,name)
    rows=schema.global_describe().get("sobjects",[])
    return [{k:x.get(k) for k in ("name","label","keyPrefix","queryable","createable","updateable","deletable","custom")} for x in rows]


@router.get("/connections/{name}/objects/{object_name}/describe")
def describe(name:str,object_name:str,environment:str="sandbox",db:Session=Depends(get_db),p:Principal=Depends(get_principal)):
    authorize_environment(p,environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,environment)
    _,schema,_=build_client(db,p.tenant_id,env.id,name); info=schema.object(object_name)
    return {"name":info.name,"label":info.label,"key_prefix":info.key_prefix,"capabilities":{"queryable":info.queryable,"createable":info.createable,"updateable":info.updateable,"deletable":info.deletable},"fields":[f.__dict__ for f in info.fields.values()],"create_schema":schema.json_schema(object_name,operation="create"),"update_schema":schema.json_schema(object_name,operation="update")}


def _query_field_allowed(info, name: str) -> bool:
    base=name.split(".",1)[0]
    if base in info.fields: return True
    return base in {f.relationship_name for f in info.fields.values() if f.relationship_name}


@router.post("/query")
def query(payload:QueryRequest,db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,payload.environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,payload.environment)
    client,schema,_=build_client(db,p.tenant_id,env.id,payload.connector); info=schema.object(payload.object_name)
    if not info.queryable: raise HTTPException(422,f"{payload.object_name} is not queryable")
    for f in payload.fields:
        if not _query_field_allowed(info,f): raise HTTPException(422,f"unknown field or relationship {f}")
    conditions=[]
    for item in payload.conditions:
        field_name=str(item["field"])
        if not _query_field_allowed(info,field_name): raise HTTPException(422,f"unknown condition field or relationship {field_name}")
        conditions.append(Condition(field_name,str(item["op"]),item.get("value")))
    for field_name,_ in payload.order_by:
        if not _query_field_allowed(info,field_name): raise HTTPException(422,f"unknown order field or relationship {field_name}")
    statement=SelectQuery(payload.object_name,payload.fields,conditions,payload.order_by,payload.limit)
    return {"soql":statement.render(),"records":list(client.query(statement,include_deleted=payload.include_deleted)),"api_usage":client.last_api_usage.__dict__}


@router.post("/search")
def search(payload:SearchRequest,db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,payload.environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,payload.environment)
    statement=payload.sosl.strip()
    if len(statement)>20000 or not statement.upper().startswith("FIND ") or ";" in statement or any(ord(ch)<32 and ch not in "\t\r\n" for ch in statement):
        raise HTTPException(422,"SOSL must be one bounded FIND statement")
    client,_,_=build_client(db,p.tenant_id,env.id,payload.connector)
    return {"sosl":statement,"records":client.search(statement),"api_usage":client.last_api_usage.__dict__}


@router.post("/bulk/ingest/jobs")
def bulk_ingest_create(payload:BulkIngestCreateRequest,x_execution_approval:str|None=Header(default=None,alias="X-Execution-Approval"),db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,payload.environment,execute=True,approval_token=x_execution_approval); env=_env(db,p.tenant_id,payload.environment)
    arguments={"object":payload.object_name,"bulk_operation":payload.operation,"external_id_field":payload.external_id_field,"line_ending":payload.line_ending}
    return _execute_salesforce_runtime(db,p,env,payload.connector,"bulk_ingest_create",arguments,payload.idempotency_key,payload.session_id).__dict__


@router.put("/bulk/ingest/jobs/{job_id}/batches")
def bulk_ingest_upload(job_id:str,payload:BulkUploadRequest,x_execution_approval:str|None=Header(default=None,alias="X-Execution-Approval"),db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,payload.environment,execute=True,approval_token=x_execution_approval); env=_env(db,p.tenant_id,payload.environment)
    arguments={"job_id":job_id,"records":payload.records}
    return _execute_salesforce_runtime(db,p,env,payload.connector,"bulk_ingest_upload",arguments,payload.idempotency_key,payload.session_id).__dict__


@router.post("/bulk/ingest/jobs/{job_id}/close")
def bulk_ingest_close(job_id:str,environment:str="sandbox",connector:str="salesforce-main",idempotency_key:str="",session_id:str|None=None,x_execution_approval:str|None=Header(default=None,alias="X-Execution-Approval"),db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    if not idempotency_key: raise HTTPException(422,"idempotency_key is required")
    authorize_environment(p,environment,execute=True,approval_token=x_execution_approval); env=_env(db,p.tenant_id,environment)
    return _execute_salesforce_runtime(db,p,env,connector,"bulk_ingest_close",{"job_id":job_id},idempotency_key,session_id).__dict__


@router.get("/bulk/ingest/jobs/{job_id}")
def bulk_ingest_status(job_id:str,environment:str="sandbox",connector:str="salesforce-main",db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,environment)
    client,_,_=build_client(db,p.tenant_id,env.id,connector); return client.bulk_job(job_id)


@router.get("/bulk/ingest/jobs/{job_id}/results/{result_type}")
def bulk_ingest_results(job_id:str,result_type:str,environment:str="sandbox",connector:str="salesforce-main",db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,environment)
    client,_,_=build_client(db,p.tenant_id,env.id,connector)
    try: records=client.bulk_results(job_id,result_type)
    except ValueError as exc: raise HTTPException(422,str(exc)) from exc
    return {"job_id":job_id,"result_type":result_type,"records":records}


@router.post("/bulk/query/jobs")
def bulk_query_create(payload:BulkQueryCreateRequest,db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,payload.environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,payload.environment)
    statement=payload.soql.strip()
    if len(statement)>100000 or not statement.upper().startswith("SELECT ") or ";" in statement:
        raise HTTPException(422,"Bulk query must be one bounded SELECT statement")
    client,_,_=build_client(db,p.tenant_id,env.id,payload.connector); return client.bulk_query_create(statement)


@router.get("/bulk/query/jobs/{job_id}")
def bulk_query_status(job_id:str,environment:str="sandbox",connector:str="salesforce-main",db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,environment)
    client,_,_=build_client(db,p.tenant_id,env.id,connector); return client.bulk_job(job_id,kind="query")


@router.get("/bulk/query/jobs/{job_id}/results")
def bulk_query_results(job_id:str,environment:str="sandbox",connector:str="salesforce-main",locator:str|None=None,max_records:int=10000,db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,environment)
    if not 1<=max_records<=100000: raise HTTPException(422,"max_records must be 1-100000")
    client,_,_=build_client(db,p.tenant_id,env.id,connector); records,next_locator=client.bulk_query_results(job_id,locator=locator,max_records=max_records)
    return {"job_id":job_id,"records":records,"next_locator":next_locator}


@router.post("/sync")
def sync(payload:SyncRequest,db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,payload.environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,payload.environment)
    client,schema,graph=build_client(db,p.tenant_id,env.id,payload.connector); counts={}
    for obj in payload.object_names:
        info=schema.object(obj)
        if not info.queryable: raise HTTPException(422,f"{obj} is not queryable")
        fields=["Id"]+[f.name for f in info.fields.values() if f.name!="Id" and (f.reference_to or f.name in {"Name","Subject","Status","StageName","Amount","LastModifiedDate","SystemModstamp","OwnerId"})]
        records=list(client.query(SelectQuery(obj,fields,limit=payload.per_object_limit)))
        for record in records: graph.upsert_record(obj,record)
        counts[obj]=len(records)
    return {"synced":counts,"graph":graph.stats()}


def _runtime_context(db:Session,p:Principal,env:Environment,session_id:str|None,request:dict[str,Any]):
    if session_id:
        session=db.scalar(select(RuntimeSession).where(RuntimeSession.id==session_id,RuntimeSession.tenant_id==p.tenant_id,RuntimeSession.environment_id==env.id))
        if session is None: raise HTTPException(404,"session not found")
    else:
        dep=db.execute(select(Deployment,AgentVersion,Agent).join(AgentVersion,Deployment.agent_version_id==AgentVersion.id).join(Agent,AgentVersion.agent_id==Agent.id).where(Deployment.environment_id==env.id,Deployment.active.is_(True)).limit(1)).first()
        if not dep: raise HTTPException(409,"no active agent deployment")
        _,version,_=dep; session=RuntimeSession(id=uuid.uuid4().hex,tenant_id=p.tenant_id,environment_id=env.id,agent_version_id=version.id,state_json="{}")
        db.add(session); db.flush()
    trace_id=uuid.uuid4().hex; fingerprint=hashlib.sha256(json.dumps(request,sort_keys=True).encode()).hexdigest()
    trace=DecisionTrace(id=trace_id,tenant_id=p.tenant_id,environment_id=env.id,session_id=session.id,request_json=json.dumps(request,sort_keys=True),request_fingerprint=fingerprint,decision_json="{}",trace_json="{}",snapshot_json="{}",status="executing",duration_ms=0)
    db.add(trace); db.commit()
    return session,trace


def _execute_salesforce_runtime(db:Session,p:Principal,env:Environment,connector:str,operation:str,arguments:dict[str,Any],idempotency_key:str,session_id:str|None):
    request={"environment":env.name,"connector":connector,"operation":operation,"arguments":arguments,"idempotency_key":idempotency_key,"session_id":session_id}
    session,trace=_runtime_context(db,p,env,session_id,request)
    ctx=ActionContext(p.tenant_id,p.tenant_slug,env.id,env.name,session.id,trace.id,p.name,True,idempotency_key)
    action_spec={"name":f"salesforce.{operation}","connector":connector,"operation":operation,"input_schema":{"type":"object"}}
    try:
        result=get_engine_service().actions.execute(db,action_spec,arguments,ctx)
    except IdempotencyConflict as exc: raise HTTPException(409,str(exc)) from exc
    except (ActionError,ValueError) as exc: raise HTTPException(422,str(exc)) from exc
    trace.status=result.status
    trace.decision_json=json.dumps({"action":action_spec["name"],"execution_id":result.execution_id,"status":result.status},sort_keys=True)
    trace.trace_json=json.dumps({"salesforce_connector":connector,"operation":operation},sort_keys=True)
    db.commit()
    return result


@router.post("/actions/execute")
def execute(payload:ActionRequest,x_execution_approval:str|None=Header(default=None,alias="X-Execution-Approval"),db:Session=Depends(get_db),p:Principal=Depends(require_role("operator"))):
    authorize_environment(p,payload.environment,execute=True,approval_token=x_execution_approval); env=_env(db,p.tenant_id,payload.environment)
    return _execute_salesforce_runtime(db,p,env,payload.connector,payload.operation,payload.arguments,payload.idempotency_key,payload.session_id).__dict__


@router.post("/graph/impact")
def impact(payload:GraphRequest,db:Session=Depends(get_db),p:Principal=Depends(get_principal)):
    authorize_environment(p,payload.environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,payload.environment); _,_,graph=build_client(db,p.tenant_id,env.id,payload.connector)
    return {"root":payload.node_id,"impact":graph.impact_radius(payload.node_id,max_depth=payload.max_depth),"graph":graph.stats()}


@router.post("/graph/root-causes")
def root_causes(payload:GraphRequest,db:Session=Depends(get_db),p:Principal=Depends(get_principal)):
    authorize_environment(p,payload.environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,payload.environment); _,_,graph=build_client(db,p.tenant_id,env.id,payload.connector)
    return {"target":payload.node_id,"ranked_causes":graph.rank_root_causes(payload.node_id,max_depth=payload.max_depth),"graph":graph.stats()}

@router.post("/graph/queen")
def queen_analysis(payload:GraphRequest,db:Session=Depends(get_db),p:Principal=Depends(get_principal)):
    authorize_environment(p,payload.environment,execute=False,approval_token=None); env=_env(db,p.tenant_id,payload.environment); _,_,graph=build_client(db,p.tenant_id,env.id,payload.connector)
    from .cognitive import SalesforceQueenService
    result=SalesforceQueenService().analyze(graph,target_node_id=payload.node_id)
    deterministic=graph.rank_root_causes(payload.node_id,max_depth=payload.max_depth)
    return {"target":payload.node_id,"queen":result.__dict__,"deterministic_root_causes":deterministic,"graph":graph.stats()}
