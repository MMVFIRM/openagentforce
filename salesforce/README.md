# Salesforce org setup

## Fast interactive setup

1. Start OpenAgentForce and open `http://127.0.0.1:8000/setup`.
2. Create a dedicated Salesforce integration user. Do not use a human administrator account.
3. Create an External Client App with Authorization Code flow, PKCE, the exact callback URL shown by OpenAgentForce, and `api` plus refresh-token access.
4. Paste the Consumer Key into the wizard and complete browser authorization.
5. Test the connection, discover objects, and run a bounded synchronization.

The OAuth state is one-time and expires after ten minutes. The PKCE verifier and resulting refresh token are encrypted.

## Salesforce DX starter metadata

Deploy and then narrow the included permission set:

```bash
sf project deploy start --source-dir salesforce/force-app --target-org YOUR_ORG
sf org assign permset --name Cognitive_Agent_Integration --target-org YOUR_ORG
```

The included permission set is deliberately conservative about deletes and broad enough for a demo. Production installations must remove unused object and field access.

## Unattended JWT bearer setup

For a continuously running server, enable JWT Bearer Flow on the External Client App, upload the public certificate corresponding to OpenAgentForce's private key, and pre-authorize the dedicated integration user. Create the connector through `POST /api/salesforce/connections`.

## Change Data Capture

Enable Change Data Capture for each selected object in Salesforce Setup. The worker supports standard topics such as `/data/AccountChangeEvent` and custom CDC channels.

## Validation

Run `scripts/salesforce_live_smoke.py` before enabling writes, then follow `LIVE_ORG_TEST_PLAN.md`. Use different Salesforce users, apps, OpenAgentForce connectors, and credentials for sandbox and production.
