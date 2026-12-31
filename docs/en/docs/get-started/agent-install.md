---
title: Agent installation guide
description: Execution instructions for a Coding Agent to detect the environment, choose an installation path, configure PowerContext, and verify memory.
---

# Agent installation guide

> **Check the target release first.** The plan, apply and backup options below apply only to releases that provide them. For a release with startup migrations, follow the [upgrade guide](../operate/upgrade.md). Review [backup and recovery](../operate/database-backup-recovery.md) before starting if you need rollback.

Execute this guide when the user asks you to install PowerContext. Detect the target environment, ask for decisions that cannot be inferred, then install, configure, and verify the selected path. Ask the user to handle secrets and interactive steps in their own terminal or editor. Use the platform-specific commands for the target environment.

## Rules

1. **Detect before asking**. Do not ask the user for facts you can detect on the system. Ask only for information you cannot safely establish and decisions the user needs to make; group the questions in [step 2](#2-ask-the-user).
2. **Do not handle keys**. Never read, print or copy the contents of key files, such as `~/.codex/auth.json` or the API keys in `.env`; only check whether a file exists. When a key is needed, tell the user which line of which file to fill in, and let the user fill it in.
3. **Confirm before changing things**. Back up an existing configuration file and say what you will change before modifying it. Ask before registering a background service.
4. **Check every step and stop on failure**. Verify each step against its "Check". When something fails, stop and report the command and its output to the user. Do not work around the failure another way.
5. **Only the acceptance check counts**. A running service or a passing `doctor` only shows that installation and connections work, not that memory works. Do not tell the user the installation is complete before [step 4](#4-acceptance-check) passes.

## 1. Detect the environment

First distinguish the Agent's environment from the environment that will run the Server and Gateway. Use Bash below on Linux, macOS, or inside WSL2, and PowerShell on native Windows. Do not run Bash templates in PowerShell. Record the results without asking the user for facts you can detect. Missing commands or credential files are environment findings, not failed installation steps:

```bash
uname -s; uname -m
getconf GNU_LIBC_VERSION 2>/dev/null || sw_vers -productVersion 2>/dev/null
for agent in codex agy opencode claude zcode kimi mcode pi openclaw hermes dsh; do command -v "$agent" >/dev/null && echo "agent: $agent"; done
pc_codex_home="${CODEX_HOME:-$HOME/.codex}"
test -f "$pc_codex_home/auth.json" && echo "codex credentials file: present"
command -v powercontext >/dev/null && powercontext --version
```

```powershell
[System.Environment]::OSVersion.VersionString
$env:PROCESSOR_ARCHITECTURE
foreach ($agentCommand in @("codex", "agy", "opencode", "claude", "zcode", "kimi", "mcode", "pi", "openclaw", "hermes", "dsh")) {
    if (Get-Command $agentCommand -ErrorAction SilentlyContinue) { "agent: $agentCommand" }
}
$pcCodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME ".codex" }
if (Test-Path -LiteralPath (Join-Path $pcCodexHome "auth.json") -PathType Leaf) { "codex credentials file: present" }
if (Get-Command powercontext -ErrorAction SilentlyContinue) { powercontext --version }
```

From the results, decide:

- **Where the Gateway can run:** native packages cover Linux x86_64 or arm64 with glibc 2.28 or later, and macOS 15 or later on Intel or Apple Silicon. Native Windows and musl systems such as Alpine cannot run these packages. For local Gateway deployment on Windows, follow the [WSL2 instructions](../operate/install-gateway.md#windows), running Core and the provider CLI in that Linux environment; distribution CI does not cover WSL2 host integration. A compatible Windows client can instead connect to a remote Gateway: follow its host guide for the URL, key, and protocol requirements. Without a Gateway, use the [plugin path](#3b-plugin-path).
- **Installed Agents:** use detected commands as suggestions in step 2. Honor the user's named host even when its CLI is absent from `PATH`: it may be a desktop app, use a custom launcher, or run on another machine. An absent command does not mean the host is unsupported. Ask only for the target or launcher you cannot establish from the environment.
- **Codex credentials:** use `CODEX_HOME`, falling back to the current environment's user home plus `.codex`. A present `auth.json` only establishes that a credential file exists, not that a subscription is usable. Codex can also use the OS credential store, so a missing file does not prove it is signed out. The subscription path below requires file credentials accessible to Core and the Gateway. Ask the user to confirm ChatGPT login with `codex login status` in that environment's own terminal and report only the authentication mode and success, not the raw output. Do not read or copy the credential file or change its storage mode automatically. A file on the Windows client does not establish credentials for WSL2 or a remote Gateway. See [Codex credential storage](https://learn.chatgpt.com/docs/auth#credential-storage).
- **Default storage:** use embedded seekdb for new local deployments. Current `pylibseekdb` wheels support Linux x86_64 or arm64 with glibc 2.28 or later, and macOS 15 or later on Intel or Apple Silicon; they must also match the Server's Python runtime. Use SQLite on native Windows, musl systems, older systems, or other environments without a compatible wheel, and explain the reason to the user. Assess WSL2 as its Linux environment, not its Windows host. Network, index, or download failures do not establish an unsupported platform and must not trigger an automatic fallback to SQLite.
- **Existing installation:** when PowerContext is already installed, tell the user the version and ask whether to upgrade or keep it before continuing. Preserve its storage backend, data location, and database name; the default applies only to new deployments, and changing backends does not migrate data. When the user's Agent already has the PowerContext plugin, note it for step 3a.

Use the host's installation guide and setup target below. Command names and setup targets can differ:

| Host and installation guide | CLI command | PowerContext setup target |
| --- | --- | --- |
| [Codex](../integrations/codex.md) | `codex` | `codex` |
| [Antigravity](../integrations/antigravity.md) | `agy`, or the supported desktop app | `antigravity` |
| [Claude Code](../integrations/claude-code.md) | `claude` | `claude-code` |
| [DeepSeek Harness](../integrations/dsh.md) | `dsh` | `dsh` |
| [Hermes](../integrations/hermes.md) | `hermes` | `hermes` |
| [Kimi Code](../integrations/kimi-code.md) | `kimi` | `kimi-code` |
| [MiniMax Code](../integrations/minimax.md) | `mcode` | `minimax` |
| [OpenClaw](../integrations/openclaw.md) | `openclaw` | `openclaw` |
| [OpenCode](../integrations/opencode.md) | `opencode` | `opencode` |
| [Pi Coding Agent](../integrations/pi.md) | `pi` | `pi` |
| [WorkBuddy](../integrations/workbuddy.md) | Desktop app; no CLI required | `workbuddy` |
| [ZCode](../integrations/zcode.md) | `zcode`, or the supported desktop app | `zcode` |

Kimi Code and MiniMax Code are experimental; follow their guides for version and connection limits. MiniMax has a native plugin, including a marketplace installation path, and does not automatically capture every conversation.

For other hosts, check the [portable Agent Plugin / VS Code guide](../integrations/agent-plugin.md) and the host's native MCP support. [Cindy](../integrations/cindy.md) has a separate experimental connection guide. These paths have no native `setup` target; do not invent one or reject them because they are absent from the table. An external community integration such as [Magpie](https://powercontext.oceanbase.io/en/blog/magpie-gateway-powercontext-memory/) has its own version requirements and verification scope.

## 2. Ask the user

Ask these questions at once, and state the default for each:

1. **Use it only on this computer, or deploy it for a team**? Default: only on this computer. For a team deployment, go to [step 3c](#3c-team-deployment) and skip the remaining questions.
2. **Which Agent should it connect to**? Use the user's named host, or offer the detected Agents and the desktop/other-host paths from step 1. Choose the path from this table:

   | Condition | Path |
   | --- | --- |
   | The Agent is Codex or OpenCode 1 (`opencode --version` prints 1.x), the target environment can run the Gateway, and Codex ChatGPT login and file credentials are confirmed there | Recommend the [Gateway path](#3a-gateway-path) |
   | Another Agent or configuration | Follow the host's [integration guide](../integrations/index.md); for native plugin installation, use the [plugin path](#3b-plugin-path) |

   This page's Gateway quick-start configures Codex and OpenCode 1 with a Codex subscription. OpenCode 2 takes the plugin path: its Gateway setup has not been verified, and the plugin runs in OpenCode 2's background service, which does not read the variables the OpenCode launch script exports. The Gateway accepts both OpenAI Responses and Chat Completions requests; these two hosts are not its full client list. For other setups, follow [Gateway deployment](../operate/deploy-server.md#gateway-context-injection) and the host-specific instructions, including [DeepSeek Harness](../integrations/dsh.md#leave-prompt-time-context-to-the-gateway) and [Pi](../integrations/pi.md#leave-prompt-time-context-to-the-gateway). Conversation identity, context injection and capture depend on the host, protocol and Core configuration.

   When you recommend the Gateway path, explain the trade-off and let the user decide:
   - **Benefits:** the Gateway adds cost guidance to model requests, captures completed user turns, and can reuse the Agent's cached prefix for memory generation. In this quick-start, memory generation uses the Codex subscription, so no separate generation API is needed.
   - **Costs:** the Gateway is one more long-running process. This example sends all projects to one default Scope; other deployments can select a Scope per request. Installed plugin tools remain available, with their own Scope binding as described below. Generation with a subscription does not support Topic Memory or Dream, and generation requests count against the subscription's usage limits.
3. **Which model generates memory**? The Gateway path uses the Codex subscription; do not ask. On the plugin path, the user can configure a model API (protocol, address, model name and API key), or choose basic memory, which generates no memory automatically and supports only explicit saves and searches.
4. **Which embedding model**? Subscriptions do not include an embedding model, so a separate API is needed.
   - When the user has an OpenAI-compatible embedding API, ask for the model name and output dimension, for example OpenAI's `text-embedding-3-small` with dimension 1536.
   - When the user does not want one, state the consequence: only full-text search remains, and longer prompts often recall nothing. Continue after the user confirms.

## 3a. Gateway path

These Bash steps deploy a local Gateway on Linux or macOS, including Linux inside WSL2. `<HOME>` is the absolute user home in that environment; `<CODEX_HOME>` is the absolute Codex state directory resolved in step 1. `<model>` is a model the Codex subscription can use. Read the top-level `model` from `<CODEX_HOME>/config.toml`; ask the user when the file or key is missing. For an existing remote Gateway, follow the host guide instead of installing locally or choosing credentials from the client machine.

### Install

```bash
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash -s -- --gateway
```

Run the `export PATH=...` command that the installer prints at the end.

### Install seekdb dependencies

For a new seekdb deployment, complete this step after the base installer and before running the configuration wizard or starting the Server. The plugin and single-host team paths use this step too. Skip it for SQLite or OceanBase.

Read `powercontext --version` and keep that PowerContext version. **For PowerContext 1.6.1**, explicitly install the verified binding:

```bash
uv tool install --force --with "pylibseekdb==1.4.0.post2" "powercontext[cli,server,seekdb]==1.6.1"
```

The published 1.6.1 extra allows `pylibseekdb>=1.4.0.post2,<2`, which can select the failing 1.4.1.post2 combination reported in [#2985](https://github.com/oceanbase/powercontext/issues/2985). Keep `--with` for 1.6.1; fixes or pins on `master` do not change its published package. Install the binding before opening the 1.6.1 wizard so that it reuses the installed dependency.

**For other PowerContext releases**, first check that release's compatibility guidance. Use the command below only when its published dependency constraints select a supported binding; a broad extra range alone does not establish compatibility. If needed, add `--with "pylibseekdb==<binding-version>"` using an exact version verified for that release. If no compatible combination is established, stop and investigate. Replace `<version>` with the exact installed PowerContext version; do not change it just to use the 1.6.1 example:

```bash
uv tool install --force "powercontext[cli,server,seekdb]==<version>"
```

If dependency installation fails, stop and report the cause as required by the rules above. Preserve existing deployments' storage and binding compatibility: do not downgrade the binding and open a directory created by 1.4.1 with 1.4.0. Follow [database migrations](../operate/database-migrations.md) for an intentional engine change.

**Check:** `powercontext --version` is unchanged. When the Gateway is installed, `pc-gateway --version` reports the same release.

### When the plugin is already installed

On the Gateway path, the Gateway owns each turn's context and capture. Keep the plugin installed, but turn off its prompt-time recall and capture to avoid duplicate handling; the launch scripts below set both. Tell the user first:

- The plugin's tools remain available through their configured Server connection and use the Scope the plugin binds. The Gateway selects its Scope from `X-PowerContext-Scope-ID`, or `PC_GATEWAY_DEFAULT_SCOPE` when the header is absent. Align these settings if the plugin and Gateway should use the same memories; see [Gateway request Scope](../operate/deploy-server.md#gateway-request-scope). The OpenCode launch script below aligns them for OpenCode.
- Codex: existing threads can continue. The Gateway omits complete, recognizable plugin prepared-context blocks from retained developer messages before forwarding the history. See the [Codex guide](../integrations/codex.md#leave-prompt-time-context-to-the-gateway).
- OpenCode: existing sessions can continue, including sessions with a complete, successful `pc_prepare_context` result. The Gateway replaces that result with an omission marker and keeps the tool call ID. See the [OpenCode guide](../integrations/opencode.md#leave-prompt-time-context-to-the-gateway).

Malformed or unrecognized context still goes through Core's normal admission checks.

### Configure and start the Server

```bash
mkdir -p "$HOME/powercontext"
```

Write the following to `<HOME>/powercontext/.env`, replace the values in angle brackets, then run `chmod 600 "$HOME/powercontext/.env"`:

```dotenv
POWERCONTEXT_SERVER_HTTP_PORT=17429
POWERCONTEXT_SERVER_DATABASE_KIND=seekdb
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-codex:<model>
CODEX_HOME='<CODEX_HOME>'
POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{"mode":"disabled","targets":{"approved-codex":{"endpoint":"https://chatgpt.com/backend-api/codex/responses","model":"<model>","protocol":"openai-responses","allow_streaming":true}}}'
POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL=http://127.0.0.1:8787
POWERCONTEXT_SERVER_RUNTIME_MEMORY_SCHEDULE_SECONDS=60
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL=openai:<embedding-model>
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID=<embedding-model>-<dimension>
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION=<dimension>
OPENAI_API_KEY=
```

- When the platform does not support seekdb, change `POWERCONTEXT_SERVER_DATABASE_KIND` to `sqlite`. seekdb uses the `seekdb` subdirectory of the user data directory; SQLite uses the default persistent database path. Preserve existing deployments' configuration. seekdb does not accept `POWERCONTEXT_SERVER_DATABASE_URL`; a new seekdb deployment must not retain that variable in either its environment file or the Server process environment.
- Without an embedding model, delete the last four lines. For an embedding API other than OpenAI, rewrite the embedding lines as described in [Configure models](configure-models.md).
- Leave the `OPENAI_API_KEY=` line empty and ask the user to fill it in with an editor. Continue after the user confirms.
- Wrap the JSON value in single quotes; otherwise configuration parsing strips its double quotes.
- Inference protection must stay `disabled` with the `approved-codex` target. Codex subscription requests carry no output limit, and enabled protection withholds them.

Validate the configuration and register the personal service. The service starts at login: a systemd user service on Linux, a LaunchAgent on macOS.

```bash
cd "$HOME/powercontext"
powercontext config validate --env-file .env
powercontext service install --env-file .env
powercontext service status
export POWERCONTEXT_CLIENT_SERVER_URL=http://127.0.0.1:17429
powercontext ready
powercontext scope create --title personal --summary "Personal coding context"
```

The last command prints a line such as `scp_... personal (version 1)`. The leading `scp_...` is the Scope ID, written `<scope_id>` below.

**Check:** `service status` shows `server liveness: live`. In `ready`, `database`, `inference.generation` and `runtime` are `ready`, and so is `inference.embedding` when an embedding model is configured.

### Configure the Gateway

Write the following to `<HOME>/powercontext/gateway.env`:

```dotenv
PC_GATEWAY_CORE_BASE=http://127.0.0.1:17429
PC_GATEWAY_DEFAULT_SCOPE=<scope_id>
PC_GATEWAY_INJECTION=on
PC_GATEWAY_SEDIMENT=on
PC_GATEWAY_SUBSCRIPTION=codex
PC_GATEWAY_SUBSCRIPTION_CREDENTIALS='<CODEX_HOME>/auth.json'
PC_GATEWAY_UPSTREAM_PROFILE=approved-codex
```

The Gateway connects to the Server over HTTP, so it injects context only with `PC_GATEWAY_INJECTION=on`.

Create the launch script `<HOME>/powercontext/run-gateway.sh` and run `chmod 755` on it. It starts the Gateway after the Server is ready:

```sh
#!/bin/sh
set -a
. "$HOME/powercontext/gateway.env"
set +a
until curl -sf http://127.0.0.1:17429/health/ready >/dev/null; do sleep 2; done
exec "<absolute path of pc-gateway>" >>"$HOME/powercontext/gateway.log" 2>&1
```

Get the absolute path with `command -v pc-gateway`.

### Start the Gateway automatically

`powercontext service` manages only the Server, so register the Gateway separately. After the user agrees:

**Linux:** create `~/.config/systemd/user/powercontext-gateway.service`:

```ini
[Unit]
Description=PowerContext Gateway

[Service]
ExecStart=/bin/sh <HOME>/powercontext/run-gateway.sh
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now powercontext-gateway.service
```

**macOS:** create `~/Library/LaunchAgents/io.oceanbase.powercontext.gateway.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>io.oceanbase.powercontext.gateway</string>
  <key>ProgramArguments</key>
  <array><string>/bin/sh</string><string><HOME>/powercontext/run-gateway.sh</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict>
</plist>
```

```bash
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/io.oceanbase.powercontext.gateway.plist
```

**Check:** `curl -s http://127.0.0.1:8787/healthz` responds. On failure, read `<HOME>/powercontext/gateway.log`.

### Connect Codex

Write the following to `<CODEX_HOME>/powercontext-gateway.config.toml`. It is a separate file and leaves the user's existing Codex configuration unchanged:

```toml
model = "<model>"
model_provider = "powercontext-gateway"

[model_providers.powercontext-gateway]
name = "PowerContext gateway"
base_url = "http://127.0.0.1:8787/gateway/v1"
wire_api = "responses"
env_key = "PC_GATEWAY_KEY"
```

After the user agrees, create the launch script `~/.local/bin/codex-pc` and run `chmod 755` on it:

```sh
#!/bin/sh
# Codex through the PowerContext gateway; the gateway owns prompt-time context.
export CODEX_HOME='<CODEX_HOME>'
export PC_GATEWAY_KEY=local
export POWERCONTEXT_CODEX_PROMPT_RECALL=false
export POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false
exec codex --profile powercontext-gateway "$@"
```

The Gateway listens only on this machine, so `PC_GATEWAY_KEY` can be any value, but it must be set. The last two settings matter only when the plugin is installed and are harmless otherwise.

### Connect OpenCode

This section applies to OpenCode 1 only. OpenCode 2 configures providers differently, and it runs the plugin in its background service, which keeps the environment it started with, so the settings the launch script below exports never reach the plugin. For OpenCode 2, use the [plugin path](#3b-plugin-path).

This Codex subscription example uses `@ai-sdk/openai` and the Responses API. For Chat Completions providers, `@ai-sdk/openai-compatible` streams can also be captured with `PC_GATEWAY_SEDIMENT=on` when a non-enforcing Core allows a terminal assistant response; an enforcing Core withholds streamed Chat responses. See the [OpenCode Gateway guide](../integrations/opencode.md#leave-prompt-time-context-to-the-gateway) for the protocol requirements.

Write the following to `<HOME>/powercontext/opencode-gateway.json`:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "powercontext-gateway": {
      "npm": "@ai-sdk/openai",
      "name": "PowerContext gateway",
      "options": { "baseURL": "http://127.0.0.1:8787/gateway/v1", "apiKey": "local" },
      "models": { "<model>": {} }
    }
  },
  "model": "powercontext-gateway/<model>"
}
```

After the user agrees, create the launch script `~/.local/bin/opencode-pc` and run `chmod 755` on it:

```sh
#!/bin/sh
# OpenCode through the PowerContext gateway; the gateway owns prompt-time context.
export OPENCODE_CONFIG="$HOME/powercontext/opencode-gateway.json"
export POWERCONTEXT_OPENCODE_PROMPT_RECALL=false
export POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false
export POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER=powercontext-gateway
export POWERCONTEXT_OPENCODE_SCOPE_ID=<scope_id>
export POWERCONTEXT_OPENCODE_BASE_URL=http://127.0.0.1:17429
exec opencode "$@"
```

Replace `<scope_id>` with the Scope ID created above. The `POWERCONTEXT_OPENCODE_*` settings matter only when the plugin is installed.

With `POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER`, the plugin sends each Session's Scope to the Gateway in the `X-PowerContext-Scope-ID` header, and the Gateway prepares and captures each turn in that Scope. `POWERCONTEXT_OPENCODE_SCOPE_ID` makes that Scope `<scope_id>`, the Gateway's `PC_GATEWAY_DEFAULT_SCOPE`, for every Session, so OpenCode's turns stay in the Scope that the acceptance check below searches, and the plugin's `pc_*` tools use the same Scope. Without it, each Session would use the Scope the plugin resolves for it: its Session or workspace binding, or the Server's default Scope. The explicit Scope takes precedence over Session and workspace bindings, so sessions started before the Gateway also use `<scope_id>` when they continue through `opencode-pc`. `POWERCONTEXT_OPENCODE_BASE_URL` points the plugin at the Server configured above, where `<scope_id>` exists. See [Leave prompt-time context to the gateway](../integrations/opencode.md#leave-prompt-time-context-to-the-gateway).

## 3b. Plugin path

Use this for other Agents, or when the Gateway is not used. Follow the [manual installation steps](https://powercontext.oceanbase.io/en/llms.mdx/docs/get-started/quickstart/content.md#install-manually), without returning to the Agent installation option, with these notes:

- Use the macOS/Linux or Windows installer from those steps, matching the target operating system and shell.
- For a new seekdb deployment, [install seekdb dependencies](#install-seekdb-dependencies) after the base installer and **before** `powercontext config init`. PowerContext 1.6.1 must use the command with `--with "pylibseekdb==1.4.0.post2"`; do not rely on its wizard to select the binding.
- **The setup wizard is interactive, and an Agent cannot operate it**. Ask the user to run `powercontext config init --language en --output .env` in their own terminal. In Claude Code and Codex, the user can type `! powercontext config init --language en --output .env` to run it directly. For a new deployment, explicitly tell the user to choose **seekdb** for storage and reuse the dependency installed above; do not simply accept the wizard's SQLite default. If it still asks to install a missing dependency, stop and check that the wizard is running the same PowerContext installation. Choose SQLite only when step 1 or the wizard confirms that the platform has no compatible seekdb wheel; stop and investigate installation or download failures. Preserve existing deployments' storage configuration. Choose "Only on this machine" for the usage scenario, and full memory capabilities or basic memory according to question 3.
- In the Agent connection step, choose the host only if the wizard offers it. For MiniMax, Kimi Code, ZCode, or another host without a connection-file option, choose **Finish Agent configuration**, confirm continuing without generated Agent configuration, and save the Server configuration. A missing wizard option does not mean a missing integration.
- The Quickstart registers the personal service with `powercontext service install`, so the Server starts at login.
- After the Server is ready, follow the selected host's guide in step 1 to install, configure, and diagnose its connection. Use the setup target in the table and the same release tag or checkout as the Server. Preserve the host-specific URL, authentication, Scope binding, and restart steps; do not mechanically replace `codex` in every Quickstart command.
- MiniMax uses `setup minimax` and `doctor minimax`, or its documented marketplace path. Honor its data directory and launcher requirements, and retain the private MCP connection when required by the tested official CLI path. Kimi Code requires an existing Scope selection on first setup and a raw `POWERCONTEXT_KIMI_TOKEN` for an authenticated Server; follow its guide rather than copying another host's Bearer configuration. ZCode persists its endpoint through setup.
- For the portable Agent Plugin, native MCP, or Cindy, complete the Server steps and load/configure the connection through the host's guide. There is no `setup agent-plugin` or `setup cindy` command.

**Check:** the host can call a PowerContext tool against the intended Server and Scope. A successful setup or `doctor` is not this host invocation check. Continue with the matching acceptance path in step 4.

## 3c. Team deployment

Use this when an administrator deploys PowerContext for a team, including a first test environment. This step deploys on the current Linux host. Deploying in Kubernetes or Docker requires building your own image; ask the administrator to read [Deploy the Server](../operate/deploy-server.md) and [Deploy on Kubernetes](../operate/kubernetes.md), then stop.

### Confirm with the administrator

Ask these questions at once, and state the defaults:

1. **How do members reach it?**
   - **Reverse proxy or SSH forwarding** (default): the Server listens only on this machine. The administrator's existing Nginx, Caddy or similar provides HTTPS, or members use SSH port forwarding. The Server can be registered as a personal service and start automatically.
   - **Listen on a network address:** for a test environment on an internal network. Members use `http://<host address>:17429`, without HTTPS.
2. **Enable authentication**? Default: yes.
   - With authentication, the Server generates one token and every member shares that one identity, with the same permissions and visibility. Distinguishing users requires injecting an Authentication Provider in the deployment.
   - Without authentication is suitable only for a test environment on a trusted network. When authentication is enabled later, data written before then has no owner and cannot be modified until the administrator backfills it as described in [Migrate data written before enforcement](../operate/deploy-server.md#migrate-data-written-before-enforcement).
3. **Which storage**? Default for a new single-host trial: embedded seekdb, or SQLite when the platform does not support it, with one Server process in `all` mode and data on this host. Preserve existing deployments' storage configuration. For multiple replicas or separate API/background processes, use OceanBase. Confirm the existing MySQL-compatible user tenant and database; ask the administrator to fill the connection URL directly into the private configuration file, not into the conversation.
4. **Which generation and embedding models**? A team deployment uses model APIs, not a personal subscription. Ask for each provider, base URL (optional for OpenAI), and model name, and for the embedding model's dimension.
5. **Which features**? Explain each row of this table and let the administrator decide:

| Feature | Default | When to enable | Requirements and costs |
| --- | --- | --- | --- |
| Gateway | Not deployed | Members' Agents can send compatible Responses or Chat Completions requests, and you want automatic capture, context injection and token savings | Members point their model address at the Gateway. This example uses Responses, one shared Gateway key and one default Scope. Clients can select another Scope with `X-PowerContext-Scope-ID`, subject to the Gateway's Core credentials and access rules. For this example, ask for the upstream model's Responses address and model name |
| Context injection | On with the Gateway | You want the Gateway to add relevant memory to each turn automatically | Disable the plugin's prompt-time recall when the Gateway owns context. Complete, recognizable plugin context in supported history positions is omitted; other unbound context can still be rejected by Core |
| Capture | On with the Gateway | You want completed user turns to become Sources | Captures completed turns, including tool calls and their output, but excludes injected context and provider reasoning ciphertext. Blocked or degraded requests are not captured |
| Cost guidance (Steering) | On | You want the model to avoid repeated reads and calls | Applies to both Responses and Chat Completions. It can be replaced with the team's own instruction file of up to 4096 bytes |
| Prefix extraction | On with the Gateway | You want memory generation to reuse the prefix the Agent has already cached, so less input is paid for twice | Requires capture, with the Gateway and the Server on the same host. Extraction requests go to the Gateway's upstream account and are billed; when reuse is not cheaper, normal generation is used. See [Memory extraction over the cached prefix](../operate/deploy-server.md#memory-extraction-over-the-cached-prefix) |
| One-pass memory processing | Used with prefix extraction | You want extraction, reconciliation and re-checks done in one conversation | When off, candidates are processed one at a time. Over the prefix, the existing memories being compared are also sent to the Gateway's upstream model and account |
| Inference protection | `disabled` | You need privacy and compliance checks before and after every model call | In `enforcing` mode, requests without an output limit are withheld. Codex sends no output limit, so every Codex request through the Gateway is withheld. See [Inference privacy protection](../operate/inference-protection.md) |

### Install

With the Gateway:

```bash
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash -s -- --gateway
```

Without the Gateway, drop `-s -- --gateway`. Run the `export PATH=...` command that the installer prints at the end.

For a new embedded seekdb deployment, [install seekdb dependencies](#install-seekdb-dependencies) before configuring the Server. PowerContext 1.6.1 must use the command with `--with "pylibseekdb==1.4.0.post2"`. Skip this for SQLite or OceanBase. Stop and report any dependency installation failure rather than automatically switching to SQLite. When the Gateway is deployed, recheck that `powercontext --version` and `pc-gateway --version` match.

### Write the Server configuration

```bash
mkdir -p "$HOME/powercontext"
```

Write this base configuration to `<HOME>/powercontext/.env`, append each group the administrator chose, then run `chmod 600 "$HOME/powercontext/.env"`:

```dotenv
POWERCONTEXT_SERVER_HTTP_PORT=17429
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:<generation-model>
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL=openai:<embedding-model>
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID=<embedding-model>-<dimension>
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION=<dimension>
POWERCONTEXT_SERVER_RUNTIME_MEMORY_SCHEDULE_SECONDS=60
POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_SCHEDULE_SECONDS=300
POWERCONTEXT_SERVER_RUNTIME_EXPERIENCE_SCHEDULE_SECONDS=900
OPENAI_API_KEY=
```

- For another OpenAI-compatible service, add `POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL` and `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BASE_URL`. For a different protocol, rewrite the lines as described in [Configure models](configure-models.md).
- Leave `OPENAI_API_KEY=` empty and ask the administrator to fill it in. Continue after the administrator confirms.

**For a new embedded seekdb deployment,** append this block, replacing `<HOME>` with the absolute home directory:

```dotenv
POWERCONTEXT_SERVER_DATABASE_KIND=seekdb
POWERCONTEXT_SERVER_DATABASE_PATH=<HOME>/powercontext/seekdb
```

The instance is stored beside the configuration in `<HOME>/powercontext/seekdb`, with the default database name `powercontext`, accessed by one Server process in `all` mode. seekdb does not accept a SQLAlchemy URL; neither the environment file nor the Server process environment may retain `POWERCONTEXT_SERVER_DATABASE_URL`. For an existing deployment, preserve its instance path and database name rather than replacing them with this example; see [Use embedded seekDB](install-and-run.md#use-embedded-seekdb).

**For a new SQLite deployment on a platform without seekdb support,** append this block instead. Replace `<HOME>` with the absolute home directory, keeping the resulting four slashes before an absolute Unix path:

```dotenv
POWERCONTEXT_SERVER_DATABASE_KIND=sqlite
POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///<HOME>/powercontext/powercontext.db
```

This explicitly keeps the database beside the configuration in `<HOME>/powercontext/powercontext.db`. Without an explicit URL, Linux normally uses `~/.local/share/powercontext/powercontext.db`, subject to `XDG_DATA_HOME`; the configuration directory alone does not change that default. For an existing deployment, retain its current resolved database path, including when it uses the default; do not replace it with this new-deployment example. Changing the path requires an intentional migration with backup and validated readback. Keep this deployment on one host with one Server process in `all` mode. Follow [Protect and back up data](../operate/deploy-server.md) before copying or replacing an existing database; stop writers before a file backup.

**For OceanBase,** append this block instead:

```dotenv
POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase
POWERCONTEXT_SERVER_DATABASE_URL=
```

Ask the administrator to fill the URL privately, for example `mysql+aoceanbase://user%40tenant:encoded-password@host:2881/powercontext?charset=utf8mb4`. Percent-encode reserved characters in the username and password, use the actual tenant endpoint and port, and select the database in the URL path. Do not use the `sys` tenant or fall back to SQLite if the connection fails. The database must already exist; PowerContext does not provision the instance, tenant, or account. Follow [Use OceanBase](install-and-run.md#use-oceanbase) for provisioning and account privileges, and grant the maintenance operator the identity-inspection access described in [database migrations](../operate/database-migrations.md).

Use only the selected storage block. When updating an existing file, replace its storage settings rather than appending duplicate keys. Keep the completed `.env` private.

**When listening on a network address,** append:

```dotenv
POWERCONTEXT_SERVER_HTTP_HOST=0.0.0.0
```

Without authentication, also append `POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK=true`.

**With authentication,** append `POWERCONTEXT_SERVER_ACCESS_MODE=enforced`, and generate the token straight into the file with the command below. Do not show the token; tell the administrator that it is stored as `POWERCONTEXT_SERVER_AUTH_TOKEN` in `.env`:

```bash
printf 'POWERCONTEXT_SERVER_AUTH_TOKEN=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> "$HOME/powercontext/.env"
```

**With the Gateway,** append the following. `<upstream-endpoint>` is the upstream Responses address, such as `https://api.openai.com/v1/responses`, and `<upstream-model>` is the model members use. Set the inference protection mode the administrator chose, and wrap the JSON value in single quotes:

```dotenv
POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{"mode":"disabled","targets":{"team-upstream":{"endpoint":"<upstream-endpoint>","model":"<upstream-model>","protocol":"openai-responses","allow_streaming":true}}}'
```

With prefix extraction, also append:

```dotenv
POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL=http://127.0.0.1:8787
```

Without one-pass, append `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PROCESSING_MODE=per_candidate`.

**Check:** `powercontext config validate --env-file "$HOME/powercontext/.env"` passes.

### Initialize OceanBase before starting the Server

For a release supporting [startup migration](../operate/upgrade.md), provision the selected OceanBase database and check [account privileges](install-and-run.md#use-oceanbase). For an empty database, skip the manual commands below and [start the Server](#start-the-server). For an existing database, follow the upgrade guide first.

**Earlier releases only.** Skip this section for a new embedded seekdb or SQLite database; normal Server startup initializes it. For OceanBase, configure the model profiles above before planning maintenance. The following sequence is for a newly provisioned, empty application database. If the selected database already contains data, follow [database migrations](../operate/database-migrations.md) to review compatibility, stop all writers, and choose a verified backup policy before applying anything. Do not treat an existing database as empty or silently switch to `--backup skip`.

Run all maintenance commands on one fixed host with the same durable evidence directory. Keep that directory after initialization and use it for later inspection and maintenance of this database:

```bash
powercontext server db-migrate plan --bundle server \
  --env-file "$HOME/powercontext/.env" --backup auto \
  --evidence-dir "$HOME/powercontext/migration-state" \
  --lock-coordination single-host
```

Review the plan and replace `PLAN_ID` below with its `plan_id`. Confirm that the selected database is the intended empty database and that no Server, Worker, SDK client, or automatic restart can write to it. Run apply in the administrator's terminal and accept its maintenance confirmation only after these conditions hold:

```bash
powercontext server db-migrate apply --bundle server \
  --env-file "$HOME/powercontext/.env" --backup auto \
  --evidence-dir "$HOME/powercontext/migration-state" \
  --lock-coordination single-host --plan-id PLAN_ID

powercontext server db-migrate verify --bundle server \
  --env-file "$HOME/powercontext/.env" \
  --evidence-dir "$HOME/powercontext/migration-state" \
  --lock-coordination single-host
```

Genuinely empty initialization reports backup status `not_required`; a backup failure stops maintenance. **Check:** the final verification reports `state=ready`, `readiness_scope=server`, and `server_ready=true`. Only then continue to Server startup. Creating a database or passing configuration validation alone does not initialize the full Server schema.

### Start the Server

**Reverse proxy or SSH forwarding:** register the personal service, which starts at login:

```bash
cd "$HOME/powercontext"
powercontext service install --env-file .env
powercontext service status
```

**Listen on a network address:** the personal service accepts only loopback addresses, so register the Server separately. After the administrator agrees, create `~/.config/systemd/user/powercontext-server.service`:

```ini
[Unit]
Description=PowerContext Server

[Service]
WorkingDirectory=<HOME>/powercontext
ExecStart=<absolute path of powercontext> server run --env-file <HOME>/powercontext/.env
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now powercontext-server.service
loginctl enable-linger "$USER"
```

`enable-linger` keeps the services running after the administrator logs out. If the command fails, ask the administrator to run it with an account that has permission.

Then check the Server and create the Scope the team uses. With authentication, read the token from `.env` first without showing it:

```bash
export POWERCONTEXT_CLIENT_SERVER_URL=http://127.0.0.1:17429
export POWERCONTEXT_CLIENT_API_TOKEN="$(sed -n 's/^POWERCONTEXT_SERVER_AUTH_TOKEN=//p' "$HOME/powercontext/.env")"
powercontext ready
powercontext scope create --title team --summary "Team context"
```

The last command prints a line such as `scp_... team (version 1)`. The leading `scp_...` is the Scope ID, written `<scope_id>` below.

**Check:** in `ready`, `database`, `inference.generation`, `inference.embedding` and `runtime` are `ready`.

### Configure the Gateway

Skip this section without the Gateway. Write the following to `<HOME>/powercontext/gateway.env`:

```dotenv
PC_GATEWAY_CORE_BASE=http://127.0.0.1:17429
PC_GATEWAY_DEFAULT_SCOPE=<scope_id>
PC_GATEWAY_INJECTION=on
PC_GATEWAY_SEDIMENT=on
PC_GATEWAY_UPSTREAM_PROFILE=team-upstream
PC_GATEWAY_UPSTREAM_URL_RESPONSES=<upstream-endpoint>
PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES=
```

- Leave `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES=` empty and ask the administrator to fill in the upstream API key. Start the Gateway only after the administrator confirms.
- To turn injection off, use `PC_GATEWAY_INJECTION=off`; to turn capture off, delete `PC_GATEWAY_SEDIMENT=on`. To turn Steering off, append `PC_GATEWAY_STEERING=off`; for team instructions, append `PC_GATEWAY_STEERING_FILE=<file path>`. To turn prefix extraction off, append `PC_GATEWAY_PREFIX_EXTRACTION=off`.
- With authentication, the Gateway needs the same token to call the Server. Copy it with the command below, without showing it:

  ```bash
  printf 'PC_GATEWAY_CORE_TOKEN=%s\n' "$(sed -n 's/^POWERCONTEXT_SERVER_AUTH_TOKEN=//p' "$HOME/powercontext/.env")" >> "$HOME/powercontext/gateway.env"
  ```

- Members reach the Gateway through a reverse proxy or the network, so generate the Gateway key they use, without showing it:

  ```bash
  printf 'PC_GATEWAY_API_KEY=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> "$HOME/powercontext/gateway.env"
  ```

- When listening on a network address, also append `PC_GATEWAY_LISTEN=0.0.0.0:8787`.

With prefix extraction enabled, add the Gateway key to the Server callback headers without displaying it, then validate the configuration:

```bash
printf 'POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_HEADERS='"'"'{"Authorization":"Bearer %s"}'"'"'\n' "$(sed -n 's/^PC_GATEWAY_API_KEY=//p' "$HOME/powercontext/gateway.env")" >> "$HOME/powercontext/.env"
powercontext config validate --env-file "$HOME/powercontext/.env"
```

For the personal service used with a reverse proxy or SSH forwarding, reinstall it so the updated environment file is recorded and loaded:

```bash
powercontext service install --env-file "$HOME/powercontext/.env"
powercontext service status
```

For the separately registered systemd service listening on a network address, restart it instead:

```bash
systemctl --user restart powercontext-server.service
```

Run `chmod 600 "$HOME/powercontext/gateway.env"`, then create `run-gateway.sh` and start the Gateway automatically as in [step 3a](#start-the-gateway-automatically).

**Check:** `curl -s http://127.0.0.1:8787/healthz` responds.

### Acceptance check

With the Gateway, simulate a member's Agent with one request that sends a conversation identifier and the Gateway key:

```bash
. "$HOME/powercontext/gateway.env"
curl -s http://127.0.0.1:8787/gateway/v1/responses \
  -H 'Content-Type: application/json' -H "Authorization: Bearer $PC_GATEWAY_API_KEY" \
  -H 'X-PowerContext-Conversation-ID: admin-check-1' \
  -d '{"model":"<upstream-model>","input":"Our team decided that every API response returns times in UTC. Repeat this convention."}'
```

Wait a minute or two, then search the team Scope for the decision:

```bash
curl -s http://127.0.0.1:17429/v1/memory/search -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $POWERCONTEXT_CLIENT_API_TOKEN" \
  -d '{"scope_id":"<scope_id>","query":"API response times UTC","limit":5}'
```

The `hits` in the result include the convention. The model rewrites memories, so check the meaning, not an exact string. Without the Gateway, save a memory explicitly with the `powercontext` CLI or MCP and search for it.

When done, tell the administrator:

- What members need to connect: the Server address, and the token in `.env` when authentication is enabled; with the Gateway, also the Gateway address and `PC_GATEWAY_API_KEY` from `gateway.env`. The addresses depend on the access method: the proxy's public HTTPS address with a reverse proxy, the member's forwarded local address with SSH forwarding, or `http://<host address>:17429` and `http://<host address>:8787/gateway/v1` when listening on a network address. How members connect is up to the administrator and is not covered here.
- For HTTPS, forward the reverse proxy to `127.0.0.1:17429` and `127.0.0.1:8787`.
- `.env` and `gateway.env` contain keys; do not commit them to Git.

## 4. Acceptance check

A team deployment uses the acceptance check in step 3c instead of this section.

Ask the user to start the Agent: on the Gateway path, with `codex-pc` or `opencode-pc` in a new session; on the plugin path, the chosen Agent directly. On the plugin path, Codex and Claude Code must trust the PowerContext hooks in `/hooks` in the first session.

Choose the acceptance path that matches the enabled capabilities:

- **Explicit saves:** use this for basic memory, MiniMax, portable Agent Plugin / MCP, or any connection without enabled automatic capture and generation. Ask the user to select the PowerContext plugin or Skill when the host requires it, then say: "Save this project decision in PowerContext: store all money amounts as integer cents, never as floats. Return the saved reference." Check the actual successful tool result and reference; an assistant's promise to remember is not a saved memory. No background generation wait is needed.
- **Automatic capture and generation:** use this only when the host or Gateway captures input and the Server has generation and scheduling configured. Ask: "Our project decision: store all money amounts as integer cents, never as floats. Repeat this convention." Confirm the input became a Source and wait for processing to produce memory. Check the configured schedule and processing status rather than assuming a fixed wait guarantees success.

For either path:

1. Search the same Scope for the saved decision:

   ```bash
   curl -s http://127.0.0.1:17429/v1/memory/search -H 'Content-Type: application/json' \
     -d '{"scope_id":"<scope_id>","query":"money amounts integer cents","limit":5}'
   ```

   The `hits` in the result include the convention. Generated memories may use different wording; check the meaning, not an exact string. On the plugin path, use the configured Server address and the Scope bound through that host's guide; with authentication, add an `Authorization: Bearer` header to this Server HTTP request. Do not assume that every host reads its Scope or credentials from the shared `.env`.
2. Ask the user to open a **new session** with the same Server and Scope. For explicit saves, select PowerContext if needed and ask: "Use PowerContext to find how money amounts are stored in this project, with the saved reference." Verify the search tool result and reference. For automatic recall, ask "How are money amounts stored in this project?" and verify that the configured recall path supplies the saved convention.
3. On the Gateway path, check prefix extraction separately: look for `atomic_memory.prefixed_extraction` in the logs that `powercontext service status` names. Its presence shows an attempt, not proof of a cache hit. For short turns, the Server can fall back to normal generation because reuse is not cheaper.

After the selected save and fresh-session retrieval checks pass, tell the user which memory behavior was verified, and that:

- On the Gateway path, only Codex or OpenCode started with `codex-pc` or `opencode-pc` goes through PowerContext; plain `codex` and `opencode` are unaffected.
- The configuration is in `<HOME>/powercontext`. `.env` contains keys; do not commit it to Git.
- To use the same memory from other computers later, see [Connect to a remote Server](../operate/connect-remote-server.md).
