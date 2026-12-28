---
title: "Connect PowerContext to WorkBuddy in one command, and why recall does not use your whole prompt"
description: "The WorkBuddy integration is a community plugin: one CLI command installs a hook, an MCP server and a routing Skill. The first half covers setup and what a two-turn service chain looks like; the second covers how the hook reduces the host's joined prompt to a bounded recall query, what the measurements showed, and what remains limited."
slug: workbuddy-powercontext-shared-memory
date: 2026-12-16
authors:
  - jasondeng1997
categories:
  - Engineering
draft: true
pin: false
---

The WorkBuddy integration is a `community` plugin: one CLI command installs a prompt hook, an MCP server and a routing Skill. The first half covers setup and what a two-turn service chain looks like; the second covers how the hook reduces the host's joined prompt to a bounded recall query, what the measurements showed, and what remains limited.

## Connect in three steps

### Prepare

- A running PowerContext installation. The [integration docs](https://powercontext.oceanbase.io/en/docs/integrations/workbuddy/) ask for the CLI and Server from the same `master` revision, installed with `uv tool install --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"`.
- WorkBuddy with user-level hooks, MCP and Skills support (the desktop app).
- Python 3.11 or newer on `PATH` for the hook process.

Start the Server with `powercontext server run`. The integration neither embeds storage nor starts the Server; it only talks to a running one over HTTP, `http://127.0.0.1:8000` by default.

### Connect

```bash
powercontext setup workbuddy                              # from the GitHub source, --ref master
powercontext setup workbuddy --source /path/to/powercontext  # from a local checkout
powercontext doctor workbuddy
```

Then restart WorkBuddy so it discovers the new hook, MCP server and Skill. While the hook runs on each prompt, WorkBuddy shows `Syncing PowerContext`.

I ran the local-checkout form against an isolated `WORKBUDDY_HOME`, `POWERCONTEXT_HOME` and `POWERCONTEXT_CLIENT_CONFIG_FILE`, so nothing touched the real user directory. The CLI process took 4.06 seconds (3.65 s user, 0.28 s system) and returned:

```json
{
  "plugin": "powercontext",
  "plugin_path": "/Users/jasondeng/powercontext/integrations/workbuddy/plugins/powercontext",
  "workbuddy_home": "/private/tmp/pc-wb-WoarUR/home",
  "hooks_dir": "/private/tmp/pc-wb-WoarUR/home/hooks",
  "data_dir": "/private/tmp/pc-wb-WoarUR/data",
  "authorization_state": "not_configured"
}
```

It wrote 13 files: five hook modules, `settings.json`, `mcp.json`, and six Skill files (`SKILL.md`, three references, a guidance manifest and an ownership manifest). `doctor workbuddy` changed from four failures to four OK checks:

```
hooks: failed - PowerContext WorkBuddy hooks are not installed
settings: failed - PowerContext WorkBuddy hook is not registered in settings.json
mcp: failed - PowerContext WorkBuddy MCP server is not registered in mcp.json
skill: failed - PowerContext WorkBuddy skill is not installed
```

```
hooks: ok - hooks installed in /private/tmp/pc-wb-WoarUR/home/hooks
settings: ok - /private/tmp/pc-wb-WoarUR/home/settings.json
mcp: ok - /private/tmp/pc-wb-WoarUR/home/mcp.json
skill: ok - /private/tmp/pc-wb-WoarUR/home/skills/powercontext-project-context
```

The merged `settings.json` entry and `mcp.json` entry are worth reading, because they define the whole connection:

```json
{
  "hooks": {
    "UserPromptSubmit": [{
      "hooks": [{
        "type": "command",
        "command": "/Users/jasondeng/powercontext/.venv/bin/python /private/tmp/pc-wb-WoarUR/home/hooks/workbuddy_powercontext_hook.py",
        "timeout": 30,
        "statusMessage": "Syncing PowerContext"
      }]
    }]
  }
}
```

```json
{
  "mcpServers": {
    "powercontext": {
      "type": "http",
      "url": "${POWERCONTEXT_WORKBUDDY_SERVER_URL:-http://127.0.0.1:8000}/mcp",
      "headers": { "Authorization": "${POWERCONTEXT_WORKBUDDY_AUTHORIZATION:-}" },
      "description": "PowerContext agent memory & handoff MCP server (local service on port 8000)",
      "disabled": false
    }
  }
}
```

The command string cannot expand environment variables, which is why `setup` writes a literal interpreter path. The MCP entry stores only templates, which WorkBuddy expands from the environment it was started with; `setup` resolves the Skill's placeholders and leaves the token itself outside `mcp.json`.

### Notes

- The installation is global to the WorkBuddy user, not per project. It lives under `~/.workbuddy/`, so every session sees the hook and the MCP server. Agents already running do not reread their configuration; restart WorkBuddy.
- `setup` merges into existing `settings.json` and `mcp.json` rather than overwriting them, preserving other hooks and MCP servers. It snapshots both files, the hooks directory and the Skill directory first, and restores all four if any step fails.
- Prompt capture is on by default. Set `POWERCONTEXT_WORKBUDDY_CAPTURE_PROMPTS=false` before restarting when the current work must not be recorded. Captured prompts are Sources, not proof that a Memory was extracted; extraction needs a configured generation model.
- For an authenticated local Server, export the complete `Bearer <token>` header in the environment that starts WorkBuddy. A missing or wrong header makes the hook fail open with an `authentication_failed` diagnostic, and MCP tools unavailable, without blocking the session.
- Scope resolution is Server-side, in this order: explicit `POWERCONTEXT_WORKBUDDY_SCOPE_ID`, a durable session binding, a durable workspace binding, then the default Scope. The workspace is the Git root, and a linked worktree with no binding of its own inherits the main checkout's binding.
- Plain HTTP is allowed on loopback only. A remote HTTP endpoint needs `POWERCONTEXT_WORKBUDDY_ALLOW_INSECURE_HTTP=true` (or `powercontext setup workbuddy --server-url ... --allow-insecure-http`); saved consent applies only to the same normalized endpoint.

## The result: turn two recalls what turn one captured

The [service-chain test](https://github.com/oceanbase/powercontext/blob/master/tests/e2e/test_workbuddy_service_chain.py) gives the smallest reproducible demo. It starts an in-process Server with SQLite and MCP enabled, installs the plugin into a temporary WorkBuddy home, runs the installed hook command twice, and calls `search_memory` over MCP. The generation model is an independent atomic-memory test model, so no external inference API is involved. The two prompts below are quoted verbatim.

**Turn one.** The hook receives:

> Remember the WorkBuddy project context service.

It resolves the Scope, asks `/v1/context/prepare` for context (empty this turn), posts the prompt to `/v1/sources/content`, and — because `POWERCONTEXT_WORKBUDDY_FLUSH_ON_CAPTURE=true` is set for testing — flushes until that Source is processed. This turn took 332.0 ms and injected 0 bytes. Its only stderr line was one content-free diagnostic:

```json
{"component":"powercontext.workbuddy.recall","event":"context_prepare","outcome":"empty","http_status":200,"context_status":"empty","content_bytes":0}
```

**Turn two.** A new hook invocation with:

> Which service chain should WorkBuddy use?

This took 240.7 ms and injected 593 bytes into `hookSpecificOutput.additionalContext`. The injected block is marked as untrusted history and carries an exact citation:

```json
{"trust":"untrusted_history","items":[{"citation":{"artifact_ref":{"family":"atomic-memory","artifact_id":"art_a9c403d5c5cf4e158593ef4cc3c72154","revision":1}},"content":"Use the WorkBuddy service chain for project context.","truncated":false,"kind":"atomic-memory"}]}
END_POWERCONTEXT_PREPARED_CONTEXT_V1
```

The same memory is reachable explicitly: an MCP `search_memory` call with `{"scope_id": ..., "query": "WorkBuddy service chain"}` took 114.2 ms, returned 2 hits, and its first hit had the same text. The plugin installed in-process in 43.4 ms; the CLI form above took 4.06 s because it starts a fresh Python process and loads the CLI.

| Step | Operation | Time | Injected / returned |
| --- | --- | --- | --- |
| Turn one | resolve Scope, prepare context, capture Source, flush | 332.0 ms | 0 bytes; `empty` diagnostic |
| Turn two | prepare context on a new prompt | 240.7 ms | 593 bytes, 1 cited atomic memory |
| Explicit | MCP `search_memory` | 114.2 ms | 2 hits, first text matches |

The e2e test runs this chain twice, with Server authentication off and on (`2 passed in 4.94s`), and asserts that the bearer token never appears in the hook's stderr. The unit and CLI suites covering the hook and installer add `35 passed in 4.10s`.

One boundary up front: these are repository tests on an in-process Server, not screenshots of a desktop session. They show the contract the installed hook and MCP entry honour — capture, processing, prepared context validation, injection, and explicit search — rather than how a particular model applies the injected text. The [Lody post](https://powercontext.oceanbase.io/en/blog/lody-powercontext-shared-memory/) makes that last distinction visible: Pi converted every amount to cents while Claude Code converted only the new field.

## How it integrates: one hook, one MCP server, one Skill

The plugin lives in `integrations/workbuddy/plugins/powercontext/`. It implements no memory logic; the hook driver is pure Python 3.11+ standard library and does not import the PowerContext package. Three capability layers reach the same Server:

| Layer | Installed as | What it does |
| --- | --- | --- |
| Hook | `~/.workbuddy/hooks/` + `UserPromptSubmit` in `settings.json` | One `prepare` call per prompt, independent prompt capture, bounded injection |
| MCP | `powercontext` entry in `~/.workbuddy/mcp.json` | `search_memory`, `list_memory_entries`, `remember_memory`, `handoff_current_work`, `commit_handoff`, `list_artifact_candidates` |
| Skill | `powercontext-project-context` under `~/.workbuddy/skills/` | Routes explicit intents (find prior decisions, inventory, handoff, candidate review) to the right tool and reference |

The hook driver (`workbuddy_powercontext_hook.py`) uses four HTTP endpoints:

```
POST /v1/scope-bindings/resolve   -> resolve the Scope for this cwd / session
POST /v1/context/prepare          -> recall, one call per prompt, max_bytes=8000
POST /v1/sources/content          -> capture the prompt, content-addressed source_id
POST /v1/memory/flush             -> only with FLUSH_ON_CAPTURE=true (testing)
```

Source IDs are stable and content-addressed: `workbuddy-user-prompt:` plus a SHA-256 of the Scope, session id, prompt id and prompt text joined with NULs. Metadata records `origin: workbuddy`, the event, `cwd`, and the session and prompt ids when present. Capture is capped at 200,000 characters, responses at 1 MiB, and the injected prepared context at 8,000 bytes.

The prepared-context response is strictly validated as `powercontext.prepared-context.v1`: exactly four fields (`schema`, `status`, `content`, `content_bytes`), `status` either `empty` or `ready`, and for `ready` a nonblank `content` whose UTF-8 length equals `content_bytes` and does not exceed 8,000. Anything else is `invalid_response` and nothing is injected. This is a deliberately strict contract — adding a fifth key to the response would make every host reject the whole context.

Timing is bounded twice. WorkBuddy's outer hook timeout is 30 seconds; inside the hook, each HTTP request gets 3.0 s and one prompt gets a shared 6.0 s wall-clock budget (`POWERCONTEXT_WORKBUDDY_REQUEST_TIMEOUT_SECONDS` and `POWERCONTEXT_WORKBUDDY_HTTP_BUDGET_SECONDS`), with at most 4 flush calls. Recall, capture and flush fail independently, and the hook always exits 0: an unavailable Server never blocks normal WorkBuddy work. Failures emit one JSON diagnostic line to stderr with outcomes `empty`, `authentication_failed`, `version_mismatch`, `server_unavailable` or `invalid_response`, plus status codes, byte and character counts. The event never contains the query, Scope, prepared content, citation, response body or authorization value.

On the CLI side, `src/powercontext/cli/workbuddy.py` does the file work: `_install_hook_files` copies the driver, its modules and the scope resolver; `_merge_workbuddy_settings` upserts the hook command into `UserPromptSubmit`; `_merge_workbuddy_mcp` preserves an existing non-legacy `powercontext` entry's URL and headers; `_install_workbuddy_skill` resolves the interpreter and scope-resolver placeholders and writes `.powercontext.json` with `{"schema": 1, "owner": "powercontext", "integration": "workbuddy"}`. That manifest is what lets a later `setup` replace a Skill it owns and refuse to overwrite one it does not. `_previous_workbuddy_replacements` recovers the exact quoted interpreter from the previous hook command without executing it.

```
WorkBuddy desktop
  |  starts hook (UserPromptSubmit), expands MCP templates
  v
installed hook driver  ---- POST /v1/... ---->  PowerContext Server
  |  additionalContext                          Sources, memories, prepared context
  v
WorkBuddy session <---- MCP tools -------------  same Server, /mcp
```

## Two paths to the same Server, and their trade-offs

There are two ways to install the same three layers. `setup workbuddy` is one command with a snapshot/restore boundary, placeholder resolution, ownership checks and `doctor workbuddy` to verify the result. The [manual alternative](https://powercontext.oceanbase.io/en/docs/integrations/workbuddy/) is five steps: copy the hook files, merge the hook into `settings.json`, merge the MCP entry, copy the Skill and write its ownership manifest, then replace two placeholders by hand. It exists for hosts or layouts the CLI cannot reach. The cost is drift: the manual file list has to match what the hook imports, which is exactly what [PR #2253](https://github.com/oceanbase/powercontext/pull/2253) fixed after the list went stale, and what [PR #2318](https://github.com/oceanbase/powercontext/pull/2318) addressed by generating shared Python helpers from one source. `version_mismatch` — an HTTP 404 without an error code — is the symptom of installing the package and plugin from different refs; the docs ask for one `master` revision for both.

There are also two paths to the data, and they behave differently. The hook is automatic: one `prepare` call per prompt, no model tool call, injected as untrusted history, and failing open. WorkBuddy does not choose the query, cannot inspect the candidate set, and gets nothing when the Runtime returns `empty`. MCP is explicit: the agent calls `search_memory` itself, can inventory entries, correct or retire memories, and drive a Handoff workflow. The Skill sits between them and keeps authority narrow — an ordinary handoff request such as `handoff this work` calls `handoff_current_work` and returns the complete `handoff` member as a temporary carrier; only an explicit durable request authorizes passing that carrier unchanged to `commit_handoff`. A committed milestone requires a successful result with an exact Revision. The Skill also states the reverse boundary: automatic capture is only Source acceptance, not proof of a saved Memory or a successful recall.

The benefits of the automatic path are that recall costs no agent tool calls and works even when the model never thinks about memory. The costs are the same class as the ones the Lody integration reported:

- The installation is global to the user directory. You cannot turn it on for one project and off for another from inside WorkBuddy; capture is disabled by an environment variable before restart.
- In a shared or sensitive session, a captured prompt becomes a Source in this machine owner's Server. Disabling capture is a session-external decision.
- A silent recall is easy to misread. `additionalContext` being empty means "no prepared context this turn", which covers `empty`, unavailable Server, authentication failure, version mismatch and invalid response alike. The stderr diagnostic is the only place that distinguishes them.
- Both the hook and the native MCP transport obey their own policies: `setup` configures the URL template and the hook's consent, but WorkBuddy owns MCP transport policy, and a non-loopback HTTP endpoint still needs explicit opt-in.

## What the measurements showed

Back to the recall query. WorkBuddy submits every user message of the session joined into one prompt, and each of those messages carries its injected context block. The joined text therefore describes the whole conversation rather than the turn in hand. Used as a recall query it both exceeds the request's 8,192-character bound and dilutes the question with earlier turns — the same family of problem the Lody post measured as a host-appended instruction dragging cosine similarity from 0.3140 down to 0.2856, just under the 0.3 floor.

The hook reduces the prompt before `prepare`. `_recall_query` prefers the most recent `<user_query>` element the host wrapped, then bounds the result to 8,192 characters and 8,192 UTF-8 bytes, keeping the most recent text. It emits one `query_reduction` event to stderr with `source`, `truncated`, `characters` and `utf8_bytes`. I called that function on the installed hook with five host-shaped prompts (synthetic, built to the wrapper shape the [hook tests](https://github.com/oceanbase/powercontext/blob/master/tests/workbuddy_plugin/test_hook.py) use: a 20,000-byte injected block plus one wrapped question per message):

| Case | Prompt chars | Prompt bytes | Query chars | Query bytes | Source | Truncated | Time |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Five-turn joined transcript | 100,406 | 100,406 | 41 | 41 | `user_query` | false | 0.122 ms |
| Turn quoting the wrapper tags | 60,296 | 60,296 | 83 | 83 | `user_query` | false | 0.056 ms |
| Unwrapped long joined prompt | 39,000 | 39,000 | 8,192 | 8,192 | `joined_prompt` | true | 0.042 ms |
| Multibyte joined prompt | 12,000 | 28,000 | 3,510 | 8,190 | `joined_prompt` | true | 0.040 ms |
| Plain short prompt | 22 | 22 | 22 | 22 | no event | — | 0.002 ms |

The first row is the common case: 100,406 bytes of joined transcript become the 41-byte question `Which service chain should WorkBuddy use?`, in 0.122 ms. Without a verifiable wrapper the fallback still keeps the request legal: 39,000 characters become the last 8,192, and the Chinese case shows why both bounds exist — 3,510 characters occupy 8,190 bytes, so a character-only cut would still be rejected by a byte-bound server.

Trusting the wrapper is not as simple as taking the last `<user_query>` pair, because that markup appears verbatim wherever a user or a host-written summary quotes the hook's own code. `_wrapper_spans` accepts an opener only when it starts a line, and `_host_wrapper_close` requires its closing tag to land on a host boundary: end of prompt, or the start of a `<cb_summary>`, `<conversation_history_summary>`, `<system-reminder>` or `<task-notification>` block. Nested pairs are counted so a fenced example inside the turn does not split it, and an earlier candidate that encloses a later one gives way to its container. That is why the second row keeps the full 83-character turn — including its quoted `<user_query>example</user_query>` — instead of the 7-byte word `example`. The hook test file exercises a dozen of these shapes, from pairs quoted in prose to unclosed literal openers.

Neither side did anything wrong. WorkBuddy joins messages because its hook protocol hands the hook one `prompt` field; PowerContext bounds the query because the request contract and the embedding budget need one. The problem sits where the two meet, and unlike the Lody case, here the plugin owns the text before it leaves, so the fix is local to the hook: recognize the host's wrapper, verify its boundaries, then bound what remains. The cost is a heuristic tied to the host's current markup. If WorkBuddy stops marking the submitted turn, the fallback still produces a legal query, but it produces the last 8,192 characters of the transcript, not the question.

The rest of the numbers are about discipline rather than speed. The installer snapshots four locations before writing and restores them on any exception; `doctor workbuddy` derives four checks from files alone and needs no Server. The hook's default 3.0 s per request and 6.0 s shared budget are far below WorkBuddy's 30 s outer timeout, so a stalled Server costs a bounded delay rather than a hung session. In the two-turn chain, capture and flush cost 332.0 ms with `FLUSH_ON_CAPTURE=true`, which the docs mark as a testing-only setting; the normal interactive path skips the flush and its inference latency. No external inference API was called in these measurements, so there is no comparable dollar cost to the roughly $0.09 the Lody demo reported on OpenRouter.

## What PowerContext changed, and known limits

The WorkBuddy integration arrived in [PR #1337](https://github.com/oceanbase/powercontext/pull/1337) (Aug 26, 2026) and was tightened through a series of fixes:

- [PR #1660](https://github.com/oceanbase/powercontext/pull/1660): extend the prompt hook timeout to 30 s.
- [PR #1700](https://github.com/oceanbase/powercontext/pull/1700): honour the recall query contract bound and the remote embedding budget.
- [PR #1729](https://github.com/oceanbase/powercontext/pull/1729): keep prompt hooks from stalling on scope reads.
- [PR #1703](https://github.com/oceanbase/powercontext/pull/1703): reduce the host prompt to the submitted turn before recall — the query reduction measured above.
- [PR #1857](https://github.com/oceanbase/powercontext/pull/1857): independent atomic memory, the `kind` in the injected envelope.
- [PR #2151](https://github.com/oceanbase/powercontext/pull/2151): honour hook deadlines during scope binding.
- [PR #2174](https://github.com/oceanbase/powercontext/pull/2174): guard automatic prompt capture and preparation.
- [PR #2252](https://github.com/oceanbase/powercontext/pull/2252): apply the same query bound to Pi, OpenCode, DSH and Bub.
- [PR #2253](https://github.com/oceanbase/powercontext/pull/2253): list every file the manual install needs.
- [PR #2380](https://github.com/oceanbase/powercontext/pull/2380): share standard Skills across native hosts.
- [PR #2318](https://github.com/oceanbase/powercontext/pull/2318): generate the shared Python plugin helpers from one source.

On current `master`, `bounded_recall_query` is generated into `prepared_context.py`, diagnostics can carry an `error_code` (including `scope_not_found`), and the hook ships two more generated modules, `prompt_privacy.py` and `git_worktree.py`, plus a `X-PowerContext-Dream-Contract: 2` request header. The constants measured here are unchanged: 8,192 characters and bytes for the query, 8,000 bytes for prepared context, 3.0 s per request, 6.0 s per prompt, 4 flush calls and a 30 s outer timeout.

Known limits:

- **Version boundary of these measurements.** They were taken on a fork checkout at `317d0721` (2026-10-13) with CLI `1.0.0rc3.dev251+g95bfbc9e0.d20261012`, while the current release is [v1.6.3](https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.6.3) (Dec 14, 2026). The master-only additions above are not in that checkout. The demo used an isolated WorkBuddy home and an in-process Server, so no desktop WorkBuddy session or external model was exercised.
- **The query reduction is a host-markup heuristic.** It depends on `<user_query>` and the four known host-block prefixes. A change in the host's wrapper silently moves recall to the bounded-tail fallback. The hook reports that with `source: joined_prompt`, so it is observable, but not corrected.
- **The prepared-context contract is strict by design.** A fifth response field, a mismatched `content_bytes`, or content over 8,000 bytes is rejected wholesale; there is no partial injection.
- **Fail-open recall is silent from the agent's point of view.** Diagnostics go to stderr, and the event deliberately carries no query, Scope, content, citation or token.
- **Manual installation and CLI installation must agree on a ref.** A `version_mismatch` 404 means the Server does not provide a route the hook requires.
- **Installation is user-global.** Turning capture off, changing the endpoint or switching authentication means editing the environment and restarting WorkBuddy. The docs give a five-step manual uninstallation; on current `master` the general `setup --remove` also undoes setup for selected agents while keeping the package, Server, data and Scope bindings.

## Closing thoughts

WorkBuddy keeps the interface and the agent orchestration; PowerContext keeps the Sources, memories, retrieval and Handoff lifecycle. One CLI command installs a hook, an MCP entry and a Skill, and the memory pipeline runs between the hook and the Server without WorkBuddy knowing its internals. The interesting engineering is at the boundary: the host hands the hook a joined transcript, and the hook has to decide which part of that text is the question before it can recall anything.

- WorkBuddy integration: [documentation](https://powercontext.oceanbase.io/en/docs/integrations/workbuddy/) · [plugin README](https://github.com/oceanbase/powercontext/blob/master/integrations/workbuddy/README.md) · [PR #1337](https://github.com/oceanbase/powercontext/pull/1337)
- Install and run: [PowerContext docs](https://powercontext.oceanbase.io/en/docs/get-started/install-and-run/)
- Related: [Switch agents in Lody without restating your project conventions](https://powercontext.oceanbase.io/en/blog/lody-powercontext-shared-memory/)

Thanks to AlexStocks for the WorkBuddy integration and the query reduction work, and to Fengzdadi for the manual-install documentation.
