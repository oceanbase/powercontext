---
title: "RFC 3183: Native Agent Discovery, Status Observation, and One-Click Management in Desktop"
description: "A design proposal for local Agent discovery, version and health observation, isolated verification, self-contained one-click install/upgrade/uninstall, and independent enablement toggles in PowerContext Desktop."
---

- Proposal Name: `desktop_native_agent_discovery`
- Start Date: 2026-12-09
- RFC PR: [oceanbase/powercontext#3183](https://github.com/oceanbase/powercontext/pull/3183)
- Tracking Issue: [oceanbase/powercontext#3152](https://github.com/oceanbase/powercontext/issues/3152)

# Summary

This RFC proposes a native, security-bounded architecture inside PowerContext Desktop's **Services & Agents** and **Home** workspaces for **local Agent discovery, version and health status observation, isolated on-demand verification, self-contained one-click installation/upgrade/uninstallation, independent enable/disable switching, and guided service & workspace Space binding**.

Rather than re-implementing host configuration parsers in Desktop's TypeScript or Rust layers, Desktop extends its existing pinned independent Ops bridge (`desktop/src-tauri/src/ops_bridge/` -> `powercontext.ops`) with a versioned, read-only-first Agent inspection and setup contract that reuses PowerContext's authoritative host-integration layer (`src/powercontext/cli/` and `integrations/capabilities.toml`).

The design separates three layers strictly: fast, process-free filesystem discovery with dual version checks (Phase 1, safe for page loads, offline/stopped Servers, window-focus refreshes, and manual refreshes); on-demand isolated single-host health checks (preventing unrelated third-party MCP timeouts and orphan grandchild leaks); and explicit `preflight` -> user approval -> `apply` one-click install, upgrade, enable/disable Switch toggling, targeted repair, service switching, and uninstall backed by SHA-256-verified bundled plugin artifacts and a self-contained runtime with zero manual toolchain prerequisites (Phase 2). Both Phase 1 and Phase 2 belong to the complete delivery scope of this RFC and ship in two mergeable milestones for safer review and faster user value. Host credentials never enter the webview renderer, command-line arguments, plans, or diagnostic exports.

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

When a user opens **Services & Agents** (or **Home**), Desktop inspects local Agent installations in the background without blocking startup or requiring the local PowerContext Server to be running. Users can also click **Refresh** at any time to immediately re-check host availability, versions, and health.

### 1. Page layout: Compact top Services area + Flat Agent card grid

To avoid burying Agents inside nested local/remote service accordions or extra tabs that add unnecessary clicks, **Services & Agents** adopts a flat two-tier layout:

- **Top compact Services area**: A concise status bar/strip managing local service start/stop, model configuration, and saved remote services.
- **Flat Agent card grid below**: Displays detected local Agent cards by default on one screen without tab switching.
- **Collapsed not-installed hosts section**: Supported Agents not detected on the machine stay collapsed under a bottom **"View all supported Agents"** disclosure, keeping the primary view uncluttered while letting users discover full host support and official installation guidance.
- **Independent Workspace Space Binding entry**: Maps `local project folder -> Memory Space` (`shared:workspace`, effective across all Agents) from a clean, dedicated entry point so it does not crowd individual Agent install/toggle flows.
- **Honest stopped-Server presentation**: Stopping the local PowerContext Server marks the **service** status as `Stopped`, while Agents bound to that service retain their truthful installed/enabled state with a calm note that the service is stopped — never misreporting a stopped Server as a broken Agent plugin.

### 2. Agent card design: Separating Install/Uninstall from the Enable/Disable Switch

Each Agent card follows `desktop/PRODUCT.md`'s calm progressive-disclosure principles and separates **plugin lifecycle (Install / Upgrade / Uninstall)** from **feature enablement (Switch)**:

- **Host not installed (`not_installed`)**:
  - Clearly reports `Not detected on this computer`, leaves installation inactive, and offers a brief official installation hint or troubleshooting note.
- **Host installed, plugin not installed (`installed_not_configured`)**:
  - Displays an **Install** button (no Switch).
  - Pre-install checks cover only conditions Desktop cannot automatically fulfill for the user (host binary/app installed, an available PowerContext Service, readable existing host config). Desktop never blocks users by asking them to manually install `git`, `uv`, or `python3`.
- **Plugin installed (`configured` / `disabled` / `needs_repair`)**:
  - **Independent Switch**: Toggles whether PowerContext is currently enabled (`Enabled` / `Disabled`) without deleting the plugin or its configuration. All four Tier A hosts (Codex, Claude Code, DSH, and MiniMax Code) provide a uniform lossless Switch experience in Phase 2 (with safe `cordis.patch.yml` enable/disable implemented for DSH in Phase 2), explicitly declared via `supported_actions`.
  - **Separate Uninstall button**: Undoes only PowerContext-owned host files/registrations (`installation.remove`) and never deletes Server data, Spaces, Memories, or Scope bindings. For hosts that do not support safe automated CLI removal (such as **MiniMax Code**), the card omits automated uninstall and shows plain-language guidance directing the user to manage removal inside MiniMax Code.
  - **Clear status badge (never color-only)**: `Running normally`, `Disabled`, `Needs repair`, `Plugin not installed`, or `Unreadable config`, paired with a compact summary line showing the bound service (emphasized when multiple services exist) and versions.
  - **Dual version display & one-click plugin upgrade**:
    - Shows both the **PowerContext plugin version** (for example, `Plugin v1.6.1`, read directly from the local manifest with zero subprocesses) and the **Agent host version** (for example, `Codex 0.174.0`, read from app metadata or short-timeout memory-cached probes, refreshed on manual refresh / health check).
    - Desktop compares the installed plugin version against its bundled plugin version and surfaces a subtle **`Update available -> Update plugin`** one-click upgrade action whenever an installed plugin is outdated.
  - **Host-specific guidance for MiniMax Code**: MiniMax Code supports one-click installation/launch and enable/disable switching from Desktop, while displaying a concise card note guiding the user to MiniMax Code for initial activation confirmation or manual removal.

### 3. Layered Health Check and targeted one-click repair

The card surface stays uncluttered. Clicking **Health check** (or an unhealthy badge) runs an isolated single-host deep check inside a dialog (preserving page-level state per `docs/en/development/desktop-interface.md` Section 8.2) and displays an itemized checklist:

1. Host installation & version (including minimum compatible version checks)
2. PowerContext plugin installation & version
3. Plugin enablement state (Switch state)
4. Service endpoint & credential health (`0600` permissions, URL binding, Hook/MCP URL consistency)
5. Isolated native MCP/Hook load verification (stripping unrelated third-party MCP entries so slow external tools cannot cause false failures)
6. Target PowerContext Server liveness and authentication

For automatically fixable problems (such as credential URL mismatch, unsafe permissions, damaged plugin files, or an outdated plugin), the dialog offers a targeted **One-click repair** button backed by the same plan-preview confirmation flow.

### 4. Minimal service binding, plan preview, and restart reminder (Phase 2)

1. **Zero extra choices for ~90% of users**:
   - When only **1 service** is saved (the default local-service setup), clicking **Install** defaults directly to that service so one confirmation completes installation without forcing users to reason about local vs. remote services.
   - Only when **multiple services** are saved does the install/settings dialog present a service selector and each card label which service it targets (with quick rebinding in card settings).
   - If no usable service exists yet, Desktop gently guides the user in-app to install the local service or connect a remote service before installing plugins.
2. **Transparent preflight plan preview**:
   - Before installing, upgrading, repairing, switching services, or uninstalling, Desktop previews the target host, target service address, PowerContext-owned files/plugins to be modified (confirming unrelated user settings and third-party MCP servers are preserved), whether credentials from Desktop's secure storage will be written (without ever displaying the secret), and an explicit takeover warning when the host currently targets an unsaved service (`other_service`).
   - Plugin packages come directly from Desktop's SHA-256-verified bundled/release artifacts rather than requiring local `git` or live GitHub access.
3. **Post-action restart / new-session reminder**:
   - After install, upgrade, Switch toggle, repair, or service rebind, whenever the host does not hot-reload active chats (`requires_host_restart: true`), Desktop displays a clear reminder (for example, "Enabled. Open a new session or restart Codex for changes to take effect.").

### 5. Fallback when Ops is unavailable or a host is outside the automated tier

If Desktop runs without a provisioned Ops bundle (for example, an unpackaged local development run) or the user wants to connect a host outside the currently qualified automated tier, Desktop explicitly explains that automatic discovery/installation is unavailable for that target and preserves the manual prompt-copy fallback in `ConnectAgentDialog`.

# Reference-level explanation

## 1. Architecture and responsibility boundaries

```text
Desktop UI (desktop/ui/src/app/)
  ServiceAgentWorkspace / Overview / AgentCard / AgentHealthDialog / AgentPlanDialog
  - Plan A layout: compact top Services area + flat Agent card grid + independent Workspace Space binding
  - Renders typed discovery, dual versions, health checklists, and plan previews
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
Independent Ops Producer (src/powercontext/ops/ -> src/powercontext/cli/)
  - Runs from Desktop's verified pinned Ops bundle (resources/ops)
  - Ships/verifies offline-capable plugin packages and self-contained runtime (no local git/GitHub)
  - Does NOT require an installed local Server (works for connect-only users)
  - Tier 1 (agent_discover): fast, process-free filesystem + curated-path inspection + dual versions
  - Tier 2 (agent_verify): isolated single-host CLI/MCP probe with process-group cleanup
  - Phase 2 (agent_preflight / agent_apply / status / cancel / resume):
    reuses src/powercontext/cli/ installation, native_transport, authorization, and publish()
```

### Key boundary rules

1. **Single source of truth**: Host config layouts, transport precedence, credential validation, plugin install/configure/enable/disable/remove, and `capabilities.toml` declarations remain owned by Python under `src/powercontext/cli/` and `integrations/capabilities.toml`. `desktop/src-tauri/` never parses host-specific config files directly.
2. **Decoupled from local Server installation**: Today `src/powercontext/ops/__main__.py` requires either `--target-file` or `--catalog-file`. Packaged Desktop already ships `resources/ops` and `resources/server/catalog.json` (`ManagedCatalog` mode) even before the user installs a local Server (`scripts/prepare_desktop_product.py`). Host-agent actions MUST execute under the verified Ops bundle without requiring `ManagedInstaller` to have an installed Server or database admission state, and MUST also support a `--host-only` / binding-independent mode when Ops is provisioned without a Server catalog.
3. **No breaking changes to existing Ops v1**: Existing local-Server actions (`inspect`, `config_validate`, `preflight`, `apply`, `resume`, `operation_status`, `cancel` under `protocol_version: 1`) remain unchanged. Agent actions are introduced under `protocol_version: 2` (with backwards support for `protocol_version: 1` requests in `src/powercontext/ops/protocol.py`), negotiated via the Ops bundle's pinned version so Desktop and its bundled Ops always agree.
4. **Offline-capable plugin packages & zero user-side toolchain prerequisites**: Phase 2 one-click installation MUST NOT rely on user-installed `git` or live GitHub `git clone`; it uses SHA-256-verified bundled/release-manifest plugin artifacts as its primary source. Furthermore, Desktop follows a self-contained runtime policy and MUST NOT block ordinary users with manual `uv` or `python3` installation requirements (see Section 3.4).

## 2. Qualified host tiers and platform alignment

Host eligibility is governed by two checked-in authorities:
1. `integrations/capabilities.toml` (declared availability, profiles, and capabilities)
2. Desktop's release-pinned allowlist in `desktop/src-tauri/src/ops_bridge/` and `src/powercontext/ops/agents.py`

### Phase 1 & Phase 2 initial qualified tier (Tier A)

| `host_id` | Display Name | Primary Config Surface | Binding Scope Kind | Enable/Disable Switch | Phase 2 Automated Uninstall |
| --- | --- | --- | --- | --- | --- |
| `codex` | Codex | `~/.codex` (`CODEX_HOME`), plugin cache `.mcp.json`, `credentials.json` | `workspace_dynamic` | Yes (`codex plugin` `enabled` state) | Yes (`CodexInstaller.remove`) |
| `claude-code` | Claude Code | `~/.claude` (`CLAUDE_CONFIG_DIR`), `settings.json`, `credentials.json` | `workspace_dynamic` | Yes (`claude plugin enable/disable`) | Yes (`ClaudeInstaller.remove`) |
| `dsh` | DSH | DSH profile (`web`/`desktop`) settings, `cordis.patch.yml`, `credentials.json` | `workspace_dynamic` | Yes (safe `cordis.patch.yml` enable/disable added to `DshInstaller` & `dsh_config.mjs` in Phase 2) | Yes (`DshInstaller.remove`) |
| `minimax` | MiniMax Code | `~/.minimax` (`MINIMAX_DATA_DIR`), `plugins/powercontext`, `mcp.json` | `workspace_dynamic` | Yes (`mcode plugin enable/disable powercontext@local` & `mcp.json` `enabled`) | No (no `remove()`; omits `"uninstall"`, card guides removal inside MiniMax Code) |

### Subsequent expansion tier (Tier B — incremental after per-host qualification)

`opencode`, `zcode`, `kimi-code`, `pi`, `workbuddy`, `hermes`, `openclaw`.

Adding a Tier B host requires implementing its Tier-1 read-only inspector, verifying its platform path rules and redaction tests, and adding its `host_id` to the allowlist — with zero wire-schema changes. Hosts without safe automated removal (`minimax`, `hermes`, `openclaw`, see `src/powercontext/cli/installation.py`) MUST omit `"uninstall"` from `supported_actions`; hosts without lossless enable/disable MUST omit `"toggle_enabled"`.

## 3. Two-tier probing, version resolution, and self-contained installation

### 3.1 Solving the sanitized `PATH` problem safely

`desktop/src-tauri/src/ops_bridge/trust.rs` intentionally runs `env_clear()` and supplies a minimal system `PATH` (`/usr/bin:/bin:/usr/sbin:/sbin` on POSIX; `%SystemRoot%\System32` on Windows). Executing interactive user login shells (`.zshrc`, `.bashrc`, PowerShell profiles) to recover `PATH` is explicitly **forbidden** because user shell profiles can hang, print arbitrary stdout, or execute untrusted code.

Instead, Tier-1 discovery and Tier-2 verification resolve host executables and app bundles deterministically using **curated, per-platform candidate locations** relative to the trusted `HOME` / `LOCALAPPDATA` / `APPDATA` / `ProgramFiles` roots already passed by `trust.rs`:

- **macOS**: `/opt/homebrew/bin`, `/usr/local/bin`, `$HOME/.local/bin`, `$HOME/.npm-global/bin`, `$HOME/.cargo/bin`, `$HOME/.volta/bin`, `$HOME/.bun/bin`, `/Applications/<App>.app`, `$HOME/Applications/<App>.app`, plus standard system `PATH`.
- **Windows**: `%LOCALAPPDATA%\Programs\*`, `%APPDATA%\npm`, `%LOCALAPPDATA%\Microsoft\WinGet\Links`, `%USERPROFILE%\.local\bin`, `%USERPROFILE%\.cargo\bin`, `%ProgramFiles%\*`, plus `%SystemRoot%\System32`.
- **Linux**: `/usr/local/bin`, `$HOME/.local/bin`, `$HOME/.npm-global/bin`, `$HOME/.cargo/bin`, `$HOME/.bun/bin`, plus `/usr/bin:/bin`.

When a host's config directory exists (`~/.codex`, `~/.claude`, etc.) with a valid PowerContext integration, but no binary is found in curated locations, Tier-1 reports `install_state: "config_only_cli_not_found"` (rather than falsely claiming `not_installed`), while keeping the configured endpoint and status visible and explaining that automatic CLI verification needs the CLI on a standard path.

### 3.2 Tier 1: Fast read-only local discovery & dual versions (`agent_discover`)

Invariants:
- **Strictly read-only**: zero writes to host files, zero temp directories created inside host homes.
- **Process-free & offline (routine polls)**: routine page loads and focus refreshes MUST NOT spawn host CLIs and MUST NOT make outbound network/HTTP requests.
- **Dual version resolution**:
  - **`plugin_version` and `update_available`**: read directly from the installed plugin manifest (`.codex-plugin/plugin.json`, `.claude-plugin/plugin.json`, `package.json`, `.minimax-plugin/plugin.json`) with zero subprocesses, and compared against Desktop's `bundled_plugin_version`.
  - **`host_version`**: prefers zero-subprocess metadata reads (macOS app `Info.plist`, sibling npm `package.json`, Windows PE version info). Only when static metadata is unavailable and the user explicitly triggers a manual refresh or single-host health check may Ops run `<cli> --version` in an isolated process group with a `<= 2 s` timeout and cache the result in memory, never blocking initial page rendering.
- **Per-host fault isolation**: an unreadable, malformed, or symlink-attacked config for one host produces `integration_status: "unreadable_config"` with a stable `diagnostic_code` for that host only; other hosts still complete normally.
- **Bounded file reads**: every inspected JSON/TOML/YAML file is read with a strict size cap (`<= 2 MiB`) and symlink/regular-file checks consistent with `authorization.py`.
- **Latency budget**: target `< 300 ms` across Tier A hosts for routine discovery; hard `ops_bridge` deadline `5 s`.

### 3.3 Tier 2: Isolated on-demand health check (`agent_verify`)

Invariants:
- Runs only on explicit user action (**Health check**) or as the final step of Phase 2 `apply`, for **one `host_id`** at a time.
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
   - Desktop's build pipeline (`scripts/produce_managed_resources.py` and `scripts/prepare_desktop_product.py`) packages SHA-256-verified Tier A plugin payloads (for example, under `resources/ops/plugins/<host_id>/` or verified release archives). Pre-built DSH bundles (`lib/index.js`, `lib/client.js`, `lib/assets/`) and static MiniMax manifests/skills are shipped ready to install.
   - `PluginSource` consumes the verified local payload directly (offline-capable, zero `git` dependency), reserving custom checkouts for explicit dev mode only.
2. **Zero user-side runtime toolchain prerequisites (stdlib-only plugins + Desktop-managed Python)**:
   - **Pre-install check scope**: Pre-install checks cover only prerequisites Desktop cannot install for the user — whether the Agent host itself is installed, whether a usable PowerContext Service exists, and whether existing host config files are readable. Missing `uv` or system `python3` MUST NOT be surfaced as a manual "install this toolchain yourself first" blocker.
   - **Eliminating third-party runtime dependencies in Codex plugin**: Migrate `integrations/codex/plugins/powercontext/settings.py` to a pure Python stdlib `@dataclass` implementation matching `claude_code_settings.py`, removing `pydantic-settings`, `typing-extensions`, and the `uv run` runtime requirement (eliminating both the `uv` prerequisite and `uv run` cold-start overhead inside Codex's 10-second Hook timeout budget).
   - **Unified binding to Desktop's managed standalone Python**: Packaged Desktop already ships a signed, SHA-256-verified standalone Python runtime inside `resources/ops/runtime/` (`scripts/prepare_desktop_product.py`). When installing Codex and Claude Code plugins, Desktop binds hook, `http_headers_helper`, `headersHelper`, and `statusLine` commands to Desktop's privately managed standalone Python interpreter at a stable managed runtime path (or synchronizes references automatically upon Desktop upgrades so existing plugin hooks never break across versions). This eliminates both `uv` and system `python3` dependencies (including Windows Store `python3.exe` alias traps and macOS Xcode CLT prompts).

## 4. State model and truthful fact separation

Consistent with [RFC 1455](1455-desktop-control-center.md) Section 11, every discovered host record separates five orthogonal dimensions:

### 4.1 `install_state` (host presence)

- `not_installed`
- `installed` (binary or app bundle found)
- `config_only_cli_not_found` (host config root found, CLI absent from curated locations)
- `unsupported_on_platform`

### 4.2 `integration_status` (PowerContext configuration state)

- `not_installed`: host is not installed and has no PowerContext config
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

Ops intentionally does **not** read Desktop's saved `profiles.json`. Instead, the Rust native layer correlates each host's `configured_endpoint` against Desktop's `ProfileView`s using canonical URL origin normalization:
- Scheme lowercased (`http` or `https`), hostname lowercased, default port elided (`:80` for `http`, `:443` for `https`), trailing slashes stripped, path `/mcp` suffix stripped by Ops before emitting `configured_endpoint`.
- Exact canonical origin match populates `matched_profile_ids: Vec<String>` and sets `service_relation`:
  - `active_service`: matches the currently active Desktop profile
  - `saved_service`: matches one or more non-active saved Desktop profiles
  - `other_service`: valid endpoint matching no saved Desktop profile
  - `none`: no configured endpoint
- **Loopback alias honesty**: `http://127.0.0.1:8000` and `http://localhost:8000` do **not** silently masquerade as identical strings; if a host uses a different loopback hostname on the same port and scheme as a local profile, Rust surfaces `endpoint_match_kind: "loopback_alias"` so the UI can note the hostname difference cleanly without dropping the association.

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
  "hosts": ["codex", "claude-code", "dsh", "minimax"],
  "refresh_host_versions": false
}
```
(`hosts` is optional; when omitted, Ops inspects all allowlisted hosts qualified for the current platform. `refresh_host_versions` defaults to `false` and is set to `true` only on explicit user manual refresh to allow bounded `<= 2 s` version fills for hosts lacking static metadata.)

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
      "supported_actions": [
        "verify",
        "toggle_enabled",
        "upgrade",
        "rebind",
        "set_capture",
        "uninstall"
      ]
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
  "host_version": "0.174.0",
  "plugin_version": "1.6.2",
  "verification_status": "verified",
  "checks": [
    { "id": "host_binary", "status": "ok", "code": "host_found" },
    { "id": "plugin", "status": "ok", "code": "plugin_installed" },
    { "id": "plugin_enabled", "status": "ok", "code": "plugin_enabled" },
    { "id": "mcp_configuration", "status": "ok", "code": "mcp_configured" },
    { "id": "authorization", "status": "ok", "code": "credential_valid" },
    { "id": "mcp_tools", "status": "ok", "code": "tools_discovered", "count": 63 },
    { "id": "server_liveness", "status": "ok", "code": "server_live" }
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
- `host_id`, `operation`, `options`
- `plugin_artifact_sha256` (when installing, upgrading, or repairing plugin files)
- `before_digest`: SHA-256 fingerprint of the target host's current PowerContext-relevant config files (guards against concurrent edits between preview and apply)
- `effects`: `{ "preserves_unrelated_config": true, "preserves_server_data": true, "requires_host_restart": true, "replaces_existing_endpoint": false }`
- `affected_targets`: allowlisted logical target descriptors (for example, `["plugin_registration", "mcp_config", "host_credential_file"]`, plus owner-only local preview paths stripped from exports)
- `existing_endpoint`: current normalized endpoint if any (so UI forces explicit confirmation when rebinding away from another Server)

`agent_apply` request mirrors `ops_apply`:
- Requires `{ "approval_id", "plan_id" }` validated by `OpsHost` against its in-memory native approval table (`APPROVAL_TTL = 600s`, one-time consumption, binding fingerprint check).
- Emits bounded progress events on `ops-progress` (`preparing` -> `installing_plugin` -> `configuring_transport` -> `verifying` -> `complete`).
- Persists durable operation status under `PowerContext/Ops/state` so `agent_operation_status` / `agent_cancel` / `agent_resume` follow the exact recovery model already proven in `ops_bridge`.

### 5.2 URL validation adjustment in `ops_bridge/wire.rs`

Existing `wire::endpoint()` in `desktop/src-tauri/src/ops_bridge/wire.rs` restricts local-Server endpoints to loopback `http://`. Host agents legitimately connect to remote HTTPS Servers (or explicitly consented remote HTTP Servers). Therefore, host-agent wire validation introduces a separate `agent_endpoint()` parser that:
- Accepts `https://` and `http://` URLs up to 2048 bytes with no control characters, no `username`/`password`, no `query`, and no `fragment`.
- Never relaxes `wire::endpoint()` for local-Server Ops actions.

### 5.3 Tauri IPC commands (`desktop/src-tauri/src/commands.rs`)

Phase 1:
- `ops_agent_discover(input: AgentDiscoverInput) -> Result<AgentDiscoveryReply, OpsBridgeError>` (supports `refresh_host_versions: bool` to distinguish routine discovery from manual refresh)
- `ops_agent_verify(input: AgentVerifyInput) -> Result<AgentVerifyReply, OpsBridgeError>`

Phase 2:
- `ops_agent_preflight(input: AgentPreflightInput) -> Result<AgentPreflightReply, OpsBridgeError>` (takes `host_id`, `operation`, `profile_id` instead of raw URL/secret when binding to a saved profile, plus optional `enabled`, `capture_prompts`, `scope_id`)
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

## 6. Security, privacy, and credential handoff

1. **Zero secret exposure to renderer**:
   - `agent_discover` and `agent_verify` read `credentials.json` strictly to validate permissions, schema, and URL match; token bytes never leave `authorization.py`.
   - In Phase 2, when `credential_mode` is `write_from_profile`, the renderer supplies only `profile_id`. After validating the user-approved `plan_id` matches that profile's exact normalized endpoint, Rust retrieves the bearer token from OS secure storage (`desktop/src-tauri/src/credentials.rs`) and writes it to a private, single-use `0600` temporary secret file descriptor (or passes it in a private temp file unlinked immediately after Ops reads it, referenced via an inherited fd / single-use private path inside `PowerContext/Ops`), NEVER via `argv`, environment variables visible in process lists, `plan` JSON, `bridge-operations.json`, or logs.
2. **Integrity of bundled plugin artifacts and managed runtimes**:
   - Bundled plugin payloads and any managed runtime binaries are pinned in the release manifest's SHA-256 chain; symlinks, path traversal, and hash drift are rejected before writes.
3. **Atomic host config updates & preservation of unrelated settings**:
   - All Phase 2 writes reuse `powercontext.cli.installation.publish()` atomic copy-backup-replace semantics so interrupted writes restore prior host files and unrelated MCP servers, plugins, and user settings are untouched.
4. **No silent takeover**:
   - If `before_digest` changes between `preflight` and `apply`, Ops rejects with `plan_stale`.
   - If the host currently points at a different endpoint (`existing_endpoint != target_endpoint`), `preflight` sets `replaces_existing_endpoint: true` and the Desktop UI requires explicit user acknowledgment before calling `apply`.
5. **Diagnostic export redaction**:
   - Session diagnostic exports (`session_observations`) record only allowlisted host IDs, status enums, versions, normalized error codes, and bounded latencies — never host file paths, usernames, prompts, or credentials.

## 7. Walkthrough against guide-level examples

1. **Local Server stopped, Codex installed and enabled**:
   - UI calls `ops_agent_discover`. Ops reads `~/.codex/plugins/cache/.../.mcp.json`, the plugin manifest, and `~/.codex/powercontext/credentials.json` without spawning `codex` or calling HTTP.
   - Ops returns `install_state: "installed"`, `integration_status: "configured"`, `plugin_enabled: true`, `configured_endpoint: "http://127.0.0.1:8000"`, `plugin_version: "1.6.1"`, `bundled_plugin_version: "1.6.2"`, `update_available: true`.
   - Rust correlates `http://127.0.0.1:8000` with the saved local service profile (`service_relation: "active_service"`).
   - The top service area truthfully displays `Stopped`; the Codex card below shows Switch ON, a calm note that the bound service is stopped, a subtle `Update available -> Update plugin` prompt, and an independent Uninstall button.
2. **Codex has 12 slow third-party MCP servers; user clicks "Health check"**:
   - UI calls `ops_agent_verify({ host_id: "codex", probe_native_mcp: true, probe_server: true })`.
   - Ops builds an isolated temporary `CODEX_HOME` retaining only PowerContext's plugin entry and runs `codex app-server` in a dedicated process group with a 10s sub-timeout.
   - Verification succeeds in ~2–3s with a structured checklist (`tools_discovered (63)`), terminates the process group cleanly, and leaves zero orphan processes.
3. **One-click Codex / Claude Code install on a clean machine without `git` or `uv` (Phase 2)**:
   - The user has only the local PowerContext service and Codex installed, with no `git`, `uv`, or system `python3`.
   - Clicking **Install** on the Codex card defaults straight to the single saved local service (no service dropdown) and previews the `ops_agent_preflight` plan.
   - User confirms -> `ops_agent_apply` installs from Desktop's SHA-256-verified bundled plugin payload with a self-contained managed runtime -> verification passes -> UI displays a reminder to open a new session or restart Codex, and the card transitions to Switch ON + Uninstall button.
4. **MiniMax Code one-click install and Switch toggle (Phase 2)**:
   - Clicking **Install** on the MiniMax Code card runs `MiniMaxInstaller.install` + `configure` using the offline bundled payload.
   - Afterwards, the user toggles PowerContext on/off directly via the card's Switch (`agent_set_enabled`) without reinstalling; because automated uninstall is unavailable for MiniMax Code, the card omits Uninstall and displays clear guidance to manage removal inside MiniMax Code.

## 8. Implementation phases and acceptance criteria

Both Phase 1 and Phase 2 are part of the complete delivery scope of this RFC, split into two sequential milestones to keep pull requests reviewable and deliver user value early.

### Phase 1 — Read-only discovery, dual versions, manual refresh, and isolated verification

1. **Ops producer (`src/powercontext/ops/`)**:
   - Add `agents.py` implementing Tier-1 read-only discovery for `codex`, `claude-code`, `dsh`, and `minimax` (including separate `disabled` state, `plugin_version`/`bundled_plugin_version`/`update_available`, and zero-subprocess/cached `host_version`), plus Tier-2 isolated `agent_verify` (including [#3085](https://github.com/oceanbase/powercontext/issues/3085) temporary `CODEX_HOME` isolation, MiniMax read-only snapshot verification, and process-group/Job Object cleanup).
   - Extend `protocol.py` and `__main__.py` with `protocol_version: 2` actions `agent_discover` and `agent_verify` without requiring an installed local Server.
2. **Desktop native bridge (`desktop/src-tauri/`)**:
   - Extend `ops_bridge/` with `agent_discover` / `agent_verify` wire parsers, `agent_endpoint()` URL validation, dedicated read lane, and canonical profile correlation.
   - Expose `ops_agent_discover` and `ops_agent_verify` in `commands.rs` and regenerate `desktop/ui/src/generated/ipc.ts`.
3. **Desktop UI (`desktop/ui/src/app/`)**:
   - Evolve **Services & Agents** into Plan A (compact top Services area + flat Agent card grid), wired to live discovery, dual version badges, manual refresh, and the itemized Health Check dialog; remove the release `agents = []` limitation while keeping manual prompt fallback prior to Phase 2 or when Ops is unavailable.
   - Provide full Simplified Chinese and English localization, WCAG 2.1 AA keyboard/screen-reader accessibility, and non-color-only status indicators.
4. **Phase 1 acceptance criteria**:
   - Python unit & fixture tests covering all `integration_status` (including `disabled`) / `credential_status` / `binding_scope_kind` states, dual version & `update_available` logic, malformed configs, symlink safety, zero secret leakage, and process-group cleanup on timeout.
   - Rust unit & mock-helper tests covering duplicate-key rejection, unknown-field rejection, host allowlist enforcement, loopback vs. HTTPS correlation, concurrency-lane isolation, and timeout handling.
   - Frontend Vitest tests covering the Plan A card grid, enabled/disabled/stopped/offline/remote-only/needs-repair/update-available/ops-unavailable states, and failed-poll retention.
   - Real-host qualification on at least macOS and Windows with genuinely installed Tier A hosts (explicitly reported separately from mocked tests).

### Phase 2 — Offline self-contained install, upgrade, Switch toggle, repair, and service/workspace binding

1. **Offline plugin packaging & self-contained runtime (`scripts/` + `integrations/` + `src/powercontext/cli/`)**:
   - Bundle SHA-256-verified Tier A plugin payloads in Desktop's product build pipeline (eliminating `git` and GitHub dependencies).
   - Migrate Codex plugin's `settings.py` to pure Python stdlib (removing `pydantic-settings` / `uv`), and bind Desktop-installed Codex and Claude Code hooks, credential helpers, and `statusLine` commands to Desktop's managed standalone Python runtime at a stable path.
   - Implement safe `cordis.patch.yml` enable/disable inside `DshInstaller` and `dsh_config.mjs` (modeling `disabled: true` as a first-class lossless paused state) so all four Tier A hosts offer a uniform Switch.
2. **Ops producer**: add `agent_preflight`, `agent_apply`, `agent_operation_status`, `agent_cancel`, `agent_resume` supporting `agent_connect`, `agent_upgrade`, `agent_set_enabled`, `agent_repair`, `agent_rebind`, `agent_set_capture`, and `agent_disconnect`, reusing `installation.py` + `publish()`, `before_digest` stale-plan guards, and private single-use credential handoff.
3. **Desktop native bridge**: extend `OpsHost` approval store and OS credential handoff (`credentials.rs` -> private fd/file, never renderer/argv/plan), plus durable recovery references.
4. **Desktop UI**:
   - Wire independent **Install / Upgrade / Uninstall** buttons, **Enable/Disable Switch**, and MiniMax Code guidance notes onto Agent cards;
   - Implement the single-service fast path and multi-service selector, plan-preview confirmation dialog, explicit `other_service` takeover warning, in-dialog **One-click repair**, and post-action restart/new-session reminders;
   - Add the clean, independent **Workspace Space Binding** entry point calling existing Server `set_scope_binding` + `shared:workspace`.
5. **Phase 2 acceptance criteria**:
   - Clean-machine verification of offline one-click install and upgrade without `git` or `uv` installed;
   - End-to-end tests verifying Switch toggling preserves configuration, atomic rollback on simulated mid-apply failure, preservation of unrelated MCP servers/plugins, `plan_stale` rejection on concurrent host-file edits, zero secret leakage across IPC/logs/state files, and real-host install -> health check -> Switch toggle -> upgrade -> repair -> rebind -> uninstall qualification.

# Drawbacks

- **Expanded Ops protocol and slightly larger installer size**: Maintaining `protocol_version: 2` alongside `protocol_version: 1` adds schema and parser code in both Python and Rust. Bundling verified static plugin payloads adds a few MiB to the Desktop package, traded for reliable offline installation free of `git`/GitHub failures.
- **Ops bundle coupling**: Automated discovery and installation rely on the packaged Ops bundle (`resources/ops`). Unpackaged dev setups without `ops-provision.json` must explicitly fall back to manual instructions or provide a dev target binding.
- **Curated path heuristics have edge cases**: Users who install Agent CLIs into non-standard custom directories outside curated paths will see `config_only_cli_not_found` (or `not_installed` before configuring) until they add the CLI to a standard path or use manual setup.
- **Host upstream drift**: Third-party Agent hosts evolve their config schemas, toggle mechanisms, and plugin paths independently; Tier-1 read-only inspectors and Phase 2 toggle adapters require ongoing maintenance alongside `src/powercontext/cli/`.

# Rationale and alternatives

1. **Keep manual prompt-copy only (`ConnectAgentDialog` as-is)**
   - *Rejected*: Leaves **Services & Agents** effectively hollow in release builds and forces non-technical users to manually inspect host configs and CLI commands to verify connectivity, contradicting `desktop/PRODUCT.md`.
2. **Implement host config parsers directly in Rust inside `desktop/src-tauri/`**
   - *Rejected*: Duplicates rapidly evolving host config, plugin, and transport-precedence rules already maintained in `src/powercontext/cli/` across 10+ hosts, causing inevitable status drift between Desktop and `powercontext doctor` / `powercontext setup`, and still cannot execute Phase 2 Python-based installers without Ops.
3. **Keep GitHub `git clone` and block install via preflight checks asking users to install `uv` / `python3`**
   - *Rejected*: Telling ordinary desktop users to manually install `uv`, `python3`, or `git` before clicking Install breaks the promise of one-click desktop setup and fails frequently on Windows and restricted corporate networks. Because Desktop already ships a verified managed Python runtime and `resources/ops`, bundled plugin payloads plus stdlib-only plugins bound to managed Python eliminate these prerequisites at the root.
4. **Keep Codex plugin's `uv run` manifest and bundle an extra private `uv` binary inside Desktop**
   - *Rejected*: While this avoids touching Codex plugin's `settings.py`, it adds ~15–30 MiB of platform binaries to Desktop installers, leaves `uv run` cold-start overhead inside Codex's 10-second Hook timeout budget, and still leaves Claude Code's system `python3` dependency unsolved on clean Windows/macOS machines. Migrating Codex plugin's `settings.py` to pure stdlib and binding both hosts to Desktop's existing managed Python solves both cleanly with zero extra binary bloat.
5. **Combine Install/Uninstall and Enable/Disable into one Switch, or split Agents into separate tabs by service**
   - *Rejected*: A single Switch cannot safely express "temporarily pause PowerContext while preserving the plugin and settings", and splitting Agents across tabs adds extra clicks to see overall status.
6. **Chosen design — Versioned JSONL contract over Desktop's pinned Ops bridge (`resources/ops`) + Plan A flat cards + separate Install/Switch controls + offline self-contained runtime**
   - *Why best*: Single source of truth with `src/powercontext/cli/` and `integrations/capabilities.toml`; works out of the box regardless of whether a local Server, `git`, `uv`, or system `python3` is installed; inherits audited SHA-256 bundle verification, plan-approval storage, bounded JSONL transport, and concurrency isolation; delivers an intuitive user workflow.

# Prior art

- **[RFC 1455](1455-desktop-control-center.md)** establishes the independent Ops helper boundary, explicit plan-approval model (`preflight` / `apply` / `operation_status`), and Section 11's requirement to distinguish declared capability, installed state, and observed verification.
- **PR [#3045](https://github.com/oceanbase/powercontext/pull/3045)** and `#2115`/`#2116` implemented the native Ops bridge (`desktop/src-tauri/src/ops_bridge/`), SHA-256 pinned `resources/ops` bundle provisioning, and bounded JSONL protocol that this RFC extends.
- **PR [#2988](https://github.com/oceanbase/powercontext/pull/2988)** defines canonical cross-host `shared:workspace` Scope bindings, informing how Desktop models `workspace_dynamic` hosts and the independent Workspace Space Binding entry.
- **Issue [#3085](https://github.com/oceanbase/powercontext/issues/3085)** documents concrete live failure modes (`codex app-server` third-party MCP timeouts and leaked grandchild processes), directly shaping the two-tier probe design and process-group cleanup invariants.

# Unresolved questions

1. **Windows Phase 1 host qualification & DSH multi-profile representation**:
   - Whether Phase 1 on Windows enables hosts incrementally per `integrations/capabilities.toml` platform qualification flags (marking unqualified pairs as `unsupported_on_platform`).
   - When both `web` and `desktop` DSH profiles exist on disk, whether to aggregate them into a single DSH card (with profile selection) or render separate entries (`dsh:web`, `dsh:desktop`).
2. **Bundling Ops in lightweight connect-only distributions**: Current recommendation is to treat `resources/ops` as the single producer and degrade honestly to manual prompt fallback whenever `ops-provision.json` is absent.

# Future possibilities

- **Tier B host expansion**: Qualify `opencode`, `zcode`, `kimi-code`, `pi`, `workbuddy`, `hermes`, and `openclaw` behind the same `protocol_version: 2` contract.
- **Gateway route awareness**: Surface whether hosts that support the local PowerContext gateway route (such as DSH in [RFC 3003](3003-dsh-gateway-model-route.md)) are currently using plugin-only capture vs. gateway whole-turn capture.
- **Workspace binding browser**: Once the Server exposes bounded `scope_bindings` listing, list all bound local project folders directly inside the independent Workspace Space Binding view with direct unbind/rebind controls.
