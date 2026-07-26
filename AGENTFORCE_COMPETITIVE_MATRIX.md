# Agentforce competitive matrix

This matrix defines the product target. It is not a claim that v0.5.1 has completed a live head-to-head benchmark against Salesforce Agentforce.

| Capability | OpenAgentForce v0.5.1 | Boundary |
|---|---|---|
| Salesforce object and field grounding | Implemented through live describe metadata | Live-org breadth still requires validation |
| Salesforce CRUD and upsert | Implemented and schema validated | Org automation can still reject requests |
| Composite and Bulk operations | Implemented | Governor and scale behavior requires live testing |
| Change Data Capture | Implemented through Pub/Sub/Avro worker | Live replay and outage behavior require org testing |
| Customer/entity relationship graph | Implemented from Salesforce relationships | Cross-system connectors beyond Salesforce remain separate work |
| Deterministic policies and scripts | Implemented | Builder UX is less mature than Salesforce tooling |
| Typed action runtime | Implemented | Packaged action catalog is much smaller |
| Idempotency and unknown outcomes | Implemented | Provider-specific reconciliation must be configured |
| Agent versioning and deployment | Implemented | Enterprise promotion workflows remain basic |
| Testing Center-style structured tests | Implemented | No LLM-generated test corpus or LLM-as-judge |
| Observability, traces, audit | Implemented | No Salesforce-native observability dashboards |
| Knowledge libraries | Implemented deterministic retrieval | No Data Cloud or native Salesforce Knowledge connector yet |
| Optional natural-language interface | Implemented with provider choice | Live model quality not benchmarked |
| OpenAI, Anthropic, Azure, compatible, local model choice | Implemented | Provider feature variations apply |
| Multi-agent delegation | Implemented through deployed structured agents | No open-ended agent society or autonomous privilege expansion |
| Graph Cognitive Fabric analysis | Implemented, experimental Queen included | Bundled checkpoint is synthetic-trained and uncalibrated |
| Voice | Not implemented | Explicit exclusion |
| Salesforce native channels and UI embedding | Not implemented | Web console and REST/MCP provided |
| Data Cloud grounding | Not implemented | External future integration |
| Marketplace/ecosystem inventory | Not comparable | Salesforce has a structural ecosystem advantage |

## Areas OpenAgentForce is designed to win

- deterministic action authorization;
- explicit idempotency and unknown-outcome state;
- traceable tool execution;
- provider independence;
- local-model option;
- zero mandatory LLM usage;
- graph-native cross-record reasoning;
- source-available downloadable deployment;
- no platform model-consumption charge when operating without a hosted LLM.

## Areas where Agentforce retains the advantage

- native Salesforce administrative experience;
- installed customer base;
- packaged action inventory;
- Data Cloud integration;
- Salesforce channels, service tooling, and ecosystem;
- voice and broad conversational product surface;
- production-scale validation across many Salesforce organizations.

## Validation required for a direct competitive claim

A fair live comparison should use the same Salesforce sandbox, permissions, data, and action catalog. It should measure:

- task completion;
- correct tool and action selection;
- policy adherence;
- unsafe or unauthorized actions;
- trace completeness;
- deterministic replay;
- latency;
- provider/model cost;
- human intervention;
- recovery after schema, validation-rule, and CDC changes.

Until that test is run, the defensible statement is architectural competitiveness, not proven overall superiority or parity.
