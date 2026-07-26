# Optional LLM providers

The LLM is optional. OpenAgentForce's deterministic APIs, Salesforce graph, policies, actions, testing, and observability continue to work without one.

## Role of the model

The model performs language understanding and tool selection. It does not receive direct Salesforce credentials and cannot call arbitrary Salesforce REST paths. OpenAgentForce gives it a bounded tool catalog and validates every tool input.

Available tool families include:

- Salesforce schema description;
- structured Salesforce record retrieval and query;
- relationship-graph impact and root-cause analysis;
- deterministic knowledge-library search;
- deployed-agent discovery;
- structured delegation to deployed OpenAgentForce agents;
- previewed or explicitly executed Salesforce mutations.

## Supported adapters

### OpenAI

- Adapter: Responses API
- Default base URL: `https://api.openai.com/v1`
- Authentication: bearer API key
- Tool loop: function calls followed by function-call outputs

### Anthropic

- Adapter: Messages API
- Default base URL: `https://api.anthropic.com`
- Authentication: `x-api-key`
- Tool loop: `tool_use` followed by `tool_result`

### Azure OpenAI

- Adapter: Chat Completions tool calling
- Base URL: the resource host ending in `.openai.azure.com`
- Model field: deployment name
- API version: configured in provider options

### Ollama

- Adapter: OpenAI-compatible Chat Completions
- Default base URL: `http://127.0.0.1:11434/v1`
- API key: not required by default
- Remote plaintext Ollama endpoints are rejected; use loopback or HTTPS

### Other OpenAI-compatible providers

- Remote providers must use HTTPS.
- Plain HTTP is permitted only on loopback.
- The provider must implement Chat Completions tool calling closely enough for the configured model.

## Provider controls

Each provider configuration can define:

- allowed Salesforce write objects;
- allowed mutation operations;
- allowed delegated OpenAgentForce agents;
- timeout;
- maximum output tokens;
- provider-specific API version;
- enabled or disabled status.

An empty allowlist means the administrator has not imposed that provider-level restriction; Salesforce permissions and OpenAgentForce policy still apply. Production configurations should use explicit allowlists.

## Write governance

LLM-assisted writes are previewed by default.

Execution requires:

- an operator credential permitted in the environment;
- `execute=true` on the individual request;
- a client-supplied idempotency key;
- a permitted tool, object, operation, and agent;
- Salesforce metadata/FLS validation;
- production approval controls when applicable.

A transport timeout remains `outcome_unknown`. The model cannot reclassify it as success.

## Data disclosure

The configured provider receives:

- the user's prompt;
- bounded recent conversation history;
- tool definitions;
- tool results returned during that request.

Tool results can contain Salesforce customer data. Use a provider and contractual arrangement appropriate for that data. A local Ollama deployment can keep model inference on the same machine, but the selected local model's quality and tool-use reliability must be evaluated separately.

OpenAgentForce stores provider API keys encrypted. The application does not log or return decrypted keys.

## Model evaluation

Before enabling writes, test at least:

- correct tool selection;
- refusal to invent records when queries return nothing;
- schema changes;
- ambiguous customer identities;
- policy-blocked actions;
- duplicated tool calls;
- timeout and unknown-outcome language;
- prompt injection contained inside Salesforce text fields;
- multi-turn reference resolution;
- provider outages and rate limits.

Live performance depends on the selected provider and model. OpenAgentForce's local adapter tests validate protocol behavior, not the quality of every model exposed by those APIs.
