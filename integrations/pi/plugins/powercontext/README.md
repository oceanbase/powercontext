# PowerContext for Pi

`community`

This native Pi package restores bounded project context before each normal prompt and captures eligible user prompts
as Source evidence. It does not sync Pi transcripts or start a PowerContext Server.

Install it from a PowerContext checkout:

```bash
powercontext setup pi --source /path/to/powercontext
```

Start `powercontext server run`, then open a new Pi session in the project. The package supplies the
`powercontext-project-context` skill, `pc_*` Memory, Handoff, structured work-continuity, Experience, Skill, Topic Memory, and candidate-inspection tools, and `/pc`
diagnostics. Candidate inspection is read-only; candidate approve, reject, and revise require explicit user confirmation and never install, publish, activate, or execute artifacts. External Skill discovery is read-only; importing or forking an exact resolved Skill requires explicit confirmation and does not execute or publish it.

The package resolves an explicit Scope, a durable workspace binding, or the Server default. Use
`POWERCONTEXT_PI_BASE_URL`, `POWERCONTEXT_PI_SCOPE_ID`, and `POWERCONTEXT_PI_CAPTURE_PROMPTS` to adjust the connection,
explicit override, and automatic prompt capture. Set `POWERCONTEXT_PI_PROMPT_RECALL=false` when Pi's model requests go
through the PowerContext gateway, which then injects context itself, and set `POWERCONTEXT_PI_GATEWAY_PROVIDER` to the
gateway's Pi provider so that the gateway works in the workspace's Scope. When the package cannot resolve the Scope, or
the gateway's `X-PowerContext-Scope-ID` header cannot carry its ID, the package marks that provider's requests
`X-PowerContext-Turn: internal` and sends no Scope or conversation header, so the gateway neither recalls nor captures
the turn, rather than doing so in its default Scope.

`/pc capture pause` pauses only the Pi plugin's automatic capture of user input for this session.
`/pc capture status` reports the local state offline. `/pc capture resume` restores the configured default for future
turns and cannot override `POWERCONTEXT_PI_CAPTURE_PROMPTS=false`. A paused session keeps its pause across session
switches within the same Pi process; a new session or a restart starts at the configured default. The plugin decides
before recall starts. Earlier turns can finish saving, but inputs
submitted while paused are never queued or backfilled on resume, flush, or compaction. Enabled recall still sends
a query derived from the input to the Server. `/pc search` and confirmed `/pc remember` saves still work. Pi history,
model requests, and independent Gateway capture follow their own settings.

Pi's public `session_before_compact` event performs a best-effort checkpoint for accepted prompt Sources. A Source
position remains pending until a complete flush response reports `current_cursor` at or beyond it. The package
retries cursor lag or `remaining_work` within `POWERCONTEXT_PI_FLUSH_MAX_CALLS`. Each lifecycle boundary has its own
one-second budget, shared by queue waiting, pending Scopes, and retry calls; session switch and shutdown flush only accepted pending positions. Pi continues compaction after handler
errors unless a handler explicitly returns `{ cancel: true }`; this package does not return that result and therefore
does not provide a required checkpoint mode. A queued boundary that exhausts its budget emits a content-free
`deadline_exceeded` diagnostic and retains pending positions.

Failure diagnostics (for example `server_unavailable` after a 503) are silent by default: Pi's TUI renders on
stdout with cursor positioning, so anything written to stderr corrupts the input bar. Set
`POWERCONTEXT_PI_DIAGNOSTICS=stderr` to print them, or point it at an absolute path (`~/` is expanded; the
parent directory is created) to append them as JSON lines. The keywords are case-insensitive; any other value
keeps diagnostics off. `/pc` shows the current status either way.

Remote HTTP is rejected by default. Explicitly allow it with `POWERCONTEXT_PI_ALLOW_INSECURE_HTTP=true`,
or use `POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP=true` as the common fallback. A host flag of `false` overrides
the common flag. Flags accept only `true/false`, `1/0`, `yes/no`, or `on/off`; HTTPS certificate validation and
redirect rejection remain enabled.

Setup-saved URLs and endpoint-specific consent are read from `~/.config/powercontext/clients.json`
(override with `POWERCONTEXT_CLIENT_CONFIG_FILE`). The host URL environment variable, then
`POWERCONTEXT_CLIENT_SERVER_URL`, override the saved URL and loopback default. Changing the endpoint does not
reuse saved HTTP consent.

For a Server with bearer authentication, run setup with the token in `POWERCONTEXT_PI_AUTHORIZATION` (complete header)
or `POWERCONTEXT_CLIENT_API_TOKEN`. Setup saves it for the configured Server URL in
`$PI_CODING_AGENT_DIR/powercontext/credentials.json` (default `~/.pi/agent/powercontext/credentials.json`), and the
package sends it only to that Server. The package ignores a credential saved for another URL, a malformed file, or a
file that group or other users can access. A `POWERCONTEXT_PI_AUTHORIZATION` header in the host's environment overrides
the saved credential.
