---
title: Kimi Code
description: Project memory, task handoffs and reviewed Experience/Skill workflows through Kimi Code native MCP.
status: community
icon: kimi
---

# Kimi Code

The integration is experimental and supports minimal, recommended and full profiles. The default minimal profile provides Memory read/write, automatic Source capture and context injection. An explicit Scope can be shared across projects, or workspace bindings can select a separate Scope for each working directory.

## Install

Install Kimi Code and Node 24+, and install PowerContext with CLI/Server extras from the same checkout used for the plugin:

```text
uv pip install -e ".[cli,server]"
powercontext server run --env-file .env
```

For an authenticated Server, set POWERCONTEXT_KIMI_TOKEN before setup so native MCP authentication is enabled. For an unauthenticated Server, leave it unset. An existing endpoint keeps its established authentication mode; a missing runtime token reports an error.

In another terminal, create or select an existing Scope using the Server/CLI/Dashboard, then run:

```text
powercontext setup kimi-code --source /path/to/powercontext --server-url http://127.0.0.1:8000 --scope-id <existing-scope-id>
powercontext doctor kimi-code
kimi
```

The source must be a local checkout or the unconfigured plugin directory from it; the installed managed copy is not an update source. Kimi and Node must be on PATH; KIMI_CLI_BIN can point to a real binary or built main.mjs for diagnostics and acceptance. KIMI_CODE_HOME selects the Kimi home, defaulting to ~/.kimi-code.

Setup installs a managed copy at <Kimi home>/plugins/managed/powercontext and registers it in plugins/installed.json. It leaves model configuration and other plugins intact, preserves plugin/MCP disablement, and restores previous registration and plugin contents if publication fails. If rollback itself is denied, setup reports where the previous contents remain; restore the reported target from that path before retrying. Repeat setup to update; omitted endpoint, Scope and capture options preserve installed settings. Reinstall from the source to change files in the managed copy.

Open a **new session** after installation or reconfiguration; an existing session may retain its old Skill or MCP configuration. The plugin is user-wide, not repository-local. Setup does not create a Scope or modify bindings. HTTPS and loopback HTTP are supported; non-loopback plaintext HTTP is rejected.

## Authentication and first use

For an authenticated Server, export the raw token in the terminal that launches Kimi:

```powershell
$env:POWERCONTEXT_KIMI_TOKEN = '<raw-server-token>'
```

On Bash use export POWERCONTEXT_KIMI_TOKEN='<raw-server-token>'. Hook and MCP consume the same variable; no token is stored in the plugin. Omit it for an unauthenticated Server. Setup does not load a separate environment file for Kimi.

Ask Kimi to save a project decision, then search it in a fresh session. The plugin exposes search_memory, remember_memory and get_artifact_revision. Current Memory results carry Atomic Memory Artifact references; exact readback uses the returned family, artifact_id and revision. Automatic Source capture is separate from an explicit save.

Ordinary text prompts attempt context preparation and Source capture. Mixed prompts retain text only; unsupported or pure-media input is skipped. Capture skips oversize/sensitive input and can be disabled:

```text
powercontext setup kimi-code --source /path/to/powercontext --no-capture-prompts
```

The Hook has a 4-second total budget within Kimi's 5-second hook timeout. Its requests share the first 3.7 seconds, each limited to 3 seconds, and context prepared in time is returned through Kimi's message field even when capture uses the rest of that budget. The message holds this request's binding metadata, followed by the Server's prepared context unchanged when one is ready; that context starts with the Server's trust policy, and the plugin adds no notice of its own. Failures continue ordinary work and emit redacted stderr diagnostics. A capture response lost after sending is unknown and is not retried automatically. Separate submissions, including identical text, get separate Source IDs.

Explicit Memory operations need no Generation API. Automatic Memory requires Server Generation and normally uses scheduled processing. An accepted Source alone does not prove Memory creation. Stop flushing is opt-in. Kimi credentials do not supply Server Generation credentials.


## Workspace Scope binding

To use separate project Scopes within one Kimi home, install or update in workspace mode:

```text
powercontext setup kimi-code --source /path/to/powercontext --workspace-scope
node "<Kimi home>/plugins/managed/powercontext/scripts/scope.mjs" bind --cwd /absolute/project --scope-id <existing-scope-id>
node "<Kimi home>/plugins/managed/powercontext/scripts/scope.mjs" resolve --cwd /absolute/project
powercontext doctor kimi-code --cwd /absolute/project --json
node "<Kimi home>/plugins/managed/powercontext/scripts/scope.mjs" unbind --cwd /absolute/project
```

Open a new Kimi session after changing the installation mode. An explicit `--scope-id` overrides workspace bindings; `--workspace-scope` clears that explicit selection, and the options are mutually exclusive. Omitting both on an update preserves the installed mode. Initial installation requires one of them.

The Hook, Scope script and doctor use the same Server resolution: explicit Scope, then the workspace binding, then the Server default. A missing or broken binding target fails resolution without client fallback or Scope creation. Explicit Scope resolution does not require a workspace key: `scope.mjs resolve` may omit `--cwd` in that mode. Workspace-mode resolution and all bind/unbind operations require an absolute working directory.

Workspace binding writes use the cross-host integration `shared`, kind `workspace`, and SHA-256 of the Git root's real path (or the working directory outside Git); resolution tries that `shared` key ahead of any legacy `kimi-code` directory key at both the current checkout and, in a linked Git worktree, its main checkout, while `unbind` removes both the `shared` key and Kimi's legacy key (unbinding the checkout for every other PowerContext host too, so hosts that still have older per-host bindings return to them; re-bind with `powercontext scope binding set <SCOPE_ID> --cwd <DIR>` and verify each host with `powercontext scope resolve --integration <host> --cwd <DIR>` (optionally cross-checking host diagnostics); to retire pre-upgrade per-host bindings so they do not return on a later clear, run `powercontext scope binding clear --cwd <DIR> --integration <host>` once per host in the main checkout (not a linked worktree) at the directory and path spelling that host originally bound, then re-bind the main checkout with `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`). It contains no raw path. Existing checkouts share a binding across subdirectories, symlink/junction aliases, and every PowerContext host on the machine; outside Git, subdirectories retain separate identities. On POSIX, symlinks are followed before interpreting subsequent `..` components; Windows normalizes drive-letter casing and extended-length prefixes after real-path resolution. In a linked Git worktree, a checkout's binding covers its linked worktrees until a worktree is bound itself; bind and unbind there change only the worktree's own keys. If real-path resolution fails on a missing trailing segment, symlinks on the deepest existing ancestor are resolved first. Bind existing, accessible directories and bind again if their resolved identity changes. Session bindings are outside this integration's scope.

Bind/unbind changes only that workspace's Server-owned binding. The JSON result keeps `binding` separate from subsequent resolution: a saved binding may be masked by an explicit Scope (`bound_scope_is_current: false`), or remain saved when resolution fails. An unconfirmed write stays `unknown` and is not retried automatically. Resolve again before claiming the active Scope changed.

For native MCP operations, use this request's Hook binding metadata or a successful read-only Scope-script result for the actual workspace; never infer a Scope from historical content. Doctor reports the current Scope ID, selection strategy (`explicit` or `workspace_or_default`), and `matched_key` (`explicit`, `shared:workspace:<id>`, `kimi-code:workspace:<id>`, or `default`).

## Select a workflow profile

Advanced tools are opt-in. Initial setup defaults to `minimal`; omitted profile options on an update preserve the installed choice, including legacy installations without a profile setting. Profile changes preserve the endpoint, authentication mode, Scope, capture preference, other Kimi plugins and existing disablement.

```text
powercontext setup kimi-code --source /path/to/powercontext --profile recommended
powercontext setup kimi-code --source /path/to/powercontext --profile full
powercontext doctor kimi-code --mcp --json
```

To change only the installed profile without replacing plugin files, use `powercontext config agent kimi-code --profile full`. Omit `--profile` when updating only the connection or Scope to preserve the current native tool selection.

Open a new session after updating. Profile selection controls native MCP tool registration:

| Profile | Tools | Workflows |
| --- | --- | --- |
| `minimal` | 3 | Search, explicit save and exact Artifact readback. |
| `recommended` | 27 | Memory inventory/changes, Source operations, Work Contract, Handoff, continuation, acknowledgment and Task Outcome. |
| `full` | 44 | Recommended workflows plus Experience, managed/external Skill and candidate inspection/decisions. |

The checked-in lists are generated from the Server MCP catalog and capability contract. Larger profiles add model tool-schema overhead on each call; only enable the workflows needed. Optional Handoff reporting, automatic flush, Scope administration and Artifact publication are not enabled by these profiles. Tools requiring Server Generation or an external Skill registry still require that Server capability; selecting a profile does not configure providers or grant authorization.

The router Skill uses the active profile and loads workflow references on demand. For a requested Work Contract, inspect the objective, facts, scope and completion criteria before writing. An ordinary Handoff request prepares a temporary carrier; only an explicitly requested durable milestone is committed. Continue with the exact prepared carrier or committed Revision, acknowledge the same target after checking live state/capability/authorization, and preserve the returned Receipt SourceRef in the Task Outcome. A partial prepare/commit failure is not a completed handoff and does not authorize another boundary write.

In full mode, propose or generate an Experience/Skill only on request, inspect its candidate, and use the current `expected_version` for an authorized approve/reject/revise decision. After a conflict, reread the changed proposal before deciding again. Pending candidates are not approved Artifacts. Read approved results using their exact ArtifactRef. External Skill resolution/import uses the inspected `external_skill_id` and `fingerprint`; import does not authorize approval, installation or execution. External registrations belong to the Server and do not imply Kimi-local Skill discovery.

Use the current Scope for all operations and the actual native tool names in Kimi's catalog; Kimi may shorten long qualified names. Missing, denied or failed MCP operations remain incomplete. Guidance never authorizes HTTP/shell domain writes as a substitute. Setup and profile selection do not bypass host approvals.

## Leave prompt-time context to the gateway

The example below uses a managed route with an API-key upstream. If you use a Kimi subscription on an
[independent route](../operate/deploy-server.md#startup-discovery-and-independent-model-traffic), the gateway forwards
SSE as it arrives for both Chat Completions and Responses.

When Kimi sends its model requests through the PowerContext gateway, the gateway prepares and injects context for each
turn and, with `PC_GATEWAY_SEDIMENT=on`, captures the turn. On managed routes, Core checks every forwarded request
and rejects any prepared-context block that the gateway did not inject. The plugin's hook result carries such a
block, so Core rejects the request with HTTP 422, the gateway returns a non-retryable HTTP 400 `gate_rejected` with
`reason_codes: ["context-binding-required"]`, and the turn fails before the model receives it. Keep the plugin
defaults where Kimi calls its model directly.

Kimi sends some reminders as separate user messages after the prompt: the date and this plugin's session-start Skill
on the first turn of a session, and the permission-mode reminder on every `kimi -p` turn. The gateway skips these
reminders when it selects the turn's prompt. It prepares context for the prompt, injects it there, and captures the
prompt as the turn's text. It forwards the reminders to the model unchanged.

### Choose the Core target

Core needs a target for the profile that `PC_GATEWAY_UPSTREAM_PROFILE` names (`default` unless set), in every privacy
mode. Without one, Core withholds each request with `target_unsupported` and the gateway returns HTTP 400. See
[Configure a supported target](../operate/inference-protection.md#configure-a-supported-target).

Kimi sends `max_output_tokens`, `store: false`, and its session ID as `prompt_cache_key`, so an enforcing Core admits
its requests when the target declares `context_window_tokens`, `max_output_tokens`, and `validated_utf8_token_bound`,
and lists `provider-default` in `allowed_cache_retention`. Kimi sends the model's `max_output_size` as
`max_output_tokens`, so set it no higher than the target's `max_output_tokens`. When `max_output_size` is not set, Kimi
2.1.1's source falls back to the model's `max_context_size`. The window check counts each UTF-8 byte of the request as a
token, so leave room in `context_window_tokens` for Kimi's tool definitions, system prompt and conversation. Restart the
gateway after changing Core's mode, because it discovers the mode at startup. See
[Context reuse and final admission](../operate/context-protection.md) and
[Inference privacy protection](../operate/inference-protection.md) before choosing a mode.

### Point Kimi at the gateway

Add an `openai_responses` provider for the gateway's `/gateway/v1` to Kimi's `config.toml`, with the gateway key as its
API key:

```toml
default_model = "gateway"

[providers.powercontext-gateway]
type = "openai_responses"
base_url = "http://127.0.0.1:8787/gateway/v1"
api_key = "<PC_GATEWAY_API_KEY value>"

[providers.powercontext-gateway.custom_headers]
X-PowerContext-Scope-ID = "<the plugin's Scope ID>"

[models.gateway]
provider = "powercontext-gateway"
model = "approved-model"
max_context_size = 64000
max_output_size = 32000
capabilities = ["tool_use"]
```

Use the Responses API. Kimi always streams. In this managed setup, the gateway calls the model without streaming and
replays the checked response to Kimi as a stream, so the turn completes and is captured. On the Chat Completions route
(`type = "openai"`), an enforcing Core withholds the streamed response and the turn fails.

The gateway accepts a model request of at most 1 MiB, measured after it injects context and adds its cost guidance,
and configuration cannot raise this ceiling; see [Gateway byte capacity](../operate/deploy-server.md#gateway-byte-capacity).
A request that arrives larger fails with HTTP 413, and one that grows past it through injection or cost guidance fails with
HTTP 403 `request_payload_too_large`, before the model is called. The window check of an enforcing Core, which counts
each byte as a token (see [Choose the Core target](#choose-the-core-target)), is tighter: with the example's
`max_output_size` of 32000, a target with `context_window_tokens = 400000` withholds a request of more than about
368,000 bytes with `context_window_exceeded`. Kimi sends the whole history on every request, so a long session reaches
these limits unless Kimi compacts it first. Set `max_context_size` low enough that Kimi compacts well before a request
reaches them.

Kimi 2.1.1's compaction trigger was not recorded, so the example assumes that Kimi compacts only when the context
reaches `max_context_size`. The example's `64000` then compacts at about 256 KB at four UTF-8 bytes per token, and
leaves the rest of that target's limit for injected context, cost guidance, JSON overhead, and the tool results of one
prompt. With a non-enforcing Core, only the 1 MiB ceiling applies, and `128000`, about 512 KB, fits. These values are
derived from the limits; they were not measured against Kimi's compaction.

`X-PowerContext-Scope-ID` selects the Scope in which the gateway prepares, checks, and captures. The gateway uses the
Scope that this header names, or `PC_GATEWAY_DEFAULT_SCOPE` without it (`gateway:default` when that is unset), not the
Scope the plugin resolves for each workspace. Kimi sends a provider's `custom_headers` with every request of every
session, so one provider entry selects one Scope. Keep the two Scopes the same: run setup with `--scope-id` set to the
header's Scope, or add one provider entry per project. `node "<Kimi home>/plugins/managed/powercontext/scripts/scope.mjs"
resolve --cwd /absolute/project` prints the plugin's current `scope_id`. Any client that can call the gateway can
select any Scope that the gateway's Core credential can access; see
[Gateway request Scope](../operate/deploy-server.md#gateway-request-scope).

In a combined deployment (`PC_GATEWAY_CORE_UDS`), the gateway forwards Core API requests to Core with the client's own
credentials, so the plugin's Server URL, which its hook and MCP tools share, can be the gateway's address.

### Turn the plugin's prompt recall and capture off

```bash
export POWERCONTEXT_KIMI_PROMPT_RECALL=false
powercontext setup kimi-code --source /path/to/powercontext --no-capture-prompts
kimi
```

The hook reads `POWERCONTEXT_KIMI_PROMPT_RECALL` from the environment Kimi starts with, so set it in the shell or in
the IDE or ACP launcher that starts Kimi; setup does not store it. It defaults to `true`. `false`, `0`, `no` and `off`
turn recall off, `true`, `1`, `yes` and `on` keep it on. With any other value, the hook skips the prompt, and the
doctor's settings check and the plugin's scripts fail; each reports `invalid_settings`.

With recall off, the hook sends no preparation request and injects nothing, so its message no longer carries this
request's binding metadata. The Skill then resolves the Scope with its `scope.mjs resolve` script, a shell command that
Kimi may ask you to approve. The hook still captures prompts unless setup turned capture off; with both off, it sends no
request for a prompt. The MCP tools and the Skill keep working; they return no prepared-context block. After a prompt,
`powercontext doctor kimi-code --runtime --json` in the workspace reports the runtime check's `prepare` as
`skipped: disabled`. The hook's runtime observations record whether recall was on, so run the doctor and the status
script with the same `POWERCONTEXT_KIMI_PROMPT_RECALL`; otherwise runtime status reports `configuration_mismatch`.

Start a new session after the change. Kimi stores each hook result in the session and sends it again with every later
turn, so a session that ran with recall on keeps the plugin's block, and Core rejects every later request of that
session.

### Configure the gateway

- Set `PC_GATEWAY_UPSTREAM_URL_RESPONSES` and `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` to the target's `endpoint` and
  the provider key. Without the URL, the Responses route returns HTTP 501 `responses_route_disabled`. Set
  `PC_GATEWAY_API_KEY` to the key in Kimi's provider (a non-loopback listener requires it), and set
  `PC_GATEWAY_SEDIMENT=on`.
- When Core enforces authentication, set `PC_GATEWAY_CORE_TOKEN` to an authenticated service identity. Grant it
  `server.observer` on the Server resource for `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID` (default `powercontext`),
  and `scope.contributor` (which includes `scope.read`) on `PC_GATEWAY_DEFAULT_SCOPE` and on every Scope that requests
  select with `X-PowerContext-Scope-ID`. Because this guide enables capture, use `scope.contributor` rather than
  `scope.viewer`. See
  [Gateway authentication boundaries](../operate/deploy-server.md#gateway-authentication-boundaries).
- Without `X-PowerContext-Scope-ID`, the gateway prepares and captures every conversation in the one Scope that
  `PC_GATEWAY_DEFAULT_SCOPE` names. Set it to the plugin's Scope in that case.
- Run the gateway in a combined deployment (`PC_GATEWAY_CORE_UDS`), which injects Kimi's requests by default. Kimi
  2.1.1 sends no per-session header, and a provider's `custom_headers` are the same for every session, so the gateway
  infers the conversation from the request instead. Kimi sends the whole history on every request, without
  `previous_response_id` or `conversation`. It sends the same `instructions` on every request of a session, and the
  history starts with the first user message. The gateway therefore prepares once per user message and replays that
  context to the tool-loop steps.
- The inferred ID is local to the gateway process and serves only this replay. Sessions that open with the same
  instructions and first user message share one. The gateway still captures each completed turn. Without a
  conversation header, capture has no conversation identity that survives a gateway restart, and prefix extraction is
  not available.
- According to its source, Kimi 2.1.1 sends its compaction request to the same provider. The request carries the
  session's history and Kimi's summary instruction as the last user message, and Kimi cannot mark it as internal. The
  gateway therefore treats it as a turn: it prepares context for the instruction and, with `PC_GATEWAY_SEDIMENT=on`,
  captures the summary as a turn. Compaction replaces the earlier conversation with the summary, so afterwards the
  gateway can infer a new conversation and prepare again. Kimi 2.1.1 requests session titles only from its own Kimi
  Code service, not from this provider.
- A standalone gateway (`PC_GATEWAY_CORE_BASE`) injects only with `PC_GATEWAY_INJECTION=on`. Do not put a fixed
  `X-PowerContext-Conversation-ID` in `custom_headers`, because the gateway would then treat every session as one
  conversation.

See [Gateway context injection](../operate/deploy-server.md#gateway-context-injection) and
[Gateway authentication boundaries](../operate/deploy-server.md#gateway-authentication-boundaries).

## Optional Stop processing

By default the Server schedules Memory processing. To request earlier processing when Kimi delivers `Stop`, enable `--boundary-flush` during setup. The second command turns it off again. Updates preserve the preference. `POWERCONTEXT_KIMI_BOUNDARY_FLUSH=true` or `false` overrides the installed setting at runtime.

```text
powercontext setup kimi-code --source /path/to/powercontext --scope-id <existing-scope-id> --boundary-flush
powercontext config agent kimi-code --no-boundary-flush
```

While enabled, the plugin tracks confirmed prompt Source positions under `powercontext/pending` in the Kimi home. Empty files encode hashed endpoint, workspace, session and Scope identities and numeric positions. Tracking is limited to 256 receipts per endpoint, workspace and session. A tracking failure leaves capture intact. Stop checks the current Scope against pending receipts, skips re-entry and allows 800 ms for network requests. `POST /v1/memory/flush` can process **other Sources in the same Scope** and incur Generation charges. Only positions covered by the returned cursor are cleared. In print mode (`kimi -p`), Kimi does not consistently deliver Stop. Scheduled processing remains available when the event is missing.

After a timeout, lost reply or invalid success response, the plugin keeps the receipts and pauses writes. On a later Stop it reads `GET /v1/scopes/{scope_id}/processing-status?family=memory`. Only when the Memory cursor for that Scope covers every receipt from the earlier attempt can it clear the pause and flush any newer, uncovered receipts. An unavailable or inconclusive status keeps writes paused.

The local `status.mjs` script below shows `pending.receipt_count` and `pending.flush_paused` for the latest observed session and Scope in the workspace. Omit `--session-id` for that selection. The first command below inspects a specific session and Scope offline. If the pause persists, including after an interrupted Hook or an older installation without a recorded target, check the Server outcome before using the second command. It acknowledges uncertainty and permits a future Stop to try again. It sends no request and refuses to release a marker less than five seconds old.

```text
node "<Kimi home>/plugins/managed/powercontext/scripts/pending.mjs" status --cwd /absolute/project --session-id <session-id> --scope-id <scope-id>
node "<Kimi home>/plugins/managed/powercontext/scripts/pending.mjs" resume-flush --cwd /absolute/project --session-id <session-id> --scope-id <scope-id> --accept-unknown-outcome
```

## Diagnose

doctor is readonly: it checks registration/enablement, Node, MCP/Hook declarations, Server readiness and Scope access. It does not prove that a real MCP call or model injection succeeded. Missing/wrong tokens surface as authentication_failed; a disabled plugin/MCP stays disabled after setup. Incorrect endpoints or inaccessible Scopes require explicit correction and a new session.

`--mcp` additionally initializes a bounded MCP transport session, discovers Server tools (including pagination), compares the selected profile, and closes the session. `mcp` reports installed declarations; `mcp_discovery` reports current Server discovery. Neither proves that the current Kimi window loaded those tools or that a domain operation succeeded. Discovery executes no domain tools and does not capture or flush.

## Inspect Hook observations

Run from the workspace where the problem occurred:

```text
powercontext doctor kimi-code --runtime --json
# Select one exact session; omission selects the workspace's latest history:
powercontext doctor kimi-code --runtime --cwd /path/to/workspace --session-id <Kimi session ID> --json
```

`runtime` reports the matching Scope, start time and `scope`, `prepare`, `capture`, and `injection` stages. Prepare `ready` means validated context was returned; `empty` is normal. Capture `accepted` confirms only the Source receipt, not Memory generation. Injection `emitted` confirms local historical-context output, not host/model receipt or adoption. Failures retain safe codes. A sent capture whose response cannot be confirmed remains `unknown`, without automatic retry.

Missing history is `not_observed`; changed configuration is `configuration_mismatch`. Attempts older than five minutes are `stale`; attempts without a completion marker are `incomplete`. These optional results do not fail otherwise healthy installation/connectivity checks. Records do not establish that the current window loaded the plugin, and workspace history does not identify the current session. Corrupt, unreadable or over-capacity storage reports a separate failure.

Observations live under `<Kimi home>/powercontext/runtime`, isolated by workspace, session and configuration fingerprints. Configuration covers endpoint, Scope, capture preference, prompt recall and authentication mode, excluding tokens. Independent files prevent late completion from overwriting newer attempts. They contain no prompts, context bodies, answers, raw workspace/session/endpoint identities or credentials, and survive plugin updates. Writes use bounded directory enumeration; at 64 records, retain the latest 32 completed records and unfinished attempts. Concurrent writes may temporarily exceed this retention threshold; within the scan budget, history stays readable and the next write prunes completed records. Enumeration stops at 128 directory entries and reads at most 4 KiB per record. Unowned files are preserved. Storage failures degrade observation while existing prepare/capture continues.

The local status script needs neither Server nor runtime token and never maintains or deletes records:

```text
node "<Kimi home>/plugins/managed/powercontext/scripts/status.mjs" --cwd /path/to/workspace --session-id <Kimi session ID>
```

In workspace mode, history retains the Scope resolved at that time; offline queries do not recheck later binding changes. Use the doctor scope result for current resolution. Doctor still probes current Server/Scope connectivity. `--runtime` adds local history without capture or flush; successful current probes do not rewrite historical outcomes.

## Verification

Pinned Kimi 2.1.1 with Node 24.21.0 is qualified on Windows and Linux for minimal/recommended/full native MCP registration, temporary and durable cross-session Handoff, exact continuation/Receipt/Task Outcome readback, Experience and managed Skill proposal/approval/readback, candidate version conflicts, external Skill fingerprint resolution/import, missing tools, host Hook denial, and full-profile workspace isolation/explicit override. These tests use a real CLI, Server and SQLite with controlled agent inference; they do not qualify live-model workflow routing.

Windows, Kimi 2.1.1 (npm CLI), Node 24.15.0 passed the real CLI + real Server + SQLite chain, including native MCP save/read/search, actual prompt injection, scheduler worker Generation with exact Source evidence, capture disablement, incorrect credentials and Server outage. Both model services in this repeatable acceptance test used controlled inference.

The same Windows, Kimi 2.1.1 and Node 24.15.0 environment also passed a manual live acceptance run against the official DeepSeek OpenAI Chat Completions API (model = deepseek-v4-flash): the live model called native MCP to save, read the exact revision and search in a fresh session; live Generation created Memory from Hook-captured Source with provenance; a fresh session answered from automatically injected Memory without calling tools. This run used an isolated Kimi home, Scope and SQLite database. It is separate from the automated tests and does not establish correct tool selection for arbitrary prompts. That live-model run does not qualify other versions/platforms, HTTPS ingress or TUI reload.

Run the focused checks from the checkout:

```text
node --test integrations/kimi-code/plugins/powercontext/tests/plugin.test.mjs
uv run pytest tests/test_cli_kimi_code.py
```

Set KIMI_CLI_BIN to the installed real binary or built main.mjs, then run uv run pytest tests/e2e/test_kimi_code_host.py tests/e2e/test_kimi_code_workflows.py. This opt-in test uses disposable Kimi homes, workspaces, Server database and local inference; it needs no live model key and does not modify the user's Kimi profile. An unset variable skips host acceptance and is not a passing qualification.

The [Kimi Code acceptance workflow](https://github.com/oceanbase/powercontext/actions/workflows/kimi-code-acceptance.yml) pins Kimi 2.1.1 and Node 24.21.0 and runs Hook tests plus real-host acceptance on Linux and Windows for pull requests and master updates. Both inference services are controlled; no live provider key is required. A skipped host test fails CI. Artifacts contain CLI provenance, JUnit results and acceptance summaries, excluding Kimi profiles and databases.

## Remove the plugin

```bash
powercontext setup kimi-code --remove
```

This removes the `powercontext` record from `plugins/installed.json`, deletes the managed `plugins/managed/powercontext` directory, and deletes the saved Kimi Code connection. The managed directory holds your Scope, capture, and profile choices, so the next setup needs `--scope-id` or `--workspace-scope` again. Kimi Code stores no PowerContext credential and the integration adds no global Hook or project configuration; unset `POWERCONTEXT_KIMI_TOKEN` yourself if you no longer need it. See [CLI](../develop/interfaces.md#cli) for what removal keeps.

## Automatic input privacy

See [Automatic prompt privacy](index.md#automatic-prompt-privacy) for this host's capture default, disable control, credential recognition limits and independent read-only query handling. Recognized inputs are skipped for capture; accepted Source content and event identity are not rewritten.
