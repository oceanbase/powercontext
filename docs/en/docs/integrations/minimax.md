---
status: community
title: MiniMax Code
description: Connect the MiniMax Desktop marketplace plugin to PowerContext, or manage a local plugin with the CLI.
icon: minimax
---

# MiniMax Code

`community` · `experimental`

The PowerContext plugin provides the `powercontext-project-context` Skill and an MCP connection. MiniMax owns the MCP session. The plugin does not start the Server or automatically capture conversations. Desktop users can install it from the marketplace and add a personal MCP connection in the app; local CLI installation is covered separately below.

## Prerequisites and versions

Start a [PowerContext Server](../get-started/install-and-run.md) first, and make sure MiniMax can already run a model conversation. The instructions below use a Server on the same computer at `http://127.0.0.1:8000`. For a remote Server, use its actual HTTPS address and append `/mcp`.

If Server authentication is enabled, have its access token ready. For a personal service, the installation summary identifies the environment file containing `POWERCONTEXT_SERVER_AUTH_TOKEN`; see [personal Server configuration](../operate/deploy-server.md). Use this Server token, not a model provider API key. Keep it out of chat messages and screenshots. If authentication is disabled, leave the request headers empty.

The Desktop check used macOS, MiniMax Desktop 3.1.23, marketplace plugin 0.2.1, and PowerContext Server 1.6.1. The plugin manifest version is independent of the Server version. Other Desktop versions and platforms need their own checks. The Linux CLI qualification below is a separate result.

## Use the plugin marketplace

The screenshots use MiniMax's Chinese interface; menu labels change with the selected language.

### 1. Install and enable PowerContext

Open MiniMax Desktop's plugin marketplace, search for **PowerContext**, and install it. Confirm that it is enabled in the installed plugin list. Keep this marketplace plugin enabled so its Skill remains available.

![PowerContext enabled on MiniMax Desktop's Manage page](../../../assets/integrations/minimax/market-plugin.png)

### 2. Add your MCP connection

Open **Plugins & Skills → Manage → MCP → Add server**, then select **Form**. If a `powercontext` connection already exists in this list, use its ellipsis menu to **Edit** it instead of adding another entry.

| Field | Value |
| --- | --- |
| Server name | `powercontext` |
| Transport | `Streamable HTTP` |
| URL | `http://127.0.0.1:8000/mcp` |
| Enabled | On |

![Basic fields in the MiniMax MCP form: name, Streamable HTTP transport, and Server URL](../../../assets/integrations/minimax/mcp-connection-form.png)

For a Server with authentication enabled, scroll down in the same form, expand **Advanced options → Headers**, and select **Add header**:

| Field | Value |
| --- | --- |
| Key | `Authorization` |
| Value | `Bearer <PowerContext Server access token>` |

Replace the placeholder with the actual token, retaining `Bearer` and the space after it. Leave the OAuth fields empty when using this Bearer header. The value field can hide its contents; keep it hidden when taking a screenshot. Save the connection with **Add server** or **Save changes**. This form stores the personal MCP configuration; you do not need to edit `mcp.json` by hand.

![Authorization header in the MCP advanced options, with its value hidden](../../../assets/integrations/minimax/mcp-auth-form.png)

The screenshot uses a hidden example value. Enter your actual Server token when configuring your connection.

### 3. Test the connection and a real tool call

In the MCP list, open the `powercontext` entry's ellipsis menu and select **Test connection**. A successful test confirms that MiniMax can connect and obtain tools.

![Testing the personal PowerContext MCP connection in MiniMax Desktop](../../../assets/integrations/minimax/test-connection.png)

Then start a conversation, select PowerContext with `@` if needed, and ask:

> Use the configured PowerContext MCP connection to call `list_scopes` and show the available Scopes. Do not create or modify anything. If the call fails, report the actual error.

Check that MiniMax shows a real tool call and its result. An empty Scope list can be a successful response from a new Server. A model's statement that it is connected is not a substitute for the tool result. After this check, the [MiniMax walkthrough](https://powercontext.oceanbase.io/en/blog/building-durable-project-context/) shows how to save and recall project decisions.

With the versions listed above, the personal connection exposed 63 tools, passed **Test connection** in the UI, and completed real `list_scopes` and `continue_handoff` calls. See the [acceptance record](https://github.com/oceanbase/powercontext/blob/master/integrations/minimax/acceptance.md#desktop-marketplace-acceptance) for the exact scope and remaining unverified paths.

### If the official plugin still reports 401

Marketplace plugin 0.2.1 declares the local MCP URL without an Authorization header. Desktop 3.1.23 loads that connection separately from your personal MCP connection: adding the personal entry does not override the official one. The official connection can therefore return `401` from a protected Server while the personal connection works and the marketplace Skill remains available.

Test the personal entry and check its real tool result. If MiniMax exposes multiple PowerContext tool namespaces, use the namespace shown by the current tool list for the working personal connection; names and numeric suffixes are not fixed. If the personal connection also returns `401`, check its URL and Server token.

Do not edit the marketplace package cache or put credentials in the distributed plugin. Manage marketplace updates in MiniMax. The `setup` and `config agent minimax` synchronization described below manages a local installation under `plugins/powercontext`; it does not update the marketplace package.

## Install and select a target

This section and the CLI configuration, upgrade, and diagnostic sections below apply to local installations managed by `powercontext setup minimax`. They are not required for the Desktop marketplace procedure above.

Use Python 3.11+ and the PowerContext CLI. Install the CLI, Server, and local plugin from the same repository revision. For a pinned release, use its matching repository tag with `--ref`. Remote refs follow the existing branch/tag convention. To install a specific commit, check it out locally and use `--source`.

Native CLI tests cover the official npm `@minimax-ai/code` versions 0.6.9 and 0.7.2 on Linux x86_64 with Node.js 22.23.3. Plugin-only MCP tool injection is not reliably qualified in either version: the host can report a connected plugin without making its tools available to the model, including through `tool_search`. Upgrading to 0.7.2, or passing setup or doctor, does not resolve this limitation. These CLI findings do not establish the behavior of Desktop 3.1.23. See the [acceptance record](https://github.com/oceanbase/powercontext/blob/master/integrations/minimax/acceptance.md) for commands, diagnostic artifacts, and the evidence boundary.

The verified official CLI 0.7.2 installation flow keeps the private `powercontext` MCP entry created by setup enabled together with the complete local plugin. This provides MCP tools through the private connection and retains the plugin Skill. Removing or disabling the private entry in those official npm versions relies on the unqualified plugin-only path. Setup preserves an existing disabled preference; explicitly enable that private entry in `mcp.json` if you choose to use this verified path, then run `powercontext config agent minimax` and restart MiniMax.

```bash
powercontext setup minimax

# Repository root or the native plugin directory
powercontext setup minimax --source /path/to/powercontext

# A branch or tag containing the plugin, matched to your Server revision
powercontext setup minimax --source oceanbase/powercontext --ref <matching-tag>

# Explicit MiniMax data root and executable launcher
powercontext setup minimax --source /path/to/powercontext \
  --minimax-data-dir "/path/to/MiniMax data" \
  --minimax-command /path/to/mcode
```

The destination is `<data root>/plugins/powercontext`, including hidden files, Skill references, icon, and license. `--minimax-data-dir` takes precedence over nonempty `MINIMAX_DATA_DIR`, then `MAVIS_DATA_DIR`, then the saved installation target. Without these choices, the installer asks the selected CLI's `plugin marketplace list --json` for its local directory, including native profile/build selection. If the CLI is missing, the default is `~/.minimax`; a selected `MAVIS_PROFILE` requires an explicit data root in that case. Older or custom builds whose marketplace response cannot be interpreted require `--minimax-data-dir`.

The launcher comes from `--minimax-command`, the saved launcher for the same data root, or `mcode` on PATH. An invalid explicit or saved launcher fails before installation. Launch MiniMax with the selected data directory. Native discovery checks run against a disposable snapshot of that installation, with its local plugin enablement state. Setup saves the target for later `doctor minimax` and `config agent minimax` commands. Environment directory overrides still take precedence over that saved target.

Interactive `powercontext setup` includes MiniMax. Multiple agents share the same setup behavior:

```bash
powercontext setup codex minimax --source /path/to/powercontext --json
powercontext doctor minimax --json
```

## Run the plugin-only source fix

The [MiniMax readiness fix](https://github.com/hidb4ai/minimax-code/commit/0ea69bd04c90cc151cae2eff9d5b7b4465d3c7dc) waits for plugin MCP discovery and inventory publication before capturing a turn's tools. The Linux source build passes plugin-only invocation in the affected environment, including 6-second and 11-second inventory delays. This is a pinned community source build based on MiniMax's public 0.7.2 synchronization branch; the official npm package does not contain this patch. [Upstream issue #570](https://github.com/MiniMax-AI/minimax-code/issues/570) tracks adoption.

Use Node.js 22.23.3 and the repository's pinned pnpm version to build the launcher:

```bash
git clone --branch fix/plugin-mcp-turn-readiness-0.7.2 https://github.com/hidb4ai/minimax-code.git
cd minimax-code
git checkout 0ea69bd04c90cc151cae2eff9d5b7b4465d3c7dc
pnpm install --frozen-lockfile
pnpm build
powercontext setup minimax --source /path/to/powercontext \
  --minimax-data-dir "/path/to/MiniMax data" \
  --minimax-command "$PWD/dist/cli.js"
```

Launch this same `dist/cli.js` with `MINIMAX_DATA_DIR` set to the selected data directory. Setup saves that launcher for subsequent configuration and diagnostics. Keep the plugin enabled and its URL/credentials synchronized before choosing to disable the private entry for plugin-only execution. Returning to an unpatched launcher restores the official-version qualification limit. See the [acceptance record](https://github.com/oceanbase/powercontext/blob/master/integrations/minimax/acceptance.md) for the source revisions and validation boundary.

## Configure a protected or remote Server

Local setup defaults to the local Server or preserves an existing native MCP endpoint. To select a different endpoint:

```bash
powercontext setup minimax --source /path/to/powercontext \
  --server-url https://memory.example
```

Supply credentials through `POWERCONTEXT_MINIMAX_AUTHORIZATION`, or the shared `POWERCONTEXT_CLIENT_API_TOKEN`, in the process environment or setup `--env-file`. The installer stores a literal Bearer header in `<data root>/mcp.json` and synchronizes enabled private connection settings into the installed `plugins/powercontext/powercontext.mcp.json`. The source/distributed package and installation record contain no credentials. Enter secrets without exposing them in shell history. On Linux/macOS, setup creates or updates these connection files with owner-only permissions; an unchanged disabled private configuration retains its existing permissions. Protect both installed connection files with appropriate ACLs on Windows.

Setup merges only the PowerContext server entry, preserving other MCP servers, unknown fields, headers, and an existing disabled preference. Existing credentials are retained. Upgrades also retain the installed plugin connection when the private entry is absent or disabled. A disabled private entry keeps its URL unless an endpoint is explicitly supplied through `--server-url` or the supported setup URL environment/file settings. With no entry changes, its entire private configuration file is left byte-for-byte unchanged. Supplying only a new credential rotates that entry’s credential at its existing URL without enabling it. The setup/config result reports `private_mcp_state`; a disabled entry remains inactive until the user enables it, and doctor continues to probe the effective bundled connection. Moving an authenticated entry to another endpoint requires an explicit replacement credential; setup will not silently forward the old credential. Malformed private configuration fails before package installation.

MiniMax exposes private and plugin MCP connections independently, potentially with names such as `powercontext` and `powercontext_2`. Setup/config synchronize their URLs and headers when the private entry is enabled, so both tool sets reach the selected Server. With a disabled private entry and no explicit endpoint, the plugin connection is preserved, and rotating a dormant private credential does not copy it into the active plugin connection. An explicit endpoint also configures the active plugin connection. Doctor reports mismatched enabled connections as a failure; rerun setup or `config agent minimax` to reconcile them. Configure literal URLs and headers; the supported private configuration does not expand `${TOKEN}` placeholders. Setup's remote HTTP consent governs PowerContext's own configuration and diagnostic requests; it does not bypass MiniMax's native HTTP/TLS restrictions. Prefer HTTPS. Doctor reads the native endpoint and headers, rather than treating a global PowerContext token as the host's credentials.

## Reinstall, upgrade, and recover

Repeat the setup command with the desired source/ref. The installer records its managed file hashes under the PowerContext data root, keyed by MiniMax data directory. It updates those files, removes unchanged obsolete managed files, and preserves user-created files and unrelated plugins. A modified managed file or a new package path colliding with user content, a directory, or a file used as its parent causes a conflict before replacement. The staged package is checked before publication; user-created files are not added to the managed inventory.

An identical manually copied package can be adopted while keeping extra user files. A different unmanaged package is rejected. Back it up outside the MiniMax `plugins` directory, preserve its private connection settings, and reconcile custom changes before retrying. Do not leave a second PowerContext package under another immediate plugin directory.

Package publication restores the prior package and ownership record on failure. Connection publication restores the prior private/shared configuration on failure. Setup reports a completed package installation separately if subsequent connection configuration fails. If interrupted publication leaves a recovery backup, restore the indicated backup before retrying.

## Understand verification results

- `package`: the native manifest and referenced local resources are present.
- `native`: MiniMax loads a disposable snapshot of the local `powercontext` plugin and its enablement state, checking the expected version and at least the required Skill/MCP counts. Counts do not establish resource names or an active MCP session. A successful command that omits the plugin fails this check.
- `server_liveness` / `server_readiness`: the selected Server responds and reports its readiness.
- `server_access`: the CLI accesses Server info with the effective native headers. It does not prove that MiniMax established a connection or invoked a tool.

These checks inspect the local installation and require `mcode` or an executable supplied through `--minimax-command` for native verification. Files copied with no CLI are reported as installed with degraded native verification and a nonzero overall exit. A missing CLI or local `plugins/powercontext` directory does not establish that a Desktop marketplace installation failed; use its UI connection test and a real tool call instead.

Doctor does not install, rewrite configuration, enable plugins, or initialize the real data directory. The CLI writes runtime records only inside a private temporary snapshot, which is removed afterward. Verification needs temporary space for the plugin and a copy of the native state database/WAL used to read enablement; unrelated sessions and provider state are not imported into the diagnostic runtime. Unsupported native state formats fail explicitly. Before the first setup, supply `--minimax-data-dir` or a directory environment override when using a native launcher; doctor does not start that launcher against the real home directory to discover a target.

Refresh the Local catalog with `Ctrl+R` in `/plugins`, or restart MiniMax, using the same data directory. Preserve user disablement during upgrades. To enable it deliberately, run the selected launcher's `plugin enable powercontext@local --json`, with the target data directory in `MINIMAX_DATA_DIR`, then rerun doctor. Restart after changing a connection that has already been used. Verify a real MCP tool result in MiniMax separately from the CLI checks.

## Remove the plugin

`powercontext setup minimax --remove` is not supported for MiniMax: MiniMax keeps plugin enablement in its own state, which setup neither changes nor records, so deleting the files could leave an enabled plugin that no longer exists. Disable and remove the plugin in MiniMax.
