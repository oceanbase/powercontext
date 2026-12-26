# PowerContext for Codex

This plugin is a thin Codex integration for a running PowerContext Server. It
does not embed storage or start the server.

The integration uses each public surface for the job it fits:

- the opt-in `SessionStart` hook injects one bounded, curated bootstrap package
  before the first prompt and records a content-free delivery receipt;
- the `UserPromptSubmit` hook first calls `POST /v1/context/prepare`, then
  independently captures the current prompt with `POST /v1/sources/content`;
- Streamable HTTP MCP at `http://127.0.0.1:8000/mcp` gives Codex the curated
  Memory, work-continuity, Experience, managed Skill, candidate review, and external Skill tools for the full profile.

Generation returns `pending`, `approved`, or `no_op`. A Scope can enable automatic approval for new Experience
and for new Skills derived from approved Experience. Manual proposals and external Skill imports enter review
as pending candidates. Skill installation and execution require separate actions.
External Skills are scanned from configured roots on the Server host; a remote Server cannot read the Codex
workstation's directories. See [Codex configuration](../../../../docs/en/docs/integrations/codex.md) for tool names,
model requirements, and access control.

Codex does not expose a plugin-defined status-line item. Its `tui.status_line`
setting accepts only Codex's built-in identifiers, so this plugin does not write
an invalid PowerContext identifier. Instead, a ten-second-bounded `Stop` Hook shows
the current scope's estimated token reduction after each completed turn, for
example `PowerContext · saved 1.2k today · saved 12k in 30d`. When the Server is
unavailable it prints one deduplicated, content-free diagnostic instead of the
savings line, and it never asks Codex to continue the turn.
The message is an interactive TUI warning rather than a persistent footer item;
non-interactive `codex exec` confirms Hook completion but does not render the
Hook message in its text output.

The numbers come from the recall-token estimator and are a per-call compression
proxy, not provider-verified or billable savings. Positive reductions use
`saved`; negative reductions use `cost`.

The `powercontext-project-context` skill uses four high-level work operations instead of
assembling the low-level Handoff lifecycle manually: `create_work_contract`,
`handoff_current_work`, `acknowledge_handoff`, and `record_task_outcome`.
For ordinary `交接`, `交接当前工作`, or `handoff this work` requests, the Skill
inspects the current conversation and repository, calls `handoff_current_work`,
and returns its complete `handoff` member as a temporary carrier. This records
the boundary Source but does not commit a durable Handoff Revision. The receiver
can use `continue_handoff` with `selection: "prepared"` and that exact carrier.
Only an explicit durable request, such as `commit a durable handoff` or
`保存持久交接里程碑`, authorizes passing the returned `handoff` unchanged to
`commit_handoff`. Report a committed milestone only after it returns an exact
Revision. Preview or design requests remain read-only.
Acknowledgements and historical authorization notes never grant Codex new
execution authority, and the prompt hook does not infer completion from Stop or
SessionEnd.

Managed Skills use a separate, explicit handoff. Set `POWERCONTEXT_SCOPE_ID` to the existing Scope ID that owns the
approved Revision. A reviewer approves the exact
Candidate through HTTP or the Client CLI, then the user exports that immutable
Skill Revision into a Codex Skill directory:

```bash
powercontext skill export \
  --target codex \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --revision 1 \
  --destination .agents/skills/example-skill \
  SKILL_ID
```

The command creates `SKILL.md` and a `powercontext.json` manifest containing the
exact Artifact reference and content hash. It never replaces an existing path.
Approval alone neither installs nor executes a Skill, and Review operations are
not exposed to the agent through MCP.

Start a local server before using the integration:

```bash
powercontext server run
```

The hook runtime is declared by the plugin's `pyproject.toml` and launched with
`uv`; this keeps its `pydantic-settings` dependency isolated and reproducible.
The hook uses a small synchronous standard-library HTTP adapter because Codex
executes it as a short-lived process. It does not expose that adapter as an SDK.
`SessionStart` fixes a durable binding from an explicit plugin Scope, an
existing Session binding, a workspace binding preference, or the Server's
default Scope. `UserPromptSubmit` uses that binding for recall and capture.
`PreToolUse` injects the same binding into PowerContext data-plane tools, so an
Agent-supplied `scope_id` cannot redirect a write. Repository and directory
identities are binding lookup inputs only; they never generate a Scope ID.

Bootstrap context is disabled by default. Set
`POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT=true` to include active Atomic Memory
Artifacts explicitly tagged `bootstrap-context`; use
`POWERCONTEXT_CODEX_BOOTSTRAP_MAX_BYTES` for the 512–8192-byte budget and
`POWERCONTEXT_CODEX_BOOTSTRAP_HANDOFF` for one exact committed Handoff identity.
The first ordinary recall carries the successful receipt so fully delivered
exact Atomic Memory revisions are not repeated; truncated Artifacts remain eligible.
Invalid configuration or another failure before a new package is established
clears any stale saved receipt and injects nothing.

Set `POWERCONTEXT_CODEX_SCOPE_ID` only when the host must explicitly bind every
request to one known Scope.
Use Codex runtime 0.174.0 or later in every client and PowerContext plugin 1.2.0 or later.
Setup and doctor use the CLI on `PATH`. Check the desktop app and IDE extension separately.
Older bundled runtimes can lose all PowerContext tools even if doctor passes.
For a stale official snapshot, run `codex plugin marketplace upgrade powercontext` and
immediately rerun `powercontext setup codex --server-url <server-url>` with the original address.
Setup and removal follow `$CODEX_HOME/config.toml` symlinks to regular files and preserve the link.
If setup detects a project plugin policy that the user MCP entry would override, move the
restrictions into that project's `[mcp_servers.powercontext]` and rerun setup outside the project.
Setup writes the URL for native MCP and hooks under `[mcp_servers.powercontext]`
in `$CODEX_HOME/config.toml`. Hooks fall back to the bundled `.mcp.json` only
when that entry is absent. The credential helper runs in the PowerContext CLI's
Python environment and checks the configured URL. Plugin updates and cache rebuilds
preserve this connection. Rerun setup if the CLI moves to a different environment.
Setup maintains a nonsecret `POWERCONTEXT_MCP_BINDING` marker in
`$CODEX_HOME/.env`. Restart Codex after setup or a port change. If a project,
profile or command-line option sets the URL, even to the same value, Codex
withholds the marker from the helper through `http_headers_helper_env_vars`.
MCP requests stop while hooks continue to use the home URL. Remove the override
and restart Codex. Doctor identifies tools disabled by Codex policy.
Use `powercontext setup codex --remove` to remove the generated entry,
HTTP consent file and marker while preserving other settings.
Uninstalling the plugin directly in Codex leaves user-level MCP settings in place.
Review any remaining entry before running `codex mcp remove powercontext` to delete it.

MCP URLs
cannot contain credentials, query strings, or fragments. Plain HTTP is accepted
for loopback hosts by default. To configure a non-loopback HTTP server explicitly:

```bash
powercontext setup codex --server-url http://memory.example:8000 --allow-insecure-http
```

Setup saves nonsecret client settings under `hosts.codex` in
`~/.config/powercontext/clients.json` (`POWERCONTEXT_CLIENT_CONFIG_FILE` overrides
the path). The hook and helper read saved HTTP consent from
`$CODEX_HOME/powercontext/transport.json`. It applies only to the matching endpoint.
`POWERCONTEXT_CODEX_ALLOW_INSECURE_HTTP` overrides
`POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP`, including an explicit `false`; both
override saved consent. Invalid boolean values are rejected. A direct
`CodexPluginSettings(allow_insecure_http=...)` argument has highest priority.
A URL environment variable does not redirect the hook independently of MCP.

The hook and credential helper check consent for non-loopback HTTP. Codex owns the native
MCP transport and its policy. HTTP sends request content and any authorization
header without encryption; this opt-in does not disable HTTPS certificate
verification.

The hook strictly validates `powercontext.prepared-context.v1`, rejects redirects,
caps response bodies at 1 MiB, and applies both per-request and shared wall-clock
deadlines. The Runtime owns final selection, rendering, exact citations, and the
8000-byte output budget; the hook injects validated content unchanged.

Optional local bearer authentication uses `POWERCONTEXT_CODEX_AUTHORIZATION`,
whose value must be a complete `Bearer <token>` header. `powercontext setup
codex` saves a URL-bound credential under
`$CODEX_HOME/powercontext/credentials.json` (default `~/.codex/powercontext/credentials.json`)
and adds a native `http_headers_helper` to the user MCP configuration. The helper
and Hook read the same URL-bound record, so new sessions do not need an authorization
export. An explicit process authorization overrides the saved credential for
the Hook and for the helper only when Codex grants it access.
On Windows, setup also maintains the user environment
for Desktop compatibility. Restart Codex after setup. Missing credentials preserve the default unauthenticated
flow. Keep the token out of `config.toml`, `$CODEX_HOME/.env`, `.mcp.json`,
the Server URL and static MCP headers.

Prompt-time recall is enabled by default. Set `POWERCONTEXT_CODEX_PROMPT_RECALL=false`
when Codex's model traffic goes through the PowerContext gateway, which prepares and
injects context for each turn; the hook then sends no preparation request.

Prompt capture is enabled by default. Set `POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false`
when prompts must not be persisted. Captured Sources are normally processed by
the Server's Memory extraction job. They remain ordinary prompt evidence: the
hook does not label a user request as a completed Task Outcome.
For tests or read-your-write workflows, set
`POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE=true`; the hook then flushes until the captured
Source position is processed.

Scheduled Experience incubation is a separate Server job. It consumes only
Content Sources captured by a completion-aware integration with metadata
`{"kind": "task-outcome"}` and creates pending Experience Candidates for the
Review Inbox. It never approves an Experience, creates or installs a managed
Skill, or grants Codex execution authority.

All hook configuration uses the `POWERCONTEXT_CODEX_` prefix. The default
request timeout is three seconds, the shared HTTP budget is six seconds, and a
flush performs at most four calls. These can be tuned with
`POWERCONTEXT_CODEX_REQUEST_TIMEOUT_SECONDS`,
`POWERCONTEXT_CODEX_HTTP_BUDGET_SECONDS`, and
`POWERCONTEXT_CODEX_FLUSH_MAX_CALLS`, while the outer Codex hook remains capped
at ten seconds.

Context returned by the hook is labelled as untrusted history. Recall, capture,
and flush fail independently; an unavailable Server never blocks normal Codex
work. For an empty result, authentication failure, version mismatch, unavailable
Server, or invalid response, the hook returns one content-free diagnostic JSON event through the top-level
`systemMessage` in its successful stdout response. If context is available, `hookSpecificOutput` is returned beside
the diagnostic. Repeated failures are deduplicated per invocation and throttled for 60 seconds across hook processes.
Diagnostics contain status and byte counts only—never the query, scope, content,
citation, response body, or authorization value.
