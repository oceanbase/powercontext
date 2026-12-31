---
title: "RFC 3183: Native Agent Discovery, Status Observation, and One-Click Management in Desktop"
description: "A design proposal for local Agent discovery, version and health observation, isolated verification, self-contained one-click install/upgrade/uninstall, and independent enablement toggles in PowerContext Desktop."
---

- Proposal Name: `desktop_native_agent_discovery`
- Start Date: 2026-12-09
- RFC PR: [oceanbase/powercontext#3183](https://github.com/oceanbase/powercontext/pull/3183)
- Tracking Issue: [oceanbase/powercontext#3152](https://github.com/oceanbase/powercontext/issues/3152)

# Summary

Desktop manages connections between Agents and PowerContext. Local discovery shows what this computer can configure. Verified Server records show which integrations have used memory. The initial release always displays cards for Codex and MiniMax Code. Automation requires a verified default configuration. Users choose another host under **Connect another Agent** to generate its setup prompt. Additional cards follow host and platform qualification.

CLI and Desktop Ops share target resolution, ownership checks and mutation rules where needed. `instance_ref` locates a local operation target. `installation_id` identifies one installation. Attributing an outcome requires a service-verified binding.

Phase 1 covers offline read-only discovery, versions and isolated verification on demand. Phase 2 adds self-contained installation, upgrades, toggling, repair, service changes and supported removal through `preflight` → approval → `apply`. One-click setup in a default directory requires no additional user toolchain. Host credentials never enter the WebView, command arguments, plans or diagnostic exports. Each phase has independent acceptance criteria and requires no new background service.

This document describes design intent; it does not mean the behavior has shipped.

# Motivation

1. **Unfinished core Desktop workflow**: PowerContext Desktop positions itself for ordinary business users (`desktop/PRODUCT.md`), and its primary management screen is **Services & Agents** (`desktop/ui/src/app/ServiceAgentWorkspace.tsx`). Today, `ConnectAgentDialog` (`desktop/ui/src/app/Overview.tsx`) returns an empty list (`[]`) in release builds and exposes a hardcoded `"Codex"` placeholder only in Tauri dev builds. In release builds, users cannot tell which local Agents are installed, whether the PowerContext plugin is installed and enabled, whether a newer plugin version is available, which Server endpoint they target, or whether their setup is healthy.
2. **Authoritative host knowledge already exists in PowerContext**: Host installation, transport resolution, credential validation, removal, and diagnostics are already maintained in `src/powercontext/cli/` (`installation.py`, `native_transport.py`, `authorization.py`, `hosts.py`, and per-host installers) and declared in `integrations/capabilities.toml`. Duplicating parsers across Rust or TypeScript would drift rapidly from `powercontext setup` and `powercontext doctor`.
3. **Current CLI installation has steep friction for desktop users**:
   - **Hard dependency on local `git` and live GitHub access**: `powercontext setup` currently defaults to `git clone` from GitHub. Non-technical users — especially on Windows or in restricted corporate networks — often lack `git` or cannot reliably clone from GitHub.
   - **Shifting plugin runtime toolchains onto end users**: Some host plugins currently expect third-party runtime tools on user `PATH` (for example, `uv run` for Codex hooks/helper and `python3` for Claude Code hooks). A genuine Desktop one-click install must not push manual `uv`, `python3`, or `git` installation onto users; it must be self-contained.
   - **Coupling installation with activation**: Users routinely want to pause PowerContext memory for a specific Agent without uninstalling the plugin and wiping its configuration, which requires separating **Install / Uninstall** actions from an independent **Enable / Disable Switch**.
4. **Real operational hazards in naive probing**:
   - **Sanitized Desktop environment**: Packaged Desktop invokes Ops with `env_clear()` and a minimal system `PATH` (`desktop/src-tauri/src/ops_bridge/trust.rs`), and GUI applications on macOS do not inherit interactive shell `PATH`. Relying solely on `which(<cli>)` misses Agents installed via Homebrew, npm, pnpm, Cargo, or user-local directories.
   - **Third-party MCP hangs and orphan grandchildren**: As documented in [#3085](https://github.com/oceanbase/powercontext/issues/3085), unisolated host CLI probes such as `codex app-server` initialize every enabled third-party MCP server in the user's global configuration, causing >15s timeouts and leaking spawned grandchild processes when only the parent PID is terminated.
   - **Honest separation of facts**: [RFC 1455](1455-desktop-control-center.md) Section 11 requires Desktop to keep declared support (`integrations/capabilities.toml`), installed ownership/configuration, enablement state, and live verification distinct, and forbids Rust from rewriting arbitrary host configs or inferring health by counting files.
   - **Workspace-scoped vs. global Space bindings**: Most workspace-aware hosts do not store a static global `scope_id` locally; they resolve Scopes dynamically on the Server per working directory (`shared:workspace` in PR [#2988](https://github.com/oceanbase/powercontext/pull/2988) or legacy `<host>:workspace`, falling back to the Server default Scope). Desktop must represent this accurately instead of fabricating a single static Space for every Agent.

# Guide-level explanation

## How users experience Services & Agents

On **Services & Agents** or **Home**, Desktop loads local configuration and available records from the current service independently. Render results as they arrive. Local defaults remain visible offline. **Refresh** updates both sources independently. Isolated verification runs only on request or after a change.

### 1. Page layout: Compact top Services area + Flat Agent card grid

To avoid burying Agents inside nested local/remote service accordions or extra tabs that add unnecessary clicks, **Services & Agents** adopts a flat two-tier layout:

- **Top compact Services area**: A concise status bar/strip managing local service start/stop, model configuration, and saved remote services.
- **Agent connections**. From Phase 1, **Services & Agents** always shows one Codex card followed by one MiniMax Code card. The bundled Desktop catalog supplies the cards. Discovery updates their status and actions in place. Keep both cards on no matches, loading, service outages and detection errors. Card presence establishes neither installation nor connection nor platform qualification.
- **Other connections on this service**. For verified integrations that cannot be linked to a local default, show only confirmed outcomes, times and the service name alongside the integration label. Offer no local install or toggle actions. A service record cannot establish that the client runs locally.
- **Independent Workspace Space Binding entry**: Maps `local project folder -> Memory Space` (`shared:workspace`, effective across all Agents) from a clean, dedicated entry point so it does not crowd individual Agent install/toggle flows.
- **Honest stopped-Server presentation**: Stopping the local PowerContext Server marks the **service** status as `Stopped`, while Agents bound to that service retain their truthful installed/enabled state with a calm note that the service is stopped — never misreporting a stopped Server as a broken Agent plugin.

**Other configurations**. For example, a local installation record pointing to `~/…/work-profile` produces “Another MiniMax Code configuration was found. Changes to the default configuration do not apply here.” Show the basis, such as “Local installation record”. Name a client only with verified source metadata. If only the directory is known, show “Managing client unknown”. Label unconfirmed records “Last recorded” without implying a current installation or running process.

- When both locations exist, name the default directory, service and impact before approval. Warn when several clients share that default. Block changes and explain why if writes to shared settings cannot be isolated.
- When an alternate location is the only hint, show “Default configuration not detected” on the corresponding card and list the hint separately. Keep the card even without hints. Users who already have the host can choose **Get setup prompt** directly without selecting it again. **Get the host** opens official installation instructions for [Codex](https://github.com/openai/codex) or [MiniMax Code](https://github.com/MiniMax-AI/minimax-code). Neither action creates a default directory or installs a local plugin.

#### Get a setup prompt from a card or Connect another Agent

1. **From a card**, go directly to its prompt preview and keep the [Codex guide](../docs/integrations/codex.md) or [MiniMax Code guide](../docs/integrations/minimax.md) available. Users of another configuration can also enter through that host’s details or location notice. **Connect another Agent** first lists hosts with a guide and a reviewed template but no permanent card, such as [Claude Code](../docs/integrations/claude-code.md), [OpenClaw](../docs/integrations/openclaw.md) and [OpenCode](../docs/integrations/opencode.md). Generate the prompt only after selection and allow users to go back and change hosts. Generate generic guidance only on explicit selection of **Other MCP-compatible Agent**.
   - Each named template includes the selected host, its official integration guide and host-specific configuration checks. For example, check active plugin settings and hooks for Claude Code, and distinguish project configuration from global plugin registration for OpenCode. The generic template first checks MCP support. On host change rebuild the preview and reset address consent and copy status without carrying prior content forward.
2. Preview and copy the full prompt into the client actually in use. Use trusted templates and allowlisted host names only. Omit the service address by default. Include only the previewed normalized base URL on explicit opt-in and warn that loopback refers to the machine running the client. Never copy credentials, local paths, Space identifiers or raw diagnostics. Authorize in a trusted credential interface.
3. Ask the target Agent to inspect the active host configuration, existing integration, intended service and shared write impact read-only first. `CODEX_HOME`, `--minimax-data-dir`, shell state and the working directory are hints only. Stop and explain what needs confirmation if host evidence is missing, permissions are insufficient, the target is ambiguous or writes cannot be isolated. Only after the user sees and approves the plan may a supported installer revalidate and apply it. A prompt alone cannot guarantee correct targeting.
4. The user verifies a save and a lookup across sessions. Copying shows only “Copied”. It never invokes Ops, starts installation or marks success. Desktop relies on actual evidence even when an Agent reports a successful install.

Example generic prompt

> Help the Agent running this session connect to PowerContext. First check whether this client supports MCP, then inspect the active configuration directory, existing connection and target service without writing anything. Do not guess the default directory. Stop and explain if unsupported, uncertain about the target or likely to affect another configuration. Follow the official guide, list changes and their impact, and wait for my approval before using supported tools. Never request or print secrets. Explain how to verify a memory save and lookup across sessions.

### 2. Agent cards show what happened with memory

The first two hosts are **Codex and MiniMax Code**. Each card answers two questions first. Has this Agent used memory? What should I do next? When several services are available, the card also names the bound service.

| Known fact | Card summary and next action |
| --- | --- |
| Checking, failed discovery or unqualified platform | Show “Checking”, “Detection failed · Retry” or “Automatic management unavailable on this platform” respectively. Do not infer absence or expose unverified controls. |
| Successful check found no default configuration | Show “Default configuration not detected”, **Get setup prompt** for that host and **Get the host**. Omit plugin installation, toggling, repair and removal. |
| Supported default configuration confirmed without a configured plugin | Show “Not connected”. Offer “Install plugin” when available in Phase 2. |
| Enabled without attributable usage evidence | Show “Enabled · Usage unconfirmed”. Suggest starting a session and trying to save or find a memory. |
| Attributable successful operation | Name the action, for example “Saved a memory 2 minutes ago” or “Found a memory 2 minutes ago”. Show only the action and time. Keep memory content private. |
| Disabled by the user or service stopped | Prioritize “Disabled” or “Local service stopped” and offer the appropriate enable or start action. Earlier success cannot override a current problem. |
| Repair needed | Explain the impact in one sentence and offer “View issue”. |

Only a successful operation attributable to this Agent and the target service counts as usage evidence. An empty search, existing configuration, an enabled switch, a passing probe or a reachable service cannot establish a memory match or prove the model used a result. Missing evidence leaves prior use unknown. Read-only discovery makes no extra network requests to populate the card.

Phase 1 is read-only. In Phase 2 a separate switch enables or disables a plugin configured in the default directory while preserving settings. Show only operations allowed by `supported_actions`. **View details** contains host and plugin versions, updates, service settings and health checks. Codex removal affects only PowerContext-managed files and registrations, preserving service data, memories, Spaces and bindings. Users confirm initial loading and remove the plugin inside MiniMax Code. Desktop omits automated removal for that host.

### 3. Layered Health Check and targeted one-click repair

Open **Health check** from details or “View issue”. The dialog preserves page state, checks one host in isolation and leads with the result and next step. Expand diagnostics to see the following checks (see Section 8.2 of `docs/en/development/desktop-interface.md`).

1. Host installation & version (including minimum compatible version checks)
2. PowerContext plugin installation & version
3. Plugin enablement state (Switch state)
4. Service endpoint & credential health (`0600` permissions, URL binding, Hook/MCP URL consistency)
5. Isolated native MCP/Hook load verification (stripping unrelated third-party MCP entries so slow external tools cannot cause false failures)
6. Target PowerContext Server liveness and authentication

For automatically fixable problems (such as credential URL mismatch, unsafe permissions, damaged plugin files, or an outdated plugin), the dialog offers a targeted **One-click repair** button backed by the same plan-preview confirmation flow.

### 4. Minimal service binding, plan preview, and restart reminder (Phase 2)

1. **Simplify selection based on available services**
   - When only **1 service** is saved (the default local-service setup), clicking **Install** defaults directly to that service so one confirmation completes installation without forcing users to reason about local vs. remote services.
   - Only when **multiple services** are saved does the install/settings dialog present a service selector and each card label which service it targets (with quick rebinding in card settings).
   - If no usable service exists yet, Desktop gently guides the user in-app to install the local service or connect a remote service before installing plugins.
2. **Transparent preflight plan preview**:
   - Show the Agent, service, impact, whether credentials will be written and any activation steps before approval. Show both addresses when switching services. Taking over an unsaved service (`other_service`) requires explicit confirmation. Expand details to inspect affected PowerContext files and plugins. Preserve unrelated settings and third-party MCP entries and never display credential values.
   - Plugin packages come directly from Desktop's SHA-256-verified bundled/release artifacts rather than requiring local `git` or live GitHub access.
3. **Post-action restart / new-session reminder**:
   - After install, upgrade, Switch toggle, repair, or service rebind, whenever the host does not hot-reload active chats (`requires_host_restart: true`), Desktop displays a clear reminder (for example, "Enabled. Open a new session or restart Codex for changes to take effect.").

### 5. When management is unavailable

When Ops is missing or fails verification, stop local discovery and changes, show “Agent management unavailable” and offer installation checks and retry. Current service records remain independent. **Connect another Agent** is user-initiated. Failed default installation, Ops errors and unsupported platforms never redirect to the prompt or bypass approval.

# Reference-level explanation

## 1. Architecture and responsibility boundaries

```text
Desktop UI (desktop/ui/src/app/)
  ServiceAgentWorkspace / Overview / AgentCard / AgentHealthDialog / AgentPlanDialog
  - Plan A layout: compact top Services area + flat Agent card grid + independent Workspace Space binding
  - Leads with usage outcomes and next steps, with versions, diagnostics and change lists in details
  - Never supplies shell commands, filesystem paths, arbitrary host IDs, or secrets
        |
        v  Typed Tauri IPC (authorize_window + ts-rs bindings)
Desktop Native Bridge (desktop/src-tauri/src/ops_bridge/ + commands.rs)
  - Enforces fixed host_id allowlist and strict JSON schema validation
  - Separates read/discovery concurrency lane from control/mutation lanes
  - Correlates normalized configured_endpoint with saved Desktop ProfileViews
  - Holds native-only plan approvals (TTL 600s, SHA-256 plan_id) and OS keychain secrets
        |
        v  Bounded JSONL over stdin/stdout (Ops protocol_version: 2)
Independent Ops Producer (src/powercontext/ops/)
  - Runs from Desktop's verified pinned Ops bundle (resources/ops)
  - Ships/verifies offline-capable plugin packages and self-contained runtime (no local git/GitHub)
  - Does NOT require an installed local Server (works for connect-only users)
  - Tier 1 (agent_discover): inspect configuration environments and return local references and versions
  - Tier 2 (agent_verify): isolated single-host CLI/MCP probe with process-group cleanup
  - Phase 2 (agent_preflight / agent_apply / status / cancel / resume):
    shares target resolution, ownership and plugin changes with CLI, reusing publication and rollback
```

### Key boundary rules

1. **Shared host rules**. `integrations/capabilities.toml` declares host capabilities. CLI handles arguments and prompts, Ops handles protocol and approvals, and both use the same Python rules. Rust and TypeScript never parse host configuration.
2. **Decoupled from local Server installation**: Today `src/powercontext/ops/__main__.py` requires either `--target-file` or `--catalog-file`. Packaged Desktop already ships `resources/ops` and `resources/server/catalog.json` (`ManagedCatalog` mode) even before the user installs a local Server (`scripts/prepare_desktop_product.py`). Host-agent actions MUST execute under the verified Ops bundle without requiring `ManagedInstaller` to have an installed Server or database admission state, and MUST also support a `--host-only` / binding-independent mode when Ops is provisioned without a Server catalog.
3. **No breaking changes to existing Ops v1**: Existing local-Server actions (`inspect`, `config_validate`, `preflight`, `apply`, `resume`, `operation_status`, `cancel` under `protocol_version: 1`) remain unchanged. Agent actions are introduced under `protocol_version: 2` (with backwards support for `protocol_version: 1` requests in `src/powercontext/ops/protocol.py`), negotiated via the Ops bundle's pinned version so Desktop and its bundled Ops always agree.
4. **Offline-capable plugin packages & zero user-side toolchain prerequisites**: Phase 2 one-click installation MUST NOT rely on user-installed `git` or live GitHub `git clone`; it uses SHA-256-verified bundled/release-manifest plugin artifacts as its primary source. Furthermore, Desktop follows a self-contained runtime policy and MUST NOT block ordinary users with manual `uv` or `python3` installation requirements (see Section 3.4).

### 1.1 Shared local instance resolution

For equivalent inputs, `powercontext setup`, `powercontext doctor` and Desktop Ops should agree on the configuration location, ownership and write impact. Reuse existing business logic in `cli/system.py`, `cli/minimax.py` and `cli/transport.py` first. Extract a responsibility only when entry points need the same rule or terminal interaction prevents reuse. For example, shared logic determines whether approval is required. CLI prompts in the terminal and Desktop shows a confirmation dialog. Preserve explicit CLI targets, batch behavior, output and exit codes. No package layout or up-front migration of all hosts is required. Agent startup, process supervision and service orchestration are out of scope.

**Identify the configuration separately from authorizing a change.** `host_id` identifies the host type. Desktop automates only `~/.codex` and `~/.minimax` under the current user’s trusted home, using its platform equivalent on Windows. Deduplicate by filesystem identity. Two clients sharing a default root get one card. A default name alone cannot establish ownership. Block automated changes on redirected roots, symlinks, reparse points, external ownership or uncertain ownership.

1. Inspect default locations and known local PowerContext installation and connection records read-only. Known overrides such as `CODEX_HOME`, `MINIMAX_DATA_DIR` and `MAVIS_DATA_DIR` are hints only. They cannot redirect Desktop. Do not infer variables missing from the sanitized environment. Never crawl client directories, run a shell or inspect plugins, credentials or databases in alternate locations. Finding a binary alongside evidence only of another configuration does not justify creating a default configuration.
2. For a confirmed manageable default target only, read-only discovery returns `instance_ref`, a local SHA-256 digest over a versioned, length-prefixed encoding of the host type, canonical configuration root and filesystem identity of that directory. For a missing directory, allow only an unambiguous first install confirmed to use the default location and bind its verified parent and expected absence. Rediscover after creation. This is a local locator only. It carries no ownership, authentication or cross-device identity and never goes to the Server or Gateway. Rediscover moved or renamed roots without inheriting history by name. Discovery writes no ID.
3. Revalidate default location, filesystem identity, ownership and full write scope at verification, preflight, apply and resume. Pass the determined root explicitly to installers without reselecting from environment variables or saved locations. `hosts[host_id]` in `cli/transport.py` is shared by host type. Even with per-directory MiniMax installation records, never replace another configuration’s connection or credentials. Omit conflicting actions from `supported_actions` and reject them again at execution. Preserve explicit target selection in the CLI.

### 1.2 Usage evidence and the Gateway boundary

Local checks answer whether configuration is usable. Usage evidence describes a successful operation by that configuration on the bound service. Update these facts independently. MCP and hooks can work without the Gateway. Local inspection can work without a running Server.

| Source | What it can establish | What it cannot establish alone |
| --- | --- | --- |
| Local configuration and isolated verification | Installed, enabled or probe passed | Memory was called in a real session |
| Plugin, MCP or hook | An operation result linked by a trusted binding | Which client acted when several share a service |
| Gateway | An identified conversation or model request traversed the gateway | Local configuration identity, a memory match or model adoption |

Show only the kind and time of a successful save or nonempty lookup when the source, installation, target service and current binding period are verified. Configuration, plugin load, heartbeats, tool lists, empty results, Gateway traffic and viewing instructions cannot prove a match or model adoption. With no trusted source, show “Usage unconfirmed”.

### 1.3 Installation identity and usage attribution

| Identifier | Purpose | Lifetime |
| --- | --- | --- |
| `host_id` | Distinguish Codex and MiniMax Code | Host type |
| `instance_ref` | Let Ops relocate the default configuration locally | Local only, invalidated by directory identity changes |
| `installation_id` | Identify one PowerContext integration installation | Created on successful setup, invalidated by removal |
| Conversation ID | Correlate a conversation | One installation can have many conversations |

1. **Creation and storage**. Read-only discovery creates no persistent ID. On approved setup the installer generates a cryptographically random UUIDv4 containing no path, device or user data. Commit it atomically with the installation record. Roll back on failure and reuse the same value for retries of the same operation. Existing installations without IDs remain usable until explicit binding approval. For prompt-guided setup, a participating installer generates the ID without Desktop writing to its directory. This namespace is separate from the remote Skill distribution `installation_id`.
2. **Service verification**. Where supported, an authorized user binds the installation to a service. The service verifies a revocable installation-specific credential or equivalent trusted channel and associates the installation with the current principal, service and binding generation. The ID only correlates activity. It cannot authenticate, grant Space access or replace authorization. Clients sharing one installation can be attributed only to that installation, never to an inferred individual client.
3. **Recording outcomes**. Prefer results from existing authenticated operations without periodic heartbeats. Participating plugins, MCP clients or hooks act through the verified binding. The Gateway correlates a request only with a trusted source binding and never infers installation identity from a conversation, model name or body. The service confirms a successful save or nonempty lookup and exposes only the latest successful operation kind and time for that binding to authorized Desktop users. No prompts, memory content, paths or secrets are needed for this evidence. Other installations cannot contribute to a default card or confer local write access.
4. **Changes and revocation**. Upgrades and temporary disablement preserve the ID. Disabled state takes precedence over history. Service changes end the previous association and start a new binding generation. Revoke on removal and issue a fresh ID on reinstall. If the old service is offline, stop attribution locally immediately and mark remote revocation unconfirmed. Reject expired, duplicate and old-generation events and prevent older events from overwriting newer results. Suspend attribution and require rebinding on detected copies or ambiguous origins.

This is the installation identity design contract. Local functionality in Phases 1 and 2 requires no new network endpoint. When either the host or service lacks verified bindings, retain configuration status and report usage as unconfirmed. Review any new enrollment, revocation and query APIs, storage migrations or Gateway transport changes before implementing them.

### 1.4 Combining local discovery and service records

`agent_discover` reads local defaults and known alternate-location hints without network requests. Desktop uses its separate authenticated Server client to read supported integration records from the current service, with bounded results and pagination on demand. Only bindings visible to the current user are eligible. Loading, errors and refresh state are independent for the two sources.

| Observation | Desktop behavior |
| --- | --- |
| Local default only | Show local facts and allowed actions. Leave usage unconfirmed without trusted evidence. |
| Matching local and service records | Show the latest successful save or nonempty lookup on one card. Preserve current states such as disabled or service stopped. |
| Service record only | Show a read-only entry under “Other connections on this service”. Infer no local directory and grant no local actions. |
| Alternate-location hint only | Show the source notice and setup prompt. A hint does not establish a connection. |
| No records from either source | Keep both permanent cards and **Connect another Agent**. Only report defaults as undetected after a successful local check. |

Merge only when the service verifies the target service, current principal, `installation_id` and binding generation together. Never guess from `host_id`, name, location hint, address or conversation ID. Clear associations and discard stale responses when the service, account or binding changes. Service outages preserve locally available actions. Label historical data with its time and stale state. When lookup is unsupported, show “Usage unconfirmed”. Plugins need no continuous presence reporting.

## 2. Qualified host tiers and platform alignment

Card visibility, prompt selection and automation are separate decisions. Two checked-in sources govern automated actions.
1. `integrations/capabilities.toml` (declared availability, profiles, and capabilities)
2. Desktop's release-pinned allowlist in `desktop/src-tauri/src/ops_bridge/` and `src/powercontext/ops/agents.py`

### Initial qualification targets for Phases 1 and 2 (Tier A)

Only Codex and MiniMax Code are in scope. Codex supports MCP and hooks. MiniMax Code uses MCP and remains experimental. Qualify each independently. A MiniMax snapshot check cannot establish memory use in a live session.

Automatic actions below apply only to supported defaults with verified ownership. Environment overrides and CLI arguments can point elsewhere without expanding Desktop automation.

| `host_id` | Display Name | Primary Config Surface | Binding Scope Kind | Enable/Disable Switch | Phase 2 Automated Uninstall |
| --- | --- | --- | --- | --- | --- |
| `codex` | Codex | `~/.codex` (`CODEX_HOME`), plugin cache `.mcp.json`, `credentials.json` | `workspace_dynamic` | Yes (`codex plugin` `enabled` state) | Yes (`CodexInstaller.remove`) |
| `minimax` | MiniMax Code | `~/.minimax` (`MINIMAX_DATA_DIR`), `plugins/powercontext`, `mcp.json` | `workspace_dynamic` | Yes (`mcode plugin enable/disable powercontext@local` & `mcp.json` `enabled`) | No (no `remove()`; omits `"uninstall"`, card guides removal inside MiniMax Code) |

### Subsequent expansion tier (Tier B — incremental after per-host qualification)

`claude-code`, `dsh`, `opencode`, `zcode`, `kimi-code`, `pi`, `workbuddy`, `hermes`, `openclaw`.

Desktop keys card order, prompt templates and guide mappings by stable `host_id`. The picker excludes hosts with cards. A picker entry never extends the Ops allowlist, triggers local probes or grants write access. After discovery, ownership, operation isolation and real-host qualification on the relevant platforms, a release can promote a host to a permanent card. Remove it from the picker while retaining its dedicated prompt and existing installation identities. Preserve existing card order and avoid a hard-coded two-card limit.

Expose only qualified actions. Hosts without safe automated removal (`minimax`, `hermes`, `openclaw`, see `src/powercontext/cli/installation.py`) must omit `"uninstall"` from `supported_actions`. Omit `"toggle_enabled"` without lossless enablement support.

## 3. Two-tier probing, version resolution, and self-contained installation

### 3.1 Configuration discovery and executable lookup

`desktop/src-tauri/src/ops_bridge/trust.rs` intentionally runs `env_clear()` and supplies a minimal system `PATH` (`/usr/bin:/bin:/usr/sbin:/sbin` on POSIX; `%SystemRoot%\System32` on Windows). Executing interactive user login shells (`.zshrc`, `.bashrc`, PowerShell profiles) to recover `PATH` is explicitly **forbidden** because user shell profiles can hang, print arbitrary stdout, or execute untrusted code.

Resolve targets as in Section 1.1. Limit binary lookup to trusted system paths, platform application locations and supported adapter locations. A binary location cannot establish the active configuration. If no executable is found, retain the endpoint and state only for a confirmed default configuration, return `config_only_cli_not_found` and disable actions requiring the executable. Other locations offer only the setup prompt and guides.

### 3.2 Tier 1: Fast read-only local discovery & dual versions (`agent_discover`)

Invariants:
- **Strictly read-only**: zero writes to host files, zero temp directories created inside host homes.
- **Process-free & offline (routine polls)**: routine page loads and focus refreshes MUST NOT spawn host CLIs and MUST NOT make outbound network/HTTP requests.
- **Dual version resolution**:
  - **`plugin_version` and `update_available`**: read directly from the installed plugin manifest (`.codex-plugin/plugin.json`, `.minimax-plugin/plugin.json`) with zero subprocesses, and compared against Desktop's `bundled_plugin_version`.
  - **`host_version`**: prefers zero-subprocess metadata reads (macOS app `Info.plist`, sibling npm `package.json`, Windows PE version info). Only when static metadata is unavailable and the user explicitly triggers a manual refresh or single-host health check may Ops run `<cli> --version` in an isolated process group with a `<= 2 s` timeout and cache the result in memory, never blocking initial page rendering.
- **Per-host fault isolation**: an unreadable, malformed, or symlink-attacked config for one host produces `integration_status: "unreadable_config"` with a stable `diagnostic_code` for that host only; other hosts still complete normally.
- **Bounded file reads**: every inspected JSON/TOML/YAML file is read with a strict size cap (`<= 2 MiB`) and symlink/regular-file checks consistent with `authorization.py`.
- **Latency budget**: target `< 300 ms` across Tier A hosts for routine discovery; hard `ops_bridge` deadline `5 s`.

### 3.3 Tier 2: Isolated on-demand health check (`agent_verify`)

Invariants:
- Verify one `(host_id, instance_ref)` at a time, including the source of the isolated snapshot, only on explicit request or after a Phase 2 change.
- **Process-group isolation & cleanup (directly addressing [#3085](https://github.com/oceanbase/powercontext/issues/3085))**:
  - Every spawned host CLI child runs in a dedicated process group (`start_new_session=True` on POSIX; Windows Job Object configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`).
  - Sub-probe timeout is `10 s`; overall `agent_verify` bridge deadline is `20 s`.
  - On normal exit, error, timeout, or cancellation, the `finally` block terminates the **entire process group / Job Object** (SIGTERM -> grace period 500 ms -> SIGKILL on POSIX; `TerminateJobObject` on Windows) so zero grandchild helper processes (`git`, `ssh`, third-party MCP servers) survive.
- **Third-party MCP & native state isolation**:
  - For hosts whose status command boots all globally enabled MCP servers (such as `codex app-server`), `agent_verify` prepares an isolated temporary `CODEX_HOME` (mode `0700`) containing read-only references/copies of PowerContext's plugin metadata and minimal `config.toml` with unrelated `[mcp_servers.*]` tables stripped, ensuring verification tests PowerContext's integration cleanly in ~2–3 seconds regardless of unrelated third-party MCP servers.
  - For MiniMax Code, verification reuses `MiniMaxInstaller._native_snapshot()` against a disposable snapshot copy without opening or locking the live SQLite/WAL database.
- **No secret leakage**: raw `stdout`/`stderr` from host CLIs are never forwarded to Desktop IPC; only structured allowlisted check outcomes, versions, and normalized diagnostic codes cross the bridge.

### 3.4 Offline plugin packaging and self-contained runtime (Phase 2 foundation)

To guarantee that ordinary Desktop users can complete one-click installation without `git`, live GitHub access, or preinstalled `uv`/`python3`, Phase 2 enforces two architectural rules:

1. **SHA-256-verified bundled/release plugin artifacts (replacing `git clone`)**:
   - `scripts/produce_managed_resources.py` and `scripts/prepare_desktop_product.py` bundle SHA-256-verified Codex and MiniMax Code plugins (for example, `resources/ops/plugins/<host_id>/` or release-manifest archives), including the MiniMax static manifest and Skill.
   - `PluginSource` consumes the verified local payload directly (offline-capable, zero `git` dependency), reserving custom checkouts for explicit dev mode only.
2. **Zero user-side runtime toolchain prerequisites (stdlib-only plugins + Desktop-managed Python)**:
   - **Pre-install check scope**: Pre-install checks cover only prerequisites Desktop cannot install for the user — whether the Agent host itself is installed, whether a usable PowerContext Service exists, and whether existing host config files are readable. Missing `uv` or system `python3` MUST NOT be surfaced as a manual "install this toolchain yourself first" blocker.
   - **Eliminating third-party runtime dependencies in Codex plugin**: Migrate `integrations/codex/plugins/powercontext/settings.py` to a pure Python stdlib `@dataclass` implementation matching `claude_code_settings.py`, removing `pydantic-settings`, `typing-extensions`, and the `uv run` runtime requirement (eliminating both the `uv` prerequisite and `uv run` cold-start overhead inside Codex's 10-second Hook timeout budget).
   - **Managed Python**. Bind Codex hooks and `http_headers_helper` to Desktop’s verified standalone Python (`resources/ops/runtime/`). Keep the entry point valid across upgrades. MiniMax Code uses its own MCP configuration independently of Codex hooks.

## 4. State model and truthful fact separation

Consistent with [RFC 1455](1455-desktop-control-center.md) Section 11, every discovered host record separates five orthogonal dimensions:

### 4.1 `install_state` (host presence)

- `not_installed`
- `installed` (binary or app bundle found)
- `config_only_cli_not_found` (host config root found, CLI absent from curated locations)
- `unsupported_on_platform`

### 4.2 `integration_status` (PowerContext configuration state)

- `not_installed` means no host or configuration was found in inspected locations. Show “Not detected” without inferring absence elsewhere.
- `installed_not_configured`: host is present, PowerContext plugin/MCP is absent
- `configured`: PowerContext plugin/MCP is installed and **enabled** with a parseable normalized endpoint (Ops reports `configured` + `configured_endpoint`; the Rust bridge then correlates against Desktop's saved `ProfileView`s to classify `active_service`, `saved_service`, or `other_service`, keeping Desktop profile metadata out of Ops)
- `disabled`: PowerContext plugin is installed and intact, but intentionally switched off via Desktop's Switch or host plugin management; rendered calmly as `Disabled` with Switch OFF rather than `Needs repair`
- `needs_repair`: PowerContext integration is partially installed, missing required MCP/hook configuration, has divergent Hook/MCP URLs, runs on an incompatible host version, or has credential status `url_mismatch` / `invalid` / `unsafe_permissions`
- `unreadable_config`: host configuration exists but failed strict parsing or contains unsupported dynamic constructs (`$include`, unresolved `${VAR}`)
- `unsupported_on_platform`: host is not qualified on the current OS/architecture

### 4.3 `credential_status` (redacted authorization health)

Directly mirrors `powercontext.cli.authorization.AuthorizationStatus`:
- `configured`
- `not_configured`
- `url_mismatch`
- `invalid`
- `unsafe_permissions`
- `not_applicable` (e.g., unauthenticated loopback or host without persisted credential store)

### 4.4 `binding_scope_kind` (Space binding model)

- `none`
- `workspace_dynamic`: resolves dynamically on Server via `resolve_scope_binding` (`session -> shared:workspace -> legacy <host>:workspace -> Server default Scope`, aligned with PR [#2988](https://github.com/oceanbase/powercontext/pull/2988))
- `static_global`: host persists a local static/default `scope_id`
- `mixed`: host supports both a local default `scope_id` and workspace-dynamic resolution
- `unknown`: configuration unreadable or unsupported

### 4.5 Version, enablement, and upgrade metadata

Every host discovery record also reports:
- `plugin_enabled: boolean | null` (`null` when plugin is absent or unreadable)
- `plugin_version: string | null` (currently installed plugin version)
- `bundled_plugin_version: string | null` (target plugin version carried by Desktop's Ops bundle)
- `update_available: boolean` (`true` when `plugin_version` is present and behind `bundled_plugin_version`)
- `host_version: string | null` (host application/CLI version from static metadata or cached lookup)
- `host_guidance_code: string | null` (allowlisted host-specific hint code, e.g., `"minimax_manage_in_host"` for MiniMax Code)

### 4.6 Profile correlation in Rust (`desktop/src-tauri/`)

Ops does not read `profiles.json`. Rust matches `configured_endpoint` against saved `ProfileView` entries by normalized service base URL.
- Lowercase scheme and host, omit default ports and trim trailing slashes. Strip one terminal `/mcp` route segment only when extracting the base from an MCP URL. Preserve the remaining path prefix and case. `https://service.example/team-a/mcp` belongs to `/team-a` and cannot match `/team-b` on the same origin.
- Match the complete base URL to populate `matched_profile_ids: Vec<String>` and `service_relation`. Multiple matches cannot select a credential automatically.
  - `active_service`: matches the currently active Desktop profile
  - `saved_service`: matches one or more non-active saved Desktop profiles
  - `other_service`: valid endpoint matching no saved Desktop profile
  - `none`: no configured endpoint
- Show `endpoint_match_kind: "loopback_alias"` only when scheme, port and path prefix match and only the loopback hostname differs (`127.0.0.1` vs `localhost`). This hint never authorizes credential reuse or automatic takeover.

## 5. Wire protocol and Tauri IPC contract

### 5.1 Ops JSONL requests and responses (`protocol_version: 2`)

All messages preserve existing `protocol.py` invariants: UTF-8, duplicate-key rejection, `MAX_LINE = 64 KiB`, `MAX_OUTPUT = 1 MiB`, strict `deny_unknown_fields`, and allowlisted error codes.

#### `agent_discover` (Phase 1 — read-only discovery & dual version check)

Request:
```json
{
  "protocol_version": 2,
  "request_id": "req-01",
  "action": "agent_discover",
  "hosts": ["codex", "minimax"],
  "refresh_host_versions": false
}
```
(`hosts` is optional; when omitted, Ops inspects all allowlisted hosts qualified for the current platform. `refresh_host_versions` defaults to `false` and is set to `true` only on explicit user manual refresh to allow bounded `<= 2 s` version fills for hosts lacking static metadata.)

`hosts` returns at most one default status per host type. `instance_ref` is a 64-character lowercase hexadecimal string. An unresolved or alternate-only target has `null` and an empty `supported_actions`. Phase 1 permits only read-only actions. `other_configurations` is a separate bounded list of notices. It may repeat a host type and contains no actions, references or credentials. `source` is `installation_record`, `connection_record` or `known_override`. `location_hint` is a safe short label omitting user and intermediate directories, or `null` when unsafe to display. Exclude hints from logs and diagnostic exports. Map `host_id` to trusted integration guides. This excerpt shows a default configuration and an alternate location record.

Match discovery results to cards by `host_id`. Unrequested hosts and missing or incomplete replies do not imply `not_installed`. Report an undetected default only on an explicit negative check. Neither cards nor the prompt picker submit unapproved targets to Ops.

Response:
```json
{
  "protocol_version": 2,
  "request_id": "req-01",
  "type": "result",
  "outcome": "succeeded",
  "schema_version": 1,
  "hosts": [
    {
      "host_id": "codex",
      "instance_ref": "f76c7b5fe70fd4ab9dae528b1f506f72fbd9c6262875b88bd9347c92600cfd81",
      "display_name": "Codex",
      "declared_availability": "master_only",
      "install_state": "installed",
      "integration_status": "configured",
      "plugin_enabled": true,
      "configured_endpoint": "http://127.0.0.1:8000",
      "allow_insecure_http": false,
      "credential_status": "configured",
      "binding_scope_kind": "workspace_dynamic",
      "configured_scope_id": null,
      "capture_prompts": true,
      "host_version": "0.174.0",
      "plugin_version": "1.6.1",
      "bundled_plugin_version": "1.6.2",
      "update_available": true,
      "host_guidance_code": null,
      "diagnostic_code": null,
      "supported_actions": ["verify"]
    }
  ],
  "other_configurations": [
    {
      "host_id": "minimax",
      "source": "installation_record",
      "location_hint": "~/…/work-profile"
    }
  ]
}
```

#### `agent_verify` (Phase 1 — on-demand isolated health check)

Request:
```json
{
  "protocol_version": 2,
  "request_id": "req-02",
  "action": "agent_verify",
  "host_id": "codex",
  "instance_ref": "f76c7b5fe70fd4ab9dae528b1f506f72fbd9c6262875b88bd9347c92600cfd81",
  "endpoint_digest": "63767aa5615dabadd32b93fdf0db0c7190c850062ba568114ea4f28b6cdc9e71",
  "options": {
    "probe_native_mcp": true,
    "probe_server": true
  }
}
```

Response:
```json
{
  "protocol_version": 2,
  "request_id": "req-02",
  "type": "result",
  "outcome": "succeeded",
  "host_id": "codex",
  "instance_ref": "f76c7b5fe70fd4ab9dae528b1f506f72fbd9c6262875b88bd9347c92600cfd81",
  "host_version": "0.174.0",
  "plugin_version": "1.6.1",
  "verification_status": "verified",
  "checks": [
    { "id": "host_binary", "status": "ok", "code": "host_found" },
    { "id": "plugin", "status": "ok", "code": "plugin_installed" },
    { "id": "plugin_enabled", "status": "ok", "code": "plugin_enabled" },
    { "id": "mcp_configuration", "status": "ok", "code": "mcp_configured" },
    { "id": "authorization", "status": "ok", "code": "credential_configured" },
    { "id": "mcp_tools", "status": "ok", "code": "tools_discovered", "count": 63 },
    { "id": "server_liveness", "status": "ok", "code": "server_live" },
    { "id": "mcp_access", "status": "ok", "code": "mcp_authorized" }
  ],
  "repairable": false,
  "repair_codes": [],
  "diagnostic_code": null
}
```
Checks return **stable machine codes** (`code`), never raw exception text or stdout/stderr. Desktop localizes every code cleanly in Simplified Chinese and English. When automatically fixable issues are detected (`url_mismatch`, `unsafe_permissions`, `plugin_damaged`, `plugin_outdated`), Ops reports `repairable: true` and `repair_codes` to drive the dialog's one-click repair action.

#### `agent_preflight` / `agent_apply` (Phase 2 — explicit plan-approved mutations)

`agent_preflight` request:
```json
{
  "protocol_version": 2,
  "request_id": "req-03",
  "action": "agent_preflight",
  "operation": "agent_connect",
  "host_id": "codex",
  "instance_ref": "f76c7b5fe70fd4ab9dae528b1f506f72fbd9c6262875b88bd9347c92600cfd81",
  "options": {
    "server_url": "http://127.0.0.1:8000",
    "allow_insecure_http": false,
    "credential_mode": "write_from_profile",
    "capture_prompts": true,
    "enabled": true,
    "scope_id": null
  }
}
```
Supported Phase 2 `operation` values:
- `agent_connect`: one-click install & activate plugin from SHA-256-verified bundled payload + self-contained runtime + configure transport + optional credential/capture
- `agent_upgrade`: in-place upgrade of an installed plugin to `bundled_plugin_version`, preserving existing service binding, credentials, and user settings
- `agent_set_enabled`: toggle PowerContext enablement via `options.enabled` (`true`/`false`) without uninstalling (only for hosts declaring `"toggle_enabled"`)
- `agent_repair`: targeted repair for fixable `diagnostic_code`s (rotating mismatched credentials, fixing permissions, repairing damaged plugin files)
- `agent_rebind`: update existing configured endpoint/credential/capture/scope without reinstalling plugin unless damaged
- `agent_set_capture`: update only the host's prompt-capture toggle (only for hosts declaring `"set_capture"`)
- `agent_disconnect`: uninstall PowerContext-owned host config/plugin/credential (`installation.remove`; only for hosts declaring `"uninstall"`)

`agent_preflight` returns a canonical SHA-256 `plan_id` binding:
- `host_id`, `instance_ref`, directory identity, write scope, `operation` and `options`
- `plugin_artifact_sha256` (when installing, upgrading, or repairing plugin files)
- `before_digest`: SHA-256 fingerprint of the target host's current PowerContext-relevant config files (guards against concurrent edits between preview and apply)
- `effects`: `{ "preserves_unrelated_config": true, "preserves_server_data": true, "requires_host_restart": true, "replaces_existing_endpoint": false }`
- `affected_targets` returns only allowlisted logical targets such as `["plugin_registration", "mcp_config", "host_credential_file"]`. Raw paths stay in the local native layer.
- `existing_endpoint`: current normalized endpoint if any (so UI forces explicit confirmation when rebinding away from another Server)

`agent_apply` request mirrors `ops_apply`:
- Requires `{ "approval_id", "plan_id" }` validated by `OpsHost` against its in-memory native approval table (`APPROVAL_TTL = 600s`, one-time consumption, binding fingerprint check).
- Emits bounded progress events on `ops-progress` (`preparing` -> `installing_plugin` -> `configuring_transport` -> `verifying` -> `complete`).
- Persists durable operation status under `PowerContext/Ops/state` so `agent_operation_status` / `agent_cancel` / `agent_resume` follow the exact recovery model already proven in `ops_bridge`.
- Resume rechecks the original target and expected file state at the recorded stage. A replaced, missing or conflicting target returns `plan_stale` and requires fresh discovery and approval. Never reselect by host type.

### 5.2 URL validation adjustment in `ops_bridge/wire.rs`

Existing `wire::endpoint()` in `desktop/src-tauri/src/ops_bridge/wire.rs` restricts local-Server endpoints to loopback `http://`. Host agents legitimately connect to remote HTTPS Servers (or explicitly consented remote HTTP Servers). Therefore, host-agent wire validation introduces a separate `agent_endpoint()` parser that:
- Accepts `https://` and `http://` URLs up to 2048 bytes with no control characters, no `username`/`password`, no `query`, and no `fragment`.
- Never relaxes `wire::endpoint()` for local-Server Ops actions.

### 5.3 Tauri IPC commands (`desktop/src-tauri/src/commands.rs`)

Phase 1:
- `ops_agent_discover(input: AgentDiscoverInput) -> Result<AgentDiscoveryReply, OpsBridgeError>` (supports `refresh_host_versions: bool` to distinguish routine discovery from manual refresh)
- `ops_agent_verify(input: AgentVerifyInput) -> Result<AgentVerifyReply, OpsBridgeError>`

Phase 2:
- `ops_agent_preflight(input: AgentPreflightInput) -> Result<AgentPreflightReply, OpsBridgeError>` (takes `host_id`, `instance_ref`, `operation`, `profile_id` instead of raw URL/secret when binding to a saved profile, plus optional `enabled`, `capture_prompts`, `scope_id`)
- `ops_agent_apply(input: OpsApprovalInput) -> Result<AgentOperationReply, OpsBridgeError>`
- `ops_agent_operation_status(input: OpsStatusInput) -> Result<AgentOperationReply, OpsBridgeError>`
- `ops_agent_cancel(input: OpsCancelInput) -> Result<AgentOperationReply, OpsBridgeError>`
- `ops_agent_resume(input: OpsApprovalInput) -> Result<AgentOperationReply, OpsBridgeError>`

All commands enforce `authorize_window(window.label())`, run on `tauri::async_runtime::spawn_blocking`, and export TypeScript bindings via `ts-rs` into `desktop/ui/src/generated/ipc.ts`.

### 5.4 Concurrency lanes and polling policy

- `OpsHost` adds a dedicated **read-only discovery lane** (max 2 concurrent slots, coalescing duplicate in-flight `agent_discover` calls) separate from the existing ordinary lane (4 slots) and control lane (2 slots for `operation_status`/`cancel`). Thus background Agent refreshes never block local-Server status or cancellation.
- **Polling, focus refresh, and manual refresh** (matching `docs/en/development/desktop-interface.md` Section 8.2):
  - `ops_agent_discover({ refresh_host_versions: false })` runs on entering **Services & Agents** / **Home**, on window focus regain (debounced to >= 10s), and immediately after any Phase 2 mutation completes.
  - Clicking **Refresh** invokes `ops_agent_discover({ refresh_host_versions: true })` to refresh installation status, dual versions, and health summaries.
  - `ops_agent_verify` is **never** called on background timers or startup.
  - A failed discovery poll MUST NOT clear the last successful Agent card grid; UI preserves the previous cards and surfaces a non-blocking stale/error indicator.
  - On page entry, manual refresh or completed setup, refresh service records independently when supported and authorized. Coalesce duplicate in-flight requests and cancel or ignore requests from superseded contexts. Copying a prompt does not trigger refresh.

## 6. Security, privacy, and credential handoff

1. **Zero secret exposure to renderer**:
   - `agent_discover` checks local permissions, schema and URL binding without contacting the service. After a successful liveness check, `agent_verify` revalidates the instance and probes MCP initialization at the same endpoint using the credential selected by the host. The direct request follows no redirects. Only `authorization.py` reads and uses a Codex helper token from `credentials.json`. Credentials and response bodies never enter Desktop IPC.
   - In Phase 2, when `credential_mode` is `write_from_profile`, the renderer supplies only `profile_id`. After validating the user-approved `plan_id` matches that profile's exact normalized endpoint, Rust retrieves the bearer token from OS secure storage (`desktop/src-tauri/src/credentials.rs`) and writes it to a private, single-use `0600` temporary secret file descriptor (or passes it in a private temp file unlinked immediately after Ops reads it, referenced via an inherited fd / single-use private path inside `PowerContext/Ops`), NEVER via `argv`, environment variables visible in process lists, `plan` JSON, `bridge-operations.json`, or logs.
2. **Integrity of bundled plugin artifacts and managed runtimes**:
   - Bundled plugin payloads and any managed runtime binaries are pinned in the release manifest's SHA-256 chain; symlinks, path traversal, and hash drift are rejected before writes.
3. **Atomic host config updates & preservation of unrelated settings**:
   - All Phase 2 writes reuse `powercontext.cli.installation.publish()` atomic copy-backup-replace semantics so interrupted writes restore prior host files and unrelated MCP servers, plugins, and user settings are untouched.
4. **No silent takeover**:
   - Verification, preflight, apply and resume accept only default targets from Section 1.1. Reject forged references and raw path input. Recheck target, ownership, write scope and `before_digest` under the write lock. Changes yield `plan_stale`. A first install approved against an absent directory may create only that planned default. Verify the new directory identity during subsequent verification and recovery.
   - If the host currently points at a different endpoint (`existing_endpoint != target_endpoint`), `preflight` sets `replaces_existing_endpoint: true` and the Desktop UI requires explicit user acknowledgment before calling `apply`.
5. **Diagnostic export redaction**:
   - Session diagnostic exports (`session_observations`) record only allowlisted host IDs, status enums, versions, normalized error codes, and bounded latencies — never host file paths, usernames, prompts, or credentials.

## 7. Walkthrough against guide-level examples

1. **Local Server stopped, Codex installed and enabled**:
   - UI calls `ops_agent_discover`. Ops reads `~/.codex/plugins/cache/.../.mcp.json`, the plugin manifest, and `~/.codex/powercontext/credentials.json` without spawning `codex` or calling HTTP.
   - Ops returns `install_state: "installed"`, `integration_status: "configured"`, `plugin_enabled: true`, `configured_endpoint: "http://127.0.0.1:8000"`, `plugin_version: "1.6.1"`, `bundled_plugin_version: "1.6.2"`, `update_available: true`.
   - Rust correlates `http://127.0.0.1:8000` with the saved local service profile (`service_relation: "active_service"`).
   - The service area and Codex card show “Local service stopped”. Preserve the enabled setting and prioritize starting the service. Place update and uninstall in Phase 2 details.
2. **Codex has 12 slow third-party MCP servers; user clicks "Health check"**:
   - UI calls `ops_agent_verify({ host_id: "codex", instance_ref: selected.instance_ref, probe_native_mcp: true, probe_server: true })`.
   - Ops builds an isolated temporary `CODEX_HOME` retaining only PowerContext's plugin entry and runs `codex app-server` in a dedicated process group with a 10s sub-timeout.
   - Verification succeeds in ~2–3s with a structured checklist (`tools_discovered (63)`), terminates the process group cleanly, and leaves zero orphan processes.
3. **One-click Codex install on a clean machine without `git` or `uv` (Phase 2)**:
   - The user has only the local PowerContext service and Codex installed, with no `git`, `uv`, or system `python3`.
   - Clicking **Install** on the Codex card defaults straight to the single saved local service (no service dropdown) and previews the `ops_agent_preflight` plan.
   - After approval, `ops_agent_apply` installs the verified bundle and binds the managed runtime. After verification, prompt the user to start a session or restart Codex. Without usage evidence, the card reads “Enabled · Usage unconfirmed”.
4. **MiniMax Code one-click install and Switch toggle (Phase 2)**:
   - Clicking **Install** on the MiniMax Code card runs `MiniMaxInstaller.install` + `configure` using the offline bundled payload.
   - Afterwards, the user toggles PowerContext on/off directly via the card's Switch (`agent_set_enabled`) without reinstalling; because automated uninstall is unavailable for MiniMax Code, the card omits Uninstall and displays clear guidance to manage removal inside MiniMax Code.
5. **An alternate MiniMax Code configuration**.
   - An installation record indicates a non-default directory. Desktop shows a redacted location and source. The user previews and copies the prompt, verifies the target in the relevant client and approves setup. Ambiguity stops installation.
   - A lookup in that client finds a memory. With a verified service binding, the result appears under “Other connections on this service” without changing the default card. A host name alone cannot establish attribution.
6. **No local defaults detected**. Codex and MiniMax Code both show “Default configuration not detected”. Users can open a Codex prompt directly from its card, or choose Claude Code in **Connect another Agent** to preview a Claude Code prompt. Copying creates no card and changes no connection status.

## 8. Implementation phases and acceptance criteria

Phase 1 delivers permanent cards, read-only discovery, service records where supported and prompt selection, preview and copy. Phase 2 adds approved default configuration changes. Qualify cross-component identity in Section 1.3 independently. Missing service capabilities must neither produce simulated results nor block local features.

### Phase 1 — Read-only discovery, dual versions, manual refresh, and isolated verification

1. **Ops producer (`src/powercontext/ops/`)**:
   - Reuse targeting and ownership rules as described in Section 1.1. `ops/agents.py` translates protocol messages. Provide Tier 1 read-only discovery, versions and disabled state plus Tier 2 isolated verification for Codex and MiniMax Code, covering [#3085](https://github.com/oceanbase/powercontext/issues/3085) process cleanup, temporary `CODEX_HOME` and MiniMax snapshots.
   - Extend `protocol.py` and `__main__.py` with `protocol_version: 2` actions `agent_discover` and `agent_verify` without requiring an installed local Server.
2. **Desktop native bridge (`desktop/src-tauri/`)**:
   - Extend `ops_bridge/` with `agent_discover` / `agent_verify` wire parsers, `agent_endpoint()` URL validation, dedicated read lane, and canonical profile correlation.
   - Expose `ops_agent_discover` and `ops_agent_verify` in `commands.rs` and regenerate `desktop/ui/src/generated/ipc.ts`.
3. **Desktop UI (`desktop/ui/src/app/`)**:
   - Render the initial two cards from the support catalog and update them from discovery, removing the release `agents = []` limitation. Provide dedicated card prompts and the picker for other hosts. Keep cards visible and disable management when Ops is unavailable.
   - Read integration records through the native Server client where supported. Merge verified matches per Section 1.4 and display unlinked service records separately.
   - Provide full Simplified Chinese and English localization, WCAG 2.1 AA keyboard/screen-reader accessibility, and non-color-only status indicators.
4. **Phase 1 acceptance criteria**:
   - Python unit & fixture tests covering all `integration_status` (including `disabled`) / `credential_status` / `binding_scope_kind` states, dual version & `update_available` logic, malformed configs, symlink safety, zero secret leakage, and process-group cleanup on timeout.
   - Rust unit & mock-helper tests covering duplicate-key rejection, unknown-field rejection, host allowlist enforcement, loopback vs. HTTPS correlation, concurrency-lane isolation, and timeout handling.
   - Cover default, shared default, alternate only, both locations, stale records and unknown sources. CLI retains explicit targets while Desktop never adopts a custom root. Alternate directories trigger no probes, config reads or writes. Unknown references authorize no operation. Cover distinct base paths on the same origin and loopback aliases.
   - Frontend Vitest tests covering the Plan A card grid, enabled/disabled/stopped/offline/remote-only/needs-repair/update-available/ops-unavailable states, and failed-poll retention.
   - Keep both cards for zero, one or two matches, partial replies, loading, errors, unqualified platforms and service-only records. Verify direct card prompts, picker exclusion and template, guide, address consent and copy state on host change. Exercise promotion to a third card without duplicates or expanded permissions for other hosts.
   - Verify that configuration alone, empty searches, passing probes and ambiguous sources never produce usage claims. Distinguish attributable saves from successful matches, prioritize stopped services and expose no alternate install path when Ops is missing.
   - Cover independent failures, unsupported lookup, distinct installations of one host, late responses after account changes and pagination. Service-only entries have no local controls.
   - Verify exact preview and clipboard equality, opt-in address inclusion and exclusion of credentials and private paths. Copying writes no configuration, issues no ID and marks no success.
   - Real-host qualification on at least macOS and Windows with genuinely installed Tier A hosts (explicitly reported separately from mocked tests).

### Phase 2 — Offline self-contained install, upgrade, Switch toggle, repair, and service/workspace binding

1. **Offline plugin packaging & self-contained runtime (`scripts/` + `integrations/` + `src/powercontext/cli/`)**:
   - Bundle SHA-256-verified Tier A plugin payloads in Desktop's product build pipeline (eliminating `git` and GitHub dependencies).
   - Move Codex `settings.py` to the standard library and use Desktop-managed Python for hooks and credential helpers. Verify that toggling preserves user settings independently for Codex and MiniMax Code.
2. **Ops producer**: add `agent_preflight`, `agent_apply`, `agent_operation_status`, `agent_cancel`, `agent_resume` supporting `agent_connect`, `agent_upgrade`, `agent_set_enabled`, `agent_repair`, `agent_rebind`, `agent_set_capture`, and `agent_disconnect`, reusing `installation.py` + `publish()`, `before_digest` stale-plan guards, and private single-use credential handoff.
3. **Desktop native bridge**: extend `OpsHost` approval store and OS credential handoff (`credentials.rs` -> private fd/file, never renderer/argv/plan), plus durable recovery references.
4. **Desktop UI**:
   - Offer install and enablement on cards. Put upgrades, Codex removal and MiniMax Code in-host removal guidance in details.
   - Implement the single-service fast path and multi-service selector, plan-preview confirmation dialog, explicit `other_service` takeover warning, in-dialog **One-click repair**, and post-action restart/new-session reminders;
   - Add the clean, independent **Workspace Space Binding** entry point calling existing Server `set_scope_binding` + `shared:workspace`.
5. **Phase 2 acceptance criteria**:
   - Clean-machine verification of offline one-click install and upgrade without `git` or `uv` installed;
   - Test configuration preservation across toggles, atomic rollback on failure, preservation of third-party MCP entries and plugins, stale plan rejection (`plan_stale`) on concurrent edits and absence of secrets in IPC, logs and state files. Exercise installation, verification, toggling, upgrade, repair and rebinding on both real hosts. Verify automated removal for Codex and in-host removal guidance followed by refresh for MiniMax Code.
   - Verify that overrides, shared connection conflicts, root replacement and recovery cannot redirect operations. With only an alternate location, never create a default configuration. Compare other configurations and credentials byte for byte.
   - Verify stopping on ambiguity, no writes on refusal and setup in the correct environment after approval. UI tests cannot qualify a real host.

### Installation identity acceptance

Verify rollback, idempotent retry, preservation on upgrade and disablement, rejection of old events after rebinding and removal, and a fresh identity on reinstall. Cover shared tokens, self-reported IDs, copy conflicts, duplicate or out-of-order events, offline revocation and service isolation. Report real plugin, MCP and Gateway evidence separately. Combinations without verified bindings show unconfirmed usage only.

# Drawbacks

- **Expanded Ops protocol and slightly larger installer size**: Maintaining `protocol_version: 2` alongside `protocol_version: 1` adds schema and parser code in both Python and Rust. Bundling verified static plugin payloads adds a few MiB to the Desktop package, traded for reliable offline installation free of `git`/GitHub failures.
- **Ops packaging dependency**. Distributions offering Agent management require a verifiable `resources/ops` bundle. Development builds also require a valid Ops binding.
- **Limited discovery**. Third-party configurations may leave no local record. A prompt can guide verification but cannot ensure the host exposes its active configuration or grants the necessary permissions. Stop on uncertainty and keep the guide available.
- **Host differences**. Configuration and plugin mechanisms change. Test shared rules for consistency and qualify each host and platform before enabling operations.

# Rationale and alternatives

1. **Keep manual prompt-copy only (`ConnectAgentDialog` as-is)**
   - *Rejected*. Copying alone cannot establish success. Keep prompts for non-default environments and use local discovery and verified service records to show configuration and outcomes independently.
2. **Implement host config parsers directly in Rust inside `desktop/src-tauri/`**
   - *Rejected*: Duplicates rapidly evolving host config, plugin, and transport-precedence rules already maintained in `src/powercontext/cli/` across 10+ hosts, causing inevitable status drift between Desktop and `powercontext doctor` / `powercontext setup`, and still cannot execute Phase 2 Python-based installers without Ops.
3. **Keep GitHub `git clone` and block install via preflight checks asking users to install `uv` / `python3`**
   - *Rejected*: Telling ordinary desktop users to manually install `uv`, `python3`, or `git` before clicking Install breaks the promise of one-click desktop setup and fails frequently on Windows and restricted corporate networks. Because Desktop already ships a verified managed Python runtime and `resources/ops`, bundled plugin payloads plus stdlib-only plugins bound to managed Python eliminate these prerequisites at the root.
4. **Keep Codex plugin's `uv run` manifest and bundle an extra private `uv` binary inside Desktop**
   - *Rejected*. Bundling another toolchain retains the Codex hook cold-start cost of `uv run`. The standard library and the existing managed Python runtime suffice.
5. **Combine Install/Uninstall and Enable/Disable into one Switch, or split Agents into separate tabs by service**
   - *Rejected*: A single Switch cannot safely express "temporarily pause PowerContext while preserving the plugin and settings", and splitting Agents across tabs adds extra clicks to see overall status.
6. **Chosen design — Versioned JSONL contract over Desktop's pinned Ops bridge (`resources/ops`) + Plan A flat cards + separate Install/Switch controls + offline self-contained runtime**
   - *Rationale*. CLI and Desktop share target resolution and write rules. The pinned Ops bridge retains bundle verification, approval and offline inspection. Read-only discovery needs no daemon or external registry.

# Prior art

- **[RFC 1455](1455-desktop-control-center.md)** establishes the independent Ops helper boundary, explicit plan-approval model (`preflight` / `apply` / `operation_status`), and Section 11's requirement to distinguish declared capability, installed state, and observed verification.
- **PR [#3045](https://github.com/oceanbase/powercontext/pull/3045)** and `#2115`/`#2116` implemented the native Ops bridge (`desktop/src-tauri/src/ops_bridge/`), SHA-256 pinned `resources/ops` bundle provisioning, and bounded JSONL protocol that this RFC extends.
- **PR [#2988](https://github.com/oceanbase/powercontext/pull/2988)** defines canonical cross-host `shared:workspace` Scope bindings, informing how Desktop models `workspace_dynamic` hosts and the independent Workspace Space Binding entry.
- **Issue [#3085](https://github.com/oceanbase/powercontext/issues/3085)** documents concrete live failure modes (`codex app-server` third-party MCP timeouts and leaked grandchild processes), directly shaping the two-tier probe design and process-group cleanup invariants.

# Unresolved questions

Which Windows host versions meet the real-host criteria in Section 8? Until qualified, each unsupported host and platform pair returns `unsupported_on_platform`.

Which hosts can reliably carry an installation binding on authenticated operations, and which can show only configuration state? Which trusted sources can support attribution for Gateway-only traffic?

# Future possibilities

- **Expand permanent cards**. Add hosts incrementally under Section 2 qualification criteria. The two initial cards impose no long-term limit.
- **Gateway route awareness**: Surface whether hosts that support the local PowerContext gateway route (such as DSH in [RFC 3003](3003-dsh-gateway-model-route.md)) are currently using plugin-only capture vs. gateway whole-turn capture.
- **Workspace binding browser**: Once the Server exposes bounded `scope_bindings` listing, list all bound local project folders directly inside the independent Workspace Space Binding view with direct unbind/rebind controls.
