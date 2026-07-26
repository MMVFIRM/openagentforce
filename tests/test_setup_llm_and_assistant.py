from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import select

from cap.bootstrap_cli import initialize
from cap.db import Connector, Environment, LlmProvider, Tenant, session_scope
from cap.llm.providers import AnthropicAdapter, LlmRunResult, OpenAIResponsesAdapter, ToolCall, ToolResult, validate_base_url, LlmError
from cap.salesforce.oauth import complete_oauth, start_oauth
from tests.salesforce_mock import MockSalesforceOrg


def test_cap_init_generates_secure_ready_to_run_config(tmp_path):
    result=initialize(tmp_path)
    env=(tmp_path/'.env').read_text()
    assert 'CAP_SECRET_KEY=' in env and 'CAP_BUNDLE_PRIVATE_KEY_B64=' in env
    assert (tmp_path/'.cap-admin-key').read_text().strip()==result['admin_key']
    with pytest.raises(FileExistsError): initialize(tmp_path)


def test_salesforce_pkce_oauth_round_trip_persists_refresh_connector(client):
    captured={}
    def handler(request:httpx.Request):
        captured['form']=parse_qs(request.content.decode())
        return httpx.Response(200,json={
            'access_token':'access-1','refresh_token':'refresh-1','instance_url':'https://example.my.salesforce.com',
            'issued_at':'1785088800000','expires_in':7200,'id':'https://login.salesforce.com/id/00DORG/005USER'
        })
    with session_scope() as db:
        tenant=db.scalar(select(Tenant).where(Tenant.slug=='default'))
        env=db.scalar(select(Environment).where(Environment.tenant_id==tenant.id,Environment.name=='sandbox'))
        started=start_oauth(db,tenant_id=tenant.id,environment=env,connector_name='oauth-test',login_url='https://test.salesforce.com',client_id='consumer-key',client_secret=None,redirect_uri='http://127.0.0.1:8000/api/salesforce/oauth/callback',scope='api refresh_token',api_version='67.0',actor='tester')
        query=parse_qs(started.authorization_url.split('?',1)[1]); state=query['state'][0]
        assert query['code_challenge_method']==['S256'] and query['scope']==['api refresh_token']
        row=complete_oauth(db,state=state,code='auth-code',transport=httpx.MockTransport(handler))
        config=json.loads(row.config_json)
        assert config['auth_flow']=='refresh_token' and config['org_id']=='00DORG'
        assert 'code_verifier' in captured['form'] and captured['form']['client_id']==['consumer-key']
        assert not captured['form'].get('client_secret')


def test_openai_responses_tool_loop():
    calls=[]
    def handler(request:httpx.Request):
        body=json.loads(request.content); calls.append(body)
        if len(calls)==1:
            return httpx.Response(200,json={'output':[{'type':'function_call','id':'fc1','call_id':'call1','name':'salesforce_describe_object','arguments':'{"object_name":"Account"}'}],'usage':{'input_tokens':10,'output_tokens':5}})
        assert any(x.get('type')=='function_call_output' for x in body['input'])
        return httpx.Response(200,json={'output_text':'Account is available.','output':[{'type':'message','content':[{'type':'output_text','text':'Account is available.'}]}],'usage':{'input_tokens':20,'output_tokens':8}})
    adapter=OpenAIResponsesAdapter(model='gpt-test',base_url='https://api.openai.com/v1',api_key='secret',config={},transport=httpx.MockTransport(handler))
    result=adapter.run(system='test',prompt='Describe Account',history=[],tools=[{'type':'function','name':'salesforce_describe_object','description':'x','parameters':{'type':'object','properties':{'object_name':{'type':'string'}},'required':['object_name']}}],execute=lambda call:{'name':call.arguments['object_name']},max_steps=3)
    assert result.text=='Account is available.' and result.tool_results[0].name=='salesforce_describe_object' and len(calls)==2


def test_anthropic_tool_loop():
    calls=[]
    def handler(request:httpx.Request):
        body=json.loads(request.content); calls.append(body)
        if len(calls)==1:
            return httpx.Response(200,json={'content':[{'type':'tool_use','id':'tu1','name':'salesforce_describe_object','input':{'object_name':'Account'}}],'usage':{'input_tokens':10,'output_tokens':5}})
        assert body['messages'][-1]['content'][0]['type']=='tool_result'
        return httpx.Response(200,json={'content':[{'type':'text','text':'Account is available.'}],'usage':{'input_tokens':20,'output_tokens':8}})
    adapter=AnthropicAdapter(model='claude-test',base_url='https://api.anthropic.com',api_key='secret',config={},transport=httpx.MockTransport(handler))
    result=adapter.run(system='test',prompt='Describe Account',history=[],tools=[{'type':'function','name':'salesforce_describe_object','description':'x','parameters':{'type':'object','properties':{'object_name':{'type':'string'}},'required':['object_name']}}],execute=lambda call:{'name':call.arguments['object_name']},max_steps=3)
    assert result.text=='Account is available.' and len(calls)==2


def test_provider_url_boundaries():
    assert validate_base_url('ollama','http://127.0.0.1:11434/v1').endswith('/v1')
    assert validate_base_url('openai_compatible','http://localhost:1234/v1').endswith('/v1')
    with pytest.raises(LlmError): validate_base_url('openai','https://evil.example/v1')
    with pytest.raises(LlmError): validate_base_url('openai_compatible','http://10.0.0.2:8000/v1')


def test_governed_assistant_preview_and_execution(client,headers,monkeypatch,tmp_path):
    from cap.salesforce.auth import SalesforceAuthConfig, SalesforceTokenManager
    from cap.salesforce.client import SalesforceClient
    from cap.salesforce.graph import SalesforceGraphStore
    from cap.salesforce.schema import SalesforceSchemaCatalog
    org=MockSalesforceOrg(); transport=org.transport()
    sf_client=SalesforceClient(SalesforceTokenManager(SalesforceAuthConfig(flow='static',access_token='x',instance_url='https://mock.my.salesforce.com'),transport=transport),api_version='67.0',transport=transport)
    schema=SalesforceSchemaCatalog(sf_client); graph=SalesforceGraphStore(tmp_path/'assistant-graph.db',schema)
    import cap.assistant_tools as tools_mod
    import cap.salesforce.factory as factory_mod
    monkeypatch.setattr(tools_mod,'build_client',lambda *a,**k:(sf_client,schema,graph))
    monkeypatch.setattr(factory_mod,'build_client',lambda *a,**k:(sf_client,schema,graph))

    created=client.post('/api/salesforce/connections',headers=headers,json={'environment':'sandbox','name':'assistant-sf','auth_flow':'static','api_version':'67.0','instance_url':'https://mock.my.salesforce.com','access_token':'x'})
    assert created.status_code==200
    provider=client.post('/api/llm/providers',headers=headers,json={'environment':'sandbox','name':'fake','kind':'ollama','model':'local-test','base_url':'http://127.0.0.1:11434/v1','config':{'allowed_write_objects':['Account'],'allowed_operations':['update']}})
    assert provider.status_code==200,provider.text

    class FakeGateway:
        def run(self,db,provider,**kw):
            update=kw['execute'](ToolCall('call-1','salesforce_update_record',{'object_name':'Account','record_id':'001A','values':{'Industry':'Finance'}}))
            agents=kw['execute'](ToolCall('call-2','platform_list_agents',{}))
            knowledge=kw['execute'](ToolCall('call-3','platform_search_knowledge',{'library':'enterprise-policies','query':'credit verified identity','limit':3}))
            return LlmRunResult('Prepared the governed update.',[ToolResult('call-1','salesforce_update_record',update),ToolResult('call-2','platform_list_agents',agents),ToolResult('call-3','platform_search_knowledge',knowledge)],[{'mock':True}],{'input_tokens':1,'output_tokens':1})
    import cap.assistant_router as route_mod
    monkeypatch.setattr(route_mod,'LlmGateway',FakeGateway)

    preview=client.post('/api/heisenberg/run',headers=headers,json={'environment':'sandbox','provider':'fake','connector':'assistant-sf','prompt':'Set Acme industry to Finance','execute':False})
    assert preview.status_code==200,preview.text
    assert preview.json()['product']=='OpenAgentForce' and preview.json()['assistant']=='Heisenberg'
    assert preview.json()['tool_results'][0]['result']['status']=='preview'
    assert preview.json()['tool_results'][1]['result']['agents']
    assert preview.json()['tool_results'][2]['result']['results'][0]['checksum']
    assert org.records['Account']['001A']['Industry']=='Technology'

    executed=client.post('/api/heisenberg/run',headers=headers,json={'environment':'sandbox','provider':'fake','connector':'assistant-sf','prompt':'Set Acme industry to Finance','execute':True,'idempotency_key':'assistant-write-1'})
    assert executed.status_code==200,executed.text
    assert executed.json()['executed_actions'] and org.records['Account']['001A']['Industry']=='Finance'


def test_openagentforce_branding_and_legacy_assistant_alias(client, headers):
    status=client.get('/api/status',headers=headers)
    assert status.status_code==200
    body=status.json()
    assert body['product']=='OpenAgentForce'
    assert body['assistant']=='Heisenberg'
    assert body['platform']=='Cognitive Agent Platform'
    schema=client.get('/openapi.json').json()
    assert schema['info']['title'].startswith('OpenAgentForce')
    assert '/api/heisenberg/run' in schema['paths']
    assert '/api/assistant/run' in schema['paths']
    assert schema['paths']['/api/assistant/run']['post'].get('deprecated') is True
