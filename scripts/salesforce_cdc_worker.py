#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import time

from cap.db import Environment, session_scope
from cap.salesforce.cdc import normalize_change_event
from cap.salesforce.factory import build_client
from cap.salesforce.pubsub import SalesforcePubSubClient


def main():
    parser=argparse.ArgumentParser(description='Consume Salesforce CDC through Pub/Sub API and update the Cognitive Agent graph.')
    parser.add_argument('--tenant-id',type=int,default=1)
    parser.add_argument('--environment',default='sandbox')
    parser.add_argument('--connector',default='salesforce-main')
    parser.add_argument('--topic',required=True,help='For example /data/AccountChangeEvent or a custom CDC channel')
    parser.add_argument('--endpoint',default='api.pubsub.salesforce.com:443')
    parser.add_argument('--batch-size',type=int,default=20)
    parser.add_argument('--max-events',type=int)
    parser.add_argument('--reconnect-seconds',type=float,default=2.0)
    args=parser.parse_args()

    # The control-plane session is needed only to construct the cached connector
    # stack. Do not hold a SQLAlchemy transaction open for the lifetime of a
    # streaming subscription.
    with session_scope() as db:
        env=db.query(Environment).filter(Environment.tenant_id==args.tenant_id,Environment.name==args.environment).one()
        client,schema,graph=build_client(db,args.tenant_id,env.id,args.connector)

    processed=0
    while args.max_events is None or processed < args.max_events:
        cursor=graph.get_cursor(args.topic)
        replay_id=base64.b64decode(cursor) if cursor else None
        preset='CUSTOM' if replay_id else 'LATEST'
        remaining=None if args.max_events is None else args.max_events-processed
        pubsub=SalesforcePubSubClient(client.tokens,endpoint=args.endpoint)
        try:
            for envelope in pubsub.subscribe(args.topic,replay_preset=preset,replay_id=replay_id,batch_size=args.batch_size,stop_after=remaining):
                event=normalize_change_event(envelope.payload,schema_fields=pubsub.schema_fields(envelope.schema_id),replay_id=envelope.replay_id,topic=args.topic)
                records=[]
                if event.change_type not in {'DELETE','GAP_OVERFLOW'}:
                    for record_id in event.record_ids:
                        try:
                            records.append(client.get(event.object_name,record_id))
                        except Exception as exc:
                            print(json.dumps({'warning':'record fetch failed','object':event.object_name,'record_id':record_id,'error':str(exc)}))
                graph.apply_change(event,fetched_records=records)
                if event.replay_id_b64: graph.set_cursor(args.topic,event.replay_id_b64)
                processed+=1
                print(json.dumps({'processed':processed,'object':event.object_name,'records':event.record_ids,'change_type':event.change_type,'graph':graph.stats()},default=str))
            if args.max_events is not None and processed>=args.max_events:
                return
        except KeyboardInterrupt:
            return
        except Exception as exc:
            print(json.dumps({'warning':'subscription interrupted','error':str(exc),'resume_cursor_present':bool(graph.get_cursor(args.topic))}))
            try: client.tokens.get_token(force=True)
            except Exception as refresh_exc: print(json.dumps({'warning':'token refresh failed','error':str(refresh_exc)}))
            time.sleep(max(0.1,args.reconnect_seconds))
        finally:
            pubsub.close()

if __name__=='__main__': main()
