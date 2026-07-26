from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from cap.salesforce.auth import SalesforceAuthConfig, SalesforceTokenManager
from cap.salesforce.cdc import normalize_change_event
from cap.salesforce.client import SalesforceClient
from cap.salesforce.graph import SalesforceGraphStore
from cap.salesforce.pubsub import PB
from cap.salesforce.schema import SalesforceSchemaCatalog, SchemaValidationError
from cap.salesforce.soql import Condition, SelectQuery, SoqlError
from tests.salesforce_mock import MockSalesforceOrg


def stack(tmp_path: Path):
    org=MockSalesforceOrg(); transport=org.transport()
    auth=SalesforceAuthConfig(flow='static',access_token='mock-token',instance_url='https://mock.my.salesforce.com',org_id='00DORG')
    tokens=SalesforceTokenManager(auth,transport=transport)
    client=SalesforceClient(tokens,api_version='67.0',transport=transport)
    schema=SalesforceSchemaCatalog(client,ttl_seconds=60)
    graph=SalesforceGraphStore(tmp_path/'sf-graph.db',schema)
    return org,client,schema,graph


def test_schema_discovery_and_field_level_validation(tmp_path):
    _,client,schema,_=stack(tmp_path)
    objects=schema.global_describe()['sobjects']
    assert {x['name'] for x in objects}>={'Account','Contact','Opportunity','Case'}
    account=schema.object('Account')
    assert account.key_prefix=='001' and account.fields['External_Id__c'].external_id
    assert schema.validate_record('Account',{'Name':'New Co','Industry':'Technology'},operation='create')['Name']=='New Co'
    with pytest.raises(SchemaValidationError): schema.validate_record('Account',{'Name':'New Co','Industry':'Invalid'},operation='create')
    with pytest.raises(SchemaValidationError): schema.validate_record('Account',{'Id':'001A'},operation='update')
    generated=schema.json_schema('Opportunity',operation='create')
    assert {'Name','StageName','CloseDate'}.issubset(generated['required'])


def test_safe_soql_builder():
    query=SelectQuery('Opportunity',['Id','Name','Amount'],[Condition('StageName','=','Prospecting'),Condition('Amount','>=',1000)],order_by=[('Amount','DESC')],limit=50)
    assert query.render()=="SELECT Id, Name, Amount FROM Opportunity WHERE StageName = 'Prospecting' AND Amount >= 1000 ORDER BY Amount DESC LIMIT 50"
    with pytest.raises(SoqlError): SelectQuery('Opportunity; DELETE',['Id']).render()
    with pytest.raises(SoqlError): Condition('Name','RAW','x').render()


def test_rest_crud_external_id_composite_bulk_and_usage(tmp_path):
    org,client,schema,_=stack(tmp_path)
    created=client.create('Account',schema.validate_record('Account',{'Name':'Beta','Industry':'Finance'},operation='create'))
    assert created['success'] and created['id'].startswith('001')
    client.update('Account',created['id'],schema.validate_record('Account',{'Industry':'Technology'},operation='update'))
    assert client.get('Account',created['id'])['Industry']=='Technology'
    upsert=client.upsert('Account','External_Id__c','acct-new',{'Name':'External Co'})
    assert upsert['success']
    rows=list(client.query(SelectQuery('Account',['Id','Name','External_Id__c'],limit=100)))
    assert len(rows)>=3
    composite=client.composite([{'method':'POST','url':'/services/data/v67.0/sobjects/Account','referenceId':'a','body':{'Name':'Composite'}}])
    assert composite['compositeResponse'][0]['httpStatusCode']==201
    graph_result=client.composite_graph([{'graphId':'g1','compositeRequest':[{'method':'POST','url':'/services/data/v67.0/sobjects/Account','referenceId':'a','body':{'Name':'Graph'}}]}])
    assert graph_result['graphs'][0]['isSuccessful'] is True
    collection=client.sobject_collection([{'attributes':{'type':'Account'},'Name':'Collection'}])
    assert collection[0]['success'] is True
    job=client.bulk_ingest_create('Account','upsert',external_id_field='External_Id__c')
    client.bulk_ingest_upload(job['id'],[{'Name':'Bulk','External_Id__c':'bulk-1'}]); closed=client.bulk_ingest_close(job['id'])
    assert closed['state']=='UploadComplete' and client.bulk_results(job['id'])[0]['sf__Id']=='001A'
    assert client.last_api_usage.used==25 and client.last_api_usage.limit==15000


def test_graph_relationships_paths_changes_and_root_causes(tmp_path):
    org,client,schema,graph=stack(tmp_path)
    for obj in ('Account','Contact','Opportunity','Case','User'):
        info=schema.object(obj)
        fields=['Id']+[f.name for f in info.fields.values() if f.name!='Id']
        for row in client.query(SelectQuery(obj,fields,limit=100)):
            graph.upsert_record(obj,row)
    case='sf:Case:500K'; account='sf:Account:001A'; contact='sf:Contact:003C'
    assert graph.shortest_path(case,account)
    assert graph.shortest_path(case,contact)
    event=normalize_change_event({
        'ChangeEventHeader':{'entityName':'Opportunity','recordIds':['006O'],'changeType':'UPDATE','commitNumber':1,'transactionKey':'tx-1','sequenceNumber':1,'commitTimestamp':1785088800000},
        'changedFields':['04'],'nulledFields':[],'diffFields':[],'Amount':55000,
    },schema_fields=['Name','AccountId','Amount','StageName'],replay_id=b'abc')
    graph.apply_change(event,fetched_records=[org.records['Opportunity']['006O']])
    ranked=graph.rank_root_causes(account,max_depth=3)
    assert ranked and ranked[0]['object_name']=='Opportunity'
    assert graph.stats()['nodes']>=5 and graph.stats()['edges']>=4 and graph.stats()['changes']==1


def test_cdc_normalization_and_dynamic_pubsub_wire_messages():
    event=normalize_change_event({
      'ChangeEventHeader':{'entityName':'Account','recordIds':['001A'],'changeType':'UPDATE','commitTimestamp':1785088800000},
      'changedFields':['03'],'nulledFields':['04'],'diffFields':[], 'Name':'Acme 2'
    },schema_fields=['Name','Industry','OwnerId','External_Id__c'],replay_id=b'\x01\x02')
    assert event.object_name=='Account' and event.record_ids==('001A',)
    assert event.changed_fields==('Name','Industry')
    assert base64.b64decode(event.replay_id_b64)==b'\x01\x02'
    request=PB['FetchRequest'](topic_name='/data/AccountChangeEvent',num_requested=10)
    copy=PB['FetchRequest'].FromString(request.SerializeToString())
    assert copy.topic_name=='/data/AccountChangeEvent' and copy.num_requested==10


def test_salesforce_api_routes_with_mock_stack(client,headers,monkeypatch,tmp_path):
    org,sf_client,schema,graph=stack(tmp_path)
    import cap.salesforce.router as router_mod
    import cap.salesforce.factory as factory_mod
    monkeypatch.setattr(router_mod,'build_client',lambda *a,**k:(sf_client,schema,graph))
    monkeypatch.setattr(factory_mod,'build_client',lambda *a,**k:(sf_client,schema,graph))
    # Persist a connector record; static secret is encrypted by the product.
    create=client.post('/api/salesforce/connections',headers=headers,json={
      'environment':'sandbox','name':'salesforce-test','auth_flow':'static','api_version':'67.0',
      'instance_url':'https://mock.my.salesforce.com','org_id':'00DORG','access_token':'mock-token'
    })
    assert create.status_code==200,create.text
    described=client.get('/api/salesforce/connections/salesforce-test/objects/Account/describe?environment=sandbox',headers=headers)
    assert described.status_code==200 and described.json()['key_prefix']=='001'
    queried=client.post('/api/salesforce/query',headers=headers,json={'environment':'sandbox','connector':'salesforce-test','object_name':'Account','fields':['Id','Name'],'limit':20})
    assert queried.status_code==200 and queried.json()['records']
    synced=client.post('/api/salesforce/sync',headers=headers,json={'environment':'sandbox','connector':'salesforce-test','object_names':['Account','Contact','Opportunity','Case']})
    assert synced.status_code==200 and synced.json()['graph']['nodes']>=4
    action=client.post('/api/salesforce/actions/execute',headers=headers,json={'environment':'sandbox','connector':'salesforce-test','operation':'create','arguments':{'object':'Account','values':{'Name':'API Account','Industry':'Technology'}},'idempotency_key':'sf-create-1'})
    assert action.status_code==200,action.text
    duplicate=client.post('/api/salesforce/actions/execute',headers=headers,json={'environment':'sandbox','connector':'salesforce-test','operation':'create','arguments':{'object':'Account','values':{'Name':'API Account','Industry':'Technology'}},'idempotency_key':'sf-create-1'})
    assert duplicate.status_code==200 and duplicate.json()['deduplicated'] is True
    rejected=client.post('/api/salesforce/actions/execute',headers=headers,json={'environment':'sandbox','connector':'salesforce-test','operation':'create','arguments':{'object':'Account','values':{'Name':'Rejected','Industry':'NotAValue'}},'idempotency_key':'sf-rejected-1'})
    assert rejected.status_code==200 and rejected.json()['status']=='failed'
    assert rejected.json()['result']['phase']=='preflight'
    search=client.post('/api/salesforce/search',headers=headers,json={'environment':'sandbox','connector':'salesforce-test','sosl':'FIND {Acme} RETURNING Account(Id,Name)'})
    assert search.status_code==200 and search.json()['records']==[]
    bulk=client.post('/api/salesforce/bulk/ingest/jobs',headers=headers,json={'environment':'sandbox','connector':'salesforce-test','object_name':'Account','operation':'upsert','external_id_field':'External_Id__c','idempotency_key':'bulk-job-1'})
    assert bulk.status_code==200,bulk.text
    job_id=bulk.json()['result']['id']
    upload=client.put(f'/api/salesforce/bulk/ingest/jobs/{job_id}/batches',headers=headers,json={'environment':'sandbox','connector':'salesforce-test','records':[{'Name':'Bulk API','External_Id__c':'bulk-api-1'}],'idempotency_key':'bulk-upload-1'})
    assert upload.status_code==200 and upload.json()['result']['uploaded']==1
    close=client.post(f'/api/salesforce/bulk/ingest/jobs/{job_id}/close?environment=sandbox&connector=salesforce-test&idempotency_key=bulk-close-1',headers=headers)
    assert close.status_code==200 and close.json()['result']['state']=='UploadComplete'
    status=client.get(f'/api/salesforce/bulk/ingest/jobs/{job_id}?environment=sandbox&connector=salesforce-test',headers=headers)
    assert status.status_code==200 and status.json()['object']=='Account'
    results=client.get(f'/api/salesforce/bulk/ingest/jobs/{job_id}/results/successfulResults?environment=sandbox&connector=salesforce-test',headers=headers)
    assert results.status_code==200 and results.json()['records'][0]['sf__Id']=='001A'
    query_job=client.post('/api/salesforce/bulk/query/jobs',headers=headers,json={'environment':'sandbox','connector':'salesforce-test','soql':'SELECT Id, Name FROM Account'})
    assert query_job.status_code==200 and query_job.json()['id']=='750QUERY'
    query_results=client.get('/api/salesforce/bulk/query/jobs/750QUERY/results?environment=sandbox&connector=salesforce-test',headers=headers)
    assert query_results.status_code==200 and query_results.json()['records'][0]['Name']=='Acme'

def test_salesforce_queen_is_wired_to_product_graph(tmp_path):
    org,client,schema,graph=stack(tmp_path)
    for obj in ('Account','Contact','Opportunity','Case','User'):
        info=schema.object(obj); fields=['Id']+[f.name for f in info.fields.values() if f.name!='Id']
        for row in client.query(SelectQuery(obj,fields,limit=100)): graph.upsert_record(obj,row)
    for seq,(obj,rid,bitmap) in enumerate([('Opportunity','006O','04'),('Case','500K','02'),('Contact','003C','01')],1):
        event=normalize_change_event({'ChangeEventHeader':{'entityName':obj,'recordIds':[rid],'changeType':'UPDATE','commitNumber':seq,'transactionKey':f'tx-{seq}','sequenceNumber':seq,'commitTimestamp':1785088800000+seq*1000},'changedFields':[bitmap]},schema_fields=['Name','AccountId','Amount','Status'],replay_id=bytes([seq]))
        graph.apply_change(event,fetched_records=[org.records[obj][rid]])
    from cap.salesforce.cognitive import SalesforceQueenService
    result=SalesforceQueenService().analyze(graph,target_node_id='sf:Account:001A')
    assert result.ranked_nodes and abs(sum(result.action_probabilities.values())-1)<1e-5
    assert result.model_provenance['production_calibrated'] is False


def test_cdc_compound_bitmap_uses_complete_avro_schema():
    fields = [
        {'name':'ChangeEventHeader','type':{'type':'record','name':'Header','fields':[]}},
        {'name':'Name','type':'string'},
        {'name':'Industry','type':['null','string']},
        {'name':'OwnerId','type':['null','string']},
        {'name':'BillingAddress','type':['null',{'type':'record','name':'Address','fields':[
            {'name':'Street','type':['null','string']},
            {'name':'City','type':['null','string']},
            {'name':'State','type':['null','string']},
            {'name':'Country','type':['null','string']},
            {'name':'PostalCode','type':['null','string']},
        ]}]},
    ]
    event=normalize_change_event({
        'ChangeEventHeader':{
            'entityName':'Account','recordIds':['001A'],'changeType':'UPDATE',
            'commitTimestamp':1785088800000,
            'changedFields':['0x02','4-0x10'],
            'nulledFields':['4-0x08'],
        },
        'Name':'Acme 2',
    },schema_fields=fields,replay_id=b'cdc')
    assert event.changed_fields==('Name','BillingAddress.PostalCode')
    assert event.nulled_fields==('BillingAddress.Country',)

    all_children=normalize_change_event({
        'ChangeEventHeader':{
            'entityName':'Account','recordIds':['001A'],'changeType':'UPDATE',
            'changedFields':['4-0x1F'],
        },
    },schema_fields=fields)
    assert all_children.changed_fields==('BillingAddress',)


def test_jwt_bearer_oauth_and_token_cache():
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    from urllib.parse import parse_qs
    import jwt as pyjwt

    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    private_pem=key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public_pem=key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    requests=[]
    def handler(request: httpx.Request):
        requests.append(request)
        form=parse_qs(request.content.decode())
        assert form['grant_type']==['urn:ietf:params:oauth:grant-type:jwt-bearer']
        claims=pyjwt.decode(form['assertion'][0],public_pem,algorithms=['RS256'],audience='https://login.salesforce.com')
        assert claims['iss']=='client-id' and claims['sub']=='integration@example.com'
        return httpx.Response(200,json={
            'access_token':'jwt-token','instance_url':'https://example.my.salesforce.com',
            'issued_at':str(int(__import__('time').time()*1000)),'expires_in':7200,
            'id':'https://login.salesforce.com/id/00DORG/005USER',
        })
    manager=SalesforceTokenManager(SalesforceAuthConfig(
        flow='jwt',client_id='client-id',username='integration@example.com',private_key_pem=private_pem,
    ),transport=httpx.MockTransport(handler))
    first=manager.get_token(); second=manager.get_token()
    assert first.access_token=='jwt-token' and first.org_id=='00DORG'
    assert second is first and len(requests)==1


def test_salesforce_origin_connector_and_composite_guards(client, headers, tmp_path):
    from cap.salesforce.actions import SalesforceActionGateway
    from cap.salesforce.auth import SalesforceAuthError

    with pytest.raises(SalesforceAuthError):
        SalesforceTokenManager(SalesforceAuthConfig(
            flow='static',access_token='x',instance_url='https://169.254.169.254'
        )).get_token()

    bad_name=client.post('/api/salesforce/connections',headers=headers,json={
        'environment':'sandbox','name':'../../escape','auth_flow':'static','api_version':'67.0',
        'instance_url':'https://mock.my.salesforce.com','org_id':'00DORG','access_token':'mock-token'
    })
    assert bad_name.status_code==422

    _,sf_client,schema,_=stack(tmp_path)
    gateway=SalesforceActionGateway(sf_client,schema)
    with pytest.raises(ValueError,match='sObject resources'):
        gateway.execute('composite',{'requests':[{
            'method':'POST','url':'/services/apexrest/danger','referenceId':'x','body':{}
        }]})
    with pytest.raises(SchemaValidationError):
        gateway.execute('composite',{'requests':[{
            'method':'POST','url':'/services/data/v67.0/sobjects/Account',
            'referenceId':'x','body':{'Name':'Bad','Industry':'NotAValue'}
        }]})


def test_record_id_prefix_resolves_polymorphic_reference(tmp_path):
    _,_,schema,_=stack(tmp_path)
    assert schema.object_from_record_id('005U',candidates=('User','Group'))=='User'
    assert schema.object_from_record_id('001A',candidates=('Account','Opportunity'))=='Account'
    assert schema.object_from_record_id('ZZZunknown',candidates=('User','Account')) is None
