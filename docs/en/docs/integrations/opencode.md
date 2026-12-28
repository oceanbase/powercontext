---
title: OpenCode
description: Install the PowerContext OpenCode plugin and configure automatic recall, prompt capture, and authenticated Server access.
status: community
icon: opencode
---

# OpenCode

`community`

## Install or refresh the plugin

OpenCode 1.18.21 or newer in the 1.x line, or OpenCode 2.4.1 or newer in the 2.x line, is required. Install the
plugin from the same PowerContext Git ref as the Server and CLI:

```bash
powercontext setup opencode
```

The setup command registers the native plugin globally and installs its owned `powercontext-project-context` Skill under the
OpenCode config directory. It refuses to replace an existing same-name Skill that is not owned by PowerContext.

Setup installs the layout that the installed OpenCode loads. For OpenCode 1, it writes the server plugin to
`plugins/powercontext-opencode.js` and adds the TUI plugin to `tui.json`. For OpenCode 2, it copies both parts into
`plugins/powercontext-opencode/` and removes the OpenCode 1 layout. It refuses to replace a directory of that name
that it did not create, and setup and removal keep files you add to the directory it created. It also drops the
PowerContext entries that OpenCode 2's first start copies from `tui.json` into `cli.json`. Run setup again after
upgrading OpenCode from 1.x to 2.x. A running OpenCode 2 service loads, reloads, or unloads the plugin when setup
changes it, so it needs no restart.

A local checkout is also supported:

```bash
powercontext setup opencode --source .
```

Start the Server, then open a new OpenCode session:

```bash
powercontext server run
opencode
```

## Understand the behavior

For each normal user turn, the plugin asks `POST /v1/context/prepare` for one bounded context value and independently
captures eligible prompt text through `POST /v1/sources/content`. Prepared context is labelled as untrusted history
and inserted transiently before model dispatch; it is not stored in the OpenCode transcript. When OpenCode's model
traffic goes through the gateway, turn prompt-time recall off so the gateway prepares context; see
[Leave prompt-time context to the gateway](#leave-prompt-time-context-to-the-gateway).

Named `pc_*` tools expose curated Memory, Handoff, Experience, Skill, and read-only Candidate operations. OpenCode
asks for confirmation before a durable mutation. Candidate approval and rejection remain explicit human CLI actions.

The plugin gives OpenCode per-turn guidance to call `pc_task_outcome` when the task is actually complete or
explicitly interrupted. Intermediate turns, `Stop`, and session end leave the task outcome open on their own.
Recording uses the current Scope and the `record_task_outcome` permission pattern.

The confirmation is OpenCode's `powercontext` permission, which the plugin sets to `ask`. In OpenCode 1, a rule you
configure that matches it, such as `"*": "allow"` in `permission` or in an agent's `permission`, takes precedence.
Each request uses the operation as its pattern, so `"permission": {"powercontext": {"remember_memory": "allow"}}`
saves memories without asking while other writes still ask.

OpenCode 2 reads permissions as an ordered `permissions` list, and the last matching rule applies. The plugin adds
`{"action": "powercontext", "resource": "*", "effect": "ask"}` after each agent's base rule, so a rule you configure
still decides the operations it matches. Each request names the operation as its resource, so
`"permissions": [{"action": "powercontext", "resource": "remember_memory", "effect": "allow"}]` saves memories
without asking while other writes still ask.

Answering "Allow always" approves only that call. OpenCode 2's terminal client offers only "Allow once" and "Reject"
for these requests.

In OpenCode 1's `opencode run`, OpenCode rejects each permission request and ends the turn, so a non-interactive run
stops at its first PowerContext write. Allow the operations such a run needs, for example with
`"permission": {"powercontext": "allow"}`, rather than approving every permission for the run.

## Configure the connection

Set variables before starting OpenCode:

```bash
export POWERCONTEXT_OPENCODE_BASE_URL=http://127.0.0.1:8000
export POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=true
opencode
```

OpenCode 2 runs the server part of the plugin in its background service and the TUI part in the terminal client. The
TUI part reads these variables from the shell that starts `opencode`. The server part reads them from the service,
which keeps the environment it started with. Save each variable for the service as well, then stop the service so
that OpenCode starts it again with the saved variables:

```bash
opencode service set env POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS true
opencode service stop
```

A running service reads the saved connection only when it loads the plugin. Running setup again reloads the plugin.
`powercontext config agent opencode` does not, so stop the service after changing the connection with it. After either
change, also restart any terminal client that is already open. Until you do, its status line and `/pc` commands,
including `/pc remember`, can keep using the previous connection.

Each OpenCode session resolves an explicit `POWERCONTEXT_OPENCODE_SCOPE_ID`, its durable Session binding, the
checkout's cross-host `shared` workspace binding (real Git root path) ahead of OpenCode's legacy directory binding,
then the Server default. A saved Session binding keeps the same Scope on resume. Binding a
checkout once through `powercontext scope binding set <SCOPE_ID> --cwd <DIR>` or another host's workspace helper
applies in OpenCode across subdirectories and symlinks, and in a linked Git worktree that has no workspace binding of
its own, the main checkout's binding applies. Clearing a checkout binding from the CLI or any host removes `shared` for
every host (hosts with older pre-upgrade bindings return to them); re-bind with
`powercontext scope binding set <SCOPE_ID> --cwd <DIR>` and verify each host with `powercontext scope resolve --integration <host> --cwd <DIR>` (optionally cross-checking host diagnostics); to retire pre-upgrade per-host bindings so they do not return on a later clear, run `powercontext scope binding clear --cwd <DIR> --integration <host>` once per host in the main checkout (not a linked worktree) at the directory and path spelling that host originally bound, then re-bind the main checkout with `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`. Set the explicit variable only to an existing Server-owned Scope.

For a Server using bearer authentication, supply its token while running setup, through the complete header in
`POWERCONTEXT_OPENCODE_AUTHORIZATION` or the token in `POWERCONTEXT_CLIENT_API_TOKEN`:

```bash
export POWERCONTEXT_OPENCODE_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup opencode
```

Setup saves the credential for the Server URL it configures in `$OPENCODE_CONFIG_DIR/powercontext/credentials.json`
(by default, `~/.config/opencode/powercontext/credentials.json`), and the plugin sends it to that Server, so OpenCode
needs no authorization export when it starts. The plugin ignores the saved credential when its Server URL differs from
the one it was saved for, when the file is malformed, or when its POSIX permissions allow group or other access; it
then sends no Authorization header. A complete `POWERCONTEXT_OPENCODE_AUTHORIZATION` header in the environment that
starts OpenCode overrides the saved credential without changing it. Rerunning setup without a token keeps the saved
credential; supplying a new token replaces it.

Never put credentials in the URL. Plain HTTP is allowed on loopback by default; for non-loopback HTTP, explicitly set
`POWERCONTEXT_OPENCODE_ALLOW_INSECURE_HTTP=true`. HTTPS certificate validation stays enabled. See
[Connect to a remote Server](../operate/connect-remote-server.md) for setup and saved consent.
Set `POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false` when prompts must not be persisted as Source evidence.
`POWERCONTEXT_OPENCODE_PROMPT_RECALL` defaults to `true`; set it to `false` to stop preparing and injecting context
for each prompt. With recall off, the plugin also does not offer the `pc_prepare_context` tool; `pc_search` stays
available for explicit retrieval.

## Leave prompt-time context to the gateway

This section has been verified with OpenCode 1 only. OpenCode 2 configures providers differently, and its model
requests have not been checked against the gateway.

When OpenCode sends its model requests through the PowerContext gateway, the gateway prepares and injects context for
each turn and, with `PC_GATEWAY_SEDIMENT=on`, captures the turn. Turn the plugin's prompt-time recall and prompt
capture off, and name the gateway provider, before starting OpenCode:

```bash
export POWERCONTEXT_OPENCODE_PROMPT_RECALL=false
export POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false
export POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER=powercontext-gateway
opencode
```

Under OpenCode 2, the server part of the plugin reads these variables only from the background service. Save them with
`opencode service set env` and stop the service, as in [Configure the connection](#configure-the-connection).

With recall off, the plugin sends no preparation request, adds no context to the user message, and does not offer the
`pc_prepare_context` tool. The plugin still captures prompts while
`POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS` is `true`; with both off, it sends no request for a prompt. The Session Scope,
the other `pc_*` tools, and the TUI keep working. Keep the default where OpenCode calls its model directly, because the
gateway does not carry that traffic.

You can continue an existing OpenCode session. OpenCode discards the context added to a user message by prompt-time
recall and keeps `pc_prepare_context` tool results in the session history. When a replayed tool result carries
a complete PowerContext prepared-context block, the gateway replaces that result's text with
`PowerContext plugin prepared context omitted by the gateway.` and keeps its tool call ID. The request and response
still go through Core's normal checks.

With recall off, prompt-time context comes only from the gateway. `POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER` names the
OpenCode provider that points at the gateway, by its key under `provider` in the OpenCode configuration (`providers`
under OpenCode 2). While recall is off, the plugin sends the Session's Scope, the one its `pc_*` tools use, as
`X-PowerContext-Scope-ID` on every model request to that provider. The gateway then prepares, checks, and captures each
turn in that Scope instead of `PC_GATEWAY_DEFAULT_SCOPE`. Requests to any other provider carry no Scope header, so name
only the gateway's provider: while recall is off, a provider named here by mistake receives the Session's Scope ID in
that header. A saved Session binding takes precedence over the workspace when resuming a Session.
Even with recall and capture both off, the plugin resolves the Scope whenever it needs the Scope and has none
cached, for example after a restart or a failed resolution. Under OpenCode 1 it also resolves the Scope each time
OpenCode reports that the Session was created or updated, which can happen several times in one turn. Each resolution
sends `POST /v1/scope-bindings/resolve` and, unless `POWERCONTEXT_OPENCODE_SCOPE_ID` is set, attempts to save the result
with `PUT /v1/scope-bindings`. If automatic Session binding returns `403 forbidden`, the host uses the resolved
Scope without saving a new binding. Without a saved Session binding, later resolution can follow a changed
workspace. Explicit binding commands still report errors.

When `POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER` is unset or the plugin cannot resolve the Session's Scope, the
request carries no Scope header and the gateway uses `PC_GATEWAY_DEFAULT_SCOPE`. If the provider variable is
unset, set that default to the Scope the plugin resolves.
The plugin sets the header itself, so do not also add it to the provider's configuration. A Scope whose ID the header
cannot carry (Scopes from early releases can have one) also gets no header: the gateway uses its default Scope, and
under OpenCode 1 the plugin logs a warning once per Session; OpenCode 2 gives plugins no log API. See
[Gateway request Scope](../operate/deploy-server.md#gateway-request-scope) for the header's rule.

When Core enforces authentication, set `PC_GATEWAY_CORE_TOKEN` to an authenticated service identity. Grant it
`server.observer` on the Server resource for `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID` (default `powercontext`),
and, when capture is enabled, `scope.contributor` (which includes `scope.read`) on `PC_GATEWAY_DEFAULT_SCOPE` and on
every Session Scope the plugin sends. Otherwise `scope.viewer` is sufficient for the gateway's read-side calls. Any
client that can call the gateway can select any Scope that the gateway's Core credential can access. See
[Gateway authentication boundaries](../operate/deploy-server.md#gateway-authentication-boundaries).

OpenCode sends its session ID in the `x-opencode-session-id` header of every model request. A gateway connected to
the Core over UDS therefore prepares and injects each OpenCode turn by default; a standalone gateway needs
`PC_GATEWAY_INJECTION=on`. See [Gateway context injection](../operate/deploy-server.md#gateway-context-injection).

OpenCode always streams. Configure the OpenCode provider that points at the gateway's `/gateway/v1` with
`@ai-sdk/openai`, which uses the Responses route. The gateway requests a Responses result from the upstream model
without streaming and replays the released result as a stream, so streaming does not stop these turns or their
capture in any Core [privacy mode](../operate/inference-protection.md#configure-a-supported-target). An enforcing
Core still applies its other request and response rules. `@ai-sdk/openai-compatible` uses the Chat Completions route.
An enforcing Core withholds streamed Chat Completions responses, and the gateway returns HTTP 400. With a
non-enforcing Core, including the default `disabled` mode, the gateway releases the stream unchanged. With
`PC_GATEWAY_SEDIMENT=on`, it also assembles the assistant's text from a terminal stream and captures the completed turn.

Core also needs a target for the profile that `PC_GATEWAY_UPSTREAM_PROFILE` names (`default` unless set), in every
privacy mode, including `disabled`. Without one, Core withholds each request with `target_unsupported`, and the gateway
returns HTTP 400 for every turn on either route, not only for streamed Chat Completions turns. The `reason_codes` field
of the gateway's response body names the reason and tells the two cases apart. See
[Configure a supported target](../operate/inference-protection.md#configure-a-supported-target).

## Verify the installation

### Recover a failed refresh

If setup reports that it could not restore a target, keep the backup path named in the error. Restore that backup
to the reported target before retrying. Setup refuses to treat a missing target with a retained backup as a fresh
installation.

If an active Skill or multiple backups exist, compare and reconcile their contents before choosing a version.
Preserve personal files and notes outside managed regions; deleting backups just to bypass the check can discard
them. After recovery, rerun setup and the checks below. Recovery covers caught filesystem failures; it does not
guarantee recovery from process crashes or concurrent setups.

### Check the plugin

```bash
powercontext doctor
powercontext doctor opencode
```

The integration-specific doctor checks the OpenCode version, the installed plugin, and the owned Skill. For OpenCode 1
it reads the resolved plugin configuration; for OpenCode 2 it checks the plugin directory.
Doctor starts its own OpenCode server with doctor's environment, so for OpenCode 2 it does not see variables saved with
`opencode service set env`. A saved value that the plugin rejects, such as a non-loopback `http://` URL without
`POWERCONTEXT_OPENCODE_ALLOW_INSECURE_HTTP=true`, leaves the plugin inactive in the service without a message, while
doctor can still report it active. Check the saved values with `opencode service get env`.
An unavailable Server does not block OpenCode and is checked separately by the default doctor command.

## Remove the plugin

```bash
powercontext setup opencode --remove
```

This deletes the plugin and Skill that setup installed in the OpenCode configuration directory, the PowerContext entries
in `tui.json` or `tui.jsonc` and in OpenCode 2's `cli.json`, any source checkout that setup cloned, the stored
credential, and the saved OpenCode connection. Other entries and comments in those files stay. A checkout that anything
else still links to stays: another entry in those files, a package in a DSH profile, or a Codex or Claude Code
marketplace set up with `--source` pointing into it. So does any checkout while another agent's configuration can't be
read, and the result names what kept it.
Without the OpenCode CLI on `PATH`, removal cannot find the configuration directory; it still deletes the stored
credential and the saved connection, and the result says what is left. See [CLI](../develop/interfaces.md#cli) for
what removal keeps.

## Automatic input privacy

See [Automatic prompt privacy](index.md#automatic-prompt-privacy) for this host's capture default, disable control, credential recognition limits and independent read-only query handling. Recognized inputs are skipped for capture; accepted Source content and event identity are not rewritten.
