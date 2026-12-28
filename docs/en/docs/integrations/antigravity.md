---
title: Antigravity
description: Install the PowerContext Antigravity plugin and configure recall, prompt capture, scope-bound MCP tools, and authentication.
status: community
icon: antigravity
---

# Antigravity

`community`

## Check prerequisites

Install PowerContext and Antigravity first, and make sure `python3` is available in the environment that will run setup:

```bash
powercontext --version
agy --version
python3 --version
```

Antigravity (`agy` CLI and the Antigravity desktop app) runs the plugin's Hooks with a Python 3.9+ standard-library interpreter resolved during setup. No separate plugin virtual environment is needed.

Use the same PowerContext repository ref for the Python package and plugin. The Hook validates a versioned Prepared Context contract, so mixing an older Server with a newer plugin can disable recall without blocking Antigravity.

## Install or update the plugin

First generate configuration and start the Server through [Quick Start](../get-started/quickstart.md).
On the Antigravity machine, load the client file:

```bash
set -a
. ./.env
set +a
powercontext setup antigravity --server-url "$POWERCONTEXT_ANTIGRAVITY_SERVER_URL"
```

Setup installs or updates the plugin at `~/.gemini/config/plugins/powercontext`, writes `powercontext.json` (`server_url`, `allow_insecure_http`, and `capture_prompts`) and `mcp_config.json`, and preserves user customizations and omitted capture preferences across updates. If `~/.gemini/config/plugins/powercontext` is a recognized development symlink, setup replaces it with a managed copy while preserving saved preferences and user guidance edits.

For a local checkout, pass its directory:

```bash
powercontext setup antigravity --source ./powercontext
```

After installation, confirm the Server is running, check the plugin, and start a new Antigravity session:

```bash
powercontext doctor antigravity
agy
```

If Antigravity is already running when you install or update the plugin, reload the window or restart Antigravity so it picks up the updated MCP server configuration and Hooks. `doctor antigravity` checks the local installation and Server readiness; complete the [Source and Topic check](../get-started/quickstart.md#4-verify-memory-in-your-selected-mode) to verify memory behavior.

For a new Scope, run the creation request in `.env.next-steps.md`, write the returned real `scope_id` to `POWERCONTEXT_ANTIGRAVITY_SCOPE_ID` in `.env`, reload it, and start a new session. Load `.env` on the client; copy it only to trusted machines.

## Understand the plugin behavior

For each user prompt, the `PreInvocation` Hook:

1. deduplicates multi-step model loops and reactive wakeups using `invocationNum` and the session transcript step boundary;
2. resolves the current Scope from explicit, session, workspace, and default bindings;
3. calls `POST /v1/context/prepare` at most once per turn, validates `powercontext.prepared-context.v1`, and injects per-turn guidance plus prepared context through `injectSteps`;
4. independently captures the prompt as ordinary Content Source evidence.

Recall scrubs recognized credentials and trims whitespace before bounding the query to at most 8,192 characters and 8,192 UTF-8 bytes (retaining the tail when longer). When credential scrubbing changes the prompt, capture skips the event rather than storing rewritten text; see [automatic prompt privacy](index.md#automatic-prompt-privacy).

With a resolved Scope, `PreInvocation` also provides per-turn guidance so Antigravity calls the MCP tool `record_task_outcome` when a task is actually complete or explicitly interrupted. Intermediate turns, `Stop`, and session end leave the task outcome open on their own.

Bootstrap context is a separate, opt-in `SessionStart` path:

```bash
export POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_CONTEXT=true
agy
```

When enabled, `SessionStart` injects at most six active Atomic Memory Artifacts tagged `bootstrap-context` under `powercontext.scope-bootstrap.v1` (4096 bytes by default, configurable from 512 through 8192 bytes via `POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_MAX_BYTES`), with an optional exact committed Handoff in `POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_HANDOFF`.

The `PreToolUse` Hook (`hooks/bind_tools.py`) intercepts PowerContext MCP calls (`call_mcp_tool` and `mcp_powercontext*`), verifies that the Hook and `mcp_config.json` Server URLs match, and rewrites `scope_id`, `selection`, `binding_keys`, or session `key` to the active session and workspace Scope while preserving `"decision": "ask"` host approval rules. In headless runs (`agy -p`), Antigravity denies MCP tools that no allow rule covers; pass an explicit allow rule when a non-interactive run should invoke PowerContext MCP tools:

```bash
agy -p "…" --settings '{"permissions":{"allow":["mcp(powercontext_powercontext/*)"]}}'
```

For a transport failure or HTTP 502, 503 or 504, `PreToolUse` can retry the read-only Scope lookup once.
Each attempt has a timeout of at most 3 s, and both share the same binding keys and HTTP deadline.
The Hook reserves 2 s of the 8 s host timeout for startup and output, leaving at most 6 s for HTTP requests and the retry delay.
The Hook waits 300 ms only if more than 800 ms remain, then retries only if more than 500 ms remain.
It never retries binding writes or MCP tool calls. If resolution still fails, the Hook denies the call.

If the Server consistently takes 4 s to respond, both attempts time out and the Hook denies the call even within the 6 s `PreToolUse` HTTP deadline.
Raising `POWERCONTEXT_ANTIGRAVITY_HTTP_BUDGET_SECONDS` above its 9 s default cannot extend this deadline. Lowering it can leave too little time to retry.
For example, with a 3 s budget, a first attempt that times out after 3 s leaves no time for a second attempt.

Scope resolution uses this order:

1. `POWERCONTEXT_ANTIGRAVITY_SCOPE_ID`, when explicitly set;
2. a durable session binding stored by PowerContext;
3. a durable workspace binding stored by PowerContext;
4. the Server's default Scope.

If automatic Session binding returns `403 forbidden`, the host uses the resolved Scope without saving a new binding.
Without a saved Session binding, later resolution can follow a changed workspace. Explicit binding commands still report errors.

Bind a known Scope to the checkout with the bundled resolver:

```bash
python3 "${HOME}/.gemini/config/plugins/powercontext/scripts/scope_binding.py" \
  --cwd "$PWD" --bind-scope "SCOPE_ID"
```

The workspace is the Git root. Binding writes the cross-host `shared` workspace key, resolved ahead of any legacy `antigravity` workspace key, so binding a checkout once applies across every PowerContext host on the machine. A linked Git worktree that has no workspace binding of its own uses its main checkout's binding; binding and clearing there change only the worktree's own binding.

`--clear-scope` removes both the shared binding and Antigravity's legacy workspace binding, which also unbinds the checkout for every other host; hosts that still have older per-host bindings return to them. To restore a shared Scope, re-bind with `powercontext scope binding set <SCOPE_ID> --cwd <DIR>` and verify each host with `powercontext scope resolve --integration <host> --cwd <DIR>` (optionally cross-checking host diagnostics). To retire pre-upgrade per-host bindings so they do not return on a later clear, run `powercontext scope binding clear --cwd <DIR> --integration <host>` once per host in the main checkout (not a linked worktree) at the directory and path spelling that host originally bound, then re-bind the main checkout.

## Configure the Server endpoint and prompt capture

Set the endpoint or disable automatic prompt capture during setup:

```bash
powercontext setup antigravity \
  --server-url http://127.0.0.1:9000 \
  --no-capture-prompts
```

Environment variables can override the Hook process for a single launch:

```bash
export POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS=false
agy
```

To switch to a different Server URL, rerun `powercontext setup antigravity --server-url …` rather than setting `POWERCONTEXT_ANTIGRAVITY_SERVER_URL` alone, because `PreToolUse` denies PowerContext MCP calls whenever the Hook's URL and `mcp_config.json` disagree.

The Hooks and the bundled Scope resolver use the first Server URL that is set:

1. `POWERCONTEXT_ANTIGRAVITY_SERVER_URL`, which does not change the MCP tools;
2. the URL that setup saved in the plugin's `powercontext.json`, then the one in `~/.config/powercontext/clients.json`;
3. the URL in the plugin's `mcp_config.json`;
4. `POWERCONTEXT_CLIENT_SERVER_URL`;
5. `http://127.0.0.1:8000`.

After setup, `POWERCONTEXT_CLIENT_SERVER_URL` therefore does not move the Hooks to another Server. Setup itself still reads the variable when you omit `--server-url`. A plugin copy installed without setup uses the URL in its `mcp_config.json`, which is `http://127.0.0.1:8000/mcp/` unless you edit it; run setup to connect it to another Server.

In earlier releases, `POWERCONTEXT_CLIENT_SERVER_URL` moved the Hooks away from the Server that setup saved, and `PreToolUse` then denied every PowerContext MCP call. Run setup again to update such an installation, and pass the `--server-url` you want, with its token if it requires one: that Server then serves both the Hooks and the MCP tools. If it is not the Server that the variable names, new prompts are no longer captured on the variable's Server.

### Turn off prompt-time recall

Before each prompt, the `PreInvocation` Hook prepares context and adds it to the turn. To stop this and keep prompt capture, set the variable for one launch:

```bash
export POWERCONTEXT_ANTIGRAVITY_PROMPT_RECALL=false
agy
```

To keep it off, add `"prompt_recall": false` to `~/.gemini/config/plugins/powercontext/powercontext.json`. Running setup again keeps the value.

The Hook then sends no preparation request and adds no prepared context. It still captures the prompt and adds PowerContext's short task-outcome guidance. With capture off as well, it sends no request and adds nothing. Bootstrap context and the MCP tools keep working, so the model can still search Memory when it needs to.

## Connect an authenticated Server

Start the Server with its token loaded from your secret manager:

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

Run setup from an environment containing the matching header:

```bash
export POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup antigravity
```

Setup stores a URL-bound credential with `0600` permissions and writes the normalized `Bearer` header to the plugin's `mcp_config.json`. Rerunning setup with a new token rotates both; rerunning without a token preserves the saved credential for the same endpoint. Reload or restart a running Antigravity instance after rotating credentials. Plain HTTP is allowed on loopback by default; for a non-loopback HTTP Server, use HTTPS or explicitly set `POWERCONTEXT_ANTIGRAVITY_ALLOW_INSECURE_HTTP=true`.

## Understand failure behavior

Recall and capture are independent and fail open. When Scope resolution fails, `PreInvocation` neither recalls nor captures and reports `scope_resolve` without blocking Antigravity. When Scope resolution succeeds, per-turn task-outcome guidance is still emitted even if Prepared Context is empty or recall fails.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_ANTIGRAVITY_SERVER_URL` | URL saved by setup | Server base URL used by Hooks (must match `mcp_config.json` for `PreToolUse`) |
| `POWERCONTEXT_ANTIGRAVITY_ALLOW_INSECURE_HTTP` | `false` | Explicitly permit non-loopback plaintext HTTP |
| `POWERCONTEXT_ANTIGRAVITY_SCOPE_ID` | unset | Override durable bindings and the Server default Scope |
| `POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION` | unset | Complete `Bearer <token>` header overriding saved Hook credentials |
| `POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_CONTEXT` | `false` | Inject the curated bootstrap profile on `SessionStart` |
| `POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_MAX_BYTES` | `4096` | Bootstrap package limit (512 through 8192 bytes) |
| `POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_HANDOFF` | unset | JSON identity of one exact committed Handoff (`{"artifact_id":"...","revision":3}`) |
| `POWERCONTEXT_ANTIGRAVITY_PROMPT_RECALL` | `true` | Prepare and inject context for each prompt |
| `POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS` | `true` | Capture user prompts as ordinary Source evidence |
| `POWERCONTEXT_ANTIGRAVITY_FLUSH_ON_CAPTURE` | `false` | Wait for Source processing after capture (intended for tests) |
| `POWERCONTEXT_ANTIGRAVITY_REQUEST_TIMEOUT_SECONDS` | `6` | Per-request Hook timeout. `PreToolUse` caps each Scope lookup at 3 s. |
| `POWERCONTEXT_ANTIGRAVITY_HTTP_BUDGET_SECONDS` | `9` | Shared Hook HTTP budget for recall, capture, and optional flush |
| `POWERCONTEXT_ANTIGRAVITY_FLUSH_MAX_CALLS` | `4` | Maximum flush calls per prompt (1 through 16) |

## Remove the plugin

```bash
powercontext setup antigravity --remove
```

This deletes the plugin directory that setup installed at `~/.gemini/config/plugins/powercontext` (including saved capture preferences), removes the stored Antigravity credential, and deletes the saved Antigravity connection. Server data, Scope bindings, and other Antigravity plugins and settings stay. Reload the window or restart a running Antigravity instance afterwards. See [CLI](../develop/interfaces.md#cli) for what removal keeps.

## Automatic input privacy

See [Automatic prompt privacy](index.md#automatic-prompt-privacy) for this host's capture default, disable control, credential recognition limits, and independent read-only query handling.
