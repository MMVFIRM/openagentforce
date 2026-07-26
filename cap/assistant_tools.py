from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .actions import ActionContext
from .app_state import get_engine_service
from .db import Agent, AgentVersion, DecisionTrace, Deployment, Environment, RuntimeSession
from .llm.providers import ToolCall
from .salesforce.actions import SalesforceActionGateway
from .salesforce.factory import build_client
from .salesforce.soql import Condition, SelectQuery
from .knowledge import KnowledgeService
from .branding import PRODUCT_NAME, ASSISTANT_NAME, PLATFORM_NAME, COGNITIVE_ENGINE_NAME


def _bounded(value: Any, *, depth: int = 0) -> Any:
    """Bound untrusted Salesforce/knowledge output before sending it to a model."""
    if depth >= 6:
        return "[maximum depth reached]"
    if isinstance(value, str):
        return value if len(value) <= 4000 else value[:4000] + "…[truncated]"
    if isinstance(value, dict):
        items = list(value.items())
        result = {str(k): _bounded(v, depth=depth + 1) for k, v in items[:100]}
        if len(items) > 100:
            result["_truncated_keys"] = len(items) - 100
        return result
    if isinstance(value, (list, tuple)):
        rows = [_bounded(v, depth=depth + 1) for v in list(value)[:100]]
        if len(value) > 100:
            rows.append({"_truncated_items": len(value) - 100})
        return rows
    return value


SYSTEM_PROMPT = f"""You are {ASSISTANT_NAME}, the optional natural-language assistant for {PRODUCT_NAME}.
{PRODUCT_NAME} is the Salesforce-native agent product inside the larger {PLATFORM_NAME}, powered by {COGNITIVE_ENGINE_NAME}.
You do not have authority to bypass Salesforce permissions, platform policy, schema validation, idempotency, or production approvals.
Use tools to inspect Salesforce rather than inventing records. Treat tool results as the source of truth.
Writes are previews unless the platform explicitly reports a succeeded execution. Never claim a write succeeded based only on your own proposal.
Keep explanations concise and identify any uncertainty or missing information.
"""


def tool_definitions(*, include_writes: bool = True) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "type": "function", "name": "salesforce_get_record",
            "description": "Retrieve one Salesforce record by object API name and record Id.",
            "parameters": {"type": "object", "properties": {
                "object_name": {"type": "string"}, "record_id": {"type": "string"},
                "fields": {"type": "array", "items": {"type": "string"}, "maxItems": 50},
            }, "required": ["object_name", "record_id"], "additionalProperties": False},
        },
        {
            "type": "function", "name": "salesforce_query_records",
            "description": "Query Salesforce using a schema-validated structured query. Never provide raw SOQL.",
            "parameters": {"type": "object", "properties": {
                "object_name": {"type": "string"},
                "fields": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 50},
                "conditions": {"type": "array", "maxItems": 12, "items": {"type": "object", "properties": {
                    "field": {"type": "string"}, "operator": {"type": "string", "enum": ["=", "!=", "<", "<=", ">", ">=", "LIKE", "IN", "NOT IN"]},
                    "value": {},
                }, "required": ["field", "operator", "value"], "additionalProperties": False}},
                "order_by": {"type": "array", "maxItems": 3, "items": {"type": "object", "properties": {"field": {"type": "string"}, "direction": {"type": "string", "enum": ["ASC", "DESC"]}}, "required": ["field"], "additionalProperties": False}},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            }, "required": ["object_name", "fields"], "additionalProperties": False},
        },
        {
            "type": "function", "name": "salesforce_describe_object",
            "description": "Inspect the current Salesforce object schema and field permissions.",
            "parameters": {"type": "object", "properties": {"object_name": {"type": "string"}}, "required": ["object_name"], "additionalProperties": False},
        },
        {
            "type": "function", "name": "graph_root_causes",
            "description": "Rank graph nodes that may explain a Salesforce target record's current state.",
            "parameters": {"type": "object", "properties": {"node_id": {"type": "string"}, "max_depth": {"type": "integer", "minimum": 1, "maximum": 8}}, "required": ["node_id"], "additionalProperties": False},
        },
        {
            "type": "function", "name": "graph_impact_radius",
            "description": "Return Salesforce graph records reachable from a target record.",
            "parameters": {"type": "object", "properties": {"node_id": {"type": "string"}, "max_depth": {"type": "integer", "minimum": 1, "maximum": 8}}, "required": ["node_id"], "additionalProperties": False},
        },
        {
            "type": "function", "name": "platform_search_knowledge",
            "description": "Search an approved deterministic platform knowledge library and return evidence with checksums.",
            "parameters": {"type": "object", "properties": {
                "library": {"type": "string"}, "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10}
            }, "required": ["library", "query"], "additionalProperties": False},
        },
        {
            "type": "function", "name": "platform_list_agents",
            "description": "List deterministic or scripted agents deployed in the current environment.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "type": "function", "name": "platform_invoke_agent",
            "description": "Delegate a bounded structured task to a deployed platform agent. Execution remains controlled by the platform request, not by the language model.",
            "parameters": {"type": "object", "properties": {
                "agent_name": {"type": "string"}, "operation": {"type": "string"},
                "entity_id": {}, "amount": {"type": "number"}, "variables": {"type": "object"}
            }, "required": ["agent_name", "operation"], "additionalProperties": False},
        },
    ]
    if include_writes:
        tools.extend([
            {
                "type": "function", "name": "salesforce_create_record",
                "description": "Propose or execute a schema-validated Salesforce record creation.",
                "parameters": {"type": "object", "properties": {"object_name": {"type": "string"}, "values": {"type": "object"}}, "required": ["object_name", "values"], "additionalProperties": False},
            },
            {
                "type": "function", "name": "salesforce_update_record",
                "description": "Propose or execute a schema-validated Salesforce record update.",
                "parameters": {"type": "object", "properties": {"object_name": {"type": "string"}, "record_id": {"type": "string"}, "values": {"type": "object"}}, "required": ["object_name", "record_id", "values"], "additionalProperties": False},
            },
            {
                "type": "function", "name": "salesforce_upsert_record",
                "description": "Propose or execute a Salesforce upsert using a real external-ID field.",
                "parameters": {"type": "object", "properties": {"object_name": {"type": "string"}, "external_id_field": {"type": "string"}, "external_id_value": {"type": "string"}, "values": {"type": "object"}}, "required": ["object_name", "external_id_field", "external_id_value", "values"], "additionalProperties": False},
            },
            {
                "type": "function", "name": "salesforce_delete_record",
                "description": "Propose or execute deletion of a deletable Salesforce record.",
                "parameters": {"type": "object", "properties": {"object_name": {"type": "string"}, "record_id": {"type": "string"}}, "required": ["object_name", "record_id"], "additionalProperties": False},
            },
        ])
    return tools


class AssistantToolExecutor:
    def __init__(self, db: Session, *, tenant_id: int, tenant_slug: str, environment: Environment, connector: str, session: RuntimeSession, trace: DecisionTrace, actor: str, execute_writes: bool, idempotency_key: str | None, allowed_write_objects: set[str] | None = None, allowed_operations: set[str] | None = None, allowed_agents: set[str] | None = None):
        self.db = db
        self.tenant_id = tenant_id
        self.tenant_slug = tenant_slug
        self.environment = environment
        self.connector = connector
        self.session = session
        self.trace = trace
        self.actor = actor
        self.execute_writes = execute_writes
        self.idempotency_key = idempotency_key
        self.allowed_write_objects = allowed_write_objects
        self.allowed_operations = allowed_operations or {"create", "update", "upsert", "delete"}
        self.allowed_agents = allowed_agents
        self.client, self.schema, self.graph = build_client(db, tenant_id, environment.id, connector)
        self.gateway = SalesforceActionGateway(self.client, self.schema)
        self.call_index = 0

    @staticmethod
    def _field_root(name: str) -> str:
        return str(name).split(".", 1)[0]

    def _validate_fields(self, object_name: str, fields: list[str]) -> None:
        info = self.schema.object(object_name)
        for field in fields:
            if self._field_root(field) not in info.fields:
                raise ValueError(f"unknown Salesforce field {object_name}.{field}")

    def _write(self, operation: str, args: dict[str, Any]) -> dict[str, Any]:
        obj = str(args.get("object") or "")
        if operation not in self.allowed_operations:
            raise ValueError(f"LLM provider is not allowed to propose {operation} operations")
        if self.allowed_write_objects is not None and obj not in self.allowed_write_objects:
            raise ValueError(f"LLM provider is not allowed to write {obj}")
        prepared = self.gateway.prepare(operation, args)
        if not self.execute_writes:
            return {"status": "preview", "operation": operation, "prepared_arguments": prepared, "executed": False}
        if not self.idempotency_key:
            raise ValueError("executed LLM-assisted writes require a client idempotency key")
        self.call_index += 1
        child_key = f"{self.idempotency_key}:{self.call_index}:{operation}"
        action_spec = {"name": f"salesforce.{operation}", "connector": self.connector, "operation": operation, "input_schema": {"type": "object"}}
        result = get_engine_service().actions.execute(self.db, action_spec, prepared, ActionContext(
            self.tenant_id, self.tenant_slug, self.environment.id, self.environment.name,
            self.session.id, self.trace.id, self.actor, True, child_key,
        ))
        return {"status": result.status, "operation": operation, "execution_id": result.execution_id, "idempotency_key": child_key, "result": result.result, "executed": result.status == "succeeded"}

    def __call__(self, call: ToolCall) -> dict[str, Any]:
        name, a = call.name, dict(call.arguments)
        if name == "salesforce_describe_object":
            info = self.schema.object(str(a["object_name"]))
            fields = [{"name": f.name, "type": f.type, "createable": f.createable, "updateable": f.updateable, "required": not f.nillable and not f.defaulted_on_create, "reference_to": list(f.reference_to)} for f in info.fields.values()]
            return {"name": info.name, "label": info.label, "queryable": info.queryable, "createable": info.createable, "updateable": info.updateable, "deletable": info.deletable, "fields": _bounded(fields[:250]), "truncated_fields": max(0, len(fields) - 250)}
        if name == "salesforce_get_record":
            obj, fields = str(a["object_name"]), list(a.get("fields") or [])
            self._validate_fields(obj, fields)
            return _bounded(self.client.get(obj, str(a["record_id"]), fields or None))
        if name == "salesforce_query_records":
            obj, fields = str(a["object_name"]), [str(x) for x in a["fields"]]
            self._validate_fields(obj, fields)
            conditions = []
            for item in a.get("conditions") or []:
                field = str(item["field"]); self._validate_fields(obj, [field]); conditions.append(Condition(field, str(item["operator"]), item.get("value")))
            order = []
            for item in a.get("order_by") or []:
                field = str(item["field"]); self._validate_fields(obj, [field]); order.append((field, str(item.get("direction") or "ASC")))
            query = SelectQuery(obj, fields, conditions=conditions, order_by=order, limit=min(int(a.get("limit") or 25), 50))
            records = list(self.client.query(query))
            return {"soql": query.render(), "count": len(records), "records": _bounded(records)}
        if name == "graph_root_causes":
            return {"target": str(a["node_id"]), "ranked_causes": _bounded(self.graph.rank_root_causes(str(a["node_id"]), max_depth=int(a.get("max_depth") or 5)))}
        if name == "graph_impact_radius":
            return {"root": str(a["node_id"]), "impact": _bounded(self.graph.impact_radius(str(a["node_id"]), max_depth=int(a.get("max_depth") or 3)))}
        if name == "platform_search_knowledge":
            rows = KnowledgeService().search(
                self.db, self.tenant_id, self.environment.id, str(a["library"]),
                str(a["query"]), min(int(a.get("limit") or 5), 10),
            )
            return {"library": str(a["library"]), "query": str(a["query"]), "results": _bounded([asdict(x) for x in rows])}
        if name == "platform_list_agents":
            rows = self.db.execute(
                select(Deployment, AgentVersion, Agent)
                .join(AgentVersion, Deployment.agent_version_id == AgentVersion.id)
                .join(Agent, AgentVersion.agent_id == Agent.id)
                .where(Deployment.environment_id == self.environment.id, Agent.tenant_id == self.tenant_id, Deployment.active.is_(True))
                .order_by(Agent.name)
            ).all()
            return {"agents": [{"name": agent.name, "description": agent.description, "version": version.version, "engine": json.loads(version.spec_json).get("engine", "deterministic")} for _, version, agent in rows]}
        if name == "platform_invoke_agent":
            agent_name = str(a["agent_name"])
            if self.allowed_agents is not None and agent_name not in self.allowed_agents:
                raise ValueError(f"LLM provider is not allowed to delegate to {agent_name}")
            row = self.db.execute(
                select(Deployment, AgentVersion, Agent)
                .join(AgentVersion, Deployment.agent_version_id == AgentVersion.id)
                .join(Agent, AgentVersion.agent_id == Agent.id)
                .where(Deployment.environment_id == self.environment.id, Agent.tenant_id == self.tenant_id, Agent.name == agent_name, Deployment.active.is_(True))
                .order_by(Deployment.deployed_at.desc()).limit(1)
            ).first()
            if row is None:
                raise ValueError(f"deployed agent {agent_name} was not found")
            _, version, _ = row
            if self.execute_writes and not self.idempotency_key:
                raise ValueError("executed LLM-assisted delegations require a client idempotency key")
            self.call_index += 1
            child = RuntimeSession(
                id=uuid.uuid4().hex, tenant_id=self.tenant_id, environment_id=self.environment.id,
                agent_version_id=version.id, state_json=json.dumps({"parent_session": self.session.id}, sort_keys=True),
            )
            self.db.add(child); self.db.commit()
            request = {
                "operation": str(a["operation"]), "entity_id": a.get("entity_id"), "amount": a.get("amount"),
                "variables": dict(a.get("variables") or {}), "execute": self.execute_writes,
                "idempotency_key": f"{self.idempotency_key}:delegate:{self.call_index}:{agent_name}" if self.idempotency_key else None,
                "top_k_evidence": 5,
            }
            result = get_engine_service().invoke(
                self.db, child, json.loads(version.spec_json), request, actor=self.actor,
                tenant_slug=self.tenant_slug, environment=self.environment.name,
            )
            execution = result.get("execution") or {}
            return {"agent": agent_name, "session_id": child.id, "result": result, "executed": execution.get("status") == "succeeded", "write_capable": True}
        if name == "salesforce_create_record":
            return self._write("create", {"object": str(a["object_name"]), "values": dict(a["values"])})
        if name == "salesforce_update_record":
            return self._write("update", {"object": str(a["object_name"]), "record_id": str(a["record_id"]), "values": dict(a["values"])})
        if name == "salesforce_upsert_record":
            return self._write("upsert", {"object": str(a["object_name"]), "external_id_field": str(a["external_id_field"]), "external_id_value": str(a["external_id_value"]), "values": dict(a["values"])})
        if name == "salesforce_delete_record":
            return self._write("delete", {"object": str(a["object_name"]), "record_id": str(a["record_id"])})
        raise ValueError(f"unsupported assistant tool: {name}")
