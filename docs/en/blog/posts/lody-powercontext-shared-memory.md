---
title: "Switch agents in Lody without restating your project conventions"
description: "Starting with v0.121.0, Lody can connect PowerContext as a memory provider. The first half covers setup and what happens once it is connected; the second covers how the integration works, the trade-offs between two ways to connect, and what the measurements showed."
slug: lody-powercontext-shared-memory
cover: assets/blog/lody-powercontext-shared-memory/cover.png
cover_alt: A cut-paper underwater scene. On the seabed sits a pile of memory cards with a sign reading PowerContext. Three different submarines, marked with the Pi, Claude Code and Codex icons, all shine blue searchlights on the same card at the top of the pile, which carries the PowerContext mark. Lody's blue-and-teal jellyfish floats above them.
date: 2026-12-14
authors:
  - fengzc
categories:
  - Engineering
draft: false
pin: false
---

Lody can dispatch different coding agents in the same project: Claude Code takes this task, Pi or Codex the next. But each agent keeps its own memory, and they don't share it. A project convention you just explained to Claude Code often has to be explained again in a new Pi session. Instruction files in the repository solve part of this, but many conventions are settled in conversation, and few people stop to update the docs on the spot.

Starting with v0.121.0, Lody can connect PowerContext as a memory provider. Once connected, each connected agent captures your prompts into your own PowerContext Server: every turn's input is written there. The Server periodically turns that material into memories, such as a project convention. Later, when any connected agent starts a new turn, PowerContext recalls the memories relevant to that turn's prompt, that is, finds them and places them in the agent's context.

Two more terms come up later. Captured raw material, such as one turn's prompt, is called a Source in PowerContext. Sources and memories both belong to a Scope. A Scope is PowerContext's boundary for isolating data: usually one project maps to one Scope, and memories in different Scopes can't see each other.

This post has two parts. The first is for users who want to connect: which versions you need, how to connect, and what actually happens afterwards. The second is for developers interested in how the integration is built: what Lody and PowerContext connect through, the trade-offs between two ways to connect, what the measurements showed, and what PowerContext has improved and still limits.

## Connect PowerContext in three steps

### Prepare

- Lody v0.121.0 or later.
- PowerContext v1.6.2 or later, with the Server running.
- The agents you want to connect, already installed. Claude Code, Codex, Kimi Code, OpenCode and Pi are supported today.

If you haven't installed PowerContext yet, follow [Install and run](https://powercontext.oceanbase.io/en/docs/get-started/install-and-run/) to install the CLI, generate a configuration with the wizard, and register the background service:

```bash
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash
powercontext config init --output .env
powercontext config validate --env-file .env
powercontext service install --env-file .env
```

One thing to watch: when Lody runs `powercontext` commands in the background, it uses your login shell's environment, and Lody manages the working directory, so the `.env` above is not read. The CLI connects to `http://127.0.0.1:8000` by default, while the configuration wizard suggests port 17429. If your Server isn't on port 8000, export its address in your login shell's profile (for example `~/.zprofile`). If the Server has authentication enabled, export the token in the same profile. Reopen Lody afterwards.

```bash
export POWERCONTEXT_CLIENT_SERVER_URL=http://127.0.0.1:17429
export POWERCONTEXT_CLIENT_API_TOKEN='<server-token>'   # only when authentication is enabled
```

### Connect

1. Open Lody's settings, choose **Memory** on the left, and click **Add memory**.
2. In the dialog, choose PowerContext from the **Memory providers** list. The right side lists the agents PowerContext supports; each row shows how it connects (Hook or MCP) and whether it is connected.
3. Click **Connect** on a row, or **Connect all**. Lody first shows a confirmation that explains what connecting changes (Figure 1). If it looks right, click **Connect and sync**.

[![Lody's confirmation dialog: Sync memory to PowerContext](../../../assets/blog/lody-powercontext-shared-memory/connect-confirm.en.png)](../../../assets/blog/lody-powercontext-shared-memory/connect-confirm.en.png)

Figure 1: the confirmation shown before connecting Claude Code. Original Lody screenshot.

The confirmation is worth reading. Most importantly, the connection is global: it is written to each agent's own global configuration, so when you run Claude Code or Pi straight from a terminal, outside Lody, it recalls and captures just the same. Prompt capture is on by default. In a shared session, a connected agent captures every participant's prompts into this machine owner's PowerContext. Disconnecting asks first too: it removes PowerContext from those agents everywhere and deletes the credential stored for the connection.

In the demo, going from confirmation to the row showing Connected took 8.6 seconds for Claude Code and 6.9 seconds for Pi. Meanwhile, Lody runs `powercontext setup` in the background. Figure 2 shows the result.

[![Claude Code and Pi both shown as Connected under PowerContext](../../../assets/blog/lody-powercontext-shared-memory/connected.en.png)](../../../assets/blog/lody-powercontext-shared-memory/connected.en.png)

Figure 2: Claude Code and Pi are connected, and the Pi row also says to select the extension in Pi settings. Only these two agents were installed in the demo environment. Original Lody screenshot.

### Notes for each agent

| Agent | Connection | Notes |
| --- | --- | --- |
| Claude Code | Hook | Nothing else to do. |
| Pi | Hook | Pi in Lody loads only the extensions selected in Lody's settings. After connecting, edit Pi under **AI Providers**, click **Scan extensions** under **Pi extensions**, tick `powercontext.ts`, and save. Lody clears the selection when you disconnect. |
| Kimi Code | Hook | Kimi's hooks and MCP share `POWERCONTEXT_KIMI_TOKEN` from your login shell. If the Server has authentication enabled, export it in your login shell first. |
| Codex | MCP | Codex runs its hooks only after you trust them in Codex's own terminal interface, so Lody marks its access method as MCP: the agent can search and write memories on its own, but until you trust the hooks there is no automatic recall or capture on each turn. A Codex that Lody runs with an account profile has its own `CODEX_HOME` and doesn't see this connection. |
| OpenCode | Hook | Only 1.x (1.18.21 or later) is supported today. Support for 2.x is [in review](https://github.com/oceanbase/powercontext/pull/3027). |

A few more things:

- After you connect or disconnect, agents that are already running don't reread their configuration. The change applies once you start a new session.
- DeepSeek Harness isn't in the list yet. Lody uses a separate profile and directory for each DeepSeek Harness provider, while `setup` in PowerContext 1.6.2 supports only the web and desktop profiles. A change that lets `setup` handle any profile and directory is [in review](https://github.com/oceanbase/powercontext/pull/2968); once it lands, Lody needs matching support.
- In v0.121.0, when the Lody window is at its default size (900 pixels wide) or narrower, part of the Add memory dialog extends past the window ([reported to Lody](https://github.com/LodyAI/Lody/issues/4241)). Widen the window before opening the dialog.

## The result: Pi follows a convention stated in Claude Code

The demo uses a tiny Python project, tiny-ledger. `ledger/invoice.py` has two classes, `LineItem` and `Invoice`, that store amounts as floats; nothing in the code counts in cents. Every session starts from this initial state, so later sessions can learn the convention only from memory. The demo repository has no Scope binding, so everything lands in the default Scope. The Server processes memories every 30 seconds (the configuration wizard recommends 60). The prompts below are quoted verbatim.

**Turn one, Claude Code.** State the convention in Claude Code and ask it to change the code:

> Team convention for tiny-ledger, which is not written down anywhere yet: every money amount is stored as an integer number of cents, and its field or variable name ends in `_cents` (for example `unit_price_cents`). Please update LineItem in ledger/invoice.py to follow it, keeping the change small.

PowerContext captured this prompt, and 28 seconds later the Server extracted a constraint memory from it:

> In the tiny-ledger project, every money amount is stored as an integer number of cents, and its field or variable name ends in `_cents` (for example `unit_price_cents`).

**Switch to Pi in a new session.** The prompt:

> Add an optional shipping fee to Invoice and include it in the subtotal. Follow our team convention for storing money amounts.

Automatic recall selected that memory for this turn and injected 710 bytes into the context. The injected block is marked as untrusted historical context and cites where the memory came from; the agent decides how to use it against the current code and the user's instructions. Pi (DeepSeek V4 Flash, reasoning off) called no memory tool and converted every amount to cents: `unit_price` became `unit_price_cents: int`, `total()` became `total_cents()`, it added `shipping_fee_cents: Optional[int] = None`, and `subtotal()` became `subtotal_cents()`. It finished by running a small test (Figure 3).

[![Pi's reply in a new session after changing the code to follow the convention](../../../assets/blog/lody-powercontext-shared-memory/pi-session-reply.png)](../../../assets/blog/lody-powercontext-shared-memory/pi-session-reply.png)

Figure 3: Pi completes the change in a new session, following the convention. Original Lody screenshot, cropped to the conversation.

**The same prompt in Claude Code.** The memory was injected through the hook here too, but Claude Code used `_cents` only for the new field (`shipping_fee_cents: int = 0`) and left `LineItem.unit_price` as a float. Its reply pointed out that the subtotal now adds a shipping fee in cents to item amounts in dollars, and asked whether to convert `LineItem` as well. Recall delivered the convention, but how each agent applies it differs.

**A different wording, in another new Pi session.** This prompt doesn't mention money:

> Add an optional shipping fee to Invoice and include it in the subtotal. Follow our team conventions for this codebase.

Automatic recall returned nothing this time. Pi called `pc_search` twice on its own, with the queries "tiny-ledger Invoice shipping fee conventions" and "tiny-ledger conventions code style dataclass". Both found the memory, and Pi again converted everything to cents. Why automatic recall missed is covered below, in "What the measurements showed".

| Session | Agent | Prompt | Automatic recall | Result |
| --- | --- | --- | --- | --- |
| Turn one | Claude Code | States the convention, updates `LineItem` | None (no memory yet) | A constraint memory extracted 28 s later |
| New session | Pi | Shipping fee, per the convention for money amounts | 1 selected | `_cents` throughout |
| New session | Claude Code | Same as above | 1 selected | `_cents` only for the new field; flags the unit mismatch and asks |
| New session | Pi | Shipping fee, per the team conventions | None | Two `pc_search` calls find the memory; `_cents` throughout |

## How it integrates: three CLI commands

On Lody's side, PowerContext support lives in one file (`apps/cli/src/lib/powercontext-provider.ts`). It implements no memory logic and calls only three PowerContext CLI commands:

```bash
powercontext doctor claude-code codex kimi-code opencode pi --json   # read status
powercontext setup <host> --json                                     # connect
powercontext setup <host> --remove --json                            # disconnect
```

`<host>` is a PowerContext host name. Each Lody agent type maps to a host; for example, both `claude` and `claude-p` map to `claude-code`. Recall, capture and memory processing run between the agent and the PowerContext Server, not through Lody. Lody only shows status and runs the commands after the user confirms (Figure 4).

Two hosts need extra handling. Kimi Code's first install must say where the Scope comes from, so while Kimi has no saved configuration, Lody adds `--workspace-scope` to `setup` to resolve the Scope from the workspace. Pi's extension loads only when it is selected in Lody's settings, which `setup` can't reach, so Lody asks the user to select it after connecting. On disconnect, Lody removes the deleted extension from the selection; otherwise Pi would fail to start because the extension file is missing.

<figure class="fig" id="fig-cli-contract">
<div class="fig-canvas" style="--fw:960;--fh:276" role="img" aria-label="Lody calls three powercontext commands to write or remove each agent&#x27;s global configuration; recall and capture then run between the agent and the Server">
<svg viewBox="0 0 960 276">
<path class="fig-wire accent" d="M200 60 L294 60" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M580 60 L674 60" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire" d="M750 120 L750 150 Q750 160 740 160 L450 160 Q440 160 440 170 L440 194" marker-end="url(#fig-arrow)"/>
<path class="fig-wire muted" d="M200 238 L294 238" marker-end="url(#fig-arrow-muted)"/>
<path class="fig-wire" d="M586 238 L674 238" marker-end="url(#fig-arrow)" marker-start="url(#fig-arrow)"/>
</svg>
<div class="fig-box" style="--x:0;--y:0;--w:200;--h:120"><b>Lody</b><span>Settings → Memory</span><span>PowerContext provider</span></div>
<div class="fig-box accent" style="--x:300;--y:0;--w:280;--h:120"><b><code>powercontext</code> CLI</b><span><code>doctor … --json</code></span><span><code>setup &lt;host&gt; --json</code></span><span><code>setup &lt;host&gt; --remove --json</code></span></div>
<div class="fig-box fill" style="--x:680;--y:0;--w:280;--h:120"><b>Agent's global config</b><span>Hooks, plugin, MCP, credential</span><span>Applies outside Lody too</span></div>
<div class="fig-box" style="--x:0;--y:200;--w:200;--h:76"><b>Lody session</b><span>Starts the agent</span></div>
<div class="fig-box" style="--x:300;--y:200;--w:280;--h:76"><b>Agent process</b><span>Claude Code, Pi, Codex…</span></div>
<div class="fig-box fill" style="--x:680;--y:200;--w:280;--h:76"><b>PowerContext Server</b><span>Sources, memories, recall</span></div>
<span class="fig-label accent small center" style="--x:250;--y:30">3 commands</span>
<span class="fig-label accent small center" style="--x:630;--y:30">write, remove</span>
<span class="fig-label small center" style="--x:595;--y:132">read at startup</span>
<span class="fig-label muted small center" style="--x:250;--y:212">starts</span>
<span class="fig-label small center" style="--x:630;--y:212">recall, capture</span>
</div>
<figcaption>Figure 4: Lody reaches PowerContext only through three commands (blue). Every turn's recall and capture runs between the agent and the Server, without Lody.</figcaption>
</figure>

`doctor --json` returns a set of checks for each host, and Lody derives the status from the check names:

- If the check for the host's own command (for example `claude_code`) passes, the agent is installed on this machine and can be connected.
- If the check for what `setup` registered (`package` for Pi, `plugin` for the other hosts) passes, the row shows Connected.
- If any host's Server check passes (`server` for Kimi, `server_liveness` for the others), the Server is reachable; otherwise Lody says it can't reach the Server.
- If a host is connected but its overall status is a failure, Lody reports a failed check and suggests running `powercontext doctor` in a terminal to see which one.

Lody infers the status from check names because `doctor`'s output has no stable "connected" field yet. That is a compromise for now: if a check is renamed, Lody has to change too.

In Lody's memory provider descriptor, PowerContext sets `confirmsEveryChange: true`, so every connect and disconnect asks for confirmation (Figure 1). The reason was covered above: `setup` changes each agent's global configuration, which reaches beyond Lody.

Every status on the settings page comes from `doctor`, so its speed decides how soon the panel appears. Offline, one `doctor` run across the five hosts took 18.2 seconds on PowerContext 1.6.1, because the OpenCode check waited up to 15 seconds even when OpenCode wasn't connected. Version 1.6.2 skips that step when OpenCode isn't connected, bringing the run down to 2.8 seconds. Lody, for its part, caches the results and rechecks only when you click the refresh button.

Right after merging PowerContext support, the Lody maintainer turned memory providers into one common interface in [a follow-up change](https://github.com/LodyAI/Lody/pull/4138) and redesigned the settings page: each provider declares whether it is Per role or Global, and both PowerContext and EverMe are Global. The [design note](https://github.com/LodyAI/Lody/blob/main/.agents/notes/implemented/feature/2026-11-28-powercontext-memory-provider.md) in the Lody repository has more detail on the integration.

For PowerContext, the integration shows that the CLI itself can serve as the interface for other applications: an application only needs to call `doctor` and `setup` and read the JSON output, without knowing the memory pipeline's internals.

## Two ways to connect, and their trade-offs

Among Lody's existing memory providers, Nowledge Mem connects the other way. When Lody starts an agent, it injects a per-role identity through the `NMEM_AGENT_ID` environment variable, so memories are isolated by role and apply only inside Lody. PowerContext reuses its own `setup` instead: Lody injects nothing when it starts an agent and doesn't choose an identity for it.

The benefit is that an agent uses the same connection and the same Server inside and outside Lody. Memories built up while you use Claude Code directly in a terminal can be recalled in a Claude Code session in Lody, as long as both land in the same Scope. PowerContext resolves the Scope from the working directory's binding; Lody isn't involved.

The costs are just as clear:

- The connection is global. You can't turn it on inside Lody and off outside it.
- Lody's isolated sessions run in worktrees that Lody manages. Those directories have no Scope binding, so memories land in the default Scope rather than the one you bound to the project.
- It doesn't leave the agents untouched either: `setup` installs the PowerContext plugin and stores a connection credential in each agent's global configuration. That is exactly why every connect and disconnect asks first.
- Shared sessions are affected by the global connection too: a connected agent captures every participant's prompts into this machine owner's PowerContext. Lody states this explicitly in the confirmation.

The two approaches can also be combined. In PowerContext 1.6.2, the Claude Code, Codex, OpenCode, Pi and DeepSeek Harness plugins all read a per-host Scope environment variable, such as `POWERCONTEXT_PI_SCOPE_ID`. If Lody injected that variable per project when starting an agent, the way it injects `NMEM_AGENT_ID`, isolated sessions would land in the right Scope while keeping one shared memory inside and outside Lody. Kimi Code has no such variable; its Scope is set at `setup` time with `--scope-id` or `--workspace-scope`.

## What the measurements showed

Back to the automatic recall that missed.

After every user prompt, Lody adds two blank lines and appends an instruction for the agent. In short: use Lody's MCP tools when relevant; read the matching help before first creating a session or using an automation; and link any pull request this session opens with Lody's tool. The instruction helps the agent, but the prompt the hook receives carries it too. PowerContext uses the whole text as the recall query, so the query picks up a passage that has nothing to do with the project.

PowerContext 1.6.2 applies two thresholds during recall. Vector retrieval requires a cosine similarity of at least 0.3 between a candidate memory and the query. Lexical retrieval requires matching at least 25% of the query terms, and at least 2 terms. The two result lists are then merged and ranked.

The table below gives each query's cosine similarity to that memory. The Server doesn't log per-candidate scores, so these numbers were recomputed afterwards with the embedding model the Server is configured with (`openai/text-embedding-3-small`).

| Query | As sent (with Lody's instruction) | User's text only |
| --- | --- | --- |
| Turn one: stating the convention | 0.6026 | 0.7173 |
| Per the convention for money amounts (new Pi and Claude Code sessions) | 0.3409 | 0.3803 |
| Per the team conventions (new Pi session) | **0.2856** | 0.3140 |
| Pi's own two `pc_search` queries | 0.4561, 0.4576 | — |
| Lody's instruction alone | 0.1735 | — |

In the team-conventions turn, the query as sent scored 0.2856, just short of 0.3; without the instruction it scores 0.3140, just enough to pass. Lexical retrieval is affected too. With turn one's prompt as the query, the text as sent has 63 query terms and needs 16 matches; it matched 15 and failed. Without the instruction it has 30 query terms and needs 8, so the same 15 matches pass.

Neither side did anything wrong. Lody appends the instruction so that agents make good use of Lody's tools; PowerContext sets the 0.3 floor so that unrelated memories stay out of the context. The problem sits where the two meet: an instruction the host writes for the agent becomes part of the recall query.

In that turn, Pi called `pc_search` itself and found the memory with shorter, more on-topic queries that scored above 0.45. That fallback works, but it depends on the agent choosing to search, and it costs two extra tool calls.

Handling this isn't simple. The hook receives one block of text, and the plugin can't tell which part the user wrote and which part the host appended. One option is for the plugin to recognize and strip the host's fixed instruction, but that breaks as soon as the wording changes. Another is for the host to pass appended content separately from the user's input, which needs both sides to cooperate. Which way to go is still being evaluated.

Another finding concerns session titles. Lody starts a separate Pi process to generate each session's title, using the Pi provider's default model. Because Pi is connected, those title prompts were captured too: at the end of the demo the Server held 6 Sources, 2 of them from title generation. They aren't anything the user said to an agent, so capturing them serves no purpose.

Finally, cost. Across the whole demo, the Server's memory processing and embeddings, plus Pi's turns and title generation, cost about $0.09 on OpenRouter. Memory processing made 10 generation calls, with about 25,000 input tokens and 20,000 output tokens.

## What PowerContext improved, and known limits

For this integration, PowerContext 1.6.2 added two changes:

- **Disconnect**: Lody needed a removal command symmetric with `setup`, which became [`setup --remove`](https://github.com/oceanbase/powercontext/pull/2889). With a PowerContext older than 1.6.2, Lody recognizes that the CLI lacks this option and asks you to update before disconnecting.
- **Faster status checks**: when OpenCode isn't connected, `doctor` [skips the activation probe](https://github.com/oceanbase/powercontext/pull/2898). That is where the drop from 18.2 to 2.8 seconds came from.

Two related fixes landed in the same period:

- **Plugins read the credential `setup` saved**: `setup` saves a credential for the Server address it configures, but the OpenCode and Pi plugins used to read credentials only from environment variables. With authentication enabled, a Pi that had only run `setup` was refused (401). Lody's end-to-end test ran into this as well. After [the fix](https://github.com/oceanbase/powercontext/pull/2931), both plugins read the credential `setup` saved; the Pi in this demo connected through `setup` alone.
- **Worktrees inherit the main repository's binding**: an agent running in a Git worktree now [uses the main repository's Scope binding](https://github.com/oceanbase/powercontext/pull/2875). Lody's isolated-session worktrees sit under Lody's own repository mirror, though, so this rule doesn't reach them.

In progress: [support for any DeepSeek Harness profile](https://github.com/oceanbase/powercontext/pull/2968) and [support for OpenCode 2.x](https://github.com/oceanbase/powercontext/pull/3027).

Known limits:

- The Connected status is inferred from check names; `doctor` has no stable status field yet.
- Recall queries carry Lody's appended instruction; see the previous section.
- Prompts that generate session titles are captured too.
- Lody's isolated sessions land in the default Scope.
- A Codex that Lody runs with an account profile doesn't see the connection.
- Lody calls `setup` without `--ref`, so the agent-side plugins install by default from the master branch of the PowerContext repository on GitHub, which may be newer than the local CLI. The documentation recommends pinning the tag that matches the CLI version.

## Closing thoughts

Lody lets one project move between different agents, and PowerContext lets those agents remember the same conventions. The integration implements no memory logic in Lody and relies only on PowerContext's existing CLI. The problems the measurements found where the two meet are all listed above.

- Lody's integration change: [feat(memory): add PowerContext as a memory provider](https://github.com/LodyAI/Lody/pull/3699)
- PowerContext docs: [Install and run](https://powercontext.oceanbase.io/en/docs/get-started/install-and-run/)

Thanks to Lody maintainer Leeeon233 for reviewing and merging the change, and for the follow-up work on the memory provider interface.
