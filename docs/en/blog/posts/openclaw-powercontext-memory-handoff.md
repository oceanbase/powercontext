---
slug: openclaw-powercontext-memory-handoff
title: "Connecting OpenClaw to PowerContext: Persistent Context and Handoff for an Always-On Agent"
description: "OpenClaw is an always-on, multi-channel personal assistant rather than a repository-bound coding agent. Here is how its PowerContext plugin handles lifecycle recall, credential boundaries, /pc workflows, and continuity from Work Contract to Task Outcome."
cover: assets/blog/openclaw-powercontext-memory-handoff/cover.png
cover_alt: "Paper-cut editorial illustration: a multi-channel personal assistant console connected by a cobalt-blue ribbon carrying clipped index cards through an interlocking plugin tile to a two-drawer archival filing cabinet with tabbed folders."
date: 2026-12-10
authors:
  - xnlemon
categories:
  - Engineering
draft: false
pin: false
source: https://xnlemon.top/powercontext-openclaw/
---

After using an always-on agent for a while, the recurring friction is rarely model capability. It is context trapped inside a single conversation: decisions settled yesterday have to be explained again today, half-finished work cannot resume cleanly in a new session, or the agent vaguely remembers what happened without knowing where the task stands or what should happen next.

That is the gap I set out to close when building PowerContext's OpenClaw integration. Shipped as the `memory-powercontext` plugin ([`integrations/openclaw`](https://github.com/oceanbase/powercontext/tree/master/integrations/openclaw)), it adds cross-session memory and verifiable work continuity while keeping OpenClaw's multi-channel routing, long-lived sessions, and tool orchestration intact.

This post walks through the main design choices behind the integration: why OpenClaw differs from repository-bound coding agents, why Memory and Handoff solve different problems, how the plugin hooks into OpenClaw's lifecycle and `/pc` command surface, and how work moves from a Work Contract through Handoff to a Task Outcome.

## OpenClaw is not a repository-bound coding agent

Before writing the adapter, it helps to look closely at the host's abstraction. Tools such as Codex, Claude Code, and OpenCode center on a code repository, a terminal, and a scoped engineering change. OpenClaw is closer to a self-hosted, always-on personal assistant and agent control plane: it connects multiple messaging channels, maintains long-running sessions, routes requests to models and tools, loads plugins and skills, and coordinates work across sessions and agents.

| Dimension | Repository-bound coding agent | OpenClaw |
| --- | --- | --- |
| Primary workspace | Repository, Git branch, or worktree | Long-lived personal assistant and multi-channel sessions |
| Typical work | Editing code, running tests, delivering a scoped change | Cross-channel interaction, ongoing coordination, tool orchestration |
| Context needs | Repository rules, code diffs, verification traces | Past decisions, durable preferences and constraints, task progress, and next steps |

OpenClaw can certainly write code, too, yet coding is only one kind of work it handles. Because it serves an ongoing assistant relationship rather than a single branch or pull request, replaying entire terminal transcripts into every prompt is rarely the right abstraction. What it needs most is to remember past decisions, long-lived constraints, where an ongoing task stopped, what evidence the previous session left behind, and where the next session should pick up.

## Memory and Handoff solve two different problems

PowerContext is not designed to stuff full chat transcripts back into the model window. Instead, it separates durable material by role and recalls a bounded slice when needed. Within a single Scope, those artifacts form two complementary tracks:

- **Durable knowledge (`Source` → `Memory`)**: `Source` preserves raw input and provenance; `Memory` stores reusable facts, decisions, and constraints.
- **Work continuity (`Work Contract` → `Handoff` → `Task Outcome`)**: `Work Contract` defines a delegated task's objective, scope, and completion criteria; `Handoff` captures in-flight state, blockers, and next steps; `Task Outcome` records what actually finished and what was verified.

<figure class="fig" id="fig-context-layers">
<div class="fig-canvas" style="--fw:960;--fh:390" role="img" aria-label="Inside one Scope, context/prepare recalls configured families with Memory and Experience by default; a committed Handoff is resumed through an explicit powercontext_handoff_continue call before Task Outcome.">
<svg viewBox="0 0 960 390">
<path class="fig-wire" d="M288 136 L334 136" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M632 136 L678 136" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M186 308 L204 308" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M388 308 L406 308" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire" d="M708 308 L726 308" marker-end="url(#fig-arrow)"/>
</svg>
<div class="fig-panel" style="--x:0;--y:0;--w:960;--h:390"><header><b>Single Scope</b><span>Isolates project data and provenance</span></header></div>
<span class="fig-label muted small" style="--x:20;--y:52">Durable knowledge — automatic recall</span>
<div class="fig-card" style="--x:20;--y:76;--w:268;--h:120"><b>Source</b><span>Eligible user prompts</span><span>Deterministic IDs</span></div>
<div class="fig-box start" style="--x:340;--y:76;--w:292;--h:120"><b>Memory</b><span>Decisions &amp; constraints</span><span>Reusable across sessions</span></div>
<div class="fig-card" style="--x:684;--y:76;--w:256;--h:120"><b>Bounded recall</b><span><code>context/prepare</code></span><span>Memory + Experience</span><span>Default · 8,000 bytes</span></div>
<span class="fig-label muted small" style="--x:20;--y:220">Work continuity — explicit cross-session continuation</span>
<div class="fig-box start" style="--x:20;--y:246;--w:166;--h:124"><b>Work Contract</b><span>Objective &amp; scope</span><span>Completion rules</span></div>
<div class="fig-box start" style="--x:210;--y:246;--w:178;--h:124"><b>Handoff</b><span>Committed revision</span><span>State &amp; next step</span></div>
<div class="fig-box start accent" style="--x:412;--y:246;--w:296;--h:124"><b>Continue Handoff</b><span><code>powercontext_handoff_continue</code></span><span><code>selection: latest</code> / <code>exact</code></span><span><code>untrusted_history</code></span></div>
<div class="fig-box start" style="--x:732;--y:246;--w:208;--h:124"><b>Task Outcome</b><span>Actual result &amp; checks</span><span>Artifacts &amp; gaps</span></div>
</div>
<figcaption>Figure 1: <code>context/prepare</code> recalls its configured families (Memory and Experience by default); a committed Handoff is resumed with an explicit <code>powercontext_handoff_continue</code> call before Task Outcome.</figcaption>
</figure>

Put simply, **Memory answers "can we find this again later?"**, while **Handoff answers "can the next session pick up from here?"**. Those are not interchangeable. Prompt-time recall uses `context/prepare` for its configured context families; it does not retrieve a committed Handoff by default. To resume one, the agent explicitly calls `powercontext_handoff_continue` with `selection: "latest"` or `selection: "exact"` plus an exact Handoff reference.

A Memory entry might look like this:

> The user wants all local development services to default to port 9000.

A Handoff is anchored to one active piece of work:

> Service configuration updates are complete, but tests have not run yet. The current blocker is that the local database is stopped; next step is to start the database and run integration tests.

The first belongs in long-term reuse; the second moves one task across a pause or handoff. PowerContext keeps their retrieval paths distinct: `context/prepare` returns configured context families, while a committed Handoff is read with `powercontext_handoff_continue`. Both remain untrusted historical evidence (`untrusted_history`), not new system instructions.

![Automatic recall of demonstration context in a new OpenClaw session](../../../assets/blog/openclaw-powercontext-memory-handoff/recall-new-session.png)

*An example of prompt-time context recall. This does not retrieve a committed Handoff; use `powercontext_handoff_continue` for that. Original product screenshot from the Chinese demo session.*

## How the plugin fits into OpenClaw's lifecycle

The division of responsibilities stays narrow: **OpenClaw owns interaction, routing, and execution; PowerContext Server owns persistence and retrieval for Scope, Source, Memory, Handoff, and Task Outcome.**

The `memory-powercontext` plugin is a thin HTTP adapter. It does not reimplement storage and does not embed the Python Server inside OpenClaw's Node process. Browsers and messaging channels never connect directly to PowerContext Server; every request goes from the plugin running on the OpenClaw side.

<figure class="fig" id="fig-openclaw-architecture">
<div class="fig-canvas" style="--fw:960;--fh:444" role="img" aria-label="User surfaces connect through the OpenClaw memory-powercontext plugin to PowerContext Server over HTTP /v1, separating synchronous pre-prompt recall, asynchronous capture and checkpointing, and explicit tools.">
<svg viewBox="0 0 960 444">
<path class="fig-wire" d="M166 192 L208 192" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M600 106 L718 106" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire dashed" d="M600 214 L718 214" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M600 328 L718 328" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M0 428 L36 428"/>
<path class="fig-wire dashed" d="M480 428 L516 428"/>
</svg>
<div class="fig-box" style="--x:0;--y:140;--w:166;--h:104"><b>User Surfaces</b><span>WebUI &amp; channels</span><span>Long sessions</span></div>
<span class="fig-label muted small wrap" style="--x:0;--y:260;--w:166">Never calls Server directly</span>
<div class="fig-panel" style="--x:214;--y:0;--w:404;--h:396"><header><b>OpenClaw</b><span>memory-powercontext plugin</span></header></div>
<div class="fig-box start accent" style="--x:232;--y:64;--w:368;--h:84"><b><code>before_prompt_build</code></b><span>Bounded recall · 8 KB · redaction</span><span>Wraps in <code>&lt;powercontext_memory&gt;</code></span></div>
<div class="fig-box start dashed" style="--x:232;--y:170;--w:368;--h:88"><b><code>agent_end</code> · <code>before_compaction</code></b><span>Private prompt capture (idempotent)</span><span>Best-effort checkpoint &amp; flush</span></div>
<div class="fig-box start" style="--x:232;--y:280;--w:368;--h:96"><b><code>powercontext_*</code> tools &amp; <code>/pc</code></b><span>5 Memory + 6 continuity tools</span><span><code>/pc</code> delegates via <code>continueAgent</code></span></div>
<div class="fig-panel" style="--x:706;--y:0;--w:254;--h:396"><header><b>PowerContext Server</b><span>HTTP /v1</span></header></div>
<div class="fig-card accent" style="--x:724;--y:64;--w:218;--h:84"><b><code>/v1/context/prepare</code></b><span>Resolve Scope &amp; rank</span></div>
<div class="fig-card" style="--x:724;--y:170;--w:218;--h:88"><b>Source &amp; Flush</b><span>Journal cursor &amp; extract</span></div>
<div class="fig-card" style="--x:724;--y:280;--w:218;--h:96"><b>Durable Artifacts</b><span>Scope · Memory · Handoff</span><span>Work Contract · Outcome</span></div>
<span class="fig-label accent small center" style="--x:662;--y:82">HTTP</span>
<span class="fig-label muted small center" style="--x:662;--y:190">async</span>
<span class="fig-label muted small center" style="--x:662;--y:304">explicit</span>
<span class="fig-label muted small" style="--x:46;--y:419">Recall: pre-prompt, fails open on error</span>
<span class="fig-label muted small" style="--x:526;--y:419">Capture &amp; flush: non-blocking, private only</span>
</div>
<figcaption>Figure 2: the plugin stays a thin HTTP adapter inside OpenClaw. Pre-prompt recall fails open on errors; capture and checkpointing never block replies.</figcaption>
</figure>

The integration is organized around three entry points: pre-prompt recall, selective capture and checkpointing, and explicit agent tools plus `/pc`.

### Before each reply: bounded recall and credential boundaries

When `autoRecall` is enabled (the default), OpenClaw triggers `before_prompt_build` before assembling a prompt. The plugin resolves the current Scope on the Server and calls `POST /v1/context/prepare` once with a default 8,000-byte budget to fetch relevant decisions, constraints, experience, and supporting evidence from its configured context families (Memory and Experience by default, not committed Handoffs).

The returned context is wrapped in `<powercontext_memory>` tags as untrusted historical reference, with any embedded `<powercontext_memory>` tags escaped so recalled text cannot close the block early. Current system instructions, the active user request, and live workspace state always take precedence. Before sending a recall query to the Server, the plugin scans for common secret patterns (`api_key=` assignments, `Authorization` and `Cookie` headers, bearer tokens, private keys, and the value of the configured `tokenEnv` variable) and replaces them with `[REDACTED]`.

### After a turn and before compaction: selective capture and checkpointing

The plugin never synchronizes complete OpenClaw transcripts. On a successful `agent_end`, only the latest eligible user message from a direct or private session—and only when it contains no detected credentials—is captured as a Content Source with a deterministic Source ID so retries stay idempotent. Group chats, public channels, and incognito sessions are excluded.

When a long session approaches compaction, `before_compaction` runs a best-effort checkpoint: it resolves the Scope once, captures the latest eligible user prompt, tracks the returned Source journal position, and performs bounded flushes until a valid Server response confirms `current_cursor >= position` (an HTTP 2xx alone does not count as acknowledgement). Any unacknowledged accepted positions stay queued for `session_end`, `gateway_stop`, or Server background scheduling.

All automatic hooks **fail open**: if PowerContext Server is unreachable, times out, or returns an unexpected response, recall, capture, and boundary flushing degrade cleanly so ordinary OpenClaw conversations keep moving. Two operational boundaries are worth noting:

- **Accepting a Source does not mean Memory extraction is done**: explicit write tools store Memory directly, whereas automatic Memory extraction from captured Sources requires a generation model configured on the Server.
- **When routing through PowerContext Gateway**: `pc-gateway` handles prompt-time context injection. To capture completed turns, first set `PC_GATEWAY_SEDIMENT=on` in its own environment; capture is off by default and requires Core batch Source capture support. Then disable plugin-side `autoRecall` and `autoCapture` to avoid duplicate context injection and turn capture.

### Explicit tools and the `/pc` control surface

Alongside automatic lifecycle hooks, the plugin registers two groups of explicit agent tools:

| Group | Tools | Purpose |
| --- | --- | --- |
| Memory | `powercontext_memory_search`, `powercontext_memory_get`, `powercontext_memory_store`, `powercontext_memory_revise`, `powercontext_memory_retire` | Explicit search, paginated reads of exact revisions, creation, ETag/CAS revisions, and reversible retirement |
| Work continuity | `powercontext_work_contract_create`, `powercontext_handoff_current_work`, `powercontext_handoff_commit`, `powercontext_handoff_continue`, `powercontext_handoff_acknowledge`, `powercontext_task_outcome` | End-to-end delegated work boundaries, handoff preparation/commit/continuation/acknowledgement, and task outcome recording |

For human-initiated control in the OpenClaw WebUI and other command surfaces, the plugin registers `/pc`:

```text
/pc
/pc help
/pc status
/pc contract
/pc handoff
/pc outcome
```

A deliberate implementation choice here is how `/pc` delegates workflow actions. `/pc status` directly queries `/health/ready` and `/v1/capabilities` to report Server readiness and extraction status. By contrast, `/pc contract`, `/pc handoff`, and `/pc outcome` **do not hardcode workflow logic inside the command handler**: they return `continueAgent: true` alongside the plugin's `agentPromptGuidance`, handing control back to the active agent so it can inspect the current session and call the matching `powercontext_*` tools. Users get a predictable entry point while the agent retains full visibility into live workspace state.

![OpenClaw WebUI output after running /pc help](../../../assets/blog/openclaw-powercontext-memory-handoff/pc-help.png)

*`/pc help` listing available PowerContext controls and agent tool availability; original product screenshot.*

![OpenClaw WebUI output after running /pc status showing Server readiness](../../../assets/blog/openclaw-powercontext-memory-handoff/pc-status.png)

*`/pc status` reporting Server readiness, extraction state, and registered tools; original product screenshot.*

## From Work Contract to Task Outcome

Making cross-session handoff verifiable comes down to five explicit stages from task boundaries to recorded completion.

<figure class="fig" id="fig-work-continuity-flow">
<div class="fig-canvas" style="--fw:960;--fh:284" role="img" aria-label="Five stages of work continuity across sessions: Work Contract, Prepared Draft, Handoff Commit in the current session, followed by Continue &amp; Ack and Task Outcome in a new session.">
<svg viewBox="0 0 960 284">
<path class="fig-wire muted thin" d="M0 48 L0 44 Q0 40 4 40 L560 40 Q564 40 564 44 L564 48"/>
<path class="fig-wire muted thin" d="M594 48 L594 44 Q594 40 598 40 L956 40 Q960 40 960 44 L960 48"/>
<path class="fig-wire" d="M168 160 L192 160" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M366 160 L390 160" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M564 160 L588 160" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire" d="M762 160 L786 160" marker-end="url(#fig-arrow)"/>
</svg>
<span class="fig-label muted small center" style="--x:282;--y:12">Current session</span>
<span class="fig-label muted small center" style="--x:777;--y:12">New session or next agent</span>
<span class="fig-label muted small" style="--x:0;--y:64">01</span>
<div class="fig-box start" style="--x:0;--y:86;--w:168;--h:148"><b>Work Contract</b><span><code>/pc contract</code></span><span>Goal &amp; scope</span><span>Criteria &amp; limits</span></div>
<span class="fig-label muted small" style="--x:198;--y:64">02</span>
<div class="fig-box start dashed" style="--x:198;--y:86;--w:168;--h:148"><b>Prepared Draft</b><span><code>/pc handoff</code></span><span>State &amp; blockers</span><span>Reviewable first</span></div>
<span class="fig-label muted small" style="--x:396;--y:64">03</span>
<div class="fig-box start accent" style="--x:396;--y:86;--w:168;--h:148"><b>Handoff Commit</b><span>Immutable revision</span><span>Evidence linked</span><span>Durable milestone</span></div>
<span class="fig-label muted small" style="--x:594;--y:64">04</span>
<div class="fig-box start accent" style="--x:594;--y:86;--w:168;--h:148"><b>Continue &amp; Ack</b><span>Exact revision</span><span><code>untrusted_history</code></span><span>Verify live state</span></div>
<span class="fig-label muted small" style="--x:792;--y:64">05</span>
<div class="fig-box start" style="--x:792;--y:86;--w:168;--h:148"><b>Task Outcome</b><span><code>/pc outcome</code></span><span>Result &amp; checks</span><span>Artifacts &amp; gaps</span></div>
<span class="fig-label muted small" style="--x:0;--y:256">Dashed box: reviewable prepared draft before immutable commit · Blue path: cross-session handoff transfer</span>
</div>
<figcaption>Figure 3: separating Prepared Draft from Handoff Commit keeps milestones deliberate, while Continue &amp; Ack verifies untrusted history against live state.</figcaption>
</figure>

### Work Contract: define the boundary first

When handing off a concrete piece of work to an agent—or setting up work another agent will later pick up—`/pc contract` asks the agent to build a Work Contract grounded in the current request and verified facts. It records the objective, known facts, in-scope items, explicit exclusions, completion criteria, authority limits, and open questions. That prevents silent scope creep and avoids granting permissions the user never approved.

### Prepared Handoff and Commit: separate drafts from milestones

When pausing or transferring work mid-flight, `/pc handoff` prompts the agent to inspect the objective, completed work, modified items, checks already run, blockers, omissions, and next action. It first calls `powercontext_handoff_current_work` to produce a reviewable **Prepared Handoff**; once confirmed, `powercontext_handoff_commit` stores it unchanged as an immutable **Handoff Revision**.

### Continue and Acknowledge: verify live state before resuming

When a new session or another agent continues from a committed Handoff, it calls `powercontext_handoff_continue` with `selection: "latest"`, or `selection: "exact"` plus an exact revision reference. The tool returns the Revision, Scope, status claims, and linked evidence as `untrusted_history`. The receiver checks live state instead of blindly executing stored next steps, then calls `powercontext_handoff_acknowledge` to record acceptance, environment match, capability and authority checks, and any needed clarification—turning "I'll take it from here" into a traceable event.

### Task Outcome: close the loop

When the task finishes or stops, `/pc outcome` records whether it succeeded, what was actually completed, which checks ran, what artifacts were produced, and what remains unresolved. Instead of disappearing into chat scrollback, the task leaves an auditable continuity trail.

## Walking through a cross-session handoff

Consider a multi-session task in OpenClaw: evaluating options, updating local configuration, running verification, and reporting a conclusion across two separate sessions.

In the first session, `/pc contract` sets the objective, scope, and completion criteria. As work progresses, settled decisions can be saved through the Memory tools, and eligible private-session user prompts are captured as Sources. When pausing mid-task, running `/pc handoff` triggers `powercontext_handoff_current_work` followed by `powercontext_handoff_commit`, storing completed items, remaining work, and the next step as durable `handoff` revision 1:

![Tool calls for PowerContext Handoff Current Work and Handoff Commit creating revision 1](../../../assets/blog/openclaw-powercontext-memory-handoff/pc-handoff-tools.png)

*`/pc handoff` invoking preparation and commit tools to persist `handoff` revision 1; original product screenshot from the Chinese demo session.*

In a brand-new second session, there is no need to scroll through prior chat logs. Asking OpenClaw to check the workspace's latest Handoff—or to resume yesterday's task—leads the agent to explicitly call `powercontext_handoff_continue` with `selection: "latest"` (or `selection: "exact"` plus an exact reference when one is known). That call returns committed `handoff` revision 1 with its Scope, completed steps, remaining items, the `untrusted_history` label, and no final `Task Outcome` yet. If `autoRecall` is enabled, the separate `before_prompt_build` hook calls `context/prepare` for configured context families; it does not retrieve the Handoff.

![New OpenClaw session showing the result of a Handoff lookup](../../../assets/blog/openclaw-powercontext-memory-handoff/second-session-recall.png)

*A new-session Handoff result. Retrieve the exact revision with `powercontext_handoff_continue`, separately from `context/prepare` recall; original product screenshot from the Chinese demo session.*

After verifying live state and finishing the remaining checks, running `/pc outcome` records the final result and verification evidence.

## Installation and verification

The following commands set up a local PowerContext Server with OpenClaw (requiring OpenClaw `2026.8.1-beta.2` or newer, Node.js `24.15+`, and `pnpm`; see the [OpenClaw integration guide](/en/docs/integrations/openclaw/) for full configuration and Gateway routing details).

Install the CLI and plugin from the same `master` revision:

```bash
uv tool install --force \
  "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"

powercontext setup openclaw \
  --source oceanbase/powercontext \
  --ref master
```

`setup openclaw` builds and packs the plugin archive with `pnpm`, installs it through OpenClaw's plugin flow, and—without overriding an existing disable flag, allowlist exclusion, or alternative memory slot—enables `memory-powercontext`, selects it for the `memory` slot, turns on `autoRecall` and `autoCapture`, and restarts the OpenClaw Gateway. When no server URL is passed, it defaults to `http://127.0.0.1:8000`.

Start PowerContext Server and OpenClaw:

```bash
powercontext server run
openclaw
```

Verify Server readiness and confirm that OpenClaw reports `memory-powercontext` as installed and active:

```bash
powercontext doctor
powercontext doctor openclaw
```

![Terminal output of powercontext doctor and powercontext doctor openclaw confirming Server readiness and active plugin](../../../assets/blog/openclaw-powercontext-memory-handoff/doctor-openclaw.png)

*`powercontext doctor` and `powercontext doctor openclaw` verifying local Server readiness and active `memory-powercontext` plugin status; original terminal output.*

For a remote PowerContext Server, point the plugin at an HTTPS endpoint and pass the Bearer token through the Gateway environment (`POWERCONTEXT_CLIENT_API_TOKEN` by default), using `caFile` when trusting a private CA bundle—never embed credentials in the endpoint URL.

## Boundary choices: keeping OpenClaw itself

One boundary stayed fixed throughout this integration: PowerContext does not take over OpenClaw's model routing, messaging channels, or tool execution, and we should not bend OpenClaw's product shape just to check off parity with repository-bound coding agents.

That is why the integration prioritizes what an always-on personal assistant needs first:

- Explicit Memory operations and bounded automatic recall;
- Selective private-session Source capture and best-effort pre-compaction checkpointing;
- Scope isolation and credential redaction boundaries;
- `/pc` controls and the Work Contract, Handoff, and Task Outcome continuity loop.

Repository-centric workflows—Git branches, worktree coordination, code-evaluation traces, and artifact approval queues—may have a place later when the use case calls for them, but they do not belong forced into OpenClaw's default interaction model. The natural first step for OpenClaw is remembering the user and carrying work forward, not turning into another coding agent.

Related repositories:

- [PowerContext](https://github.com/oceanbase/powercontext)
- [OpenClaw](https://github.com/openclaw/openclaw)
- [PowerContext OpenClaw Integration](https://github.com/oceanbase/powercontext/tree/master/integrations/openclaw)
