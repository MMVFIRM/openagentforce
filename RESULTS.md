# Results — v0.5.1 naming release

## Local validation

- 31/31 automated tests pass.
- Existing Salesforce-native contract and security tests remain green.
- Browser OAuth uses one-time state and PKCE S256.
- Refresh tokens and optional client secrets are encrypted before persistence.
- OAuth state reuse and expiration are rejected.
- Salesforce connection, schema, CRUD, Composite, Bulk, CDC, and graph contracts remain covered by the stateful mock org.
- OpenAI Responses function-call continuation is tested with protocol-shaped responses.
- Anthropic `tool_use` / `tool_result` continuation is tested with protocol-shaped responses.
- OpenAI-compatible local endpoints are restricted to loopback for plaintext HTTP.
- LLM-assisted Salesforce mutations are previewed by default and executed only through the hardened action registry.
- Deterministic knowledge retrieval and deployed-agent discovery are available to the LLM tool layer.
- The one-command launcher, installation scripts, setup wizard, operations console, and live smoke utilities are included.

## What these tests establish

They establish that the package is internally coherent and that its Salesforce and LLM adapter contracts behave correctly against controlled transports and a stateful mock org.

They do not establish:

- successful OAuth against the user's live Salesforce External Client App;
- compatibility with every org-specific Flow, Apex trigger, validation rule, managed package, sharing model, or governor condition;
- live Salesforce Pub/Sub replay behavior;
- correctness or tool-use quality of every selectable LLM model;
- direct performance parity with Salesforce Agentforce;
- production readiness without an external security and deployment review.

## Next empirical boundary

The next release gate is the supplied live Salesforce org. The ordered test plan is in `LIVE_ORG_TEST_PLAN.md` and begins with read-only OAuth, metadata, and graph synchronization before any mutation or LLM execution is permitted.
