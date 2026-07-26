# Product naming

## OpenAgentForce

**OpenAgentForce** is the Salesforce-native agent product. It supplies governed Salesforce tools, deterministic execution, schema grounding, graph intelligence, testing, deployment, observability, and optional model-provider integration.

OpenAgentForce is a product layer inside the broader **Cognitive Agent Platform**, and its graph-native cognitive engine is the **Graph Cognitive Fabric**.

## Heisenberg

**Heisenberg** is OpenAgentForce's optional natural-language assistant. When an LLM provider is connected, Heisenberg translates user requests into bounded tool calls. Heisenberg cannot bypass Salesforce permissions, OpenAgentForce policy, schema validation, idempotency, environment authorization, or audit.

## Compatibility names

The Python package remains internally organized under `cap` for upgrade compatibility. The `cap` command and `/api/assistant` endpoints remain deprecated aliases. New integrations should use:

- CLI: `openagentforce` or `oaf`
- Assistant API: `/api/heisenberg/*`
- Product name: OpenAgentForce
- Assistant name: Heisenberg
