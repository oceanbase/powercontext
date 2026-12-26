---
title: Codex
description: Connect Codex to PowerContext for automatic context recall, prompt capture, and explicit Memory and Handoff operations.
status: official
icon: codex
---

# Codex

`official`

## Install or refresh the plugin

First follow [Quick Start](../get-started/quickstart.md) to install this branch, generate configuration, and start the Server.
On the Codex machine, load the client settings and install the matching plugin:

```bash
set -a
. ./.env
set +a
powercontext setup codex
powercontext doctor codex
```

The command adds the repository as a Codex marketplace, installs the PowerContext plugin, builds the plugin's Python
environment, and creates the user data directory. It is safe to run again. Pass the same `--ref` used to install the
PowerContext tool.

Every Codex client sharing this configuration needs a Codex runtime **0.174.0 or later** for
`http_headers_helper_env_vars` and PowerContext plugin **1.2.0 or later** for per-home settings.
Setup and doctor use the CLI on `PATH`. The desktop app and IDE extension may bundle older runtimes.
Check each client before setup. An older client can lose access to all PowerContext tools even when doctor passes.

Setup checks the marketplace snapshot before replacing the installed plugin. If the official Git snapshot
is too old, run `codex plugin marketplace upgrade powercontext`, then immediately run
`powercontext setup codex --server-url <server-url>` with your original address before starting a session.
For a local marketplace, update its checkout first. If `$CODEX_HOME/config.toml` is a symlink, setup and
removal preserve the link and update its target. Repair broken links or links to non-regular files first.

Plugin hooks use `uv` from `PATH`. Setup builds their Python environment before the first session and may need
access to the package index. Use the same `UV_PYTHON` as Codex, or leave it unset when starting Codex, to avoid
rebuilding the environment on `SessionStart`. If `powercontext doctor codex` reports `plugin_runtime` as degraded
after a plugin update, rerun setup to prepare the new hook environment.

The MCP credential helper runs in the PowerContext CLI's Python environment. Plugin updates and cache rebuilds
keep the helper available. If you move or reinstall the CLI in a different environment, rerun setup and restart Codex.

PowerContext's MCP server is optional to Codex, so an unavailable Server never blocks a session. Codex waits for
optional servers for one second by default (`mcp_optional_startup_grace_ms`) before it lists a session's first tools;
on a slow or busy machine that first turn can run without PowerContext's MCP tools. For non-interactive runs such as
`codex exec`, where the first turn may be the only one, set `mcp_optional_startup_grace_ms = 0` at the top level of
Codex's `config.toml`, not under a server table, to wait up to the server's `startup_timeout_sec` (10 seconds by
default) instead.

When refreshing setup, client endpoint declarations in the setup `.env` file or process environment supersede saved
client settings and the previously installed MCP URL. Without a new declaration, setup reuses saved endpoints.
Conflicting file and process declarations still require an explicit choice; use `--server-url` and align or unset
runtime URL overrides before rerunning setup. `--source` selects plugin code, not the Server endpoint.

On Windows, setup and diagnostics resolve the Codex executable on PATH, including npm `.cmd` launchers.
A launcher found in the working directory is not preferred over PATH: discovery enumerates PATH directories
directly, while explicit entries - including `.` and empty entries - keep their usual position and meaning.
An empty `PATH` value means no search at all, and an unset `PATH` falls back to the standard system search
roots, matching `shutil.which` in both cases.
For `.cmd` / `.bat` launchers, PowerContext rejects shell metacharacters (`& | < > ( ) ^ % ! "`) and ASCII control characters
in the executable path or command arguments before starting that command. Spaces and Unicode are supported.
This avoids silently changing a source or ref through batch interpretation; use a native executable or a launcher path
and arguments without these characters. The restriction does not apply to native executables or other platforms.
Unsupported source/ref arguments are rejected before marketplace registration. If a later command is rejected because
of a returned marketplace name, registration may already have completed; this does not roll back the installation.

### First-session Hook trust

Restart Codex after setup. Before sending the first message, use `/hooks` to inspect PowerContext's hooks
and, when prompted, grant trust. `SessionStart` resolves the Session Scope and optionally loads startup context;
`UserPromptSubmit` prepares relevant context and independently captures the user input as a Source. When Codex's model
traffic goes through the gateway, turn prompt-time recall off so the gateway prepares context; see
[Leave prompt-time context to the gateway](#leave-prompt-time-context-to-the-gateway). The plugin also
uses `PreToolUse` for MCP Scope binding. Loading the plugin or discovering MCP tools does not prove that these hooks ran.

With recall or capture enabled and a resolved Scope, `UserPromptSubmit` also gives Codex per-turn guidance.
When a task is actually complete or explicitly interrupted, Codex can call the MCP tool `record_task_outcome` if available.
Intermediate turns, `Stop`, and session end leave the task outcome open on their own.

If trust was skipped or denied, inspect the PowerContext entries in `/hooks` and follow the host's available controls
to enable or trust them. Follow any instruction to open a new session; check the hooks again before retrying capture.
Controls and prompts depend on the Codex build. If the expected hooks are absent, check plugin installation and host
support using the diagnostics below; do not treat a missing trust prompt as evidence that the hooks are enabled.

With `UserPromptSubmit` disabled, automatic recall and prompt capture do not run. A working MCP connection is a separate
path and is not evidence of automatic behavior. After enabling the hook, send a distinctive project decision and verify
that it appears in the bound Scope's Source journal, then run the [memory checks](../get-started/quickstart.md#4-verify-memory-in-your-selected-mode).
Prompt capture is enabled by default; see [Control prompt capture](#control-prompt-capture) if you intentionally disabled it.

### Installation and connectivity diagnostics

`powercontext doctor codex --json` reports basic MCP connectivity as `mcp_tools` and complete tool coverage as
`mcp_full_profile`. Full coverage requires every capability-bearing tool in the Codex integration's `server-mcp`
manifest, including Memory maintenance, Scope management and Handoff operations. Missing tools produce a degraded
result and are listed by name; discovery does not prove model readiness, Hook execution or write authorization.
Setup reports installation completion separately from diagnostics. Basic Memory support can remain usable while `doctor` reports
incomplete full coverage. Authentication and basic connection failures still produce a failed result.
Doctor identifies missing tools that Codex policy explicitly disables or excludes from the allowed list.

## Understand automatic recall, Memory, and Handoff

The plugin has two paths to the same Server:

- a prompt hook asks the Runtime to prepare one final, bounded context value, then independently captures the
  user's prompt as Source evidence;
- MCP gives Codex explicit tools to read and maintain Memory, plus an explicit Handoff workflow.

### Approve MCP tools that change data

Codex asks for approval before it runs an MCP tool that the server does not mark read-only. PowerContext marks its
reading tools, such as `search_memory`, read-only; tools that change data, such as `remember_memory` and
`handoff_current_work`, need approval. The plugin's `PreToolUse` hook answers `allow` only to bind each call to the
session's Scope. In Codex that rewrites the call without approving it, so the approval is still asked for.

In an interactive session, approve the call when Codex asks. A non-interactive run has no one to answer: under
`codex exec` with `approval_policy = "never"`, the call fails with "MCP tool call requires approval, but approval
policy is never" and nothing reaches the Server. For unattended runs, approve the tools the task needs in Codex's
`config.toml`, one tool at a time:

```toml
[mcp_servers.powercontext.tools.remember_memory]
approval_mode = "approve"
```

When creating `[mcp_servers.powercontext]`, setup copies compatible tool restrictions and approval settings from
`[plugins."powercontext@powercontext".mcp_servers.powercontext]` in the user configuration.
Setup checks the current project and trusted project roots listed in that configuration. It stops if the new
entry would override a project plugin policy. In the affected project's `.codex/config.toml`, move the
restrictions and per-tool rules to `[mcp_servers.powercontext]`. Keep `enabled = false` there if the project
disables the plugin. Leave the URL in the user configuration. Rerun setup from outside the project, then
check the tool filters with `codex mcp get powercontext --json` in the project and verify approval prompts
in a new session. Check other workspaces
and nested project configurations before use. Setup does not recursively scan directories or edit project files.
Make subsequent changes under `[mcp_servers.powercontext]`. Rerunning setup preserves those user-level rules.
Setup grants no new approvals. An approved tool runs without prompting in all sessions using this configuration.
Setting `default_tools_approval_mode = "approve"` in the server table approves every tool, including future ones.
Only enabled, trusted plugin hooks bind calls to the session's Scope.

## Hand off the current work in one turn

In a Codex session with the plugin installed and the PowerContext Server available, enter:

```text
handoff this work
```

The `powercontext-project-context` Skill inspects the conversation and repository, assembles the objective, current
state, observed checks, omissions, and next action, then calls `handoff_current_work` in the current Session Scope.
An ordinary transfer returns the complete temporary Handoff carrier for the receiver; it does not commit a durable
Revision. `交接` and `交接当前工作` use the same temporary-transfer path.

To save a durable milestone, explicitly ask to `commit a durable handoff`. The Skill prepares the boundary and calls
`commit_handoff`, reporting the exact Revision only after success. Existing authorization does not need a second
confirmation. To inspect proposed content without writing, ask to `preview the handoff without committing`; the Skill
renders the proposed fields in chat and calls no write tool. Discussing Handoff design does not authorize a write.

At Session start, Codex resolves Scope in this order: an explicit `POWERCONTEXT_CODEX_SCOPE_ID`, an existing Session
binding, a host-managed workspace binding, and the Server's default Scope. The selected Scope is fixed to the Session.
Repository and directory identities are lookup inputs only; they never generate a Scope ID. The prompt hook uses the
binding for recall and capture, while `PreToolUse` injects it into data-plane tools so Agent input cannot redirect a
read or write. The host must create or bind a different Scope when the Session changes work boundaries.

The hook binds every PowerContext tool call that names a Scope. A null `scope_id` or `selection` names none, like an
omitted one: data-plane tools still receive the Session's Scope, and a Server-wide call such as the Source instance
control view stays unscoped. When the hook cannot bind a call, it denies the call: the binding
cannot be resolved, the call payload is incomplete, the hook fails unexpectedly, or the plugin's modules cannot load.
Codex runs such a call with the Agent's own arguments only when the hook produces no decision at all: when its process
cannot start, exits with an error before the hook's code runs, or exceeds the hook's 10-second timeout. The call can
then still reach only the Scopes that the saved credential is authorized for.

After a transport failure or HTTP 502, 503 or 504, `PreToolUse` can retry the read-only Scope lookup once.
It waits 300 ms only if more than 800 ms remain in the original HTTP budget. After the wait, it retries only
if more than 500 ms remain. Both attempts use the same binding keys and deadline. The hook never retries
the MCP tool call or a binding write.

To keep later sessions in one Git root on an existing Scope, bind that checkout:

```bash
uv run --frozen --quiet --project "$PLUGIN_ROOT" python "$PLUGIN_ROOT/scripts/scope_binding.py" \
  --cwd "$PWD" --bind-scope "SCOPE_ID"
```

`$PLUGIN_ROOT` is the installed Codex plugin root, the same value the hooks use. In an ordinary terminal, replace it
with that directory, such as `powercontext/powercontext/<version>` in the plugin cache or
`integrations/codex/plugins/powercontext` in this repository. The command stores a cross-host workspace binding with
`integration=shared` and `kind=workspace` (resolved ahead of any legacy `integration=codex` binding), so binding a
checkout once applies across every PowerContext host on the machine. Its external id is the SHA-256 of the real Git
root path. It does not create a Scope, and it does not derive a `scope_id` from the path, remote, or branch. Run the
script again without `--bind-scope` to print the Scope resolved for that directory, or pass `--diagnose` to inspect
`matched_key` (`"explicit"`, `"<integration>:<kind>:<id>"`, or `"default"`). `--clear-scope` removes both the shared
workspace binding and Codex's legacy workspace binding for that checkout, which also unbinds the checkout for every
other PowerContext host (hosts that still have older per-host bindings fall back to them); re-bind with
`powercontext scope binding set <SCOPE_ID> --cwd <DIR>` and verify each host with `powercontext scope resolve --integration <host> --cwd <DIR>` (optionally cross-checking host diagnostics); to retire pre-upgrade per-host bindings so they do not return on a later clear, run `powercontext scope binding clear --cwd <DIR> --integration <host>` once per host in the main checkout (not a linked worktree) at the directory and path spelling that host originally bound, then re-bind the main checkout with `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`.

`POWERCONTEXT_CODEX_SCOPE_ID` still takes precedence. A Session that already started keeps the Session binding written
at startup. A new Session in that Git root uses the workspace binding when no explicit variable and no earlier Session
binding apply. A linked Git worktree that has no workspace binding of its own uses its main checkout's binding, so a
checkout's binding also covers its linked worktrees. Bind inside the worktree to give it a separate Scope; binding and
clearing there change only the worktree's own binding. `powercontext session import` follows the same rule while the
recorded worktree still exists. The MCP `set_scope_binding` tool changes only the current Session and does not replace this command.

The Hook calls `POST /v1/context/prepare` once before Codex analyzes the prompt. It requests an 8000-byte total budget,
strictly validates `powercontext.prepared-context.v1`, and injects the returned content unchanged. The recall query is
credential-scrubbed and trimmed before bounding: text of at most 8,192 characters and 8,192 UTF-8 bytes is retained,
while a longer prompt recalls from its most recent text, cut to the last 8,192 characters and then to the last 8,192
bytes. A long prompt therefore narrows the query instead of failing the recall; prompt capture is unaffected and keeps
its own limit. The Runtime labels
Memory-derived items as untrusted history, preserves exact citations, and owns final selection and rendering. Explicit
search remains available through the Client and MCP; it is not a second automatic recall step. Automatically injected
content and Handoffs are historical information. Codex must still check current code, user requests, and system
instructions before acting on them.

Memory stores durable, reusable decisions, constraints, and state. A Handoff temporarily transfers the current task to
another task, session, or model. It must be explicitly prepared, inspected, and delivered, rather than substituted with
a few Memory entries. Read [Memory and Handoff](../workflows/memory-and-handoff.md) for the boundary and
[Hand off work in Codex](../workflows/handoff-with-codex.md) for the procedure.

## Opt in to Session bootstrap context

Bootstrap context is off by default. To load a small, deterministic package before Codex's first prompt on
`startup`, `resume`, `clear`, `compact`, or `fork`, start Codex with:

```bash
export POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT=true
codex
```

The fixed `powercontext.scope-bootstrap.v1` profile includes at most six active Atomic Memory Artifacts explicitly
tagged `bootstrap-context`, considering the current Scope before at most eight direct Context References. It never
scans all Memory, Sources, transcripts, pending Candidates, or generated instructions. Secret-like Memory kinds are
excluded. Historical text is marked as untrusted and cannot override current user, developer, system, or repository
instructions.

The default package limit is 4096 UTF-8 bytes. It can be set from 512 through 8192 bytes:

```bash
export POWERCONTEXT_CODEX_BOOTSTRAP_MAX_BYTES=6144
```

No Handoff is selected automatically. To add one exact committed Handoff from the current Scope, provide its immutable
identity before starting Codex:

```bash
export POWERCONTEXT_CODEX_BOOTSTRAP_HANDOFF='{"artifact_id":"HANDOFF_ID","revision":3}'
```

Use the Atomic Memory Artifact tag API to add `bootstrap-context` only to reviewed decisions, constraints, objectives,
verified state, or repository guidance suitable for every new Session. A content-free delivery receipt makes retries
idempotent; after successful injection, the first ordinary query sends that receipt so the Runtime suppresses only
fully delivered exact Atomic Memory revisions. Artifacts truncated during bootstrap and newer revisions remain eligible
for recall.
Preparation, validation, and receipt failures all fail open and inject nothing.
Failures before a new lifecycle package is established, including invalid configuration, also clear any stale saved receipt.

## Experience and Skill

Alongside Memory, Source capture, context injection,
Work Contracts, Handoffs, acknowledgements, Task Outcomes and candidate review, MCP exposes:

| Capability | Tools |
| --- | --- |
| Experience | `get_experience`, `generate_experience`, `propose_experience` |
| Managed Skill | `list_managed_skills`, `get_skill`, `generate_skill`, `propose_skill` |
| External Skill | `scan_external_skills`, `list_external_skills`, `resolve_external_skill`, `import_external_skill` |

For example, ask Codex to “generate an Experience candidate from these exact Source references” or “list the approved
Skills in this Scope.” Generation requires the corresponding Server model configuration; caller-authored proposals
do not. By default, generated candidates enter review as `pending`. A Scope can enable automatic approval separately
for new Experience and for new Skills derived from approved Experience. For `approved`, read the exact
`candidate.result_artifact` revision. For `pending`, report the candidate ID and version for review. A `no_op`
result means no candidate was created. Manual proposals and external Skill imports enter review as pending
candidates. Skill installation and execution require separate actions.

External Skill discovery uses configured roots on the **Server host**. Configure `POWERCONTEXT_SERVER_EXTERNAL_SKILLS`
for custom roots and host identity; see [Agent Skill targets](../workflows/configure-agent-skill-targets.md).
A remote Server cannot scan the Codex workstation. Under enforced access control, scanning requires `server.admin`,
listing and resolving require
`server.observe`, and import requires contribution access to the bound Scope. Select an exact external Skill ID and
fingerprint from the scan/list result before resolving or importing it. Changed content makes the old fingerprint
unavailable. `mode: import` captures the exact package into review without generation; `mode: fork` requires a Skill
generation model. See [Experience and Skill lifecycle](../workflows/experience-and-skill-lifecycle.md).

Upgrade the Server and refresh the plugin together, then open a new Codex session to discover the tools. These MCP
operations share the existing Session Scope binding and Server authorization checks. The shared MCP surface also
provides these capabilities to Claude Code and WorkBuddy; `full` describes the capability profile, not automatic
approval or guaranteed model availability.

## Choose standard context text

Set `POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY` to a JSON assembly object before starting Codex. This opts into
readable text with configurable Memory/Experience sections, limits, and metadata. See
[Prepare standard context text](../workflows/prepare-context-text.md) for a complete example and output rules.

## Data flow and capture controls

Automatic prompt operations require the hook to be enabled and trusted as described in
[First-session Hook trust](#first-session-hook-trust). MCP connectivity alone does not enable them.

| Event/entry | Data sent | Direct recipient | Default/trigger | Disable | Effect when disabled |
| --- | --- | --- | --- | --- | --- |
| `UserPromptSubmit`: prepare | Credential-scrubbed, bounded query and bound Scope; returned prepared context is supplied to Codex | PowerContext Server; returned context goes to Codex | Enabled hook and a nonblank prompt | Disable this hook in the host | Stops both automatic prompt recall and capture; explicit MCP tools remain separate |
| `UserPromptSubmit`: capture | Eligible original prompt plus working directory and available session/turn metadata, as a Source | PowerContext Server | `POWERCONTEXT_CODEX_CAPTURE_PROMPTS=true`; skip recognized credentials and prompts over 200,000 characters | Set `POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false` | Automatic recall and explicit MCP reads/writes remain available |
| Flush after capture | Bound Scope and processing requests for the accepted Source position, not another transcript upload | PowerContext Server | `POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE=false`; opt in for tests | Set `POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE=false` | Stops hook waiting; does not undo capture or disable Server scheduling |
| `SessionStart`: bootstrap | Scope-bound bootstrap request and optional exact Handoff identity; returned historical context | PowerContext Server; returned context goes to Codex | `POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT=false`; see [bootstrap controls](#opt-in-to-session-bootstrap-context) | Set `POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT=false` | Stops bootstrap injection, not prompt recall/capture or explicit tools |
| Explicit MCP operations | Arguments of the selected read, write, or Handoff operation | PowerContext Server | Explicit tool invocation, subject to Scope binding and authorization | Do not invoke the operation | Automatic capture settings do not disable explicit writes |
| Evaluation injection trace | Scrubbed prompt, exact injected context, Scope and available session/turn identifiers | Local trace file | On nonempty injection when `POWERCONTEXT_EVAL_TRACE_PATH` is set, or an `eval:` Scope has absolute `POWERCONTEXT_HOME` | Unset the trace path and avoid the evaluation-home fallback | Stops new evaluation traces; recall and capture remain independent |

Trace files contain sensitive content despite credential scrubbing. Capture controls do not disable this separate trace path.
Recognized credentials are replaced in the read-only query; when scrubbing changes the prompt, capture skips the entire
event rather than persisting a rewritten Source. Query bounding follows scrubbing. Recognition covers specific patterns
and the configured credential, not all sensitive information or complete DLP; see [automatic prompt privacy](index.md#automatic-prompt-privacy).

There are three separate data directions: Codex sends queries, Sources or explicit operation arguments to the Server;
the Server may send queries, candidates or evidence to configured embedding, rerank or generation backends; and Codex
may include returned historical context in requests to its own model. Loopback describes only the first connection.
Plugin code running locally does not itself imply that a third-party network service receives data.
See [configuration](../operate/configuration.md), [inference protection](../operate/inference-protection.md) and
[context protection](../operate/context-protection.md) for deployment and supported payload boundaries. Inference
protection defaults to `disabled`; `shadow`/`advisory` do not stop delivery. Installing this plugin does not automatically
place every Codex model request behind an enforcing protection boundary.

Source acceptance is not Memory extraction; disabling generation does not disable capture. Changing these controls does
not delete existing Sources, Memory, revisions, local traces or provider-held records. A prepared value, checkpoint,
host injection, model use and a correct answer are distinct outcomes; HTTP success alone does not establish all of them.

### Control prompt capture

Prompt capture is enabled by default. Disable it before starting Codex when the current work must not be recorded:

```bash
export POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false
codex
```

Captured prompts become Source evidence. Turning capture on does not guarantee automatic Memory extraction; that
requires a configured generation model. Explicit `remember_memory` calls do not require a model.

For testing only, make the hook wait for captured Source processing:

```bash
export POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE=true
```

This adds inference latency to each prompt and is not the normal interactive setting.

## Leave prompt-time context to the gateway

When Codex sends its model requests through the PowerContext gateway, the gateway prepares and injects context for
each turn and, with `PC_GATEWAY_SEDIMENT=on`, captures the turn. Codex stores the plugin's prepared context in
developer messages and resends it with the thread history. The gateway omits complete PowerContext prepared-context
blocks before preparing the model request. Managed routes retain Core's normal checks. When Core confirms
independent execution at startup, the Gateway contacts Core for memory operations without per-request checks.

Keep the plugin defaults where Codex calls its model directly, because the gateway does not carry that traffic. With a
ChatGPT subscription, the gateway can reuse the Codex CLI sign-in through an
[OAuth subscription](../operate/deploy-server.md#gateway-oauth-subscriptions) (`PC_GATEWAY_SUBSCRIPTION=codex`) while
Codex points at the gateway.

On an independent subscription route, keep the usual HTTP client configuration. The Gateway can send only
new tool results to Codex over an upstream WebSocket when the rendered prefix, previous outputs and settings
match. After a disconnect, the next request sends full history. The Gateway never automatically resends an
uncertain model write. See [Gateway OAuth subscriptions](../operate/deploy-server.md#gateway-oauth-subscriptions).

### Run Core in a non-enforcing mode

Codex does not send an output limit (`max_output_tokens`). An enforcing Core requires a token budget on the target and
an output limit on every generation request, so it withholds each Codex request (for example with
`output_limit_required`), the gateway returns HTTP 400, and the turn fails before the model receives it. Run Core with
inference protection in `disabled`, `shadow`, or `advisory` mode, with a target for the profile that
`PC_GATEWAY_UPSTREAM_PROFILE` names (`default` unless set). Core withholds a check for an unknown target in every
mode. For example:

```bash
export POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{
  "mode": "advisory",
  "targets": {
    "default": {
      "endpoint": "https://models.example/v1/responses",
      "model": "approved-model",
      "protocol": "openai-responses"
    }
  }
}'
```

None of these modes stops delivery for a privacy rule. Core reports incomplete privacy coverage, which the gateway
accepts only when it discovered a non-enforcing Core at startup, so restart the gateway after changing the mode. See
[Context reuse and final admission](../operate/context-protection.md) and
[Inference privacy protection](../operate/inference-protection.md) before choosing a mode.

Codex sends `prompt_cache_key` with every request. A non-enforcing Core does not withhold the request for it, so
adding `provider-default` to the target's `allowed_cache_retention` is optional.

### Point Codex at the gateway

Add a provider for the gateway's `/gateway/v1` to `~/.codex/config.toml` and select it. Codex 0.167 accepts only
`wire_api = "responses"` for a custom provider, and on the Responses route the gateway identifies the conversation
from Codex's `thread-id` header:

```toml
model = "approved-model"
model_provider = "powercontext-gateway"

[model_providers.powercontext-gateway]
name = "PowerContext gateway"
base_url = "http://127.0.0.1:8787/gateway/v1"
wire_api = "responses"
env_key = "PC_GATEWAY_KEY"
```

Keys at the top level of `~/.codex/config.toml` send every Codex session through the gateway. To choose per session,
put the same keys in `~/.codex/powercontext-gateway.config.toml` and start Codex with
`codex --profile powercontext-gateway`; Codex 0.167 rejects a `[profiles.<name>]` table in `config.toml`.

Export the gateway's `PC_GATEWAY_API_KEY` value as `PC_GATEWAY_KEY` in the environment that starts Codex; Codex sends
it as the bearer token. While `PC_GATEWAY_KEY` is unset, Codex stops with `Missing environment variable` before it
sends a request. A gateway on a loopback listener may run without `PC_GATEWAY_API_KEY` and then accepts any token, but
Codex still needs the variable.

In a combined deployment (`PC_GATEWAY_CORE_UDS`), the gateway forwards Core API and MCP requests to Core with the
client's own credentials, so the plugin can use the gateway's address as its Server URL
(`powercontext setup codex --server-url`).

### Turn the plugin's prompt recall and capture off

Turn the plugin's prompt-time recall and prompt capture off before starting Codex:

```bash
export POWERCONTEXT_CODEX_PROMPT_RECALL=false
export POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false
codex
```

You can continue an existing thread after changing these settings. When the gateway omits replayed context, it logs
`PowerContext plugin prepared context omitted by the gateway.`

With recall off, `UserPromptSubmit` sends no preparation request. It adds task-outcome guidance when prompt capture is enabled and Scope resolution succeeds. It still captures prompts while
`POWERCONTEXT_CODEX_CAPTURE_PROMPTS` is `true`; with both off, it sends no request and adds no prompt-hook guidance. The Gateway's default steering does not supply this task-outcome guidance. The Session binding, bootstrap
context, MCP tools, and diagnostics keep their own settings.

### Configure the gateway

Run the gateway in a combined deployment (`PC_GATEWAY_CORE_UDS`), which injects requests that carry a conversation by
default. Set:

- `PC_GATEWAY_UPSTREAM_URL_RESPONSES` to the target's `endpoint`, and `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` to the
  provider key. The gateway sends to this URL itself, and without it the Responses route returns HTTP 501
  `responses_route_disabled`.
- `PC_GATEWAY_API_KEY` to the key that Codex sends as `PC_GATEWAY_KEY`. A non-loopback listener requires it.
- `PC_GATEWAY_CORE_TOKEN` when Core enforces authentication.
- `PC_GATEWAY_SEDIMENT=on`, so that the gateway captures each completed turn as a Source.
- `PC_GATEWAY_DEFAULT_SCOPE` to the fallback Scope. To use the Scope this plugin resolves for the workspace,
  run `scope_binding.py` without
  `--bind-scope`, as described in [Hand off the current work in one turn](#hand-off-the-current-work-in-one-turn),
  to print that Scope.

The gateway reads these settings at startup. For its authentication and injection settings, see
[Deploy the Server](../operate/deploy-server.md#gateway-authentication-boundaries). A model request body through the
gateway is limited to at most 1 MiB, so a long thread can be refused before it is sent; see
[Gateway byte capacity](../operate/deploy-server.md#gateway-byte-capacity).

With recall off, prompt-time context comes only from the gateway, with two differences:

- The gateway prepares and captures in the Scope selected by `X-PowerContext-Scope-ID` and uses the fallback Scope
  when the header is absent. The plugin's Session and workspace bindings are independent. See
  [Gateway request Scope](../operate/deploy-server.md#gateway-request-scope).
- The gateway does not send the bootstrap receipt, so Memory already injected by
  [Session bootstrap context](#opt-in-to-session-bootstrap-context) can appear again in the gateway's context.

## Connect to an authenticated local Server

Local Server authentication is disabled by default and can be enabled independently of Dashboard.
A fresh local configuration wizard leaves Dashboard off unless you select it; selecting it does not require a token.

Load one token from your local secret manager, then start the Server with authentication enabled:

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

Run setup once from an environment that contains the matching complete Authorization header:

```bash
export POWERCONTEXT_CODEX_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup codex
powercontext doctor codex
```

On Windows PowerShell, set the value for the setup process like this:

```powershell
$env:POWERCONTEXT_CODEX_AUTHORIZATION = "Bearer $env:POWERCONTEXT_LOCAL_TOKEN"
powercontext setup codex
powercontext doctor codex
```

Setup stores a URL-bound credential under `$CODEX_HOME/powercontext/credentials.json` (by default,
`~/.codex/powercontext/credentials.json`) and configures a native MCP `http_headers_helper` to read that same record.
The helper and prompt Hook reject saved credentials for a different URL, malformed storage or unsafe POSIX
permissions. New sessions need no authorization export. An explicit `POWERCONTEXT_CODEX_AUTHORIZATION`
overrides the saved credential for the Hook and for the helper only when Codex grants it access.
Keep tokens out of `config.toml`, `$CODEX_HOME/.env`, `.mcp.json`, the Server URL and static MCP headers.

On Windows, setup also maintains the current user's authorization environment for Desktop compatibility. Existing
processes do not receive environment changes. Restart Codex after setup to load the updated plugin configuration.
Rerunning setup without a token preserves the saved credential; supplying a new token rotates it.
If the Server endpoint changes without a new token, the old credential remains bound to the previous endpoint and is
not forwarded. Setup and doctor probe the new endpoint without that credential, so an unauthenticated Server can
connect normally. For an authenticated Server, supply its token through `POWERCONTEXT_CODEX_AUTHORIZATION` or
`POWERCONTEXT_CLIENT_API_TOKEN` while rerunning setup; the new token replaces the saved record for the selected URL.

To verify a new session without a process override on Linux or macOS:

```bash
unset POWERCONTEXT_CODEX_AUTHORIZATION
powercontext doctor codex
```

If doctor reports that the host cannot use a saved credential, upgrade Codex and the plugin, rerun setup
and restart Codex.

When no stored credential or process override is configured and Server authentication is disabled, the plugin behaves
exactly as it does by default. When Server authentication is enabled but the effective credential is missing or
incorrect, the Hook fails open and emits an `authentication_failed` diagnostic; MCP tools remain unavailable without
blocking the Codex session.

If the Server is unavailable, hook recall and capture fail open. Codex work continues, and explicit Memory tools
report that the service is unavailable. Recall and capture both need the current Scope, so when Scope resolution
fails the Hook does neither and reports the failure as a `scope_resolve` event.

For a normal empty result or recall failure, the Hook emits a content-free JSON diagnostic. Failure outcomes are
returned through the top-level `systemMessage` in the successful stdout hook response; `empty` remains a local
diagnostic. Outcomes include `empty`, `authentication_failed`, `version_mismatch`, `server_unavailable`, and
`invalid_response`. An `invalid_response` can carry the Server's `error_code`, such as `scope_not_found` when the
configured Scope does not exist or no binding resolves. The event never contains the query, scope, prepared content,
citation, response body, or authorization value.

## Use a generated environment file

After generating configuration with the wizard, load `.env` before running setup.
It supplies the URL, Authorization, and selected Scope without exposing the Server's model API keys:

```bash
set -a
. ./.env
set +a
powercontext setup codex
```

For a planned new Scope, run the creation request in `.env.next-steps.md`, put the returned real `scope_id` in
`POWERCONTEXT_CODEX_SCOPE_ID` in the client file, reload it, and open a new session. The planned title is not an ID.
Without an explicit binding, Agents may share the Server default; changing project directories does not create isolation.
After an ordinary prompt, the plugin recalls from the bound Scope and captures the prompt as Source evidence.
The Server Scheduler processes new Sources at the configured interval.

## Check both Hook and MCP connections

Run `powercontext setup codex --server-url <server-url>` to change the address, then restart Codex.
Native MCP and hooks use the `url` in `[mcp_servers.powercontext]` in `$CODEX_HOME/config.toml`
(default `~/.codex/config.toml`). The credential helper checks that URL before supplying a saved credential.
If you use multiple Codex homes, run setup separately with each `CODEX_HOME` and its intended Server URL.
The CLI saves client settings under `hosts.codex` in `~/.config/powercontext/clients.json`.
The Hook and helper use `$CODEX_HOME/powercontext/transport.json` for this home's consent to unencrypted HTTP.
Consent applies only to the matching address. Prefer HTTPS for remote Servers.

Setup automatically maintains a nonsecret `POWERCONTEXT_MCP_BINDING` marker in `$CODEX_HOME/.env`.
Codex loads it on startup. If a project, profile or command-line option sets the same MCP server's URL,
even to the same value, Codex withholds the marker and the helper blocks MCP requests. Hooks still use
the home URL. Remove the override and restart Codex to restore MCP.

Setup keeps the marketplace source and the plugin's `.mcp.json` intact. Hooks fall back to `.mcp.json` only
when the user-level MCP entry is absent. If you manage a same-name entry yourself, review and move it before setup.
The Hook binds the Scope for MCP data operations.

Re-enabling the plugin does not re-enable a disabled user-level MCP entry. Setup preserves an explicit
`enabled = false`. To restore MCP, enable `powercontext` in Codex's MCP settings, rerun setup, restart Codex,
and run `powercontext doctor codex`.

Desktop apps do not inherit changes made inside an already running terminal. On Windows, setup persists the value in
the current user's environment, but an already running Desktop instance must still be restarted. Run `powercontext
doctor codex`, then check Hook capture and MCP separately. An MCP connected status does not prove Source capture.
Complete the [Source, topic evolution, and cross-session recall check](../get-started/quickstart.md#4-verify-memory-in-your-selected-mode).

## Remove the plugin

```bash
powercontext setup codex --remove
```

Setup removes its generated MCP entry, HTTP consent file and binding marker, preserving other entries in
`$CODEX_HOME/.env` and custom MCP servers. Disabling or uninstalling the plugin
directly in Codex leaves the user-level MCP entry active. To disable it as well, set `enabled = false` under
`[mcp_servers.powercontext]` and restart Codex. For a full uninstall, use the command above even if you already
removed the plugin. If an edited entry remains, review it and run `codex mcp remove powercontext` to delete it.

This removes the plugin with `codex plugin remove`, along with its marketplace when that marketplace offers only
PowerContext and no other installed plugin uses it. It also deletes the stored credential and the saved Codex
connection, and on Windows the `POWERCONTEXT_CODEX_AUTHORIZATION` value that setup wrote for Codex Desktop. If the Codex
CLI is not on `PATH`, the plugin and its marketplace stay, and removal prints the command that removes the plugin. See
[CLI](../develop/interfaces.md#cli) for what removal keeps.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_CODEX_ALLOW_INSECURE_HTTP` | `false` | Explicitly permit non-loopback plaintext HTTP for hooks |
| `POWERCONTEXT_CODEX_SCOPE_ID` | unset | Explicitly select an existing Scope instead of resolving bindings and the Server default |
| `POWERCONTEXT_CODEX_AUTHORIZATION` | unset | Complete `Bearer <token>` runtime override; setup saves it for subsequent Hook and native MCP connections |
| `POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT` | `false` | Inject the curated bootstrap profile on supported `SessionStart` events |
| `POWERCONTEXT_CODEX_BOOTSTRAP_MAX_BYTES` | `4096` | Bootstrap package limit; valid values are 512 through 8192 bytes |
| `POWERCONTEXT_CODEX_BOOTSTRAP_HANDOFF` | unset | JSON identity of one exact committed Handoff, for example `{"artifact_id":"...","revision":3}` |
| `POWERCONTEXT_CODEX_PROMPT_RECALL` | `true` | Prepare and inject context for each prompt; set `false` when the gateway carries Codex's model traffic |
| `POWERCONTEXT_CODEX_CAPTURE_PROMPTS` | `true` | Capture user prompts as Source evidence |
| `POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE` | `false` | Wait for Source processing after capture |
| `POWERCONTEXT_CODEX_REQUEST_TIMEOUT_SECONDS` | `3` | Per-request hook timeout |
| `POWERCONTEXT_CODEX_HTTP_BUDGET_SECONDS` | `6` | Shared hook HTTP budget; the `PreToolUse` and `Stop` hooks use at most 8 seconds so they finish within their 10-second timeout |
| `POWERCONTEXT_CODEX_FLUSH_MAX_CALLS` | `4` | Maximum flush calls per prompt |

Hooks allow loopback HTTP by default; remote HTTP requires explicit consent, and HTTPS certificate validation stays
enabled. Setup saves consent for the selected endpoint. Changing only a Hook variable cannot redirect native MCP.
Codex's own MCP policy still applies. See
[Connect to a remote Server](../operate/connect-remote-server.md).

If `PreToolUse` denies a tool call, a timeout or unavailable Server does not establish that a binding is missing.
Check connectivity first. For `scope_not_found` (404), check the configured Scope and bindings. For
`scope_binding_target_missing` (409), ask the operator to repair the saved binding. An invalid response is reported
separately. Denials never include raw response bodies or transport exception messages.

The outer Codex hook timeout is ten seconds. Recall, capture, and flush fail independently and never block Codex when
the Server is unavailable or rejects authentication. Without an explicit Scope, the plugin resolves the Session
binding, workspace binding, then Server default. Process-level settings must be present in the environment that starts
Codex. Windows setup writes authorization to the user environment, but Desktop must be restarted to inherit it.

## Automatic input privacy

See [Automatic prompt privacy](index.md#automatic-prompt-privacy) for this host's capture default, disable control, credential recognition limits and independent read-only query handling. Recognized inputs are skipped for capture; accepted Source content and event identity are not rewritten.
