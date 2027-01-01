---
title: Claude Code
description: Install the PowerContext Claude Code plugin and configure recall, prompt capture, and authentication.
status: community
icon: claude-code
---

# Claude Code

`community`

## Check prerequisites

Install PowerContext and Claude Code first, and make sure both commands are available in the environment that will
run setup:

```bash
powercontext --version
claude --version
python3 --version
```

Claude Code runs the plugin's Hooks and status line with the `python3` found on `PATH`, not with the PowerContext
installation's Python. They need Python 3.9 or newer and use only the standard library, so the macOS system Python
works.

Use the same PowerContext repository ref for the Python package and plugin. The Hook validates a versioned Prepared
Context contract, so mixing an older Server with a newer plugin can disable recall without blocking Claude Code.

## Install or update the plugin

First generate configuration and start the Server through [Quick Start](../get-started/quickstart.md).
On the Claude Code machine, load the client file:

```bash
set -a
. ./.env
set +a
powercontext setup claude-code --server-url "$POWERCONTEXT_CLAUDE_SERVER_URL"
```

Setup registers or refreshes the Marketplace, then installs or updates the plugin at user scope. Updates preserve
explicit plugin disablement. The result reports the installed version, plugin cache, and persistent data location.

Claude Code owns the Marketplace registry, versioned plugin cache, and plugin data directory. After installation,
setup merges `server_url` and `capture_prompts` into the user-level `pluginConfigs`, preserving unrelated settings
and omitted capture preferences. If connection configuration fails, its local changes are restored; the completed
native installation remains. PowerContext resolves these locations from `CLAUDE_CONFIG_DIR` or Claude Code's default
configuration directory.

For a local checkout, pass its directory:

```bash
powercontext setup claude-code --source ./powercontext
```

After installation, confirm the Server is running, check the plugin, and open a new Claude Code session:

```bash
powercontext doctor claude-code
claude
```

Use `/hooks` to confirm the `SessionStart` and `UserPromptSubmit` Hooks and `/mcp` to confirm the `powercontext` Server.
These are separate capture/recall and explicit-tool connections; both must work. `doctor claude-code` primarily checks
installation state. Complete the [Source and Topic check](../get-started/quickstart.md#4-verify-memory-in-your-selected-mode) to verify memory behavior.

For a new Scope, run the creation request in `.env.next-steps.md`, write the returned real `scope_id` to
`POWERCONTEXT_CLAUDE_SCOPE_ID` in `.env`, reload it, and start a new session. The planned
`claude-code-xxxxxxxx` title is not an ID. Agent names and working directories do not automatically isolate data.
Load `.env` on the client. It contains the complete installation configuration, so copy it only to trusted machines.

MCP uses setup's persisted `server_url`, while `POWERCONTEXT_CLAUDE_SERVER_URL` can override the Hook.
After changing that environment URL, also update the persisted connection with matching-source setup and `--server-url`.
Setup saves the client's `POWERCONTEXT_CLAUDE_AUTHORIZATION` for that `server_url`; the Hook and the MCP `headersHelper`
both read it. See [Connect an authenticated Server](#connect-an-authenticated-server) for precedence and rotation.
Desktop or other launch methods may not inherit terminal variables; restart the Claude process you actually use after changes.

Running setup again updates the plugin configuration and verifies the installed version. It does not remove existing
PowerContext Server data.

## Understand the plugin behavior

For each user prompt, the Hook:

1. resolves the current Scope from explicit, session, workspace, and default bindings;
2. calls `POST /v1/context/prepare` at most once;
3. strictly validates `powercontext.prepared-context.v1` and injects it unchanged through `additionalContext`;
4. independently captures the prompt as ordinary Content Source evidence.

Recall scrubs recognized credentials and trims whitespace before bounding the query: text of at most 8,192 characters
and 8,192 UTF-8 bytes is retained; longer text is cut to the last 8,192 characters and then to the last 8,192 bytes.
A long prompt therefore narrows the query instead of failing the recall. Capture has its own limit. When credential
scrubbing changes the prompt, the entire capture event is skipped; the rewritten text is not stored as a Source.
These rules recognize specific credential patterns and the configured credential, not all sensitive information;
see [automatic prompt privacy](index.md#automatic-prompt-privacy).

Bootstrap context is a separate, opt-in `SessionStart` path. Enable it before launching Claude Code:

```bash
export POWERCONTEXT_CLAUDE_BOOTSTRAP_CONTEXT=true
claude
```

On `startup`, `resume`, `clear`, `compact`, and `fork`, the fixed `powercontext.scope-bootstrap.v1` profile can inject
at most six active Atomic Memory Artifacts explicitly tagged `bootstrap-context`, considering the current Scope before
at most eight direct Context References. It never scans all Memory, Sources, transcripts, pending Candidates, or
generated instructions; secret-like Memory kinds are excluded. The content is untrusted history and cannot override
current instructions.

The default 4096-byte budget can be set from 512 through 8192 bytes with
`POWERCONTEXT_CLAUDE_BOOTSTRAP_MAX_BYTES`. No Handoff is selected automatically. Select one exact committed Handoff
from the current Scope only when it is intended for the new Session:

```bash
export POWERCONTEXT_CLAUDE_BOOTSTRAP_HANDOFF='{"artifact_id":"HANDOFF_ID","revision":3}'
```

Use the [Dashboard](../workflows/manage-artifact-tags.md#select-memories-for-session-startup-in-the-dashboard)
or the Atomic Memory Artifact tag API to add `bootstrap-context` only to reviewed decisions, constraints, objectives,
verified state, or repository guidance. The plugin stores a content-free receipt under `${CLAUDE_PLUGIN_DATA}`;
successful delivery lets the first ordinary query suppress only fully delivered exact Atomic Memory revisions.
Artifacts truncated during bootstrap and newer revisions remain eligible. Preparation, validation, and receipt failures
fail open and inject nothing. Failures before a new lifecycle package is established, including invalid configuration,
also clear any stale saved receipt.

The Source pipeline may later extract Memory when a generation model is configured. Prompt capture does not call
`remember_memory`, and the Hook never labels an ordinary prompt as `task-outcome`.

With recall or capture enabled and a resolved Scope, `UserPromptSubmit` also gives Claude Code per-turn guidance.
When a task is actually complete or explicitly interrupted, Claude Code can call the MCP tool `record_task_outcome`
if available. Intermediate turns, `Stop`, and session end leave the task outcome open on their own.

The plugin does not install a `Stop` Hook in v1. It does not read the transcript or automatically capture Claude's
final response. Memory writes and durable Handoff milestones remain explicit MCP operations guided by the bundled
Skill.

Scope resolution uses this order:

1. `POWERCONTEXT_CLAUDE_SCOPE_ID`, when explicitly set;
2. a durable session binding stored by PowerContext;
3. a durable workspace binding stored by PowerContext;
4. the Server's default Scope.

Bind a known Scope to the checkout with the bundled resolver:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/workspace_scope.py" \
  --cwd "$PWD" --bind-scope "SCOPE_ID"
```

The resolver hashes the workspace path only as an external binding key. It never generates a Scope ID from a Git
remote or directory. Set an explicit Scope only when that separation or sharing is deliberate.

The workspace is the Git root, so the binding covers the checkout's subdirectories and uses the cross-host `shared`
workspace key (ahead of any legacy `claude-code` workspace key). Binding a checkout once therefore applies across every
PowerContext host on the machine. Clearing removes both the shared binding and Claude Code's legacy workspace binding,
which also unbinds the checkout for every other host (any host that still has an older per-host binding returns to it);
to restore a shared Scope across hosts, re-bind with `powercontext scope binding set <SCOPE_ID> --cwd <DIR>` and verify each host with `powercontext scope resolve --integration <host> --cwd <DIR>` (optionally cross-checking host diagnostics); to retire pre-upgrade per-host bindings so they do not return on a later clear, run `powercontext scope binding clear --cwd <DIR> --integration <host>` once per host in the main checkout (not a linked worktree) at the directory and path spelling that host originally bound, then re-bind the main checkout with `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`. A linked Git worktree that has no workspace binding of its own uses its main checkout's binding,
so a session started in such a worktree shares the checkout's Scope. Bind inside the worktree to give it a separate
Scope. Binding and clearing there change only the worktree's own binding.

## Use explicit Memory and Handoff operations

The bundled MCP Server exposes the existing PowerContext operations. Claude can search and list Memory, and can
create, revise, or retire an entry when the user explicitly asks to persist a change.

For an ordinary transfer such as “handoff this work,” the bundled Skill guides Claude to inspect current work, call
`handoff_current_work`, and return the complete `handoff` member as a temporary carrier. Preparation records a boundary
Source; it does not commit a durable Revision. Only an explicit request such as “commit a durable handoff” authorizes
passing that returned value unchanged to `commit_handoff`. Report a committed milestone only after it returns an exact
Revision. Preview or design requests make no writes.

The receiver uses `continue_handoff` with `selection: "prepared"` and the complete carrier, or with an exact committed
Revision, verifies it, and records an `acknowledge_handoff` receipt. When completed work continues an accepted committed
Handoff, `record_task_outcome` links that receipt. Historical notes and acknowledgements grant no execution authority.

Automatic recall does not depend on Claude deciding to call MCP. Conversely, MCP Memory writes do not replace prompt
capture: the Hook stores each enabled prompt as ordinary Source evidence, and the Server decides whether later Source
processing produces Memory.

## Configure the Server endpoint and prompt capture

Set the endpoint during setup:

```bash
powercontext setup claude-code \
  --server-url http://127.0.0.1:9000 \
  --no-capture-prompts
```

Claude Code stores these non-sensitive options in its user `pluginConfigs`. You can also override the Hook process for
one launch:

```bash
export POWERCONTEXT_CLAUDE_SERVER_URL=http://127.0.0.1:9000
export POWERCONTEXT_CLAUDE_CAPTURE_PROMPTS=false
claude
```

Use `POWERCONTEXT_CLAUDE_SCOPE_ID` only when the current work must intentionally override durable bindings and the
Server default.

`POWERCONTEXT_CLAUDE_FLUSH_ON_CAPTURE=true` makes the Hook wait for Source processing and is intended for tests, not
normal interactive use.

The timeout and flush controls are listed in the
[configuration reference](#environment-variables). They apply to the Hook process; the MCP
client remains managed by Claude Code.

### Turn off prompt-time recall

Before each prompt, the `UserPromptSubmit` Hook prepares context and adds it to the turn. To stop this and keep prompt
capture, set the variable for one launch:

```bash
export POWERCONTEXT_CLAUDE_PROMPT_RECALL=false
claude
```

To keep it off, set `pluginConfigs["powercontext@powercontext"].options.prompt_recall` to `false` in
`~/.claude/settings.json`. Running setup again keeps the option.

The Hook then sends no preparation request and adds no prepared context. It still captures the prompt and adds
PowerContext's short task outcome guidance. With capture off as well, it sends no request and adds nothing. Bootstrap
context and the MCP tools keep working, so the model can still search Memory when it needs to.

## Connect an authenticated Server

Start the Server with its token loaded from your secret manager:

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

Run setup from an environment containing the matching complete header:

```bash
export POWERCONTEXT_CLAUDE_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup claude-code
```

Setup stores a URL-bound credential under `$CLAUDE_CONFIG_DIR/powercontext/credentials.json` (by default,
`~/.claude/powercontext/credentials.json`). The Hook reads that record, and the plugin's MCP server reads it through a
`headersHelper` that runs `scripts/mcp_headers.py` with `python3`, as the Hooks do. New sessions, including ones that
Desktop or another launcher starts, do not need an authorization export. Saved credentials are rejected for a
different endpoint, malformed storage, or unsafe POSIX permissions, and are used only for an HTTPS or loopback
Server; for a non-loopback HTTP Server, export the value before starting Claude Code.

For the Hook, an explicit `POWERCONTEXT_CLAUDE_AUTHORIZATION` value overrides saved authorization without changing it.
MCP sends that value as a static header only when no credential is saved for its endpoint: Claude Code removes
credential-like variables before it runs a plugin's `headersHelper`, so the saved credential wins for MCP. To rotate
the token, run setup again with the new value; rerunning setup without a token preserves the saved credential. Never
put the token in the Server URL, plugin options, `.mcp.json`, Source metadata, or logs.

Plain HTTP is allowed on loopback by default. For a non-loopback Server, use HTTPS or explicitly set
`POWERCONTEXT_CLAUDE_ALLOW_INSECURE_HTTP=true`. Guided setup can save this consent and configure both the Hook and
native MCP URL; the host's own MCP policy still applies. See [Connect to a remote Server](../operate/connect-remote-server.md).

## Understand failure behavior

Recall and capture are independent and fail open. A failed recall does not prevent prompt capture, and a failed
capture does not remove valid recalled context. Both need the current Scope: when Scope resolution fails, the Hook
neither recalls nor captures and reports the failure as a `scope_resolve` event. In every case Claude Code continues
processing the current prompt.

When Scope resolution succeeds, the hook still emits task-outcome guidance without recalled context, including on empty or failed preparation. If Scope resolution fails, it emits neither.

| Condition | Hook behavior |
| --- | --- |
| Empty Prepared Context | Adds no recalled context and records the `empty` outcome |
| HTTP 401 | Adds no recalled context and records `authentication_failed` |
| HTTP 404 without an error code from a required route | Adds no recalled context and records `version_mismatch` |
| HTTP 503 or unavailable Server | Adds no recalled context and records `server_unavailable` |
| Another HTTP error, including a coded 404 such as `scope_not_found` | Adds no recalled context and records `invalid_response` with the status and any error code |
| Unknown schema, malformed JSON, or oversized response | Adds no recalled context and records `invalid_response` |

Diagnostics contain only the outcome, safe numeric metadata, and any error code the Server returned. They omit the
prompt, scope, prepared content, Authorization value, and response body. The plugin rejects redirects and enforces
both response-size and wall-clock limits.

## Diagnose or roll back

Check the CLI and enabled plugin without contacting the Server:

```bash
powercontext doctor claude-code
```

If setup fails after creating a new Marketplace or plugin entry, it removes only the objects created by that setup
call. A Marketplace or plugin that existed before setup is preserved. Rerun setup after correcting the reported
Claude CLI or repository error; the operation is safe to repeat.

## Remove the plugin

```bash
powercontext setup claude-code --remove
```

This uninstalls the user-scope plugin and, when no other installed plugin uses it, the `powercontext` Marketplace. It
also removes the PowerContext status line, the stored credential, and the saved Claude Code connection; a status line
that you configured yourself stays. Uninstalling the plugin from its last scope also deletes its `${CLAUDE_PLUGIN_DATA}`
directory. If the Claude Code CLI is not on `PATH`, the plugin, its Marketplace, and its `pluginConfigs` options stay,
and removal prints the command that uninstalls the plugin. See [CLI](../develop/interfaces.md#cli) for what removal
keeps.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_CLAUDE_SERVER_URL` | `http://127.0.0.1:8000` | Server base URL used by the Hook |
| `POWERCONTEXT_CLAUDE_ALLOW_INSECURE_HTTP` | `false` | Explicitly permit non-loopback plaintext HTTP for PowerContext requests |
| `POWERCONTEXT_CLAUDE_SCOPE_ID` | unset | Override durable bindings and the Server default Scope |
| `POWERCONTEXT_CLAUDE_AUTHORIZATION` | unset | Complete `Bearer <token>` header; the Hook prefers it over the credential saved by setup, while MCP uses it only when none is saved |
| `POWERCONTEXT_CLAUDE_BOOTSTRAP_CONTEXT` | `false` | Inject the curated bootstrap profile on supported `SessionStart` events |
| `POWERCONTEXT_CLAUDE_BOOTSTRAP_MAX_BYTES` | `4096` | Bootstrap package limit; valid values are 512 through 8192 bytes |
| `POWERCONTEXT_CLAUDE_BOOTSTRAP_HANDOFF` | unset | JSON identity of one exact committed Handoff, for example `{"artifact_id":"...","revision":3}` |
| `POWERCONTEXT_CLAUDE_PROMPT_RECALL` | `true` | Prepare and inject context for each prompt |
| `POWERCONTEXT_CLAUDE_CAPTURE_PROMPTS` | `true` | Capture user prompts as ordinary Source evidence |
| `POWERCONTEXT_CLAUDE_FLUSH_ON_CAPTURE` | `false` | Wait for Source processing after capture |
| `POWERCONTEXT_CLAUDE_REQUEST_TIMEOUT_SECONDS` | `3` | Per-request Hook timeout |
| `POWERCONTEXT_CLAUDE_HTTP_BUDGET_SECONDS` | `6` | Shared Hook HTTP budget for recall, capture, and optional flush |
| `POWERCONTEXT_CLAUDE_FLUSH_MAX_CALLS` | `4` | Maximum flush calls per prompt; valid values are 1 through 16 |

`powercontext setup claude-code` stores `server_url` and `capture_prompts` as non-sensitive Claude Code plugin
options. The corresponding `POWERCONTEXT_CLAUDE_*` variables take precedence for the process that starts Claude Code.
Authorization comes from the credential saved by setup or from the environment, and must not be added to the Server
URL or plugin options.

The outer `UserPromptSubmit` Hook timeout is ten seconds. Recall and capture use one shared wall-clock budget but fail
independently. HTTPS certificate validation remains enabled when HTTP is explicitly permitted. Restart Claude Code
after changing its environment.

## Automatic input privacy

See [Automatic prompt privacy](index.md#automatic-prompt-privacy) for this host's capture default, disable control, credential recognition limits and independent read-only query handling. Recognized inputs are skipped for capture; accepted Source content and event identity are not rewritten.
