from __future__ import annotations

import argparse
import json
import os
from pathlib import Path


def _client(args):
    from .client import CognitiveAgentClient
    key=args.key or os.getenv("CAP_API_KEY")
    if not key:
        key_file=Path(".cap-admin-key")
        if key_file.exists(): key=key_file.read_text().strip()
    if not key: raise SystemExit("provide --key, CAP_API_KEY, or run from a directory containing .cap-admin-key")
    return CognitiveAgentClient(args.url,key)


def main():
    p=argparse.ArgumentParser(prog="openagentforce",description="OpenAgentForce command line (the legacy `cap` command remains supported)")
    p.add_argument("--url",default=os.getenv("CAP_URL","http://127.0.0.1:8000"))
    p.add_argument("--key",default=os.getenv("CAP_API_KEY"))
    sub=p.add_subparsers(dest="cmd",required=True)
    init=sub.add_parser("init",help="generate secure local configuration"); init.add_argument("--root",default="."); init.add_argument("--force",action="store_true")
    sub.add_parser("doctor",help="validate local configuration and package imports")
    sub.add_parser("status")
    serve=sub.add_parser("serve"); serve.add_argument("--host",default=None); serve.add_argument("--port",type=int,default=None)
    inv=sub.add_parser("invoke"); inv.add_argument("--action",required=True); inv.add_argument("--entity",required=True); inv.add_argument("--amount",type=float); inv.add_argument("--execute",action="store_true"); inv.add_argument("--idempotency-key")
    a=p.parse_args()
    if a.cmd=="init":
        from .bootstrap_cli import initialize
        print(json.dumps(initialize(a.root,force=a.force),indent=2)); return
    if a.cmd=="doctor":
        from .settings import load_settings
        from .db import init_db
        settings=load_settings(); init_db()
        print(json.dumps({"ok":True,"database_url":settings.database_url,"data_root":str(settings.data_root),"setup_url":f"{a.url}/setup"},indent=2)); return
    if a.cmd=="serve":
        import uvicorn
        from .settings import load_settings
        load_settings()
        uvicorn.run("cap.app:app",host=a.host or os.getenv("CAP_HOST","127.0.0.1"),port=a.port or int(os.getenv("CAP_PORT","8000")),reload=False); return
    c=_client(a)
    if a.cmd=="status": result=c.status()
    else:
        s=c.create_session(); req={"action":a.action,"entity_id":a.entity,"amount":a.amount,"variables":{"credit_limit":100000},"execute":a.execute,"idempotency_key":a.idempotency_key}; result=c.invoke(s["id"],req)
    print(json.dumps(result,indent=2,default=str))


if __name__=="__main__": main()
