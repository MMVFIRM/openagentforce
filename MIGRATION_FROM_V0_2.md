# Migration from v0.2

v0.3 intentionally starts with a new database schema. Do not point it at a v0.2 SQLite file.

## Removed claims

- The v0.2 synthetic 98.61% benchmark is not used as evidence of learned reasoning.
- The old affine adapter result is described as affine contract recovery, not general semantic learning.
- Dry-run ASGI timing is not called end-to-end throughput.

## Required operational changes

1. Generate fresh encryption and signing keys with `scripts/generate_keys.py`.
2. Create new scoped API keys. Production execution must be granted explicitly.
3. Recreate or import agent specs as reviewed drafts.
4. Configure `CAP_HTTP_ALLOWLIST`; unrestricted generic HTTP is no longer available.
5. Supply client idempotency keys for every executed action.
6. Handle `outcome_unknown` through reconciliation before compensation.
7. Reingest knowledge documents into each tenant/environment scope.

## Bundle migration

Unsigned v0.2 bundles are not accepted. Recreate them from reviewed source specs and export them through v0.3 so they receive an Ed25519 signature.
