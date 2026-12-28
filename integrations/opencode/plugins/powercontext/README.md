# PowerContext for OpenCode

This package is a thin OpenCode 1.x and 2.x plugin for a running PowerContext Server. It does not embed storage or start
the Server.

Install it from the matching PowerContext checkout:

```bash
powercontext setup opencode --source oceanbase/powercontext --ref master
powercontext server run
opencode
```

For each normal user turn, the plugin recalls bounded project context and independently captures the prompt as Source
evidence. Recalled content is inserted transiently before model dispatch and is labelled as untrusted history. It is
not persisted into the OpenCode transcript. Curated `pc_*` tools expose Memory, Handoff, Experience, Skill, and
read-only Candidate operations. OpenCode asks before a named durable mutation: the plugin sets OpenCode's
`powercontext` permission to `ask`, and a rule you configure that matches it, including `*`, takes precedence. In
OpenCode 1 that rule lives in `permission`; in OpenCode 2 it is an entry of the ordered `permissions` list.

The package also installs a TUI plugin. Run `/pc` in interactive OpenCode to open the PowerContext command prompt,
then use the same subcommands as the DSH plugin: `doctor`, `search`, `remember`, `flush`, `review`, `stats`,
`capabilities`, and `skills scan`. The command is also available from the OpenCode command palette as
`PowerContext command`. While a session is open, the prompt statusline shows a green/red connection indicator plus
two scoped token-savings numbers, for example `● PC online · saved 1.2k today · saved 12k in 30d`. Numbers come
from the recall-token estimator (a per-call compression proxy, not an end-to-end savings measurement; use the OFF/ON
evaluation harness for measured deltas). When recall made the context larger, the wording switches to `cost N`.
Saved amounts are green; `cost` amounts are red; zero or unavailable values stay muted. The status refreshes every
30 seconds; click the indicator to refresh immediately. TUI commands are human-initiated; automatic recall and capture
remain in the separate Server plugin entrypoint.

Each Session resolves an explicit Scope, its durable Session or workspace binding, or the Server default. Set
`POWERCONTEXT_OPENCODE_SCOPE_ID` only to force an existing Scope. Other configuration uses the same prefix with `BASE_URL`,
`AUTHORIZATION`, `PROMPT_RECALL`, `GATEWAY_PROVIDER`, `CAPTURE_PROMPTS`, `FLUSH_ON_CAPTURE`, `REQUEST_TIMEOUT_MS`,
`GENERATION_TIMEOUT_MS`, `HTTP_BUDGET_MS`, `MAX_BYTES`, and `FLUSH_MAX_CALLS`.

Remote HTTP is rejected by default. Explicitly allow it with `POWERCONTEXT_OPENCODE_ALLOW_INSECURE_HTTP=true`,
or use `POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP=true` as the common fallback. A host flag of `false` overrides
the common flag. Flags accept only `true/false`, `1/0`, `yes/no`, or `on/off`; HTTPS certificate validation and
redirect rejection remain enabled.

Setup-saved URLs and endpoint-specific consent are read from `~/.config/powercontext/clients.json`
(override with `POWERCONTEXT_CLIENT_CONFIG_FILE`). The host URL environment variable, then
`POWERCONTEXT_CLIENT_SERVER_URL`, override the saved URL and loopback default. Changing the endpoint does not
reuse saved HTTP consent.

For a Server with bearer authentication, run setup with the token in `POWERCONTEXT_OPENCODE_AUTHORIZATION` (complete
header) or `POWERCONTEXT_CLIENT_API_TOKEN`. Setup saves it for the configured Server URL in
`$OPENCODE_CONFIG_DIR/powercontext/credentials.json` (default `~/.config/opencode/powercontext/credentials.json`), and
the plugin sends it only to that Server. The plugin ignores a credential saved for another URL, a malformed file, or a
file that group or other users can access. A `POWERCONTEXT_OPENCODE_AUTHORIZATION` header in the host's environment
overrides the saved credential.

Prompt-time recall is enabled by default. Set `POWERCONTEXT_OPENCODE_PROMPT_RECALL=false` when OpenCode's model
traffic goes through the PowerContext gateway, which prepares and injects context for each turn; the plugin then sends
no preparation request, adds no context, and does not offer the `pc_prepare_context` tool. Also set
`POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER` to the OpenCode provider that points at the gateway; while recall is off, its
model requests carry the Session's Scope as `X-PowerContext-Scope-ID`, and requests to other providers carry none, so
name only the gateway's provider: a provider named by mistake receives the Session's Scope ID in that header. A Scope
whose ID the header cannot carry is left out, so the gateway uses its default Scope; under OpenCode 1 the plugin logs a
warning once per Session.

OpenCode 1.18.21 or newer in the 1.x line, or OpenCode 2.4.1 or newer in the 2.x line, is required. OpenCode 2 runs
the server entrypoint in its background service, so set the same variables for the service with
`opencode service set env NAME VALUE` and stop the service to apply them. Server failures are fail-open and never
block normal work.
