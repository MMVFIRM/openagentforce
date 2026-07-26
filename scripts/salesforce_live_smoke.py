#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from cap.db import Environment, session_scope
from cap.salesforce.factory import build_client
from cap.salesforce.soql import SelectQuery


def main():
    p=argparse.ArgumentParser(description='Read-only live Salesforce connectivity smoke test.')
    p.add_argument('--tenant-id',type=int,default=1); p.add_argument('--environment',default='sandbox'); p.add_argument('--connector',default='salesforce-main')
    p.add_argument('--object',default='Account'); p.add_argument('--limit',type=int,default=3)
    a=p.parse_args()
    with session_scope() as db:
        env=db.query(Environment).filter(Environment.tenant_id==a.tenant_id,Environment.name==a.environment).one()
        client,schema,graph=build_client(db,a.tenant_id,env.id,a.connector)
        info=schema.object(a.object)
        fields=['Id']+[name for name in ('Name','LastModifiedDate','SystemModstamp') if name in info.fields]
        records=list(client.query(SelectQuery(a.object,fields,limit=a.limit))) if info.queryable else []
        print(json.dumps({'connected':True,'api_version':client.api_version,'object':a.object,'capabilities':{'queryable':info.queryable,'createable':info.createable,'updateable':info.updateable,'deletable':info.deletable},'fields':len(info.fields),'sample_records':records,'limits':client.limits(),'api_usage':client.last_api_usage.__dict__,'graph':graph.stats()},indent=2,default=str))

if __name__=='__main__': main()
