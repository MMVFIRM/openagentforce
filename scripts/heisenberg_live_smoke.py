#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import httpx


def api_key(explicit: str | None) -> str:
    if explicit:
        return explicit
    if os.getenv("CAP_API_KEY"):
        return str(os.environ["CAP_API_KEY"])
    path = Path(".cap-admin-key")
    if path.exists():
        return path.read_text().strip()
    raise SystemExit("Provide --api-key, CAP_API_KEY, or run from the OpenAgentForce package directory")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a live governed LLM-to-Salesforce smoke test through OpenAgentForce and Heisenberg")
    parser.add_argument("--url", default=os.getenv("CAP_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--api-key")
    parser.add_argument("--environment", default="sandbox", choices=["sandbox", "production"])
    parser.add_argument("--provider", default="primary-llm")
    parser.add_argument("--connector", default="salesforce-main")
    parser.add_argument("--prompt", default="Describe the Account object, then find up to five recently modified Accounts. Use tools and do not invent records.")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--idempotency-key")
    parser.add_argument("--approval-token", default=os.getenv("CAP_PRODUCTION_APPROVAL_TOKEN"))
    args = parser.parse_args()

    if args.execute and not args.idempotency_key:
        raise SystemExit("--execute requires --idempotency-key")
    if args.environment == "production" and args.execute and not args.approval_token:
        raise SystemExit("production execution requires --approval-token or CAP_PRODUCTION_APPROVAL_TOKEN")

    headers = {"X-API-Key": api_key(args.api_key), "Content-Type": "application/json"}
    if args.approval_token:
        headers["X-Execution-Approval"] = args.approval_token

    with httpx.Client(base_url=args.url.rstrip("/"), headers=headers, timeout=120) as client:
        status = client.get("/api/status")
        status.raise_for_status()
        providers = client.get("/api/llm/providers", params={"environment": args.environment})
        providers.raise_for_status()
        connections = client.get("/api/salesforce/connections", params={"environment": args.environment})
        connections.raise_for_status()
        response = client.post("/api/heisenberg/run", json={
            "environment": args.environment,
            "provider": args.provider,
            "connector": args.connector,
            "prompt": args.prompt,
            "execute": args.execute,
            "idempotency_key": args.idempotency_key,
            "max_steps": 8,
        })
        response.raise_for_status()

    result = {
        "platform": status.json(),
        "provider_found": any(x["name"] == args.provider for x in providers.json()),
        "connector_found": any(x["name"] == args.connector for x in connections.json()),
        "heisenberg": response.json(),
    }
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
