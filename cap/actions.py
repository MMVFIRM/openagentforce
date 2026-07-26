from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from jsonschema import ValidationError, validate as validate_json
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .db import ActionExecution, Connector, utcnow
from .domain_store import DomainStore
from .safe_http import request as safe_request


class ActionError(RuntimeError):
    pass


class IdempotencyConflict(ActionError):
    pass


@dataclass(frozen=True)
class ActionContext:
    tenant_id: int
    tenant_slug: str
    environment_id: int
    environment: str
    session_id: str
    trace_id: str
    actor: str
    execute: bool
    idempotency_key: str | None


@dataclass(frozen=True)
class ActionResult:
    execution_id: int | None
    action: str
    status: str
    result: dict[str, Any]
    idempotency_key: str | None
    deduplicated: bool = False


Operation = Callable[[DomainStore, dict[str, Any], ActionContext], dict[str, Any]]


class ActionRegistry:
    def __init__(self):
        self._ops: dict[tuple[str, str], Operation] = {}
        self.register_defaults()

    def register(self, connector: str, operation: str, function: Operation) -> None:
        self._ops[(connector, operation)] = function

    def register_defaults(self) -> None:
        for system in ("crm", "contracts", "billing", "payments", "support", "account_admin"):
            self.register(system, "upsert", self._upsert)
            self.register(system, "get", self._get)
            self.register(system, "delete", self._delete)
        for connector, operation, fn in [
            ("sales", "schedule_followup", self._schedule_followup),
            ("support", "create_case", self._create_case),
            ("support", "replace_item", self._replace_item),
            ("billing", "issue_credit", self._issue_credit),
            ("billing", "reverse_credit", self._reverse_credit),
            ("billing", "explain_invoice", self._explain_invoice),
            ("contracts", "provision_account", self._provision_account),
            ("contracts", "revoke_access", self._revoke_access),
            ("payments", "retry_payment", self._retry_payment),
            ("account_admin", "merge_identity", self._merge_identity),
            ("account_admin", "cancel_subscription", self._cancel_subscription),
            ("account_admin", "restore_subscription", self._restore_subscription),
            ("system", "hold", self._hold),
            ("system", "human_review", self._human_review),
            ("system", "noop", self._noop),
            ("http", "request", self._http_request),
        ]:
            self.register(connector, operation, fn)

    @staticmethod
    def _request_hash(action: str, arguments: Mapping[str, Any]) -> str:
        raw = json.dumps([action, arguments], sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(raw.encode()).hexdigest()

    def execute(self, db: Session, action_spec: Mapping[str, Any], arguments: dict[str, Any], context: ActionContext) -> ActionResult:
        name = str(action_spec["name"]); connector = str(action_spec["connector"]); operation = str(action_spec["operation"])
        try:
            validate_json(arguments, action_spec.get("input_schema") or {"type": "object"})
        except ValidationError as exc:
            raise ActionError(f"typed arguments invalid for {name}: {exc.message}") from exc

        if not context.execute:
            return ActionResult(None, name, "simulated", {"arguments": arguments, "connector": connector, "operation": operation}, context.idempotency_key)
        if not context.idempotency_key:
            raise ActionError("client-supplied idempotency_key is required for execution")

        request_hash = self._request_hash(name, arguments)
        previous = db.scalar(select(ActionExecution).where(
            ActionExecution.tenant_id == context.tenant_id,
            ActionExecution.environment_id == context.environment_id,
            ActionExecution.connector == connector,
            ActionExecution.idempotency_key == context.idempotency_key,
        ))
        if previous:
            if previous.request_hash != request_hash:
                raise IdempotencyConflict("idempotency key was already used with different arguments")
            return ActionResult(previous.id, name, previous.status, json.loads(previous.result_json), context.idempotency_key, True)

        record = ActionExecution(
            tenant_id=context.tenant_id, environment_id=context.environment_id,
            session_id=context.session_id, trace_id=context.trace_id,
            idempotency_key=context.idempotency_key, request_hash=request_hash,
            action=name, connector=connector, arguments_json=json.dumps(arguments, sort_keys=True),
            status="prepared", result_json="{}", error_json="{}",
        )
        db.add(record)
        try:
            db.commit(); db.refresh(record)
        except IntegrityError:
            db.rollback()
            previous = db.scalar(select(ActionExecution).where(
                ActionExecution.tenant_id == context.tenant_id,
                ActionExecution.environment_id == context.environment_id,
                ActionExecution.connector == connector,
                ActionExecution.idempotency_key == context.idempotency_key,
            ))
            if previous is None:
                raise
            if previous.request_hash != request_hash:
                raise IdempotencyConflict("idempotency key was concurrently used with different arguments")
            return ActionResult(previous.id, name, previous.status, json.loads(previous.result_json), context.idempotency_key, True)

        sf_connector = db.scalar(select(Connector).where(
            Connector.tenant_id == context.tenant_id, Connector.environment_id == context.environment_id,
            Connector.name == connector, Connector.kind == "salesforce", Connector.enabled.is_(True),
        ))
        function = self._ops.get((connector, operation))
        if function is None and sf_connector is None:
            raise ActionError(f"unsupported connector operation {connector}.{operation}")

        gateway = None
        prepared_arguments = arguments
        client = graph = None
        if sf_connector is not None:
            # Perform metadata/FLS/shape validation while the action is still in
            # prepared state. A failed preflight is a known local failure; no
            # Salesforce business mutation has been dispatched.
            try:
                from .salesforce.actions import SalesforceActionGateway
                from .salesforce.factory import build_client
                client, schema, graph = build_client(db, context.tenant_id, context.environment_id, connector)
                gateway = SalesforceActionGateway(client, schema)
                prepared_arguments = gateway.prepare(operation, arguments)
            except Exception as exc:
                record.status = "failed"
                error={"type":type(exc).__name__,"message":str(exc),"phase":"preflight"}
                record.error_json=json.dumps(error,sort_keys=True); record.result_json=json.dumps({"error":str(exc)},sort_keys=True)
                record.updated_at=utcnow(); db.commit()
                return ActionResult(record.id,name,record.status,{"error":str(exc),"phase":"preflight"},context.idempotency_key)

        record.status = "dispatched"; record.updated_at = utcnow(); db.commit()
        store = DomainStore(context.tenant_slug, context.environment)
        try:
            if gateway is not None:
                result = gateway.execute_prepared(operation, prepared_arguments)
                object_name = str(prepared_arguments.get("object") or "")
                record_id = result.get("id") if isinstance(result, dict) else None
                if not record_id and operation == "update": record_id = prepared_arguments.get("record_id")
                if object_name and record_id and operation in {"create", "update", "upsert"}:
                    try:
                        graph.upsert_record(object_name, client.get(object_name, str(record_id)))
                        if isinstance(result,dict): result={**result,"cap_graph_refresh":{"status":"succeeded","record_id":str(record_id)}}
                    except Exception as refresh_exc:
                        if isinstance(result,dict): result={**result,"cap_graph_refresh":{"status":"failed","error":str(refresh_exc)}}
            else:
                result = function(store, arguments, context)
        except Exception as exc:
            # A Salesforce 4xx response is a known rejected action. Transport
            # failures and Salesforce 5xx responses remain epistemically unknown.
            remote = sf_connector is not None or connector == "http"
            known_failure = not remote
            if sf_connector is not None:
                from .salesforce.auth import SalesforceAuthError
                from .salesforce.client import SalesforceApiError
                known_failure = isinstance(exc, SalesforceAuthError) or (isinstance(exc, SalesforceApiError) and exc.status_code < 500)
            record.status = "failed" if known_failure else "outcome_unknown"
            error={"type": type(exc).__name__, "message": str(exc), "phase":"dispatch"}
            record.error_json = json.dumps(error, sort_keys=True); record.result_json=json.dumps({"error":str(exc)},sort_keys=True)
            record.updated_at = utcnow(); db.commit()
            return ActionResult(record.id, name, record.status, {"error": str(exc),"phase":"dispatch"}, context.idempotency_key)
        record.status = "succeeded"; record.result_json = json.dumps(result, sort_keys=True, default=str); record.updated_at = utcnow(); db.commit()
        return ActionResult(record.id, name, record.status, result, context.idempotency_key)

    def reconcile(self, db: Session, execution: ActionExecution, *, outcome: str, result: dict[str, Any], actor: str, remote_reference: str, evidence_digest: str) -> ActionResult:
        if execution.status not in {"outcome_unknown", "dispatched", "compensation_unknown"}:
            raise ActionError("only unknown/dispatched actions may be reconciled")
        if outcome not in {"succeeded", "failed"}:
            raise ActionError("outcome must be succeeded or failed")
        if not remote_reference or not evidence_digest:
            raise ActionError("remote_reference and evidence_digest are required")
        execution.status = outcome; execution.result_json = json.dumps({**result, "reconciled_by": actor, "evidence_digest": evidence_digest}, sort_keys=True)
        execution.remote_reference = remote_reference; execution.error_json = "{}"; execution.updated_at = utcnow(); db.commit()
        return ActionResult(execution.id, execution.action, execution.status, result, execution.idempotency_key)

    def compensate(self, db: Session, original: ActionExecution, compensation_spec: Mapping[str, Any], arguments: dict[str, Any], context: ActionContext) -> ActionResult:
        if original.status != "succeeded":
            raise ActionError("only known successful actions may be compensated")
        if not context.idempotency_key:
            raise ActionError("compensation requires its own client idempotency key")
        result = self.execute(db, compensation_spec, arguments, context)
        if result.execution_id:
            row = db.get(ActionExecution, result.execution_id); row.parent_execution_id = original.id; db.commit()
        if result.status == "succeeded":
            original.status = "compensated"
        elif result.status == "outcome_unknown":
            original.status = "compensation_unknown"
        else:
            original.status = "compensation_failed"
        original.updated_at = utcnow(); db.commit()
        return result

    @staticmethod
    def _system(args: dict[str, Any], default: str) -> str: return str(args.get("system", default))
    def _upsert(self, store, args, ctx): return store.upsert(self._system(args, "generic"), str(args["record_type"]), str(args["external_id"]), dict(args.get("data", {})))
    def _get(self, store, args, ctx):
        row = store.get(self._system(args, "generic"), str(args["record_type"]), str(args["external_id"]))
        if row is None: raise ActionError("record not found")
        return row
    def _delete(self, store, args, ctx): return {"deleted": store.delete(self._system(args, "generic"), str(args["record_type"]), str(args["external_id"]))}
    def _schedule_followup(self, store, args, ctx): return store.upsert("sales", "followup", str(args["entity_id"]), {"due": args.get("due"), "status": "scheduled"})
    def _create_case(self, store, args, ctx): return store.upsert("support", "case", str(args["entity_id"]), {"summary": args.get("summary", ""), "status": "open"})
    def _replace_item(self, store, args, ctx): return store.upsert("support", "replacement", str(args["entity_id"]), {"item_id": args.get("item_id"), "status": "approved"})
    def _issue_credit(self, store, args, ctx): return store.upsert("billing", "credit", str(args["entity_id"]), {"amount": float(args["amount"]), "status": "issued"})
    def _reverse_credit(self, store, args, ctx): return store.upsert("billing", "credit", str(args["entity_id"]), {"status": "reversed"})
    def _explain_invoice(self, store, args, ctx): return {"entity_id": args["entity_id"], "explanation": "invoice evidence retrieved"}
    def _provision_account(self, store, args, ctx): return store.upsert("contracts", "access", str(args["entity_id"]), {"status": "active", "product": args.get("product")})
    def _revoke_access(self, store, args, ctx): return store.upsert("contracts", "access", str(args["entity_id"]), {"status": "revoked"})
    def _retry_payment(self, store, args, ctx): return store.upsert("payments", "retry", str(args["entity_id"]), {"attempt": int(args.get("attempt", 1)), "status": "submitted"})
    def _merge_identity(self, store, args, ctx): return store.upsert("account_admin", "identity", str(args["entity_id"]), {"duplicate_id": args.get("duplicate_id"), "status": "merged"})
    def _cancel_subscription(self, store, args, ctx): return store.upsert("account_admin", "subscription", str(args["entity_id"]), {"status": "cancelled"})
    def _restore_subscription(self, store, args, ctx): return store.upsert("account_admin", "subscription", str(args["entity_id"]), {"status": "active"})
    def _hold(self, store, args, ctx): return {"held": True, "reason": args.get("reason")}
    def _human_review(self, store, args, ctx): return store.upsert("system", "review", str(args.get("entity_id", "unknown")), {"reason": args.get("reason"), "status": "queued"})
    def _noop(self, store, args, ctx): return {"noop": True}
    def _http_request(self, store, args, ctx): return safe_request(str(args.get("method", "POST")), str(args["url"]), headers=dict(args.get("headers", {})), json_body=args.get("json"))
