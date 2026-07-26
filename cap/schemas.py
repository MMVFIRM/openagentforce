from __future__ import annotations

from datetime import datetime
from typing import Any
from pydantic import BaseModel, Field


class ApiKeyCreate(BaseModel):
    name: str
    role: str = "operator"
    environments: list[str] = Field(default_factory=lambda: ["sandbox"])
    production_execute: bool = False


class SecretCreate(BaseModel):
    environment: str
    name: str
    value: str


class AgentCreate(BaseModel):
    name: str
    description: str = ""


class VersionCreate(BaseModel):
    spec: dict[str, Any]


class DeploymentCreate(BaseModel):
    environment: str
    version_id: int


class ConnectorCreate(BaseModel):
    environment: str
    name: str
    kind: str = "local"
    system: str
    config: dict[str, Any] = Field(default_factory=dict)
    schema_version: int = 1


class SessionCreate(BaseModel):
    environment: str = "sandbox"
    agent_name: str = "Cognitive Enterprise Agent"
    initial_state: dict[str, Any] = Field(default_factory=dict)


class EventIn(BaseModel):
    event_id: str
    system: str
    payload: dict[str, Any]
    provenance: dict[str, Any]
    effective_at: datetime | None = None


class EventBatchIn(BaseModel):
    events: list[EventIn]


class InvocationRequest(BaseModel):
    action: str | None = None
    operation: str | None = None
    entity_id: str | int | None = None
    amount: float | None = None
    variables: dict[str, Any] = Field(default_factory=dict)
    execute: bool = False
    idempotency_key: str | None = None
    top_k_evidence: int = Field(default=5, ge=0, le=20)


class ReconcileRequest(BaseModel):
    outcome: str
    result: dict[str, Any] = Field(default_factory=dict)
    remote_reference: str
    evidence_digest: str


class CompensationRequest(BaseModel):
    action_spec: dict[str, Any]
    arguments: dict[str, Any]
    idempotency_key: str


class KnowledgeCreate(BaseModel):
    environment: str
    library: str
    title: str
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class KnowledgeQuery(BaseModel):
    environment: str
    library: str
    query: str
    limit: int = Field(default=5, ge=1, le=20)


class TestCaseIn(BaseModel):
    name: str
    session: SessionCreate
    events: list[EventIn]
    invocation: InvocationRequest
    expected: dict[str, Any]


class TestingRunRequest(BaseModel):
    cases: list[TestCaseIn]
