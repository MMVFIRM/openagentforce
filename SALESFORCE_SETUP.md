# Salesforce connection setup

## Recommended identity

Create a dedicated Salesforce integration user for OpenAgentForce. Do not authorize OpenAgentForce as a human administrator. Use separate users, External Client Apps, and OpenAgentForce connectors for sandbox and production.

## Interactive browser setup: Authorization Code with PKCE

This is the easiest evaluation path.

1. Start OpenAgentForce and open `/setup`.
2. Copy the callback URL displayed in the Salesforce OAuth section.
3. In Salesforce Setup, create an External Client App.
4. Enable OAuth.
5. Add the exact callback URL.
6. Enable Authorization Code flow and require or permit PKCE.
7. Grant `api` and refresh-token/offline access.
8. Assign or approve the dedicated integration user according to the app's access policy.
9. Paste the Consumer Key into OpenAgentForce.
10. Paste the Consumer Secret only when the app requires a confidential client.
11. Select the Salesforce login host and connect.

OpenAgentForce generates a one-time state value and PKCE verifier. The state is stored only as a hash, expires after ten minutes, and cannot be reused. The verifier and resulting refresh token are encrypted.

## Unattended service setup: JWT bearer

For a continuously running server, JWT bearer authentication avoids an interactive refresh-token bootstrap.

1. Generate a signing key and certificate.
2. Upload the certificate to the Salesforce External Client App.
3. Permit JWT bearer flow.
4. Pre-authorize the integration user.
5. Create the connector through the REST API using the Consumer Key, integration username, and private key.

The private key is encrypted in OpenAgentForce's secret store.

## Permission strategy

Grant only the objects and fields OpenAgentForce actually needs. OpenAgentForce enforces the capabilities returned by Salesforce describe metadata, but Salesforce remains authoritative and can also reject writes because of:

- sharing rules;
- validation rules;
- duplicate rules;
- Apex triggers;
- Flow;
- record locking;
- transaction state;
- managed-package behavior.

The repository includes Salesforce DX metadata under `salesforce/` as a conservative starting point. Review and narrow it before production use.

## Initial synchronization

Start with a small, relationally useful set:

- Account
- Contact
- Opportunity
- Case
- Contract
- Order
- Asset

Add custom objects after verifying their lookup and master-detail relationships. OpenAgentForce discovers custom fields and objects dynamically; no code generation is required for ordinary CRUD and graph synchronization.

## Change Data Capture

Enable CDC only for required objects. Run one worker per channel or topic. OpenAgentForce stores the latest replay cursor, but Salesforce controls external event retention. A sufficiently long outage can require a bounded full resynchronization.

## Live test order

1. OAuth and identity.
2. Describe and limits.
3. Bounded read-only query.
4. Small object synchronization.
5. Graph verification.
6. Safe sandbox create/update/upsert/delete.
7. Idempotent retry.
8. CDC delivery and replay.
9. Read-only Heisenberg assistant.
10. Previewed and approved LLM-assisted writes.

See [LIVE_ORG_TEST_PLAN.md](LIVE_ORG_TEST_PLAN.md).
