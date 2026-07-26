# Salesforce and optional-LLM feature matrix

| Area | v0.5.1 implementation | Validation status |
|---|---|---|
| Interactive authentication | Authorization Code with PKCE, one-time state, encrypted refresh token | Protocol and persistence tested locally; live org pending |
| Server authentication | JWT bearer, refresh token, client credentials, static test token | JWT assertion and token cache tested locally; live org pending |
| API version | Configurable, default `67.0` | Mock contract tested |
| Org discovery | API versions, limits, Global Describe | Stateful mock tested |
| Object metadata | Standard/custom/managed object describe, fields, capabilities, picklists, external IDs, relationships | Stateful mock tested |
| Query | Metadata-validated structured SOQL, Query, QueryAll, pagination | Stateful mock tested |
| Search | Bounded SOSL endpoint | Stateful mock tested |
| Record operations | Get, create, update, delete, external-ID upsert | Stateful mock tested |
| Transaction APIs | Composite, Composite Graph, sObject Collections | Stateful mock tested |
| Bulk ingest | Create job, schema-validated upload, close, status, result CSV | Product API and mock tested |
| Bulk query | Create job, status, paginated result CSV | Product API and mock tested |
| Pub/Sub | gRPC/TLS Subscribe, GetSchema, GetTopic, flow control | Wire/schema logic tested; live stream pending |
| CDC | Avro decode, standard and compound bitmaps, replay cursor, record refresh | Decoder and graph integration tested; live delivery pending |
| Salesforce graph | Record nodes, lookup/master-detail edges, changes, paths, impact radius | Stateful mock tested |
| Deterministic analysis | Recency/path/change-based root-cause ranking | Stateful mock tested |
| Learned analysis | Packaged Queen inference over Salesforce graph | Product-wired; synthetic-trained and uncalibrated |
| Write governance | FLS validation, idempotency, pre-dispatch persistence, unknown outcomes, audit | Product/security tests pass |
| Environment separation | Tenant/environment connector scope and separate graph files | Product/security tests pass |
| First-run experience | One-command launcher, secure initialization, browser setup wizard | Local launcher and routes tested |
| OpenAI | Responses API function-call continuation | Protocol-shaped mock tested; live provider pending |
| Anthropic | Messages API tool-use continuation | Protocol-shaped mock tested; live provider pending |
| Azure OpenAI | Chat Completions tool adapter | Contract implemented; live provider pending |
| Ollama | Loopback OpenAI-compatible tool adapter | URL boundary tested; live model pending |
| Other compatible LLMs | HTTPS OpenAI-compatible tool adapter | Provider-dependent; live model pending |
| LLM Salesforce reads | Describe, get, structured query | Tool and schema boundary tested |
| LLM Salesforce writes | Create/update/upsert/delete preview and governed execution | Preview/execute stateful test passes |
| LLM knowledge | Deterministic library search with evidence checksum | Local test passes |
| LLM multi-agent | Deployed agent discovery and bounded structured delegation | Product path implemented; broader live tests pending |
| Live tenant | Read-only and Heisenberg smoke utilities included | Not executed in build environment |
| Agentforce comparison | Feature matrix and matched-org plan included | No direct head-to-head result yet |
