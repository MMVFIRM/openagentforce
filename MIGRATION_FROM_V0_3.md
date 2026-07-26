# Migration from v0.3

Version 0.4 retains the hardened deterministic execution platform from v0.3 and adds a Salesforce-native integration and graph plane.

## 1. Back up v0.3

Back up the control-plane database, environment data directories, signing keys, and secret-encryption key before replacing the application files.

## 2. Install new dependencies

```bash
python -m pip install -r requirements.txt
```

The new runtime dependencies are PyJWT with crypto support, gRPC, protobuf, and fastavro. PyTorch and scikit-learn remain required for the packaged experimental graph analyzer and retained benchmark utilities.

## 3. Preserve required OpenAgentForce secrets

Keep the same `CAP_SECRET_KEY` or passphrase-derived key when reusing the existing database. Changing the encryption key without a secret migration makes previously stored connector secrets unreadable.

## 4. Start the Salesforce-native product

The Salesforce integration uses existing Connector and Secret control-plane entities and creates its own per-connector graph database on first use. No destructive v0.3 control-plane migration is required by this release.

## 5. Create a Salesforce connector

Create a dedicated Salesforce integration user and External Client App, then register the connection through `POST /api/salesforce/connections`. Use separate connectors for sandbox and production.

## 6. Validate before writes

Run:

```bash
python scripts/salesforce_live_smoke.py --environment sandbox --connector salesforce-main
```

Then inspect discovered object/field capabilities in the admin console or object-describe API.

## 7. Initial graph synchronization

Call `POST /api/salesforce/sync` for the bounded object set needed by the workflow. Large initial loads should use Bulk Query and incremental graph ingestion rather than one unbounded REST query.

## 8. Enable CDC

Enable Salesforce Change Data Capture for selected objects and run `scripts/salesforce_cdc_worker.py`. The worker stores a replay cursor in the connector graph database.

## Compatibility notes

- Existing v0.3 agents, environments, deployments, traces, and actions remain available.
- Existing generic connectors are unchanged.
- The synthetic Queen is now callable over a Salesforce record graph, but remains uncalibrated and cannot be treated as an autonomous production decision authority.
- `MIGRATION_FROM_V0_2.md` is retained for users upgrading across both earlier releases.
