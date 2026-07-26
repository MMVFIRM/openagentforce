# Salesforce-native architecture

## Metadata plane

`describe global` discovers accessible objects. `sObject describe` supplies object capabilities, writable fields, field types, picklists, external IDs, lookup targets, child relationships, and the integration user's field-level permissions. The platform converts this metadata into validation contracts and graph edges.

## Data plane

- REST sObject resources: bounded record CRUD and external-ID upsert.
- Query/QueryAll and SOSL: retrieval.
- Composite and Composite Graph: dependent multi-record workflows.
- sObject Collections: synchronous batches of up to 200 records.
- Bulk API 2.0: asynchronous large-scale ingest and query.

## Event plane

The Pub/Sub client connects by gRPC over TLS, supplies Salesforce access-token, instance-URL, and org-ID metadata, decodes Avro payloads, resolves CDC bitmap fields, stores replay IDs, and refreshes the affected record before updating the graph.

## Graph plane

Each record is a node `sf:<ObjectApiName>:<Id>`. Lookup and master-detail fields create directed relationship edges. Node identity is stable across syncs. CDC events form the temporal change ledger.

Two analyzers share this graph:

1. deterministic path/recency/changed-field ranking;
2. the bounded Queen-of-Ganglia model with explicit checkpoint provenance.

## Action plane

Salesforce writes run through the OpenAgentForce action state machine:

`prepared → dispatched → succeeded | failed | outcome_unknown`

The record is persisted before the remote call. A timeout is not treated as failure. Reconciliation requires a remote reference and evidence digest. Compensation is separately idempotent and audited.

## Optional governed language layer

Version 0.5 adds a provider-neutral language boundary above the deterministic platform. The model can inspect Salesforce schemas, issue structured queries, retrieve knowledge, request graph analysis, discover deployed agents, and propose typed actions. It cannot access raw credentials or bypass the Salesforce action gateway.

```text
User request
    ↓
Optional OpenAI / Anthropic / Azure / Ollama / compatible model
    ↓ bounded tool calls
Schema catalog · Salesforce client · knowledge · graph · deployed agents
    ↓
Policy, allowlist, environment, FLS, and idempotency checks
    ↓
Audited Salesforce execution
```

The model is replaceable. The graph, policies, action state, traces, and Salesforce connection remain usable when no model is configured.
