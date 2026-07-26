from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from cap.actions import ActionContext, ActionRegistry, IdempotencyConflict
from cap.auth import Principal, authorize_environment
from cap.crypto import sign_bundle, verify_bundle
from cap.db import ActionExecution, DecisionTrace, RuntimeSession, session_scope
from cap.domain_store import DomainStore
from cap.safe_http import UnsafeDestination, validate_url
from cap.script import ExpressionError, evaluate
from cap.settings import ConfigurationError, load_settings


def create_session(client,headers,environment='sandbox'):
    r=client.post('/api/sessions',headers=headers,json={'environment':environment,'agent_name':'Cognitive Enterprise Agent','initial_state':{}})
    assert r.status_code==200,r.text
    return r.json()['id']


def test_status_and_zero_llm(client,headers):
    r=client.get('/api/status',headers=headers); assert r.status_code==200
    assert r.json()['llm_calls']==0 and r.json()['security_mode']=='fail-closed'


def test_production_execution_requires_separate_approval(client,headers):
    sid=create_session(client,headers,'production')
    body={'action':'issue_credit','entity_id':'acct-1','amount':10,'variables':{'credit_limit':100},'execute':True,'idempotency_key':'prod-1'}
    r=client.post(f'/api/sessions/{sid}/invoke',headers=headers,json=body); assert r.status_code==403
    h={**headers,'X-Execution-Approval':os.environ['CAP_PRODUCTION_APPROVAL_TOKEN']}
    r=client.post(f'/api/sessions/{sid}/invoke',headers=h,json=body); assert r.status_code==200,r.text
    assert r.json()['execution']['status']=='succeeded'


def test_physical_sandbox_production_isolation(client,headers):
    sandbox=create_session(client,headers,'sandbox'); production=create_session(client,headers,'production')
    base={'action':'issue_credit','entity_id':'same-id','variables':{'credit_limit':1000},'execute':True}
    r=client.post(f'/api/sessions/{sandbox}/invoke',headers=headers,json={**base,'amount':11,'idempotency_key':'sand-isolation'}); assert r.status_code==200
    h={**headers,'X-Execution-Approval':os.environ['CAP_PRODUCTION_APPROVAL_TOKEN']}
    r=client.post(f'/api/sessions/{production}/invoke',headers=h,json={**base,'amount':22,'idempotency_key':'prod-isolation'}); assert r.status_code==200
    sand=DomainStore('default','sandbox').get('billing','credit','same-id')
    prod=DomainStore('default','production').get('billing','credit','same-id')
    assert sand['data']['amount']==11 and prod['data']['amount']==22
    assert DomainStore('default','sandbox').path != DomainStore('default','production').path


def test_client_idempotency_survives_new_session_and_detects_conflict(client,headers):
    first=create_session(client,headers); second=create_session(client,headers)
    payload={'action':'issue_credit','entity_id':'acct-idem','amount':12,'variables':{'credit_limit':100},'execute':True,'idempotency_key':'client-op-123'}
    a=client.post(f'/api/sessions/{first}/invoke',headers=headers,json=payload); assert a.status_code==200
    b=client.post(f'/api/sessions/{second}/invoke',headers=headers,json=payload); assert b.status_code==200
    assert b.json()['execution']['deduplicated'] is True
    c=client.post(f'/api/sessions/{second}/invoke',headers=headers,json={**payload,'amount':13}); assert c.status_code==409


def test_replay_is_hermetic_after_new_event(client,headers):
    sid=create_session(client,headers)
    event={'event_id':'e1','system':'billing','payload':{'invoice':'open'},'provenance':{'tenant_id':'default','correlation_id':'c1'}}
    assert client.post(f'/api/sessions/{sid}/events',headers=headers,json={'events':[event]}).status_code==200
    r=client.post(f'/api/sessions/{sid}/invoke',headers=headers,json={'action':'explain_invoice','entity_id':'a','execute':False,'top_k_evidence':5}); assert r.status_code==200
    trace=r.json()['trace_id']
    event2={'event_id':'e2','system':'payments','payload':{'status':'failed'},'provenance':{'tenant_id':'default','correlation_id':'c1'}}
    client.post(f'/api/sessions/{sid}/events',headers=headers,json={'events':[event2]})
    replay=client.post(f'/api/traces/{trace}/replay',headers=headers).json()
    assert replay['matches'] is True and replay['snapshot_event_count']==1


def test_signed_bundle_rejects_tampering(client,headers):
    bundle=client.get('/api/agents/1/export',headers=headers).json()
    assert verify_bundle(bundle)['agent']['name']
    bundle['payload']['agent']['name']='tampered'
    r=client.post('/api/agents/import',headers=headers,json=bundle); assert r.status_code==422


def test_imported_bundle_is_not_implicitly_committed(client,headers):
    bundle=client.get('/api/agents/1/export',headers=headers).json()
    # change name before signing to avoid duplicate, preserving valid signature
    payload=verify_bundle(bundle); payload['agent']['name']='Signed imported agent'
    signed=sign_bundle(payload)
    r=client.post('/api/agents/import',headers=headers,json=signed); assert r.status_code==200
    agent_id=r.json()['id']
    with session_scope() as db:
        from cap.db import AgentVersion
        v=db.scalar(select(AgentVersion).where(AgentVersion.agent_id==agent_id))
        version_id=v.id; assert v.status=='imported'
    assert client.post(f'/api/versions/{version_id}/commit',headers=headers).status_code==409


def test_safe_expression_evaluator_blocks_object_escape_and_resource_abuse():
    with pytest.raises(ExpressionError): evaluate("x.__class__.__init__",{'x':object()})
    with pytest.raises(ExpressionError): evaluate("'a' * 1000000000",{})
    assert evaluate("risk < 0.5 and data['ok']",{'risk':.2,'data':{'ok':True}}) is True


def test_http_allowlist_blocks_unlisted_host():
    with pytest.raises(UnsafeDestination): validate_url('https://example.net/path')


class SlowHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        time.sleep(.35)
        self.send_response(200); self.end_headers(); self.wfile.write(b'{"ok":true}')
    def log_message(self,*args): pass


def test_unknown_http_outcome_is_persisted_and_not_compensated(client,headers):
    server=HTTPServer(('127.0.0.1',0),SlowHandler); thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
    try:
        with session_scope() as db:
            session=db.scalar(select(RuntimeSession).where(RuntimeSession.environment_id==1))
            # create a trace because ActionExecution enforces trace FK
            trace=DecisionTrace(id='http-trace',tenant_id=session.tenant_id,environment_id=session.environment_id,session_id=session.id,request_json='{}',request_fingerprint='x'*64,decision_json='{}',trace_json='{}',snapshot_json='{}')
            db.merge(trace); db.commit()
            spec={'name':'remote','connector':'http','operation':'request','input_schema':{'type':'object','required':['url']},'compensation':'noop'}
            ctx=ActionContext(session.tenant_id,'default',session.environment_id,'sandbox',session.id,'http-trace','test',True,'remote-op-1')
            result=ActionRegistry().execute(db,spec,{'url':f'http://127.0.0.1:{server.server_port}/side-effect','method':'POST'},ctx)
            assert result.status=='outcome_unknown'
            row=db.get(ActionExecution,result.execution_id)
            assert row.status=='outcome_unknown' and row.parent_execution_id is None
    finally: server.shutdown()


def test_reconciliation_then_separate_compensation(client,headers):
    with session_scope() as db:
        row=db.scalar(select(ActionExecution).where(ActionExecution.status=='outcome_unknown').order_by(ActionExecution.id.desc()))
        execution_id=row.id
    r=client.post(f'/api/executions/{execution_id}/reconcile',headers=headers,json={'outcome':'succeeded','result':{'provider_status':'settled'},'remote_reference':'r-1','evidence_digest':'sha256:receipt-1'}); assert r.status_code==200
    comp={'action_spec':{'name':'noop-comp','connector':'system','operation':'noop','input_schema':{'type':'object'}},'arguments':{},'idempotency_key':'comp-1'}
    r=client.post(f'/api/executions/{execution_id}/compensate',headers=headers,json=comp); assert r.status_code==200,r.text
    with session_scope() as db:
        original=db.get(ActionExecution,execution_id); child=db.scalar(select(ActionExecution).where(ActionExecution.parent_execution_id==execution_id))
        assert original.status=='compensated' and child is not None

def test_script_agent_and_multi_agent_delegation_execute(client,headers):
    sid=create_session(client,headers,'sandbox')  # create default first to ensure environment
    r=client.post('/api/sessions',headers=headers,json={'environment':'sandbox','agent_name':'Operations Orchestrator','initial_state':{}})
    assert r.status_code==200,r.text
    orch=r.json()['id']
    payload={'operation':'recover payment','entity_id':'acct-orch','variables':{'failure_reason':'payment','fraud_score':0.1},'execute':True,'idempotency_key':'orch-root-1'}
    result=client.post(f'/api/sessions/{orch}/invoke',headers=headers,json=payload)
    assert result.status_code==200,result.text
    body=result.json(); assert body['status']=='completed'
    assert body['output']['output']['action']=='retry_payment'
    assert body['output']['output']['status']=='succeeded'

def test_mcp_lists_and_calls_structured_agent(client,headers):
    listed=client.post('/mcp',headers=headers,json={'jsonrpc':'2.0','id':1,'method':'tools/list','params':{}})
    assert listed.status_code==200
    names=[x['name'] for x in listed.json()['result']['tools']]
    assert 'agent__cognitive_enterprise_agent' in names
    call={'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'agent__cognitive_enterprise_agent','arguments':{'environment':'sandbox','action':'explain_invoice','entity_id':'mcp-1','execute':False,'top_k_evidence':0}}}
    result=client.post('/mcp',headers=headers,json=call).json()['result']['structuredContent']
    assert result['action']=='explain_invoice' and result['llm_calls']==0
