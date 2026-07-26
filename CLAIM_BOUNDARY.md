# Claim boundary

## Defensible in v0.5.1

OpenAgentForce v0.5.1 is a working downloadable Salesforce-native platform with:

- secure first-run configuration;
- browser OAuth Authorization Code with PKCE;
- encrypted Salesforce and LLM credentials;
- metadata-driven Salesforce objects and fields;
- REST, Composite, Bulk, and CDC integration contracts;
- Salesforce relationship-graph synchronization;
- deterministic policy, script, action, idempotency, trace, replay, reconciliation, and compensation infrastructure;
- an optional provider-neutral LLM interface using bounded tools;
- deterministic knowledge retrieval and multi-agent delegation;
- preview-by-default LLM-assisted writes.

The complete local test suite and stateful mock Salesforce contracts pass.

## Not yet defensible

The artifact has not yet completed the supplied live-org test plan. It is not evidence of compatibility with every Salesforce edition, object model, managed package, Flow, Apex trigger, validation rule, sharing rule, duplicate rule, record lock, or governor condition.

The provider adapters have not yet been tested with the user's live OpenAI, Anthropic, Azure, Ollama, or other model configuration. Protocol-shaped tests establish adapter behavior, not model intelligence or reliability.

The presence of an optional LLM interface does not establish direct overall parity with Salesforce Agentforce. OpenAgentForce currently lacks voice, native Salesforce channels, Data Cloud integration, Salesforce's packaged action ecosystem, and broad live-org validation.

The bundled Graph Cognitive Fabric Queen checkpoint remains synthetic-trained and `production_calibrated=false`. It can rank possible graph incident origins but cannot independently authorize production writes.

## Correct competitive statement

> With an LLM attached, OpenAgentForce implements an Agentforce-style architecture—Salesforce grounding, tool use, knowledge retrieval, deployed-agent delegation, governed actions, testing, and observability—while retaining provider choice and a deterministic execution boundary. Direct feature and performance parity remains to be measured in a live matched-org benchmark.
