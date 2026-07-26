from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from dataclasses import asdict
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from .actions import ActionContext, ActionRegistry
from .db import AgentVersion, DecisionTrace, Environment, RuntimeEvent, RuntimeSession, utcnow
from .knowledge import KnowledgeService
from .script import ScriptEngine, evaluate


class PlatformEngine:
    def __init__(self):
        self.actions = ActionRegistry()
        self.knowledge = KnowledgeService()

    @staticmethod
    def fingerprint(value: Any) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()

    @staticmethod
    def _normalize(text: str) -> str:
        return "_".join("".join(c.lower() if c.isalnum() else " " for c in text).split())

    def resolve_action(self, spec: dict[str, Any], request: Mapping[str, Any]) -> dict[str, Any]:
        actions = {x["name"]: x for x in spec.get("actions", [])}
        explicit = request.get("action")
        if explicit:
            if explicit not in actions: raise ValueError(f"unknown action {explicit}")
            return actions[explicit]
        operation = self._normalize(str(request.get("operation") or ""))
        aliases = {
            "credit": "issue_credit", "refund": "issue_credit", "retry": "retry_payment",
            "provision": "provision_account", "merge": "merge_identity", "cancel": "cancel_subscription",
            "case": "create_case", "replace": "replace_item", "invoice": "explain_invoice",
            "followup": "schedule_followup", "review": "human_review", "hold": "hold",
        }
        for name in actions:
            if name == operation or name.replace("_", "") == operation.replace("_", ""):
                return actions[name]
        for token, name in aliases.items():
            if token in operation and name in actions: return actions[name]
        raise ValueError("structured action or recognized operation is required; chat inference is intentionally absent")

    @staticmethod
    def _event_snapshot(db: Session, session: RuntimeSession) -> list[dict[str, Any]]:
        rows = list(db.scalars(select(RuntimeEvent).where(
            RuntimeEvent.session_id == session.id,
            RuntimeEvent.tenant_id == session.tenant_id,
            RuntimeEvent.environment_id == session.environment_id,
        ).order_by(RuntimeEvent.effective_at, RuntimeEvent.arrived_at, RuntimeEvent.id)))
        return [{"event_id": r.event_id, "system": r.system, "payload": json.loads(r.payload_json), "provenance": json.loads(r.provenance_json), "effective_at": r.effective_at.isoformat() if r.effective_at else None, "arrived_at": r.arrived_at.isoformat()} for r in rows]

    def _evidence(self, events: list[dict[str, Any]], action_spec: dict[str, Any], top_k: int) -> list[dict[str, Any]]:
        if top_k <= 0: return []
        connector = action_spec["connector"]
        scored = []
        for index, event in enumerate(events):
            score = 2.0 if event["system"] == connector else 0.2
            prov = event.get("provenance", {})
            if prov.get("correlation_id"): score += 0.3
            if prov.get("tenant_id"): score += 0.2
            score += index / max(1, len(events)) * 0.1
            scored.append((score, event))
        return [{**event, "relevance_score": score} for score, event in sorted(scored, key=lambda x: -x[0])[:top_k]]

    @staticmethod
    def _arguments(action: str, request: Mapping[str, Any]) -> dict[str, Any]:
        entity = request.get("entity_id")
        args: dict[str, Any] = {"entity_id": entity}
        variables = dict(request.get("variables") or {})
        if action == "issue_credit": args["amount"] = request.get("amount")
        elif action == "human_review": args["reason"] = variables.get("reason", "manual review requested")
        elif action == "hold": args["reason"] = variables.get("reason", "policy hold")
        elif action == "retry_payment": args["attempt"] = int(variables.get("attempt", 1))
        elif action == "create_case": args["summary"] = variables.get("summary", "case created")
        elif action == "replace_item": args["item_id"] = variables.get("item_id")
        elif action == "provision_account": args["product"] = variables.get("product", "default")
        elif action == "merge_identity": args["duplicate_id"] = variables.get("duplicate_id")
        elif action == "schedule_followup": args["due"] = variables.get("due")
        return {k: v for k, v in args.items() if v is not None}

    def decide_snapshot(self, spec: dict[str, Any], request: dict[str, Any], events: list[dict[str, Any]], state: dict[str, Any]) -> dict[str, Any]:
        action_spec = self.resolve_action(spec, request)
        variables = {x["name"]: x.get("default") for x in spec.get("variables", [])}
        variables.update(state); variables.update(request.get("variables") or {})
        variables["entity_id"] = request.get("entity_id"); variables["amount"] = request.get("amount")
        policy_map = {x["name"]: x for x in spec.get("policies", [])}
        checks = []
        blocked = False
        for name in action_spec.get("policies", []):
            p = policy_map[name]; passed = bool(evaluate(p["expression"], variables)); checks.append({"policy": name, "passed": passed, "message": p.get("message")})
            blocked = blocked or not passed
        selected = action_spec
        if blocked:
            fallback = next((x for x in spec.get("actions", []) if x["name"] == "hold"), None)
            if fallback: selected = fallback
        evidence = self._evidence(events, selected, int(request.get("top_k_evidence", 5)))
        arguments = self._arguments(selected["name"], request)
        return {
            "subagent": selected["connector"], "action": selected["name"], "arguments": arguments,
            "policy_checks": checks, "blocked": blocked, "evidence": evidence,
            "llm_calls": 0,
        }

    def invoke(self, db: Session, session: RuntimeSession, spec: dict[str, Any], request: dict[str, Any], *, actor: str, tenant_slug: str, environment: str) -> dict[str, Any]:
        started = time.perf_counter(); trace_id = uuid.uuid4().hex
        events = self._event_snapshot(db, session); state = json.loads(session.state_json or "{}")
        snapshot = {"events": events, "state": copy.deepcopy(state), "spec": copy.deepcopy(spec), "agent_version_id": session.agent_version_id, "request": copy.deepcopy(request)}
        trace = DecisionTrace(
            id=trace_id, tenant_id=session.tenant_id, environment_id=session.environment_id, session_id=session.id,
            request_json=json.dumps(request, sort_keys=True, default=str), request_fingerprint=self.fingerprint(request),
            decision_json="{}", trace_json="{}", snapshot_json=json.dumps(snapshot, sort_keys=True, default=str), status="deciding",
        )
        db.add(trace); db.commit()

        if spec.get("engine") == "script":
            decision = self._invoke_script(db, session, spec, request, actor, tenant_slug, environment, trace_id)
            trace.decision_json = json.dumps(decision, sort_keys=True, default=str)
            trace.trace_json = json.dumps({"script_trace": decision.get("script_trace", [])}, sort_keys=True, default=str)
            trace.status = decision.get("status", "completed")
            trace.duration_ms = (time.perf_counter() - started) * 1000; db.commit()
            return {"trace_id": trace_id, **decision, "duration_ms": trace.duration_ms, "llm_calls": 0}

        decision = self.decide_snapshot(spec, request, events, state)
        trace.trace_json = json.dumps({"policy_checks": decision["policy_checks"], "evidence": decision["evidence"]}, sort_keys=True, default=str)
        action_spec = next(x for x in spec.get("actions", []) if x["name"] == decision["action"])
        result = self.actions.execute(db, action_spec, decision["arguments"], ActionContext(
            tenant_id=session.tenant_id, tenant_slug=tenant_slug, environment_id=session.environment_id, environment=environment,
            session_id=session.id, trace_id=trace_id, actor=actor, execute=bool(request.get("execute")), idempotency_key=request.get("idempotency_key"),
        ))
        decision["execution"] = asdict(result)
        trace.decision_json = json.dumps(decision, sort_keys=True, default=str); trace.status = result.status; trace.duration_ms = (time.perf_counter() - started) * 1000; db.commit()
        return {"trace_id": trace_id, **decision, "duration_ms": trace.duration_ms}

    def _invoke_script(self, db: Session, session: RuntimeSession, spec: dict[str, Any], request: dict[str, Any], actor: str, tenant_slug: str, environment: str, trace_id: str) -> dict[str, Any]:
        actions = {x["name"]: x for x in spec.get("actions", [])}
        policies = {x["name"]: str(x.get("expression", "True")) for x in spec.get("policies", [])}
        root_key = request.get("idempotency_key")
        counter = {"value": 0}
        def run_action(name, arguments, do_execute, explicit_key=None):
            if name not in actions: raise ValueError(f"unknown action {name}")
            counter["value"] += 1
            child_key = explicit_key or (f"{root_key}:{counter['value']}:{name}" if root_key else None)
            result = self.actions.execute(db, actions[name], arguments, ActionContext(session.tenant_id, tenant_slug, session.environment_id, environment, session.id, trace_id, actor, do_execute, child_key))
            return asdict(result)
        def retrieve(library, query, limit):
            return [asdict(x) for x in self.knowledge.search(db, session.tenant_id, session.environment_id, library, query, limit)]
        def delegate(agent_name, payload, do_execute):
            from .db import Agent, Deployment, Environment
            row = db.execute(select(Deployment, AgentVersion, Agent).join(AgentVersion, Deployment.agent_version_id == AgentVersion.id).join(Agent, AgentVersion.agent_id == Agent.id).where(Deployment.environment_id == session.environment_id, Agent.tenant_id == session.tenant_id, Agent.name == agent_name, Deployment.active.is_(True))).first()
            if row is None: raise ValueError(f"deployed delegate {agent_name} not found")
            _, version, _ = row
            child = RuntimeSession(id=uuid.uuid4().hex, tenant_id=session.tenant_id, environment_id=session.environment_id, agent_version_id=version.id, state_json=json.dumps({"parent_session": session.id}, sort_keys=True))
            db.add(child); db.commit()
            child_request = {"operation": payload.get("operation", "delegated"), "entity_id": payload.get("entity_id"), "variables": payload, "execute": do_execute, "idempotency_key": f"{root_key}:delegate:{agent_name}" if root_key else None, "top_k_evidence": 0}
            return self.invoke(db, child, json.loads(version.spec_json), child_request, actor=actor, tenant_slug=tenant_slug, environment=environment)
        variables = {x["name"]: x.get("default") for x in spec.get("variables", [])}
        variables.update(json.loads(session.state_json or "{}")); variables.update(request.get("variables") or {})
        variables.update({"operation": request.get("operation"), "entity_id": request.get("entity_id"), "amount": request.get("amount")})
        engine = ScriptEngine(policies=policies, action_runner=run_action, knowledge_retriever=retrieve, delegate_runner=delegate)
        result = engine.run(spec.get("script", []), variables, bool(request.get("execute")))
        return {"status": result.status, "output": result.output, "variables": result.variables, "script_trace": result.trace}

    def replay(self, db: Session, trace: DecisionTrace) -> dict[str, Any]:
        snapshot = json.loads(trace.snapshot_json)
        request = snapshot["request"]; request["execute"] = False
        decision = self.decide_snapshot(snapshot["spec"], request, snapshot["events"], snapshot["state"])
        original = json.loads(trace.decision_json)
        keys = ("subagent", "action", "arguments", "policy_checks", "blocked")
        return {
            "trace_id": trace.id,
            "request_fingerprint": trace.request_fingerprint,
            "matches": all(original.get(k) == decision.get(k) for k in keys),
            "original": {k: original.get(k) for k in keys},
            "replay": {k: decision.get(k) for k in keys},
            "snapshot_event_count": len(snapshot["events"]),
        }
