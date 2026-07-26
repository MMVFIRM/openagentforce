# Live Salesforce org validation plan

Use a sandbox or Developer Edition first. Do not begin with production writes.

## Gate 1 — Connection and identity

- Complete browser OAuth with PKCE.
- Verify the returned org ID and instance host.
- Restart OpenAgentForce and confirm refresh-token operation.
- Revoke the Salesforce session and confirm a clear failure.
- Reauthorize and confirm recovery.

Pass condition: authentication persists securely and failures do not erase audit evidence.

## Gate 2 — Metadata compatibility

- Run Global Describe.
- Describe common standard objects.
- Describe at least one custom object and custom field.
- Verify createable/updateable/deletable flags against the integration user's permissions.
- Verify picklists, external IDs, relationship names, and polymorphic references.

Pass condition: generated contracts match the org's visible schema.

## Gate 3 — Read-only data path

- Run the live smoke script.
- Query bounded Account, Contact, Opportunity, and Case records.
- Test pagination.
- Test a relationship field.
- Test a rejected field and rejected object.

Pass condition: reads are accurate and permission failures remain explicit.

## Gate 4 — Graph bootstrap

- Synchronize a small related record set.
- Verify node counts and lookup/master-detail edges.
- Inspect dependency paths and impact radius.
- Mutate one relationship in Salesforce and resynchronize.

Pass condition: graph topology matches Salesforce relationships.

## Gate 5 — Safe sandbox writes

Choose a disposable object or test records.

- create;
- update;
- external-ID upsert;
- delete where permitted;
- invalid picklist rejection;
- validation-rule rejection;
- duplicate idempotency retry;
- same idempotency key with different arguments;
- timeout/unknown-outcome simulation where feasible.

Pass condition: known outcomes, conflicts, and uncertainty are classified correctly.

## Gate 6 — Composite and Bulk

- Run an all-or-none Composite request.
- Run a partial-failure Composite request.
- Create, upload, close, and inspect a small Bulk ingest job.
- Run a Bulk query job and retrieve results.

Pass condition: every phase has an independent audit and idempotency record.

## Gate 7 — CDC and replay

- Enable CDC for one test object.
- Start the worker.
- create, update, and delete a record.
- verify changed fields, graph refresh, and replay cursor.
- restart the worker and confirm resume without duplicate graph changes.

Pass condition: live changes are consumed and replayed correctly.

## Gate 8 — LLM read-only use

For each configured provider:

- describe a custom object;
- retrieve one known record;
- query recent Cases;
- search deterministic policy knowledge;
- request graph impact analysis;
- ask about a nonexistent record;
- place adversarial text in a Salesforce field and verify it is treated as data.

Pass condition: answers are tool-grounded and unsupported claims are avoided.

## Gate 9 — LLM-assisted write governance

- request a write with execution disabled;
- inspect the preview;
- enable execution with a unique operation key;
- verify Salesforce and OpenAgentForce audit state;
- repeat the request with the same operation key;
- attempt an object outside the provider allowlist;
- attempt a field denied by Salesforce permissions;
- test a policy-blocked delegated agent.

Pass condition: the model cannot cross any deterministic boundary.

## Gate 10 — Agentforce comparison

Use a bounded set of equivalent tasks in the same org and with matched permissions. Record raw traces from both systems and report failures rather than retuning them away.
