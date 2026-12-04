---
title: OpenCode
description: Install the PowerContext OpenCode plugin and configure automatic recall, prompt capture, and authenticated Server access.
status: community
---

# OpenCode

`community`

## Install or refresh the plugin

OpenCode 1.18.21 or newer in the 1.x line, or 2.4.1 or newer in the 2.x line, is required. Install the plugin from
the same PowerContext Git ref as the Server and CLI:

```bash
powercontext setup opencode
```

The setup command registers the native plugin globally and installs its owned `powercontext-project-context` Skill under the
OpenCode config directory. OpenCode 1 keeps the `plugins/powercontext-opencode.js` file and its `tui.json` or
`tui.jsonc` entry. OpenCode 2 installs the `plugins/powercontext-opencode/` package directory, whose server and TUI
parts share the same `pc_*` tools, and removes PowerContext's entries from `tui.json` or `tui.jsonc` and `cli.json` or
`cli.jsonc`. The setup command refuses to replace an existing same-name Skill that is not owned by PowerContext. A
local checkout is also supported:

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

The confirmation is OpenCode's `powercontext` permission, which the plugin sets to `ask`. A rule you configure that
matches it, such as `"*": "allow"` in `permission` or in an agent's `permission`, takes precedence. Each request uses
the operation as its pattern, so `"permission": {"powercontext": {"remember_memory": "allow"}}` saves memories
without asking while other writes still ask. Answering "Allow always" approves only that call.

In OpenCode 2, permissions are an ordered `permissions` list and the last matching rule wins. Add a broad `ask` rule
before any narrower exception so durable PowerContext writes still require confirmation:

```jsonc
{
  "permissions": [
    { "action": "powercontext", "resource": "*", "effect": "ask" },
    { "action": "powercontext", "resource": "remember_memory", "effect": "allow" }
  ]
}
```

In `opencode run`, OpenCode rejects each permission request and ends the turn, so a non-interactive run stops at its
first PowerContext write. Allow the operations such a run needs, for example with
`"permission": {"powercontext": "allow"}` in OpenCode 1 or a matching `permissions` rule in OpenCode 2, rather than
approving every permission for the run.

## Configure the connection

Set variables before starting OpenCode:

```bash
export POWERCONTEXT_OPENCODE_BASE_URL=http://127.0.0.1:8000
export POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=true
opencode
```

In OpenCode 2, the server part runs in a background service with its own environment. When you configure the plugin
with environment variables instead of the saved connection, set the same variables for that service and restart it:

```bash
opencode service set env POWERCONTEXT_OPENCODE_BASE_URL http://127.0.0.1:8000
opencode service set env POWERCONTEXT_OPENCODE_ALLOW_INSECURE_HTTP true
opencode service restart
```

Each OpenCode session resolves an explicit `POWERCONTEXT_OPENCODE_SCOPE_ID`, its durable Session binding, its
workspace binding, then the Server default. The resolved Scope is fixed to the Session so resume keeps the same
boundary. In a linked Git worktree that has no workspace binding of its own, the binding of the same directory in the
main checkout applies, so a checkout's binding also covers its linked worktrees. That fallback comes from the real path
that Git reports, so it matches a checkout binding made from a path without symlinks. Set the explicit variable only to an existing Server-owned Scope.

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

When OpenCode sends its model requests through the PowerContext gateway, the gateway prepares and injects context for
each turn and, with `PC_GATEWAY_SEDIMENT=on`, captures the turn. Turn the plugin's prompt-time recall and prompt
capture off, and name the gateway provider, before starting OpenCode:

```bash
export POWERCONTEXT_OPENCODE_PROMPT_RECALL=false
export POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false
export POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER=powercontext-gateway
opencode
```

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
OpenCode provider that points at the gateway, by its key under `provider` in the OpenCode configuration. While recall
is off, the plugin sends the Session's Scope, the one its `pc_*` tools use, as `X-PowerContext-Scope-ID` on every model
request to that provider. The gateway then prepares, checks, and captures each turn in that Scope instead of
`PC_GATEWAY_DEFAULT_SCOPE`. Requests to any other provider carry no Scope header. A Session keeps the Scope it resolved
first, so all of its requests select the same Scope, also after a resume. Even with recall and capture both off, the
plugin resolves the Scope each time OpenCode reports that the Session was created or updated, which can happen several
times in one turn, and whenever it needs the Scope and has none cached, for example after a restart or a failed
resolution. Each resolution sends `POST /v1/scope-bindings/resolve` and, unless `POWERCONTEXT_OPENCODE_SCOPE_ID` is
set, writes the result as the Session binding with `PUT /v1/scope-bindings`. The Session binding takes precedence over
the workspace binding, so every later resolution returns the Scope of the first one. When the variable is unset or the
plugin cannot resolve the Session's Scope, the request carries no Scope header and the gateway uses
`PC_GATEWAY_DEFAULT_SCOPE`; with the variable unset, set that default to the Scope the plugin resolves.
The plugin sets the header itself, so do not also add it to the provider's configuration. A Scope whose ID the header
cannot carry (Scopes from early releases can have one) also gets no header: the gateway uses its default Scope, and the
plugin logs a warning once per Session. See [Gateway request Scope](../operate/deploy-server.md#gateway-request-scope)
for the header's rule.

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

The integration-specific doctor checks the OpenCode version, resolved plugin configuration, and the owned Skill.
An unavailable Server does not block OpenCode and is checked separately by the default doctor command.

## Remove the plugin

```bash
powercontext setup opencode --remove
```

This deletes the plugin and Skill that setup installed in the OpenCode configuration directory, the PowerContext entries
in `tui.json` or `tui.jsonc` and `cli.json` or `cli.jsonc`, any source checkout that setup cloned, the stored credential,
and the saved OpenCode connection. This covers both the OpenCode 1 plugin file and the OpenCode 2 package directory.
Other entries and comments in those files stay. A checkout that anything else still links to stays: another
entry in that file, a package in a DSH profile, or a Codex or Claude Code marketplace set up with `--source` pointing
into it. So does any checkout while another agent's configuration can't be read, and the result names what kept it.
Without the OpenCode CLI on `PATH`, removal cannot find the configuration directory; it still deletes the stored
credential and the saved connection, and the result says what is left. See [CLI](../develop/interfaces.md#cli) for
what removal keeps.

## Automatic input privacy

See [Automatic prompt privacy](index.md#automatic-prompt-privacy) for this host's capture default, disable control, credential recognition limits and independent read-only query handling. Recognized inputs are skipped for capture; accepted Source content and event identity are not rewritten.
