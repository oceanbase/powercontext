---
title: "ChatGPT and Codex now share a limit. Here’s how we used a third fewer tokens"
description: "Both runs solved the same 16 SWE-bench Pro tasks. The PowerContext gateway run used 32.57% fewer tokens, including memory generation. Here’s how we counted them and how to try it with a Codex subscription."
slug: codex-gateway-token-savings
date: 2026-12-15
authors:
  - frf12
categories:
  - Engineering
cover: assets/blog/codex-gateway-token-savings/cover.png
cover_alt: A straight blue path takes a shortcut across a folded map to a project folder, skipping the bends in a dotted route.
draft: false
pin: false
---

A lot of us used to stretch our Codex allowance by planning in ChatGPT. We’d work through the design, edge cases, and implementation with a more capable model, then paste the plan into Codex and let a lighter model make the changes. That worked well when chat and coding had separate limits.

In December, OpenAI began rolling out [shared usage limits for ChatGPT and Codex](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits) to Plus, Pro, and Business users. Once the change reaches your account, metered tasks in ChatGPT draw on the same allowance as Codex. Text chats on Instant still fall outside that allowance.

I wanted to keep using the model I liked. So I started looking at where Codex was spending tokens on long tasks. Two things stood out.

**Reading files one at a time.** Codex reads a file, thinks for a bit, reads another, thinks again, then goes back for the tests when something fails. It takes seven or eight round trips to collect what it could have fetched in one or two. Each request carries the conversation and tool output so far. That adds up fast in a long session.

**Repeating yesterday’s investigation.** You spent half the afternoon tracking down a bug. You know the root cause, which fixes you ruled out, and which project conventions could trip you up. Open a fresh session or pick up the work on another branch, and Codex starts digging through the code all over again.

## The same 16 tasks solved with a third fewer tokens

For the PowerContext 1.6 gateway evaluation, we ran Codex on a paired set of 24 SWE-bench Pro tasks. We enabled code retrieval, working guidance, and project memory together in the gateway run. Both runs solved **the same 16 tasks**.

| Token use | Control (gateway off) | PowerContext gateway |
| --- | ---: | ---: |
| Solving tasks | 26,410,221 | 15,766,986 |
| Generating memories in the background | 0 | 2,041,992 |
| Total | 26,410,221 | 17,808,978 |

Solving alone used **40.30% fewer tokens**. Even after adding back the 2.04 million tokens spent generating memories, the gateway run used **32.57% fewer tokens** overall. That saved about 8.6 million tokens.

Cost takes a separate calculation. At the rates we used for the test, we estimated a **15.42% drop in model cost** by applying the observed cache hit rate to records with missing cache data. Without that assumption, we can’t tell whether costs fell. The estimate also excludes auxiliary costs such as embeddings.

We took the 24 tasks that all configurations finished running, including failed solutions. This covers a small, nonrandom subset of SWE-bench Pro. The [benchmark report](https://github.com/oceanbase/powercontext/blob/master/docs/benchmarks/token-savings/README.md) gives the per-task results and accounting method. We saw no nonempty project memories injected during solving, so we can’t credit memory alone for the savings or predict the reduction you’ll see with a default installation.

In everyday coding, the two sources of waste call for different approaches.

Within a session, the gateway adds a short set of working instructions to requests. It prompts the model to search for specific targets first, batch independent reads, and group small edits. Fewer round trips mean fewer copies of the growing context.

Across sessions, project memory can preserve findings, trade-offs, and constraints. When you return to the same code, Codex can pick up from the conclusions it retrieves.

## Doesn’t generating memories cost tokens too?

It does. The model has just read a long conversation to finish the task. If a background job rebuilds that conversation and sends it again, a cache miss means paying full input price for the same material twice.

The PowerContext 1.6 gateway supports **prefix cache extraction**. When Core requests memory extraction, the gateway can append the extraction instructions to the conversation prefix it still holds and send the result to the upstream model.

<figure class="fig" id="fig-shared-prefix">
<div class="fig-canvas" style="--fw:960;--fh:190" role="img" aria-label="The gateway reuses the original request prefix and appends instructions to extract memories.">
<span class="fig-label strong" style="--x:0;--y:28">Coding request</span>
<div class="fig-box accent" style="--x:166;--y:0;--w:482;--h:74"><b>Same conversation prefix</b><span>Messages and tool output</span></div>
<span class="fig-label strong" style="--x:0;--y:144">Memory extraction</span>
<div class="fig-box accent" style="--x:166;--y:116;--w:482;--h:74"><b>Same conversation prefix</b><span>Messages and tool output</span></div>
<div class="fig-box" style="--x:688;--y:116;--w:272;--h:74"><b>Extraction instructions</b><span>Add, update, or merge</span></div>
<span class="fig-label strong center" style="--x:668;--y:144">+</span>
</div>
<figcaption>Figure 1. The blue blocks match token for token. Only the extraction request carries the extra instructions.</figcaption>
</figure>

Both requests start with the same long sequence of tokens. If the provider’s prompt cache hits, it typically charges a lower rate for that portion of the input.

The `one_pass` mode also helps. Evaluating memory candidates one by one can mean sending the same context repeatedly. With `one_pass`, the model decides which memories to add, update, or merge for a whole batch in one continuous conversation. That conversation can reuse the same prefix too.

Cost guidance and prefix reuse first worked with the Responses API. [PowerContext 1.6.1](https://powercontext.oceanbase.io/en/docs/changelog/) extended both to Chat Completions. The savings depend on the provider’s caching policy.

Even a cache hit costs something. In a long conversation, sending the entire prefix at a discount can cost more than sending just the material needed for extraction. If the upstream cache entry has expired, the difference can grow even larger.

<figure class="fig" id="fig-extraction-choice">
<div class="fig-canvas" style="--fw:960;--fh:216" role="img" aria-label="Use prefix extraction only when the prefix is available and reusing it is expected to cost less.">
<svg viewBox="0 0 960 216">
<path class="fig-wire accent" d="M360 74 L360 98 Q360 108 350 108 L250 108 Q240 108 240 118 L240 136" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire" d="M600 74 L600 98 Q600 108 610 108 L710 108 Q720 108 720 118 L720 136" marker-end="url(#fig-arrow)"/>
</svg>
<div class="fig-box" style="--x:240;--y:0;--w:480;--h:74"><b>Is the prefix still available?</b><span>Would reusing it cost less?</span></div>
<div class="fig-box accent" style="--x:36;--y:142;--w:408;--h:74"><b>Prefix extraction</b><span>Append instructions to the existing prefix</span></div>
<span class="fig-label accent center" style="--x:300;--y:82">Yes to both</span>
<div class="fig-box" style="--x:516;--y:142;--w:408;--h:74"><b>Standard extraction</b><span>Send the material needed for extraction</span></div>
<span class="fig-label center" style="--x:660;--y:82">Otherwise</span>
</div>
<figcaption>Figure 2. The decision uses an estimate. Only the provider can confirm a cache hit.</figcaption>
</figure>

PowerContext estimates both costs before making the request. It uses prefix extraction only when the session prefix is still available and the estimate is lower. Otherwise, it uses standard extraction. The gateway can only tell whether the provider actually hit the cache after sending the request.

## Try it with your existing Codex subscription

It’s easy to lose interest in long-term memory when the first step is to pay for a model API and an embedding API.

If you’ve signed in to the Codex CLI locally and Core and the gateway can use those subscription credentials, PowerContext can reuse that login for background extraction. You can start with local full-text search and skip the separate model API key and extra proxy.

**Background memory generation still counts toward your Codex allowance.** With the gateway and Core configured for it, prefix cache extraction works with a subscription too. Core Server can use the subscription directly to generate Memory, Experience, and Profile. Heavier offline jobs such as Topic Memory and Dream fall outside that path for now.

If you have an embedding API, add vector search to find records that express the same idea in different words. Eligible ChatGPT Pro and Business users can [claim OpenAI API credits](https://help.openai.com/en/articles/20001626-api-credits-benefit-for-eligible-chatgpt-subscriptions) and configure an embedding model through the linked API organization. Those credits are separate from the shared ChatGPT and Codex allowance.

## Let Codex handle the installation

We wrote the [agent installation guide](https://powercontext.oceanbase.io/en/docs/get-started/agent-install/) for agents to follow. You can paste this into Codex.

```text
Follow https://powercontext.oceanbase.io/en/llms.mdx/docs/get-started/agent-install/content.md to install PowerContext on this machine.
Ask me about any decisions I need to make. Don’t guess. Never read or display any of my secrets.
```

<figure class="fig" id="fig-install-checks">
<div class="fig-canvas" style="--fw:960;--fh:76" role="img" aria-label="Codex checks the environment, confirms your choices, backs up configuration, and verifies recall.">
<svg viewBox="0 0 960 76">
<path class="fig-wire" d="M204 38 L246 38" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M456 38 L498 38" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M708 38 L750 38" marker-end="url(#fig-arrow-accent)"/>
</svg>
<div class="fig-box" style="--x:0;--y:0;--w:204;--h:76"><b>Check environment</b><span>OS, CLI, login</span></div>
<div class="fig-box" style="--x:252;--y:0;--w:204;--h:76"><b>Confirm choices</b><span>Gateway or plugin</span></div>
<div class="fig-box" style="--x:504;--y:0;--w:204;--h:76"><b>Back up settings</b><span>Before editing</span></div>
<div class="fig-box accent" style="--x:756;--y:0;--w:204;--h:76"><b>Verify recall</b><span>In a new session</span></div>
</div>
<figcaption>Figure 3. Finish by retrieving a saved memory in a new session.</figcaption>
</figure>

1. **Check the environment.** Codex checks the OS version, architecture, installed agents, and whether the credentials file exists. Native gateway packages run on supported Linux and macOS systems. On Windows, you can run the gateway, Core, and Codex CLI inside WSL2.
2. **Confirm the setup.** Is this for you or a team? Gateway or plugin? Do you want to use an existing embedding API with a model such as `text-embedding-3-small`? When the environment supports the gateway and the Codex subscription is available, the guide recommends using them together.
3. **Back up the configuration.** The guide tells the agent to leave the contents of `~/.codex/auth.json` and all API keys unread and undisplayed. If you need a key, have Codex point you to the file and line so you can enter it yourself. Before changing an existing configuration, it should explain the change, ask for consent, and make a backup.
4. **Verify memory.** Check that the Server and Gateway are ready and Codex requests actually pass through the gateway. Then verify that a conversation produces a memory and that a fresh session can retrieve it.

Prefer to run the commands yourself? Follow the [manual installation instructions](https://powercontext.oceanbase.io/en/docs/get-started/install-and-run/) and add `--gateway` to the installer to get the CLI and native gateway. The PowerContext 1.6.2 installation guide uses [embedded seekdb](https://github.com/oceanbase/seekdb) for new deployments on supported systems and SQLite where no compatible package exists.

Next, generate `.env` and select the Codex subscription model. Point `base_url` in the separate Codex gateway configuration to the local `/gateway/v1` endpoint. Start a fresh session with `codex-pc` to verify the setup.

Gateway mode works on its own. You can also install the Codex plugin if you want explicit MCP tools to hand off work, edit a specific memory, or let Git worktrees inherit the main repository’s Scope binding.

```sh
powercontext setup codex
```

When running both, turn off duplicate recall and capture in the plugin so the gateway handles them. Point both at the same Scope if you want them to read and write the same project memory.

## Three habits that help in daily use

Keep asking Codex to write code and fix bugs as usual. The gateway adds working guidance and relevant memories it finds to the request. At the end of a turn, it captures the conversation as source material. Background processing then picks an extraction method. You can leave routine saves and searches to the gateway.

### Say what you concluded

A bug investigation can turn up several plausible explanations before you find the right one. At the end, add a sentence like “We confirmed A as the root cause. We ruled out B for compatibility reasons. We’re going with C.” That helps the extraction step distinguish a discarded hypothesis from the decision you reached.

### Give unrelated projects separate Scopes

The gateway selects a memory space using the `X-PowerContext-Scope-ID` request header or the default Scope. If you regularly switch between unrelated repositories, give each its own Scope to keep project A’s conventions out of project B’s conversations.

### Use the plugin for immediate changes and handoffs

An architecture change just invalidated an old convention? Halfway through a task and need to pass it to the next session? With the plugin installed, ask Codex to update that specific memory or generate a Handoff.

Of the 24 tasks, case 456 saw the largest drop in tokens, **63.49%** including memory generation. On my own long-running tasks, I care about a simpler test. When I open a fresh session tomorrow, can Codex explain why we ruled out B and keep working on C?

If you already have a Codex subscription, try that with a task you have in progress.

[Original article on WeChat (Chinese)](https://mp.weixin.qq.com/s/V0Gaxq7d0KlFu8mlwd4cbw)
