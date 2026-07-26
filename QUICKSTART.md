# Five-minute local quick start

## 1. Launch

### Windows

```powershell
py -3 launch.py
```

### macOS or Linux

```bash
./start.sh
```

The launcher creates an isolated environment, installs dependencies, creates `.env`, generates signing and encryption keys, starts OpenAgentForce, and opens the setup wizard.

## 2. Paste the generated administrator key

The key is printed by the launcher and stored in:

```text
.cap-admin-key
```

Paste it into Step 1 of the setup wizard and select `sandbox` for initial testing.

## 3. Create a Salesforce External Client App

In Salesforce Setup, create an External Client App that permits:

- OAuth Authorization Code flow;
- PKCE;
- the exact callback shown by the OpenAgentForce setup page;
- `api` and refresh-token access.

Copy the Consumer Key into the wizard. A Consumer Secret is optional only when the Salesforce app configuration permits a public PKCE client.

Complete details are in [SALESFORCE_SETUP.md](SALESFORCE_SETUP.md).

## 4. Connect and synchronize

Select the correct Salesforce login host:

- `https://test.salesforce.com` for sandboxes;
- `https://login.salesforce.com` for production or Developer Edition.

Select **Connect in Salesforce**, authorize the integration user, return to OpenAgentForce, and run **Test connection**.

Start with a bounded graph synchronization:

```text
Account, Contact, Opportunity, Case, Contract, Order, Asset
```

The limit applies independently to each object.

## 5. Use OpenAgentForce without an LLM

Open the operations console at `/` to:

- inspect schemas;
- synchronize object records;
- traverse graph impact;
- run deterministic root-cause analysis;
- execute typed Salesforce actions through the API;
- inspect traces, executions, and audit records.

## 6. Add an optional LLM

In Step 4 choose a provider, model, and optional write/agent allowlists.

The default operating mode is read-only. The setup page can test a prompt such as:

```text
Find the five newest open Cases and summarize what needs attention.
```

To permit a write for one request:

1. select **Permit validated Salesforce writes**;
2. provide a unique idempotency key;
3. use a credential authorized for the selected environment;
4. provide the production approval factor when operating in production.

The language model proposes tool calls. OpenAgentForce validates and executes them.

## 7. Stop and restart

Press `Ctrl+C` in the launcher terminal to stop OpenAgentForce.

Restart later with:

```bash
.venv/bin/openagentforce serve
```

or on Windows:

```powershell
.\.venv\Scripts\openagentforce.exe serve
```

Your encrypted connections, graph, providers, traces, and configuration persist under `data/` and the control-plane database.
