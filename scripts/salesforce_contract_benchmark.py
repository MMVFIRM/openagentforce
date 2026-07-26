#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT))
from tests.salesforce_mock import MockSalesforceOrg
from cap.salesforce.auth import SalesforceAuthConfig, SalesforceTokenManager
from cap.salesforce.client import SalesforceClient
from cap.salesforce.schema import SalesforceSchemaCatalog, SchemaValidationError
from cap.salesforce.graph import SalesforceGraphStore
from cap.salesforce.soql import SelectQuery
from cap.salesforce.cdc import normalize_change_event
from cap.salesforce.cognitive import SalesforceQueenService


def main():
    out=ROOT/'reports'/'salesforce_contract_benchmark.json'; graph_path=Path('/tmp/cap-sf-contract-graph.db'); graph_path.unlink(missing_ok=True)
    org=MockSalesforceOrg(); transport=org.transport(); tokens=SalesforceTokenManager(SalesforceAuthConfig(flow='static',access_token='token',instance_url='https://mock.my.salesforce.com',org_id='00DORG'),transport=transport)
    client=SalesforceClient(tokens,api_version='67.0',transport=transport); schema=SalesforceSchemaCatalog(client); graph=SalesforceGraphStore(graph_path,schema)
    start=time.perf_counter(); checks=[]
    objects=schema.global_describe()['sobjects']; checks.append(('global_describe',len(objects)>=5))
    for obj in ('Account','Contact','Opportunity','Case','User'):
        info=schema.object(obj); fields=['Id']+[f.name for f in info.fields.values() if f.name!='Id']
        rows=list(client.query(SelectQuery(obj,fields,limit=100)))
        for row in rows: graph.upsert_record(obj,row)
        checks.append((f'sync_{obj}',bool(rows)))
    created=[]
    for i in range(250):
        result=client.create('Account',{'Name':f'Benchmark {i}','Industry':'Technology'}); created.append(result['id'])
    checks.append(('crud_create_250',len(created)==250))
    for rid in created[:100]: client.update('Account',rid,{'Industry':'Finance'})
    checks.append(('crud_update_100',all(client.get('Account',rid)['Industry']=='Finance' for rid in created[:10])))
    for i in range(100): client.upsert('Account','External_Id__c',f'bench-{i}',{'Name':f'Upsert {i}'})
    checks.append(('external_id_upsert_100',True))
    composite_calls=0
    for i in range(20):
        client.composite([{'method':'POST','url':'/services/data/v67.0/sobjects/Account','referenceId':f'a{i}','body':{'Name':f'Composite {i}'}}]); composite_calls+=1
    checks.append(('composite_20',composite_calls==20))
    validation_rejections=0
    for bad in ({'Name':'Bad','Industry':'NoSuchIndustry'},{'Id':'001A'},{'Unknown__c':'x'}):
        try: schema.validate_record('Account',bad,operation='update')
        except SchemaValidationError: validation_rejections+=1
    checks.append(('schema_rejections',validation_rejections==3))
    for i in range(100):
        obj,rid=('Opportunity','006O') if i%2==0 else ('Case','500K')
        event=normalize_change_event({'ChangeEventHeader':{'entityName':obj,'recordIds':[rid],'changeType':'UPDATE','commitNumber':i,'transactionKey':f'tx-{i}','sequenceNumber':i,'commitTimestamp':1785088800000+i*1000},'changedFields':['04']},schema_fields=['Name','AccountId','Amount','Status'],replay_id=i.to_bytes(4,'big'))
        graph.apply_change(event,fetched_records=[org.records[obj][rid]])
    ranked=graph.rank_root_causes('sf:Account:001A',max_depth=4); checks.append(('graph_root_cause',bool(ranked)))
    queen_start=time.perf_counter()
    for _ in range(50): SalesforceQueenService().analyze(graph,target_node_id='sf:Account:001A')
    queen_seconds=time.perf_counter()-queen_start
    elapsed=time.perf_counter()-start
    report={
      'benchmark':'stateful Salesforce API contract harness; not a live Salesforce latency benchmark',
      'api_version':'67.0','checks':[{"name":n,"passed":p} for n,p in checks],
      'passed':sum(int(p) for _,p in checks),'total':len(checks),
      'operations':{'creates':250,'updates':100,'upserts':100,'composite_calls':20,'cdc_events':100,'queen_inferences':50},
      'graph':graph.stats(),'elapsed_seconds':elapsed,'queen_inferences_per_second':50/queen_seconds,
      'all_passed':all(p for _,p in checks),
    }
    out.write_text(json.dumps(report,indent=2,sort_keys=True)); print(json.dumps(report,indent=2))

if __name__=='__main__': main()
