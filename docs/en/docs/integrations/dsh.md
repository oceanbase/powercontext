---
title: DeepSeek Harness
description: Install the PowerContext DeepSeek Harness plugin, configure scoped recall and prompt capture, and verify its native tools.
status: community
icon: deepseek
---

# DeepSeek Harness

`community`

## Install a published npm package

For a version available on npm, open **Plugins → Add plugin** in DSH Web or Desktop, enter `powercontext-dsh`,
and click **Install**. To pin a version, enter `powercontext-dsh@<version>`. Select the official npm registry if
the Mainland China mirror has not synchronized the version. The npm archive includes built code and its bundle
patch; no checkout or TypeScript build is needed.

The plugin connects to a separately running PowerContext Server. Install a matching Server and configure its
connection using the instructions below; npm installation does not start or configure the Server. The default
endpoint is `http://127.0.0.1:8000`, and saved `powercontext setup dsh` connection settings are recognized.
After installation, restart DSH if requested and run `/pc doctor` in a session. Check both Server readiness and
native MCP discovery before validating capture and recall.

The same package also exposes an independent browser entry, `./client`. After restart, DSH Web and Desktop show a
PowerContext status control above the account area. If the control is absent, the host did not load the browser
entry; existing tools and lifecycle behavior remain available, so this is not a Server failure. Click the control
for connection diagnostics, version controls, and the **Open Dashboard** action. With a selected conversation,
the existing Dashboard opens in DSH's right sidebar.

The npm version follows the PowerContext Release: `1.6.0rc1` maps to `1.6.0-rc.1`, with equivalent `alpha` and
`beta` suffixes. Stable releases use `latest`; prereleases use `next`. Verify the selected npm version exists
before installation. Local `.tgz` installation verifies the archive path, not npm or mirror availability.

## Install matching Server and plugin versions

Install DeepSeek Harness Web or Desktop. The P1/P2 Web and Desktop bundled-runtime acceptance was run against
the official `0.2.2-rc.1` prerelease (published on 2026-11-04). The deterministic SDK runtime contract tests remain pinned to their older fixture.
Do not infer support for another DSH release from this result. Choose one PowerContext installation path and keep
the Server and plugin together.

For this guided-setup build:

```bash
uv tool install --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"
powercontext setup dsh
```

Keep the Server package and the plugin on this same source branch when following this website's walkthrough.

For development, install both components from one checkout and record its commit:

```bash
git clone --branch master https://github.com/oceanbase/powercontext.git powercontext-dsh-dev
git -C powercontext-dsh-dev rev-parse HEAD
uv tool install --force "./powercontext-dsh-dev[cli,server]"
powercontext setup dsh --source ./powercontext-dsh-dev
```

To update, run `git -C powercontext-dsh-dev pull --ff-only`, record the new commit, and repeat both installation
commands. A local source must contain the checked-in built `lib/index.js`.
`setup dsh --source oceanbase/powercontext --ref master` creates a new checkout and clones the requested ref on each
installation. Repeating it resolves the current moving branch again; it does not reuse an earlier checkout. Update
the Server from the same ref as well, and restart DSH after reinstalling the plugin. With `--json`, read
`hosts.dsh.result.plugin_path` and run `git -C <plugin_path> rev-parse HEAD` to record the plugin commit;
record the Server checkout commit separately.

Without `--profile`, setup, doctor, and removal use the profile saved for the selected DSH home, or `web` when that
home has none. Select a profile explicitly with `--profile`:

```bash
powercontext setup dsh --profile web
powercontext setup dsh --profile desktop
powercontext doctor dsh --profile desktop
```

Each profile installs under `$DSH_HOME/profiles/<profile>` (`DSH_HOME` defaults to `~/.dsh`). Setup calls
`dsh plugin --profile <profile> add`, which installs the package and enables its bundle in that profile's
`package.json`. The bundle supplies its own patch. Setup preserves every profile's user `cordis.patch.yml` and does
not enable the plugin in other profiles.

Profiles other than `desktop`, such as `tui` or a profile that another application creates, are set up the way Web
is: through the npm/pnpm `dsh` on PATH, or the command that `--dsh-command` names. A profile name starts with a
letter or digit and contains only letters, digits, `.`, `_`, and `-`. When the profile does not exist yet,
`dsh plugin` creates it with the bundles of the DSH profile template of that name, or with DSH's default bundles for
any other name; before that, setup checks those bundles together with the existing patches in the DSH home.

Desktop requires its **Desktop-installed command**, not npm/pnpm dsh. Open Desktop once to initialize its
profile, use **Manage dsh Command…** to install the command, open a new terminal, then fully quit Desktop
before setup. Closing the window may only hide it. Setup searches PATH for the Desktop carrier even when
an npm shim comes first. If it is not registered on PATH, pass its installed launcher explicitly:

```powershell
powercontext setup dsh --profile desktop --dsh-command "D:\Apps\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"
```

On macOS the launcher is `DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh`.
`--dsh-command` also works with `doctor dsh`. Packaged Windows/macOS Desktop layouts are supported;
unpackaged development launchers are not. Desktop inspection uses the application's Electron runtime and
configuration APIs without booting plugins. Registration success does not establish running-host readiness:
reopen Desktop and run `/pc doctor`. Setup does not start the Server or quit Desktop for you.

The profiles of one DSH home share the saved `hosts.dsh` connection settings and
`$DSH_HOME/powercontext/credentials.json`. Use the same Server for all of them; changing the shared URL affects every
profile that has no native override. Credentials remain bound to their saved Server URL. Install into each profile
separately if you use more than one.

Existing UI and model patches can remain in place. Setup checks the composed PowerContext connection settings;
see [remote connection configuration](../operate/connect-remote-server.md) for conflicts and dynamic configuration limits.
The check includes children of `group: true` groups and groups named `@deepseek-ai/cordis-plugin-group` or `cordis:group`;
multiple PowerContext entries are rejected before installation and during the installed-configuration check.
Native `@deepseek-ai/cordis-plugin-include` and `cordis:include` trees are checked with the selected host's
YAML/JSON parser and include patches. Relative paths start at the profile directory; nested includes resolve
from their containing file's directory. Unrelated UI/model expressions remain unevaluated during setup.
Enabled include files must already exist. Cycles, unsupported file types or URLs, dynamic paths or patch structure,
and unverifiable group children fail before connection settings or credentials are saved.

An unset, empty, or whitespace-only `DSH_HOME` selects `~/.dsh`. A nonblank path keeps its leading and trailing
spaces. These rules apply to configuration inspection, stored credentials, plugin dependency lookup, and the saved
record that setup, doctor, and removal use.

Setup does not start the Server. Restart DSH after installation.
The model-facing PowerContext surface is registered through DSH's native `@deepseek-ai/dsh-mcp-client`.

Recall queries exclude current DSH `runtime-context` messages (including cleared-context markers) and legacy
`@deepseek-ai/dsh-system-prompt` plugin snapshots, so host catalogs cannot displace the user request.

With `powercontext setup dsh --json`, `hosts.dsh.setup: "complete"` records completed installation/configuration.
Registration is reported separately at `hosts.dsh.checks.plugin.checks.registration: "present"`. The plugin check
also reports package capability independently: `browser_client`, `client_declaration`, and `asset_export` are
`present` or `missing`, and `host_bundle` reports the Host half. A missing browser client is a headless
installation: existing tools continue to work, but the sidebar status is unavailable. Setup reports this rather
than treating it as a Server error. The same report includes Server diagnostics, so its top-level `ok` can be
`false` and its exit code 1 even after installation completed. Inspect the failed entries under
`hosts.dsh.checks`, start or correct the selected Server, and rerun `powercontext doctor dsh --json`. This command
includes separate Server probes; registration itself does not prove running-session connectivity. Restart DSH and
use `/pc doctor` to verify the active session.

### Other DSH homes

An application can run DSH with its own `DSH_HOME`. Run setup, doctor, and removal with the same `DSH_HOME` to
connect, check, or disconnect that home:

```bash
DSH_HOME="$HOME/Library/Application Support/Example/dsh" powercontext setup dsh --profile example-acp
DSH_HOME="$HOME/Library/Application Support/Example/dsh" powercontext doctor dsh
DSH_HOME="$HOME/Library/Application Support/Example/dsh" powercontext setup dsh --remove
```

Each home keeps its own Skill, credential, and saved profile and DSH command, so connecting one home does not
replace another home's connection. The Server URL and HTTP consent in `hosts.dsh` stay shared by every home,
because the plugin reads them without knowing its home. Run each command with the DSH command that manages that
home on PATH, or pass `--dsh-command`. `powercontext doctor` without agent names checks DSH only when the selected
home has a record, so another home's connection does not show up as a failed check of `~/.dsh`.

The Client settings record the default home `~/.dsh` in the top-level `profile` and `dsh_command` fields of
`hosts.dsh`, which earlier releases also read. Every other home has a record under `hosts.dsh.homes`, keyed by
its resolved absolute path:

```json
{
  "server_url": "http://127.0.0.1:8000",
  "allow_insecure_http": false,
  "profile": "web",
  "dsh_command": null,
  "homes": {
    "/Users/me/Library/Application Support/Example/dsh": {"profile": "example-acp", "dsh_command": null}
  }
}
```

The top-level fields always belong to the default home, including a record from an earlier release that has no
`homes`, or only the Server URL. A record that an earlier release saved while `DSH_HOME` named another directory is
therefore read as the default home's. To record that home, rerun `powercontext setup dsh` with that `DSH_HOME` and
the same `--profile`, plus `--dsh-command` if the original setup used one; without `--profile`, setup records `web`
for a home that has no record.

## Start the Server and the host

For automatic Source-to-Memory extraction, generate and validate a Server configuration:

```bash
powercontext config init --output powercontext.env
powercontext config validate --env-file powercontext.env
powercontext server run --env-file powercontext.env
```

The Server runs in the foreground; keep this terminal open. Enable generation and scheduled processing.
Embedding enables vector/hybrid retrieval; it is not required for explicit Memory writes or full-text search.
A model-free Server can be healthy while extraction is disabled and recall is empty.
See [the complete Memory loop](../get-started/configure-models.md) for provider and processing configuration.

In another terminal, point DSH at that Server and launch the host:

```bash
export POWERCONTEXT_DSH_BASE_URL=http://127.0.0.1:8000
dsh web
```

In PowerShell, use `$env:POWERCONTEXT_DSH_BASE_URL = "http://127.0.0.1:8000"` before `dsh web`.
If the Server listens elsewhere, change the URL accordingly. Use `POWERCONTEXT_DSH_AUTHORIZATION` for authentication.
Do not copy Server model credentials into the plugin configuration. Leave `POWERCONTEXT_DSH_SCOPE_ID` unset for
the Server default/workspace binding, or set it to an existing Scope intentionally.

Environment overrides take precedence over plugin patch values, which take precedence over defaults. They must be
present in the process launching DSH; changing another terminal's environment does not update a running host.

## Use a custom Responses API provider

The plugin registers the Server's MCP tools with DSH, and DSH sends their definitions with every model request. A
custom `llm-pi-ai` provider that declares `api: openai-responses` sends function tools without a `strict` field
unless it sets `compat.supportsStrictMode`. The OpenAI Responses API applies strict mode to a function tool that
omits the field, and it fails a request that carries the PowerContext tool definitions in that mode. The stream ends
with `server_error`, and DSH reports:

```text
dsh: PI_AI_ERROR: An error occurred while processing your request.
```

Set the switch on the provider in the profile's `cordis.patch.yml`:

```yaml
- id: llm-pi-ai
  config:
    providers:
      my-openai:
        displayName: OpenAI
        api: openai-responses
        baseURL: https://api.openai.com/v1
        apiKeyEnv: OPENAI_API_KEY
        compat:
          supportsStrictMode: true
        models:
          - id: gpt-4.1-mini
            contextWindow: 400000
            maxTokens: 8000
```

With the switch, DSH sends every function tool with `strict: false` and leaves its JSON Schema unchanged. A model
entry accepts the same `compat` block when only some models of the provider need it. Models that DSH serves from its
installed catalog, such as those of the built-in `openai` provider, already send `strict: false`, and providers that
use `api: openai-completions` are not affected. The provider for the
[PowerContext gateway](#point-dsh-at-the-gateway) is a custom Responses provider and needs the switch.

## Optional long-term memory for dsh-pet

Pet chat in DSH Web and Desktop can recall older preferences from a dedicated PowerContext Scope while keeping the pet's
native persona, recent window and local history. The adapter is separate from the ordinary DSH agent plugin
and is off by default. The initial combination is DSH `0.2.2-rc.1`, dsh-pet `0.4.8`, and the adapter
and Server from the same PowerContext checkout or release. Desktop acceptance covers the macOS arm64 app.
Standalone pets do not use the adapter.

Create a [separate Scope](../workflows/scopes-and-access.md) for each pet on the Server. Use the exact pet
instance ID (the built-in default is `main`) and Scope ID. The selected profile must already contain one
enabled dsh-pet entry. Configure generation and [Memory processing](../get-started/configure-models.md)
on that Server to turn eligible text exchanges into searchable Memory.

Run `powercontext setup dsh` in a terminal to configure pet memory for the first time. If the selected profile
already has a compatible dsh-pet enabled, setup offers to enable long-term memory. Confirm, enter the pet instance
ID (Enter accepts `main`), and select a dedicated Scope by number or enter its exact ID. Skipping keeps pet memory
off and ordinary DSH setup completes. Rerunning setup without pet options preserves an existing pet memory configuration.

For scripts, piped input, or `--json`, opt in with both explicit options:

```bash
powercontext setup dsh --profile web --server-url http://127.0.0.1:8000 \
  --dsh-pet-memory on --dsh-pet-bind main=<PET_SCOPE_ID>
```

For Desktop, use `--profile desktop` instead. Initialize that profile by opening the installed DSH
Desktop app once, then fully quit it before running setup. Use its [Desktop-installed command](#install-matching-server-and-plugin-versions).
Web and Desktop have separate pet bindings and delivery queues. Set up each profile you want to use.

Replace `<PET_SCOPE_ID>` with the actual ID, without the angle brackets. Repeat `--dsh-pet-bind` for other
pets, with a different Scope each time. The bindings supplied to `on` are the complete set for that profile.
Remote Servers require HTTPS and authentication; use the normal URL-bound DSH credential configuration.
A loopback Server with authentication disabled must be reachable without credentials. Pet memory does not send
a stored DSH credential to that Server.
With access enforcement enabled, the credential needs Scope read and contribution access.
Setup uses the dsh-pet already enabled in the selected profile and only installs the PowerContext memory adapter.
A missing, disabled, ambiguous or incompatible pet does not block ordinary DSH setup. Check the separate
`dsh_pet_memory` result to see whether the adapter was enabled.

Restart the selected host, then run `powercontext doctor dsh --profile web` or
`powercontext doctor dsh --profile desktop`. Provider registration,
recall, pending delivery and Source acceptance are separate observations. A Source acceptance does not
mean the Server extracted a Memory. Recall is limited to the bound Scope; an empty result, outage or
timeout leaves the original chat input intact. If the single provider slot is occupied, the adapter leaves it alone.

Opting in sends newly completed text questions and replies to the configured Server. That Server may
process the text with its configured model providers, and recalled text is passed to the pet's chat model.
Attachments and past local history are excluded. The private local queue retains up to 128 records per
binding and skips records older than seven days. Retrying an already queued record reuses its Source
identity and payload. Changing the Server identity or Scope never sends the old queue to the new destination.

```bash
powercontext setup dsh --profile web --dsh-pet-memory off
powercontext setup dsh --profile web --dsh-pet-memory off --discard-dsh-pet-pending
```

The first command stops recall, capture and delivery. The second also discards unsent records for this profile.
Use `--profile desktop` to change the Desktop profile instead. Neither retracts a request the Server already accepted. Clearing the pet's local chat does not clear this queue
or delete remote Sources or Memories. Restarting or enabling the exact same binding again can retry its remaining
pending records; run one DSH host per profile.

## Sidebar status and diagnostics

The sidebar control appears above the account area. Its color and accessible label are always paired:

| State | Meaning |
| --- | --- |
| Gray | Not configured, disabled, or not a verified owner-local host |
| Yellow | Connecting, retrying, or an expired observation being re-verified |
| Green | Liveness, readiness, and the required PreparedContext capability were verified |
| Red | Connection, DSH authentication, or a required capability failed |

Clicking the control opens a diagnostics panel in Simplified Chinese by default. The language icon
switches to English; an explicit choice persists in the current browser's local storage, with Chinese as the
fallback. The compact view shows connection state, Server address, workspace and Scope. Expand **Technical details**
for the conversation ID, deployment mode, authentication source (never the credential), readiness dependencies,
context schema and automatic-path observations.
The footer shows the running plugin version. **Technical details** shows the connected Server's package version
from `GET /v1/server-info`. Unsupported metadata endpoints, failed reads or expired connection observations show **Unknown**, never
the plugin version or API contract version. The bounded metadata read does not determine readiness.
The panel reuses the same in-memory `RuntimeStatus` as `/pc`, rather than reconstructing history from logs.
It never calls a model, sends a diagnostic prompt, or polls `/pc doctor`.

The bridge is the plugin-owned authenticated route `GET /powercontext/status`. DSH's existing `requestRejection`
runs first and is never weakened. The route must also reach a verified local owner surface:

- DSH Desktop is detected from the managed `desktop` profile context provided by the Desktop Host. An Electron
executable running a Web profile is not treated as Desktop authority.
- DSH Web is accepted only for a loopback request when the owner explicitly sets `ownerLocal: true` (or
  `POWERCONTEXT_DSH_OWNER_LOCAL=true`). Set this only on your own local Web host.
- A non-loopback request, an SSH-launched host, or an unconfigured Web host is rejected. The UI reports
  non-loopback requests as an actionable failure, and SSH-launched or unconfigured Web hosts as gray unconfigured;
  none is silently labeled local.

For an explicitly local Web host, add this to the profile or home `cordis.patch.yml`:

```yaml
- id: powercontext-dsh
  config:
    ownerLocal: true
```

Or set the environment variable before starting `dsh web`:

```bash
POWERCONTEXT_DSH_OWNER_LOCAL=true dsh web
```

Do not set this for a remote, shared, container, or SSH-forwarded host. The status route only reports the connection;
handoff uses separate owner-local actions and preflight checks.

While the page is visible, the client refreshes every ten seconds. It pauses while hidden, re-verifies immediately
on return, backs off from two to thirty seconds after a failure, and marks a success older than thirty seconds as
stale instead of leaving it green. A 401/403 from DSH, an offline Server, a failed readiness dependency, or a
missing context schema produces a distinct diagnostic. The panel shows only allowlisted status fields; it never
prints the launch token, Authorization value, or a bearer header. A conversation switch changes the observed
session and invalidates responses from the previous selection. With no conversation, the panel says so and does
not create one.

Updating and restarting the plugin preserves the existing profile and connection settings. Uninstalling it removes
the browser entry, the `/powercontext/status`, `/powercontext/dashboard`, `/powercontext/updates`, and handoff routes,
subscriptions, and timers. A headless host or a package without the browser entry keeps the tools and lifecycle hooks.

### Check for PowerContext updates

The local DSH Host checks published PowerContext releases shortly after startup and every hour, even when the panel
is closed or the Server is offline. To check immediately, use the refresh icon in the version footer. The footer
links to the release notes, and the control's tooltip describes the check or installation state. Checks never install
an update. The default channel is stable; set `updateChannel: preview` in the plugin patch to include prereleases,
or set `updateHold: true` to keep the installed plugin version.

When the matching Server is already running and DSH can verify the exact compatible package on an eligible npm source,
the icon becomes **Update**. Select it to let DSH install the plugin in the current profile. Finish active turns first.
You can close the panel while installation runs; reopen it to check progress. If DSH asks for a reload or restart,
the running version changes only once the new plugin loads. If the registry does not have the package yet, check again later. Linked
checkouts, Git installs, archives, and custom registries retain their existing update workflow. Tests cover the
npm update capability reported by DSH `0.2.2-rc.2` using a simulated plugin manager. They do not verify installation
from the public npm registry or the full workflow on a real rc.2 host.

**Technical details** links to the [Server upgrade guide](../get-started/install-and-run.md#update-or-replace-an-installation).
Use the deployment's supported process for updating, restarting, and, when required, migrating its database.

## Open the Dashboard in DSH

Enable the [PowerContext Server Dashboard](../operate/configuration.md) explicitly before using this entry. From a
selected DSH conversation, click **PowerContext** above the account area, then **Open Dashboard**. The existing
Dashboard opens in the right sidebar: DSH Web uses its Browser iframe, while the 0.2.2-rc.1 Desktop release uses
an isolated Browser webview. The diagnostics panel remains available from the same PowerContext control. The
Dashboard's own permissions and write confirmations still apply.

The selected conversation's workspace binding determines its Scope. Switching conversations and opening the
Dashboard again selects the new Scope. If no conversation is selected, the panel offers **Open in browser** for
the Server's default Dashboard entry; it does not create a conversation. The local Host checks Dashboard
availability through the DSH-authenticated `GET /powercontext/dashboard` route. The returned URL contains only
the Dashboard path and selected Scope, never a token. The Browser signs in directly to PowerContext when Server
token authentication is enabled; DSH's Server credential is not copied into the page. Sign-in returns to the
selected Scope. A failed sign-in stays on the Dashboard login page for correction.

For local DSH Web, use the same scheme and loopback hostname for DSH and the Server Dashboard; the ports may
differ. For example, use `http://127.0.0.1` for both. If one uses `localhost` and the other uses `127.0.0.1`,
the iframe cannot keep the Dashboard sign-in cookie. The panel explains the mismatch and offers **Open in browser**
for the same Scope.

If Dashboard is disabled, the panel says to enable it in Server configuration. A rejected Host credential or an
unavailable Server is reported separately; the API connection status is not changed by Dashboard availability.
If the DSH Browser container is unavailable, the panel keeps diagnostics open, reports that it could not open
the sidebar, and offers **Open in browser**. A Browser navigation failure is shown by DSH's Browser tab; refresh
it after restoring the Server.
PowerContext Server rejects Dashboard startup with a custom authentication Provider; diagnose that Server startup
error separately from Browser loading. This plugin neither enables Dashboard nor changes Server authentication.
The browser entry has been exercised on the official DSH 0.2.2-rc.1 Web and Desktop release; other host releases
need their own container acceptance.

## Hand off current work to another agent

Select **Hand off to another agent** below the latest completed assistant reply, then choose a target
from the menu on the right. The plugin checks the installed version and shows the available handoff path.
Automatic prefill requires a successful preflight. Manual handoff requires explicit confirmation.
Both paths preserve the source conversation. Review and send the prompt in the destination yourself.
Click outside or press Escape to close the menu.

Open **Installation checks** to check the listed agents automatically. Each row shows the installed version or
why the agent could not be detected as soon as its check finishes. An installed version that has not been
validated for handoff is marked accordingly. If the handoff options fail to load, close and reopen the menu to retry.

### Availability and current status

On macOS, **Codex Desktop** `26.1106.51428 (26605)` with embedded CLI `0.167.0-alpha.4.1`
and **Claude Code CLI** `2.1.323` support automatic prefill. Preflight checks the receiver configuration,
Server, Scope and package access each time. Other detected builds and **Claude Desktop (Code)** support
manual handoff. If detection fails, install the target or resolve the detection problem first.
Detecting the version again never installs a plugin or sends a message.

For Codex Desktop, use the macOS account's default `~/.codex` profile. If DSH overrides `HOME` or `CODEX_HOME`
to point elsewhere, only installation checks are available. Configure the receiving plugin in Desktop itself.
The probes do not inherit DSH's credentials or Scope overrides.

For Claude Code CLI, use the default local Claude profile and ordinary local permissions in Terminal.app.
If the link is not registered or no supported terminal is recorded, open Claude Code interactively in a trusted
folder from a supported terminal and run `/help`, then check again. If PowerContext is missing in the target,
automatic setup requires the local `powercontext` command; otherwise install the receiving integration yourself.
Use a receiving plugin and Server that expose the handoff receiver hook and connection identity tool.

Native handoff currently requires macOS, whether using a verified **owner-local** DSH Desktop or an explicitly
owner-local DSH Web Host bound to loopback. Shared or remote hosts, SSH, forwarded proxies, and hosts whose location cannot be
verified are not supported. Connection status and handoff eligibility are checked separately. When native handoff is
unavailable, consult the [manual Codex handoff guide](../workflows/handoff-with-codex.md) and use the continuation
capabilities available in your agent.

### Manual handoff

1. Check the detected target and version. Choose **Prepare for manual handoff** to prepare and save a
   package for the selected reply. This does not install an integration, open an app or send a message.
   Receiver access and routing still need verification.
2. Start a new local session in the target application using the source folder shown in the panel.
   Confirm that the receiver hook is enabled and that PowerContext uses the same Server and Scope.
   If you cannot confirm these, finish configuration first.
3. Choose **Copy prompt**, paste it into the target session, review and send. If the clipboard is
   unavailable, select and copy the prompt manually. Keep the original quoted path unchanged on its own
   line. Exports are for inspection only. The receiver hook verifies the original package and local record.
4. Refresh the receipt in handoff history after sending. Saving or copying only confirms preparation.
   A saved manual delivery stays manual even if the target later supports automatic prefill.

### Automatic prefill

1. Select the handoff icon below the reply and choose an available target from the menu on its right. Preflight
   checks the selected reply, working directory, target application and its PowerContext integration, Server, and
   Scope. Install a missing target application yourself.
2. If the panel offers to install or repair PowerContext in the target, review the prompt and explicitly accept or
   decline. Follow the instructions and check again afterward. Cancellation does not undo an installation that has
   already completed. If another turn starts, reselect the reply or explicitly continue with the original.
   Confirming the original reply still requires a separate decision to install or repair the integration.
3. Once preflight passes, PowerContext prepares the handoff from the selected reply and its bounded context.
   Shell commands with recognized credential options such as `--user` or `-u` and their output are omitted.
   When generation is disabled, it can transfer the active objective, reply and available observations for review.
   If later messages leave the objective unclear or required context is missing or unsafe, the menu asks you to supply it.
4. The prefilled draft contains a short request and the package path. Check the working directory, edit the request or
   add instructions, keep the package path on its own line, and send the draft yourself. For example, add “Run the tests
   first and leave the code unchanged.” The receiving PowerContext plugin must support this workflow: it checks the
   delivery and workspace after submission. The agent continues and acknowledges through its configured PowerContext
   connection. The target uses its own sign-in and model settings. Export a saved package from **Delivery details**.
   If the draft or working directory appears to contain a credential, the launch stops with `secret_rejected`.

`~/.powercontext-dsh-handoff/` is the DSH plugin's local delivery directory. It holds the complete native PowerContext
Handoff or exact revision plus delivery and recovery information. PowerContext still handles continuation and
acknowledgement, and an ordinary delivery does not commit a milestone.

### Understand status and recovery

- **Opened** means the operating system accepted the open request. It does not mean the draft appeared, the prompt
  was sent, or the receiver accepted the handoff.
- **Awaiting receipt** means no matching acknowledgement has been read. After checking the handoff, the receiver can
  accept it, request clarification, or decline. A read failure, missing permission, or unavailable service is not a
  decline. Acceptance does not mean the task is complete. A receiver self-report has no authenticated attribution;
  an authenticated identity does not establish which application window received the handoff.
- After five minutes without confirmation, refresh manually. A saved confirmation that has not been checked again is
  marked as historical.
- Use **Change target** to pick a different agent. This stops the current request if it is still running. Saved
  deliveries and target sessions that have already opened are preserved.
- Use **Handoff history** to inspect saved handoffs for this conversation. You can refresh, export an
  available package, pin it, or explicitly delete it. Pinned and unconfirmed packages are not automatically removed
  under the confirmed-package retention period; an unpinned confirmed package expires after seven days by default.
- If preparation or opening has an unknown outcome, check the handoff history and destination first. The system does
  not automatically prepare or open again after restart. Explicitly choose a retry if another open attempt is
  needed; it reuses the saved package. Edit the draft to change what the receiver should do next. Create a new handoff
  to update the historical facts in the package.

New prefilled prompts and generated handoff notes use the plugin language. Original replies, cited evidence, and
previously saved packages are preserved.

At capacity, the Host can reclaim unreferenced failed or cancelled preflights, plus unreferenced ready records
and manual offers unused for 30 days. It keeps pending installation decisions, unknown outcomes and referenced records. After a record is reclaimed,
check the target again. See [RFC 2528](../../rfcs/2528-dsh-plugin-ui-and-agent-handoff.md) for the technical design.

## Diagnose the running configuration

Run `/pc doctor` inside the affected DSH session. Its report identifies configuration provenance and checks
liveness, readiness, capabilities, declared routes, the current Scope, and a read-only prepare operation independently.
A Scope failure leaves health results available. The endpoint summary shows only its origin, configuration source
and whether a path prefix exists; credentials, prefix text, query strings and fragments are not printed.

Doctor reports the active host's native MCP catalog separately, including the exact visible tool names.
`native_mcp_unconfigured` means no native MCP tools are visible; initialization may still be pending or have failed.
If other native MCP tools are visible but `mcp__powercontext__*` is absent, Doctor reports
`native_mcp_powercontext_missing`. These results do not fail otherwise healthy lifecycle HTTP checks, but HTTP
health alone does not establish that model-facing MCP operations are available.

Each failed check identifies the operation, a stable code, HTTP status/request ID when available, and a recovery
action. Protocol errors also include `protocol_issue`, identifying the violated JSON, status or PreparedContext field rule.
Readiness retains recognized dependency statuses, including a 503 response. It never forwards raw Server
messages or recalled content. `ok: true` means these read-only checks passed, not that capture or processing occurred.

| Check/result | Meaning and next action |
| --- | --- |
| `invalid_endpoint` | Correct the effective HTTP(S) base URL; remove userinfo, query and fragment. Use Authorization for credentials. |
| `connection_refused` / `dns_lookup_failed` | Check the configured listener or hostname respectively. |
| `request_timeout` | Inspect the named operation's Server latency/dependencies and the effective request timeout. |
| `connection_failed` | Transport failed without a more specific reason; check the endpoint, proxy, network and Server logs. |
| `authentication_failed` / `authorization_failed` | Check the host credential or the principal's operation/Scope permissions respectively. |
| `not_ready` / `degraded` | Inspect the reported dependency, such as `database` or `inference.generation`; use its recovery action. |
| `required_route_missing` | The named operation returned untyped 404. Inspect its proxy route/base path and matching versions; 404 alone does not prove a version mismatch. |
| `required_route_undeclared` | The Server OpenAPI document lacks the listed operation declarations. |
| `memory_protocol_mismatch` / `legacy_memory_operation_unsupported` | Align Server/CLI/plugin contracts, rerun setup for the active profile, restart, and search again for an Atomic reference. Never drop collection CAS. |
| `contract_unavailable` | Declarations are unchecked; expose `/openapi.json` through the same base path or verify the contract separately. |
| `scope_not_found` / `unscoped` | Check the explicit Scope override, workspace binding, and Server default. Doctor does not alter them. |
| `invalid_response` | The response fails protocol checks, even if HTTP status was 200. |
| `extraction_disabled` / prepare `empty` | Valid limited capability/empty result; neither proves a hook or Server failure. |

The route check reads the Server's existing `/openapi.json` and distinguishes declarations from live probes.
Doctor never executes capture, remember, flush, binding changes or injection. A missing contract is unchecked, and
a missing Scope skips prepare with an explicit reason. Write/processing verification belongs to acceptance below.

Standalone `powercontext doctor dsh` checks registration and the installed plugin Memory protocol declaration for the
selected profile. It also checks the Server at the endpoint resolved by the CLI. These checks cannot observe environment
overrides or cached tools inside an already running DSH process. Restart the affected profile and run `/pc doctor` there.
An undeclared installed protocol or unavailable Server contract produces a non-success result; registration alone is
insufficient. Bare `powercontext doctor` uses its own selected client endpoint.

## Inspect the last automatic attempt

Run `/pc` in the affected conversation. In addition to Scope and Server origin, the `automatic` object shows
the latest pre-step attempt for that session and workspace. Its stages are recorded independently of debug logs
and diagnostic rate limiting. This view describes observed work; `/pc doctor` checks current service/configuration health.

| Stage | Meaning |
| --- | --- |
| `scope` | `resolved`, or the exact resolution failure/skip reason. |
| `prepare` | `ready` with the validated byte count, `empty` for a normal empty result, or a failure/skip. |
| `capture` | `accepted` means the Server accepted the Source request. It does not prove Memory was produced. |
| `flush` | `completed` / `cursor_reached` means processing reached that Source position. `incomplete` / `flush_budget_exhausted` means the bounded calls did not observe it. Neither proves a Memory entry was created. |
| `injection` | `appended` means the plugin added a snapshot to the returned pre-step messages. It does not prove the model consumed or followed it. A rejected downstream step or failed message wrapper is reported separately. |

Every stage starts as `not_yet_observed`; `running` identifies an in-progress stage. `skipped` includes a specific
reason such as `capture_disabled`, `no_user_text`, `sensitive_content`, `source_too_long`, `scope_unresolved`,
`cancelled`, or `deadline_exceeded`. `unavailable` includes the operation, safe code/message, and HTTP status,
protocol issue or validated request ID when observed. Transport failures distinguish known timeout, cancellation,
connection-refusal, DNS and TLS causes; an unidentified transport failure does not guess a cause.

For example, `prepare: empty` and `capture: accepted` is a valid combination. A capture or flush failure does not
erase a successful prepare. A timed-out or otherwise unconfirmed write carries `confirmation: unconfirmed`:
the request may have taken effect. This includes incomplete successful responses and HTTP failures that do not
establish whether a write took effect. Do not interpret it as proof that nothing was written or blindly retry it.

An observed HTTP 401/403 instead carries `confirmation: rejected`: that request was refused for authentication
or authorization. It does not undo an earlier capture or earlier calls in a bounded flush sequence. Capture
rejection skips flush with `capture_rejected`; unknown capture outcomes use `capture_not_confirmed`. A failure
known to occur before sending the request does not carry an unconfirmed-write marker.

If headers arrive but the body cannot be read, status retains `http_status` and a validated `request_id`, with
`failure_phase: response_body` and `response_body_error` (`request_timeout`, `cancelled`, `connection_failed`, or
`response_too_large`). For example, a stalled 401 body still reports `authentication_failed` and `rejected`,
alongside the body timeout; fix credentials first and use the request ID to locate the request. A stalled 202
body remains unconfirmed and does not start flush. An unread 404 body cannot establish a missing route.

`attempt`, `turn`, `started_at`, per-stage `observed_at`, and `age_ms` identify the observation. `freshness: current`
means the attempt is less than five minutes old and its observed Scope still matches the resolved Scope.
`stale` identifies `age_limit`, `scope_unverified`, `scope_not_observed`, or `scope_changed`. This is the age and
applicability of local observations, not a guarantee of Server Memory freshness. A failed current Scope check
leaves the old observation visible with a stale marker; it never presents that success as verified current work.

The plugin retains only the latest attempt for up to 64 session/workspace pairs in memory. New attempts replace
older observations, including prior successes; late completion of an older attempt cannot overwrite the newer one.
Old sessions are evicted when the limit is reached. Restart or eviction returns `not_yet_observed`. No prompt,
prepared content, credentials, or raw exception text is stored in this status. Status reads may resolve the Scope
read-only, but never trigger prepare, capture, flush, or binding changes. Doctor probes and manual operations do not
overwrite the automatic record.

## Verify capture, processing and fresh-session recall

This explicit check writes test evidence. With the matching installation and extraction configuration above:

1. Run `/pc doctor`. Confirm health, Scope and prepare checks pass and extraction is enabled.
2. Send a distinctive project fact, for example: “The aurora deployment color is violet-cedar-1457.”
3. Verify Source acceptance separately from processing. Wait for the configured Scheduler, or explicitly run
   `/pc flush`. Using the [Memory-loop API checks](../get-started/configure-models.md), verify the processed cursor reaches
   the Source position and a Memory entry cites that Source. A completed flush with no generated entry does not
   prove successful extraction.
4. Open a new session with the same workspace/Scope and ask for the aurora deployment color. Inspect the recalled
   snapshot and confirm it contains the fact. A model answer alone is insufficient evidence of recall.

For deterministic, provider-free acceptance from the same checkout, run `make dsh-runtime-test`.
The pinned real-host fixture checks Source acceptance, processing, fresh-session recall and persisted snapshot
metadata. Its model responses are deterministic; it does not establish external inference-service behavior.
See the [runtime test procedure](https://github.com/oceanbase/powercontext/blob/master/integrations/dsh/plugins/powercontext/tests/runtime/README.md).

## Understand what the plugin does

The plugin has three deliberately different paths to the same Server:

- before each model step it asks the Runtime to prepare one final, bounded context value, unless
  [prompt recall is off](#leave-prompt-time-context-to-the-gateway), then independently captures the user's prompt
  as Source evidence;
- DSH's native MCP client connects to `/mcp/` and exposes the Server tools as `mcp__powercontext__<operation>`;
- `/pc` commands and automatic lifecycle stages use the bounded HTTP client for host control and diagnostics.

The automatic path follows the [automatic prompt privacy](index.md#automatic-prompt-privacy) policy. Before
preparation, recognized credentials in the recall query are replaced with `[REDACTED]`: credential assignments such
as `api_key=…` or `password: …`, `Authorization` and `Cookie` headers, bearer and provider tokens, private keys, and
the configured Server token. A prompt that contains any of them is not captured. Ordinary words that only contain a
marker, such as `task-runner` or `token budgets`, are captured unchanged. The rule recognizes common shapes, not
every secret.

The MCP surface covers the full PowerContext profile: Memory read/write, Source capture, Work Contract, Handoff and
acknowledgement, task outcome, Experience, managed and external Skill workflows, candidate inspection, Scope
organization, persistent Scope binding, and artifact publication. It also exposes the Server's additional MCP tools that
are outside the profile contract. The plugin does not register Pi/Hermes-style direct HTTP operation tools.

Scope-dependent MCP operations, including those with a path `scope_id`, must use the exact host-resolved Scope
exposed in the routing metadata: in the current turn's messages or, while prompt recall is off, in the session's
runtime context. Do not select a different Scope using
`mcp__powercontext__resolve_scope_binding` with `allow_default: true`. The plugin refuses another Scope instead of
rewriting MCP arguments; automatic lifecycle hooks and model operations use the same project context.

Optional native MCP initialization waits at most five seconds during plugin startup. Ordinary DSH conversations
continue if the handshake stalls, and the same client may finish connecting later. Tools are unavailable until
registration completes; check the current tool catalog before selecting an MCP operation.

Native MCP frames pass through a process-local streaming boundary to the fixed configured endpoint; all redirects
are rejected, including during initialization and tool calls. The native client still owns discovery and sessions.
HTTP failures expose controlled status/code information without upstream response bodies or diagnostic headers.
Explicit writes, including nested Handoff state, Drafts and prepared carriers, are rejected with `secret_rejected`
before write approval or dispatch when their content contains a credential that the
[automatic prompt privacy](index.md#automatic-prompt-privacy) rule recognizes, including the configured Server token.
Explicit writes are rejected rather than redacted, so prose such as `password: rotate it monthly` is rejected too;
ordinary words such as `task-runner` or `risk-based` are accepted. The plugin's MCP catalog and mutation approval
classification are generated from the Server's public `tools/list`, not the HTTP tool table.

`mcp__powercontext__handoff_current_work` captures its own boundary and returns `{boundary, handoff}`. Transfer only
the complete `handoff` member, then pass that exact value to `mcp__powercontext__continue_handoff` with
`selection: "prepared"`. No preliminary Source capture is needed. In the separate low-level capture/activate/finalize
flow, pass activation's top-level `draft` to finalization and transfer the complete native finalization result unchanged.

The plugin resolves one Server-owned Scope in this order: `POWERCONTEXT_DSH_SCOPE_ID`, the checkout's cross-host
`shared` workspace binding (real Git root path) ahead of DSH's legacy directory binding, then the Server default. The
workspace path is hashed only as an external binding key. A missing workspace therefore uses the Server default instead
of the Harness process directory. Binding a checkout once through `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`
or another host's workspace helper applies in DSH across subdirectories and symlinks, and in a linked Git worktree that
has no workspace binding of its own, the main checkout's binding applies. Clearing a checkout binding from the CLI or
any host removes `shared` for every host (hosts with older pre-upgrade bindings return to them); re-bind with
`powercontext scope binding set <SCOPE_ID> --cwd <DIR>` and verify each host with `powercontext scope resolve --integration <host> --cwd <DIR>` (optionally cross-checking host diagnostics); to retire pre-upgrade per-host bindings so they do not return on a later clear, run `powercontext scope binding clear --cwd <DIR> --integration <host>` once per host in the main checkout (not a linked worktree) at the directory and path spelling that host originally bound, then re-bind the main checkout with `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`.

The plugin calls `POST /v1/context/prepare` once before the model analyzes the prompt, unless prompt recall is off.
Explicit `remember_memory` calls do not require a model.

## Diagnose MCP and command failures

Scope-dependent native MCP tools and `/pc` commands return a controlled failure before dispatch if host Scope
resolution fails or returns no Scope. A failed refresh invalidates the session's cached Scope; MCP calls cannot use
a previous turn's value to bypass the failure. Ordinary conversation continues without selecting another Scope or
creating a binding. Cancellation and the existing per-request timeout also apply to lifecycle Scope resolution.

Inside DeepSeek Harness:

- `/pc doctor` checks health, capabilities, routes and Scope independently; a Scope failure preserves other results and skips prepare.
- `/pc capabilities` queries the Server capabilities without resolving a Scope.
- Unknown subcommands and missing arguments return local usage help without contacting the Server.
- Bare `/pc` shows the resolved Scope and Server origin. If resolution fails, it returns an error while still showing
  `scope=unresolved`, a controlled error, and the `/pc doctor` recovery hint. Configured Scope IDs are not reported as
  resolved. The displayed origin omits credentials, paths, query strings, and fragments.
- `search`, `remember`, `flush`, `review`, `skills scan`, and `stats` require a resolved Scope. `stats` queries that Scope.

| Result code | Meaning |
| --- | --- |
| `not_found` | A business 404. The optional `error_code` preserves a recognized public reason, such as `scope_not_found` or `memory_not_found`. |
| `version_mismatch` | A required endpoint returned 404 without a business code. Check the Server endpoint and plugin/Server compatibility; this does not establish a particular deployment cause. |
| `authentication_failed` | The Server returned 401. Check the configured Authorization header. |
| `unavailable` | Connection failure, timeout, cancellation, or HTTP 503. Native diagnostics use `server_unavailable`. |
| `unscoped` | The resolver completed without a Scope. |
| `invalid_response` | The client detected an invalid Server response. |
| `precondition_failed` | The Server rejected a write because a tag or revision precondition no longer matches the current state. Re-read the current reference, then retry with the fresh value. A 412 that carries a published business code reports that code instead. |
| `precondition_required` | The Server requires the current ETag in `If-Match` for this mutation. Read the resource, then retry with its ETag. |
| `invalid_cursor` | The Server rejected a pagination cursor that is malformed or does not match this request. Restart the listing from the beginning. This is the 400 half of the cursor pair whose expired half is `cursor_expired`. |
| `cursor_expired` | The Server rejected a pagination cursor. Restart the listing from the beginning. |
| `handoff_report_too_large` | The result exceeds the response limit; the Server's only 413 is the Handoff Report size limit. Narrow the selection and retry. |
| `capacity_exceeded` | The Server reached a capacity limit. Retry after a short delay. |

Existing conflict and validation codes, such as `revision_conflict` and `invalid_request`, retain their meaning. A domain
status keeps its own result code and recovery action: only transport failures and HTTP 5xx use the `unavailable` wording,
so a recoverable rejection is never reported as an outage. A response body that carries `error.details` preserves that
object on the tool result. Failure results preserve available HTTP status and request ID, but use fixed messages instead
of Server-provided text. Unknown error codes are omitted from `error_code` and diagnostics; their presence alone does not
imply a version mismatch.

## Diagnose automatic recall and capture

Ordinary messages also trigger Scope resolution, context preparation, prompt capture, and optional flush. A failure
in these automatic stages leaves the Harness conversation running. Scope resolution failures stop all subsequent
PowerContext operations for that step; they never select a different Scope or create a binding.

The `powercontext.dsh` logger identifies the stage as `scope_resolve`, `context_prepare`,
`capture_content_source`, `flush_memory`, or `context_inject`. It reports fixed diagnostic outcomes and recognized
public error codes, without Server messages, prompt content, credentials, or request paths. Repeated identical
warnings are suppressed for 60 seconds. Logger failures cannot discard prepared context or interrupt the conversation.

Log visibility depends on the DSH profile's native exporters. The tested DSH 0.1.2-rc.1 Web profile does not export
these warnings to the terminal by default. A profile using Cordis's console exporter
(`@deepseek-ai/cordis-plugin-logger-console`) needs `config.levels.default: 2` to include warnings, or `3` for debug
events as well. Read the terminal running `dsh web` for `powercontext.dsh` records. This uses the host logger and adds
no model message or separate log panel.

A missing required route produces `version_mismatch` only when its 404 has no business code. A Scope business 404
instead records `invalid_response` with `error_code: scope_not_found`. A resolver that completes without a Scope
records `skipped` with `reason: scope_unresolved`. A valid empty recall is normal and logged at debug level.
Use `/pc doctor` and `/pc capabilities` to check the Server even when Scope resolution fails.

Preparation and capture are independent: a prepare failure can still allow capture, and a capture or flush failure
does not discard already prepared context. An accepted Source does not mean Memory has been generated; that requires
successful Server processing. Cancellation stops subsequent operations, while an individual request timeout retains
the existing per-request behavior.

## Inspect recalled context

A non-empty PreparedContext is appended once as a plugin message with `source.form=snapshot` and a `PowerContext`
section. In DSH 0.1.2-rc.1 Web, expand a completed turn's process details, then its **Context injection — powercontext-dsh**
row. Other host versions may expose this in a context browser. The section
contains the same text sent to the model and saved in the session log: the plugin's request-specific replacement
wording, then the Server's prepared context, where the Server's trust policy precedes the recalled items. Reopening
session history retains this metadata.

Empty responses and automatic failures do not create a snapshot or a model-visible error notice. Presentation uses
the host's existing snapshot support; it does not add a separate PowerContext panel or claim receipt/source details
that the Server has not returned.

## Control prompt capture

Prompt capture is enabled by default. Disable it before starting DeepSeek Harness when the current work must not be recorded:

```bash
export POWERCONTEXT_DSH_CAPTURE_PROMPTS=false
dsh web
```

For testing only, make the plugin wait for captured Source processing:

```bash
export POWERCONTEXT_DSH_FLUSH_ON_CAPTURE=true
```

This adds inference latency to each prompt and is not the normal interactive setting. `timeoutMs`, `requestTimeoutMs`, `maxBytes`, and `flushMaxCalls` are plugin patch settings, not environment variables.

## Leave prompt-time context to the gateway

When DeepSeek Harness sends its model requests through the PowerContext gateway, the gateway prepares and injects
context for each turn and, with `PC_GATEWAY_SEDIMENT=on`, captures the turn. Core checks every request the gateway
forwards and rejects a prepared-context block that the gateway did not inject, even in a non-enforcing mode. The
plugin's recall adds such a block to the session as a snapshot message, and DSH sends the session's history with
every later request. Core rejects that request with HTTP 422, the Gateway returns a non-retryable HTTP 400
`gate_rejected` with `reason_codes: ["context-binding-required"]`, and the turn
fails before the model receives it.

Keep the plugin defaults where DSH calls its model directly, because the gateway does not carry that traffic. To route
DSH through the gateway, configure Core, DSH, the plugin, and the gateway as follows. These steps apply to DSH
`0.2.2-rc.1` and later 0.2.2 prereleases, which reach the gateway through a custom `llm-pi-ai` provider. DSH 0.2.1
and earlier do not let the plugin send the gateway headers described below.

### Choose the Core target

Core needs a target for the profile that `PC_GATEWAY_UPSTREAM_PROFILE` names (`default` unless set), in every privacy
mode, including `disabled`. Without one, Core withholds each request with `target_unsupported`, and the gateway returns
HTTP 400 for every turn. See
[Configure a supported target](../operate/inference-protection.md#configure-a-supported-target).

DSH sends an output limit (`max_output_tokens`, from the model's `maxTokens`), `store: false`, and, unless the
provider sets `cacheRetention: "none"`, its session ID as `prompt_cache_key`. An enforcing Core admits its requests
when the target:

- declares `context_window_tokens`, `max_output_tokens` at least the DSH model's `maxTokens`, and
  `validated_utf8_token_bound`;
- lists `provider-default` in `allowed_cache_retention`, and also `24h` when the provider sets
  `cacheRetention: "long"`. Otherwise Core withholds each request with `cache_retention_unapproved`;
- lists in `response_models` the model names the provider returns when they differ from `model`. Otherwise Core
  withholds each response with `response_model_mismatch`.

The window check counts each UTF-8 byte of the request as a token. DSH's tool definitions and system prompt make even
the first request of a session large, so a small `context_window_tokens` withholds every turn with
`context_window_exceeded`. For example:

```bash
export POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{
  "mode": "enforcing",
  "targets": {
    "default": {
      "endpoint": "https://models.example/v1/responses",
      "model": "approved-model",
      "protocol": "openai-responses",
      "context_window_tokens": 400000,
      "max_output_tokens": 32000,
      "validated_utf8_token_bound": true,
      "allowed_cache_retention": ["provider-default"]
    }
  }
}'
```

The endpoint, model, and limits are illustrative. Set `validated_utf8_token_bound` only after checking the bound for
your model, and restart the gateway after changing Core's mode, because it discovers the mode at startup. See
[Context reuse and final admission](../operate/context-protection.md) and
[Inference privacy protection](../operate/inference-protection.md) before choosing a mode.

### Point DSH at the gateway

In the profile's `cordis.patch.yml` (for example `$DSH_HOME/profiles/web/cordis.patch.yml`), add a provider for the
gateway's `/gateway/v1` to `llm-pi-ai` with `api: openai-responses`, and select its model with `agent-default-model`.
`apiKeyEnv` names the environment variable that holds the gateway key; DSH sends it as the bearer token:

```yaml
- id: llm-pi-ai
  config:
    providers:
      powercontext-gateway:
        displayName: PowerContext gateway
        api: openai-responses
        baseURL: http://127.0.0.1:8787/gateway/v1
        apiKeyEnv: PC_GATEWAY_KEY
        compat:
          supportsStrictMode: true
        models:
          - id: approved-model
            contextWindow: 400000
            maxTokens: 32000
- id: agent-default-model
  config:
    provider: powercontext-gateway
    model: approved-model
```

If the profile already configures `llm-pi-ai` providers, add `powercontext-gateway` to that `providers` map instead of
adding a second entry. Export the gateway's `PC_GATEWAY_API_KEY` value as `PC_GATEWAY_KEY` where DSH starts.

`compat.supportsStrictMode` makes DSH send its tool definitions, including the PowerContext MCP tools, with
`strict: false`. The gateway forwards tool definitions as DSH sends them, so without the switch the upstream fails as
described in [Use a custom Responses API provider](#use-a-custom-responses-api-provider).

Use the Responses API. DSH always streams. On the Responses route, the gateway calls the model without streaming and
replays the checked response to DSH as a stream, so the turn completes and is captured. On the Chat Completions route
(`api: openai-completions`), the gateway forwards DSH's streamed request. An enforcing Core withholds the streamed
response, and the gateway returns HTTP 400. With a non-enforcing Core, including the default `disabled` mode, the
gateway releases the stream unchanged. With `PC_GATEWAY_SEDIMENT=on`, it also assembles the assistant's text from a
terminal stream and captures the completed turn.

### Turn the plugin's prompt recall and capture off

Turn the plugin's prompt-time recall and prompt capture off, and name the gateway provider, before starting DSH:

```bash
export POWERCONTEXT_DSH_PROMPT_RECALL=false
export POWERCONTEXT_DSH_CAPTURE_PROMPTS=false
export POWERCONTEXT_DSH_GATEWAY_PROVIDER=powercontext-gateway
dsh web
```

The plugin patch settings `promptRecall`, `capturePrompts`, and `gatewayProvider` do the same. With recall off, the
plugin sends no preparation request and adds no message to the step. The gateway takes the latest user message that is
not a standalone host reminder as the turn's message, so any other message added after the prompt would replace the
prompt as the gateway's recall query and captured user text. The plugin therefore adds the Scope routing to DSH's
runtime context instead, which DSH sends as a `<system-reminder>` user message after the step's messages. DSH sends the
runtime context on a session's first request and again only when any part of it changes, such as the Scope, the approval
policy, or a compaction that replaced it, so a later prompt stays the last user message while the context is unchanged.
The plugin does not provide the [companion memory service](#read-only-companion-memory-service) either, because that
service returns a prepared-context block.

The plugin still resolves the Scope for each prompt and still captures prompts while
`POWERCONTEXT_DSH_CAPTURE_PROMPTS` is `true`; with both off, it sends only Scope resolution for a prompt. The MCP
tools, `/pc` commands, the sidebar status, and `/pc doctor` keep working, and MCP operations must still use the host
Scope, which the model reads from the routing in the runtime context. While the Scope is unresolved, the runtime
context carries no routing. In `/pc`, the `injection` stage reports `skipped` with `recall_disabled`, and so does
`prepare` once the Scope is resolved.

While recall is off, the plugin also sends the DSH session ID as `X-PowerContext-Conversation-ID` on each model request
of the session's agent loop. A combined deployment (`PC_GATEWAY_CORE_UDS`) prepares once per user message of a
conversation and replays that context to the tool-loop steps of the message. Without the header, it infers the
conversation from the opening of the request, which DSH's full-history requests also allow. The header still keeps
apart sessions that open the same way, and gives capture and prefix extraction a conversation identity that stays the
same across gateway restarts; an inferred ID is local to the gateway process and serves only preparation replay. A
standalone gateway (`PC_GATEWAY_CORE_BASE`) injects only with `PC_GATEWAY_INJECTION=on`. See
[Gateway context injection](../operate/deploy-server.md#gateway-context-injection).

DSH's compaction, session-title, and auto-review requests are not turns of the session's conversation. The plugin
sends no conversation header on them and marks them with `X-PowerContext-Turn: internal` instead. The gateway still
checks such a request with Core, but does not prepare or inject context for it, does not add its cost guidance, and
does not capture it as a turn.

DSH sends these headers to whichever provider serves the request, including one it calls directly; the gateway does
not forward them upstream. DSH's Responses requests already carry the session ID as `prompt_cache_key` unless the
provider sets `cacheRetention: "none"`.

`POWERCONTEXT_DSH_GATEWAY_PROVIDER` names the `llm-pi-ai` provider that points at the gateway, by its key under
`providers`. While recall is off, the plugin sends the Scope it resolves for the session's workspace, the one `/pc`
prints, as `X-PowerContext-Scope-ID` on every request to that provider, compaction, session-title, and auto-review
requests included. The gateway then prepares and captures turns in that Scope instead of `PC_GATEWAY_DEFAULT_SCOPE`,
and Core checks each request in it. Requests to any other provider carry no Scope header, except requests on the
[model route](#choose-the-gateway-per-session-the-model-route). The plugin resolves the Scope once per prompt, before
the prompt's first model request, so a changed binding applies from the next prompt. Every request of the prompt uses
that result, even when an MCP tool call resolves the Scope again later in the prompt. While the variable is unset and
no model route is configured, requests carry no Scope header, and the gateway uses `PC_GATEWAY_DEFAULT_SCOPE`.

The plugin sends a request to the gateway provider with `X-PowerContext-Turn: internal` and no Scope or conversation
header when the session's latest prompt resolved no Scope, when it resolved a Scope whose ID the header cannot carry,
which can happen with a Scope from an early release, or when the request cannot be matched to a resolved prompt: it
has no session ID, or no prompt of its session has resolved the Scope yet.
The gateway neither prepares, injects nor captures an internal request, so it gives such a turn no recall and does
not capture it, instead of preparing and capturing it in `PC_GATEWAY_DEFAULT_SCOPE`. Core still checks the request
before the gateway sends it and before the gateway releases the response, in `PC_GATEWAY_DEFAULT_SCOPE`. The plugin
logs one `gateway_scope` diagnostic for such a prompt, with `reason: scope_unresolved` or
`reason: scope_id_unsupported`. For a Scope whose ID the header cannot carry, the plugin's own prompt capture and MCP
tools still use that Scope. See [Gateway request Scope](../operate/deploy-server.md#gateway-request-scope) for the IDs
the header can carry.

Restart DSH after changing these settings, then start a new session. A session in which the plugin recalled context
keeps that context in its history, and DSH resends it with later requests, so Core rejects them. The gateway removes
a plugin block only from a tool result, and on the Responses route also from a developer message; the plugin's
snapshot is a user message.

### Choose the gateway per session: the model route

The steps above apply to every model DSH uses. To send only some sessions through the gateway, let the plugin
register the gateway as a model route and keep the plugin's defaults. Before starting DSH, set the gateway address
and the models to offer:

```bash
export POWERCONTEXT_DSH_GATEWAY_URL=http://127.0.0.1:8787/gateway/v1
export POWERCONTEXT_DSH_GATEWAY_MODELS=approved-model
export POWERCONTEXT_DSH_GATEWAY_API_KEY_ENV=PC_GATEWAY_KEY
dsh web
```

The plugin patch setting `gateway` (`baseUrl`, `api`, `apiKeyEnv`, `models`) does the same; the environment wins.
`api` defaults to `openai-responses` and can be set to `openai-completions`. The gateway itself still runs as
described in [Configure the gateway](#configure-the-gateway), and `PC_GATEWAY_KEY` is exported as above.

When the gateway runs without `PC_GATEWAY_API_KEY`, leave `POWERCONTEXT_DSH_GATEWAY_API_KEY_ENV` unset. DSH's
adapter requires a key for every provider, so the plugin makes the route name the placeholder credential
`POWERCONTEXT_DSH_GATEWAY_UNAUTHENTICATED` and stores it in DSH's credential store. A profile without the
credentials service, such as headless, needs that variable exported, with any nonempty value, in the environment
that starts DSH.

Give `maxTokens` and `contextWindow` for models whose limits are known. The route is a custom provider and does not
inherit the limits DSH's model catalog holds for a model of the same name; a model without limits gets DSH's generic
defaults (128,000 output tokens), which can exceed what the model accepts. Put the limits in the patch setting
`gateway.models`, or give `POWERCONTEXT_DSH_GATEWAY_MODELS` a JSON array:

```bash
export POWERCONTEXT_DSH_GATEWAY_MODELS='[{"id":"approved-model","contextWindow":400000,"maxTokens":32000}]'
```

With a comma-separated list of names, a model keeps the limits `gateway.models` configures for the same name. A
limit the profile already holds for a model of this route stays, unless the configuration above gives that model a
new value.

Through DSH's settings service the plugin writes `powercontext-gateway` into the profile's `llm-pi-ai` providers
and keeps the providers already there; the model selector then offers **PowerContext gateway**. A profile without
the settings service, such as headless, is not registered automatically: declare a provider of the same name by hand
as in [Point DSH at the gateway](#point-dsh-at-the-gateway).

The plugin decides its behavior from the model selected for each step:

| Behavior | Model on the `powercontext-gateway` route | Other models |
| --- | --- | --- |
| The plugin's prompt-time recall and prompt capture | Off; the gateway does both | Unchanged |
| PowerContext MCP tools | Hidden from that Agent | Unchanged |
| PowerContext guidance in the system prompt | Omitted | Unchanged |
| [Read-only companion memory service](#read-only-companion-memory-service) | `unavailable` for that session | Unchanged |
| Gateway headers | Sent | Not sent |

Requests on this route follow the same Scope rules as requests to the provider that
`POWERCONTEXT_DSH_GATEWAY_PROVIDER` names, described in
[Turn the plugin's prompt recall and capture off](#turn-the-plugins-prompt-recall-and-capture-off). Each request,
compaction, session-title, and auto-review requests included, carries the Scope that the session's latest prompt
resolved, the one `/pc` prints, as `X-PowerContext-Scope-ID`, so the gateway prepares and captures in the same Scope as
the `/pc` commands instead of `PC_GATEWAY_DEFAULT_SCOPE`. The plugin still resolves the Scope in each prompt's pre-step
on the route, with its own recall and capture off. When that resolution fails, times out, finds nothing, or returns a
Scope whose ID the header cannot carry, the request carries `X-PowerContext-Turn: internal` and no Scope or
conversation header: the gateway only forwards it, the turn uses no memory and is not captured, and Core checks it in
`PC_GATEWAY_DEFAULT_SCOPE`.

Known limits:

- The `powercontext-project-context` Skill stays visible on this route; DSH has no interface to hide a Skill per
  session. The MCP tools it describes are unavailable on the route, so use the `/pc` commands.
- DSH fixes a step's tool set before that step's pre-step hook. After the model changes in the middle of a session,
  the first step may still have the previous tool visibility.
- A session in which the plugin recalled context cannot move to this route, for the reason given above; start a new
  session.
- DSH has no hook that runs when a plugin is removed. Run `/pc route remove` in a session before removing the
  plugin; otherwise `powercontext-gateway` stays in the model selector. While the plugin stays installed with a
  gateway address configured, it registers the route again at the next start.

### Configure the gateway

Run the gateway in a combined deployment (`PC_GATEWAY_CORE_UDS`), which injects requests that carry a conversation by
default. Set:

- `PC_GATEWAY_UPSTREAM_URL_RESPONSES` to the target's `endpoint`, and `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` to the
  provider key. Without the URL, the Responses route returns HTTP 501 `responses_route_disabled`.
- `PC_GATEWAY_API_KEY` to the key that DSH sends through `apiKeyEnv`. A non-loopback listener requires it.
- When Core enforces authentication, `PC_GATEWAY_CORE_TOKEN` to an authenticated service identity. Grant it
  `server.observer` on the Server resource for `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID` (default `powercontext`),
  and `scope.contributor` (which includes `scope.read`) on `PC_GATEWAY_DEFAULT_SCOPE` and on every Scope that requests
  select with `X-PowerContext-Scope-ID`. With the model route or `POWERCONTEXT_DSH_GATEWAY_PROVIDER`, those are the
  workspace Scopes that the plugin sends. Because the gateway captures turns, use `scope.contributor` rather than
  `scope.viewer`. See
  [Gateway authentication boundaries](../operate/deploy-server.md#gateway-authentication-boundaries).
- `PC_GATEWAY_SEDIMENT=on`, so that the gateway captures each completed turn as a Source.
- `PC_GATEWAY_DEFAULT_SCOPE` to the Scope for requests that carry no Scope header. Without the model route and with
  `POWERCONTEXT_DSH_GATEWAY_PROVIDER` unset, set it to the Scope this plugin resolves for the workspace, which `/pc`
  prints.

Requests on the model route and requests to the provider that `POWERCONTEXT_DSH_GATEWAY_PROVIDER` names carry the
Scope that their prompt resolved. When the prompt has no usable Scope, they carry `X-PowerContext-Turn: internal`
instead: the gateway neither prepares nor captures them, and Core checks them in `PC_GATEWAY_DEFAULT_SCOPE`. When
neither is configured, no request carries a Scope header, so the gateway prepares and captures every conversation in
`PC_GATEWAY_DEFAULT_SCOPE`, not in the Scope this plugin resolves for each workspace.

The gateway key does not limit which Scope a request selects: any client that can call the gateway can select any
Scope that the gateway's Core credential can access; see
[Gateway request Scope](../operate/deploy-server.md#gateway-request-scope). When Core enforces authentication, grant
these roles on a new workspace's Scope before DSH works there. For the gateway's authentication settings and request
size limit, see [Deploy the Server](../operate/deploy-server.md#gateway-authentication-boundaries).

## Connect to an authenticated local Server

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

Start DeepSeek Harness from an environment that contains the matching complete Authorization header:

```bash
export POWERCONTEXT_DSH_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
dsh web
```

Do not put the token in the patch file or the Server URL. If the Server is unavailable, recall and capture fail open. Plugin load still requires the DeepSeek Harness peer modules.

## Verify the installation

```bash
powercontext doctor
powercontext doctor dsh
```

`doctor` checks the package and Server. `doctor dsh` checks the DeepSeek Harness CLI, registration and installed Memory protocol declaration. A package without a declaration is unverified/degraded; update the plugin and restart the actual Web/Desktop profile. See [protocol upgrade recovery](../operate/atomic-memory-migration.md#client-and-agent-host-compatibility).

## Remove the plugin

```bash
powercontext setup dsh --remove
powercontext setup dsh --remove --profile desktop
```

Removal applies to the selected DSH home: to the profile saved for that home, or to the profile that `--profile`
selects. It unregisters `powercontext-dsh`, and `powercontext-dsh-pet` when registered, with
`dsh plugin --profile <profile> remove`, then deletes the package link and any source checkout that setup cloned.
A checkout that anything else still links to stays: another package in any DSH profile of this home or another
saved home, including this profile, an entry in OpenCode's TUI config, or a Codex or Claude Code marketplace set up
with `--source` pointing into it. So does any checkout while another agent's configuration can't be read, and the
result names what kept it. The profile's `cordis.patch.yml` and the dsh-pet memory state stay, including a
`powercontext-gateway` [model route](#choose-the-gateway-per-session-the-model-route) the plugin registered; run
`/pc route remove` before removing. When the patch still declares the route, the removal result says so; setup does
not rewrite the file. Fully quit DSH Desktop before removing the plugin from its profile.

While another profile of the same home still registers the plugin, the home's Skill, stored credential, and saved
record stay; the result names each such profile and the command that removes it. They also stay while another
profile's manifest can't be read; the result names the manifest, so fix or delete that profile and run removal
again. Removing the last profile of a home drops that home's record; the shared Server URL and HTTP consent go only
with the last home's record. If the profile's DSH command is unavailable, removal still deletes PowerContext's files
and shared state and prints the `dsh plugin` commands to run later. For the Desktop profile, run them with the
Desktop-installed dsh, or rerun removal with `--dsh-command /path/to/Desktop/resources/runtime/cli/bin/dsh`
(`dsh.cmd` on Windows). See [CLI](../develop/interfaces.md#cli) for what removal keeps.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_DSH_BASE_URL` | `http://127.0.0.1:8000` | Server base URL used by the plugin |
| `POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP` | `false` | Explicitly permit non-loopback plaintext HTTP |
| `POWERCONTEXT_DSH_SCOPE_ID` | unset | Explicit existing Scope before workspace binding and Server default |
| `POWERCONTEXT_DSH_AUTHORIZATION` | unset | Complete `Bearer <token>` header for MCP and lifecycle HTTP requests |
| `POWERCONTEXT_DSH_PROMPT_RECALL` | `true` | Prepare and add context before each model step and provide the companion memory service; `false` leaves prompt-time context to the gateway and sends the gateway conversation and internal-turn headers |
| `POWERCONTEXT_DSH_GATEWAY_PROVIDER` | unset | `llm-pi-ai` provider that routes through the gateway; while prompt recall is off, its requests, like those on the model route, carry the prompt's Scope as `X-PowerContext-Scope-ID`, or `X-PowerContext-Turn: internal` when the prompt has no usable Scope; requests to other providers carry no Scope header |
| `POWERCONTEXT_DSH_CAPTURE_PROMPTS` | `true` | Capture user prompts as Source evidence |
| `POWERCONTEXT_DSH_GATEWAY_URL` | unset | The gateway's API root; when set, the plugin registers the `powercontext-gateway` [model route](#choose-the-gateway-per-session-the-model-route) |
| `POWERCONTEXT_DSH_GATEWAY_MODELS` | unset | Models the route offers: names separated by commas, or a JSON array with `contextWindow` and `maxTokens` |
| `POWERCONTEXT_DSH_GATEWAY_API` | `openai-responses` | Protocol of the route; `openai-completions` is also accepted |
| `POWERCONTEXT_DSH_GATEWAY_API_KEY_ENV` | unset | Name of the credential DSH uses as the gateway access key, not the key itself; leave unset when the gateway requires no key |
| `POWERCONTEXT_DSH_FLUSH_ON_CAPTURE` | `false` | Wait for Source processing after capture |
| `POWERCONTEXT_DSH_OWNER_LOCAL` | unset | `true` asserts that a loopback DSH Web host is your own, so the [status sidebar](#sidebar-status-and-diagnostics) accepts it; same as the patch setting `ownerLocal` |

`timeoutMs`, `requestTimeoutMs`, `maxBytes`, and `flushMaxCalls` are plugin patch settings: the two timeouts take an
integer from 1 to 2147483647 milliseconds, `maxBytes` an integer from 512 to 32768, and `flushMaxCalls` an integer
from 1 to 16. An empty value, such as `timeoutMs:` with nothing after it in YAML, uses the default.

The patch switches `promptRecall`, `capturePrompts`, `flushOnCapture`, and `ownerLocal` take `true` or `false`
without quotes; a quoted `"false"` is text and is rejected. An empty value counts as unset, so the default applies.

The boolean variables in the table accept `true`, `false`, `1`, `0`, `yes`, `no`, `on`, or `off` in any case. An
empty value counts as unset, except for `POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP`, which rejects it.

If one of these patch settings or boolean variables has an invalid value, DSH logs `invalid config` with the reason,
such as `POWERCONTEXT_DSH_CAPTURE_PROMPTS must be a boolean`, and does not start the PowerContext plugin, so it adds
no tools, hooks, or `/pc` commands until the value is corrected. Server unavailability fails open for recall and
capture; restart `dsh web` after changing these variables.

Before each model step, automatic Scope resolution, preparation, and capture share `timeoutMs` (4000 ms by
default), and each request is limited to `requestTimeoutMs` (3000 ms by default). The step waits for this budget, so
a slow Server delays each step by at most `timeoutMs`. A preparation that times out still leaves the remaining
budget for capture, and context prepared within the budget is still injected when capture or flush uses the rest of
it. Only host cancellation withdraws prepared context.

`get_readiness`, including `/pc doctor`, uses `max(requestTimeoutMs, 40000)` milliseconds so cold readiness
can finish the default 30-second inference probe and subsequent access checks (up to 5 seconds), with
transport headroom. Doctor reports this as `configuration.readiness_request_timeout_ms`, alongside the
ordinary `request_timeout_ms` (3000 ms by default). For larger custom Server probe budgets, increase
`requestTimeoutMs` accordingly. Other requests retain their configured deadline; caller cancellation
still stops readiness immediately.

Plain HTTP is allowed on loopback by default. For remote HTTP, explicitly set
`POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP=true`; HTTPS certificate validation stays enabled. The host URL aliases are
checked in the order `BASE_URL`, `SERVER_URL`, then `ENDPOINT`, before `POWERCONTEXT_CLIENT_SERVER_URL`.
See [Connect to a remote Server](../operate/connect-remote-server.md) for setup and saved consent.


## Read-only companion memory service

The host plugin provides the optional Cordis service `powercontextCompanionMemory`, with protocol
`powercontext.companion-memory.v1`. Trusted sibling plugins can soft-look it up with `ctx.get()`;
it adds no Server HTTP endpoint and does not expose credentials or the raw client. The plugin does not provide it
while [prompt recall is off](#leave-prompt-time-context-to-the-gateway), and it returns `unavailable` for a session
whose model is on the [`powercontext-gateway` route](#choose-the-gateway-per-session-the-model-route).

`prepare({ sessionId, query?, maxBytes?, signal?, traceContext? })` resolves the actual host session working directory
and uses the running plugin's client, authentication, transport policy and Scope override. A durable DSH
workspace binding or explicit Scope is required (`allow_default: false`). Without a query it returns
`connected`; with a query it prepares the Memory family and returns `ready` or `empty`. Successful
results include `bindingId`, `scopeId`, `workspace`, and optional `content`. Consumers must isolate local
history using `bindingId`; it changes with connection credentials, workspace or Scope. Equal Scope IDs
at different connections are not the same memory identity.

The service rejects missing sessions, workspace changes during a request, unresolved Scopes, malformed
prepared context, cancellation and timeouts. Safe failure reasons are `session-required`,
`workspace-unavailable`, `scope-unavailable`, and `connection-unavailable`. Plugin disposal cancels
requests and unregisters the service. Callers should validate the protocol, enforce their own deadline,
and keep normal operation available when the service is absent or fails.

This service only reads project Memory. It does not capture companion dialogue, start another Server,
merge pet memory into coding projects, or add implicit parent/user Scope recall. It is for trusted
plugins in the same DSH process; it is not a browser-facing credential proxy or a new authorization
boundary between mutually untrusted plugins.

For optional tracing, `traceContext: { traceparent }` accepts a valid W3C version-00 parent with
nonzero trace and span IDs. The client forwards it only on this call's `prepare_context` HTTP request;
invalid metadata is ignored. Concurrent calls retain their own parents. This extension does not join
workspace-binding requests, configure a global tracer/exporter, forward arbitrary headers or baggage,
change authorization, or put tracing metadata into the query. The Server must separately enable and
configure its OTLP exporter for the downstream stages to be visible. Older companions may omit this
field, and older service implementations may ignore it without affecting recall.
