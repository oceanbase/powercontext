---
title: "From Session Memory to Context Runtime: Designing a Context Foundation for Agents That Work for Years"
description: Notes from the December 12, 2026 AAIF Beijing Meetup talk on long-running agent context bottlenecks, PowerContext's three-layer architecture, context-aware gateway caching, and LoCoMo and SWE-bench Pro benchmarks.
slug: from-session-memory-to-context-runtime
date: 2026-12-12
authors:
  - beaten
categories:
  - Engineering
cover: assets/blog/from-session-memory-to-context-runtime/cover.jpg
cover_alt: AAIF Beijing Meetup iceberg illustration for the Agent Context Gap slide showing documents, README, notes, system config, and prompts above the waterline, with business knowledge, business capabilities, architecture, architecture constraints, system lifecycle, and engineering complexity below.
draft: false
pin: false
---

> On December 12, 2026, at the **first AAIF Beijing Meetup and 1st Anniversary Celebration**, **PowerContext Maintainer Tang Qing** delivered a talk titled *From Session Memory to Context Runtime: Designing and Practicing a Context Foundation for Continuous Agent Work*.
>
> Compiled from the live session, this post walks through three questions: **Where is the real bottleneck for ultra-long-running agents? Why must we evolve from "memory" to a "Context Runtime"? And how can you make agents more accurate while bringing token bills down?**

## Key Takeaways

- **A shift in horizon**: When an agent moves from running for three days to running for three years, the real bottleneck is no longer the model wrapper—it is the implicit data and context beneath the surface.
- **Architectural evolution**: Moving from PowerMem (pure memory) to PowerContext (Context Runtime) introduces a three-layer **Sources → Artifacts → On-Demand Assembly** model with **Git-like versioned traceability**, breaking down context silos across agents.
- **The cost reality**: A **third-generation gateway** tightly coupled with context and prefix caching—and why prepending a single timestamp can blow up your model bill by 10x.
- **Benchmark results**: Over **90%** accuracy on LoCoMo with retrieval latency reduced to **700ms+**; on SWE-bench Pro (Codex + GPT-5.6), task resolution climbs from **82% to over 85%**; **even after counting background memory generation overhead, total token consumption drops by more than 32%.**

## 01 | When an Agent Accompanies a Student for Three Years, the Bottleneck Lies Beneath the Surface

Earlier this year, conversations with several AI founders and researchers highlighted a striking shift.

In the past, "long-running agents" usually meant tasks running continuously for three to five days, a week, or at most half a month. Today, teams are building **ultra-long-running agents designed to operate across years—three years, five years, or even ten to twenty years**.

Consider a vivid everyday example from education:

> An agent accompanies a high school student from 10th grade all the way through college entrance exams in 12th grade. Over those three years, every practice set, tutoring plan, knowledge gap, emotional shift, and study routine flows continuously into this digital companion.

Agents are moving beyond writing quick scripts or isolated demos; they are entering daily life and core enterprise workflows.

That raises a hard question: **wrapping an LLM in a few lines of code to ship an impressive demo is easy, so what is the hardest part of keeping an agent working reliably across days, years, and sessions?**

The answer often surprises people: **not the model, but the data layer.**

Take the most mature agent category today—coding agents such as Claude Code, Codex, and WorkBuddy. The context an agent needs looks like an iceberg:

- **Above the waterline**: Visible code files, functions, classes, and repository structure.
- **Below the waterline**: Decisions reached in team discussions, implicit domain knowledge, architectural constraints, system contracts, and private enterprise norms.

Anyone who has shipped AI into production knows the gap: building a flashy demo takes a day or two, yet in real business environments the agent makes repeated mistakes.

**Bridging the gap from "AI reads the code" to "AI takes the right action" depends on continuously and accurately feeding the hidden context below the waterline.**

## 02 | Why Upgrade from PowerMem to PowerContext?

Large language models share a hard physical constraint: **the context window**.

Looking back over the last two years—from **Prompt Engineering** to **RAG**, to **Memory**, and now **Context Engineering** (where teams like Anthropic and OpenAI are investing heavily at the harness layer)—everyone has been tackling the same underlying challenge:

> **How do you pack the right information into a finite context window more accurately, more coherently, and at lower cost?**

Rather than replacing one another, these approaches form nested layers:

- **RAG** addresses stale pretraining knowledge and missing private enterprise data by attaching external knowledge bases.
- **Memory** addresses cross-session amnesia, where an agent forgets today what you told it yesterday.
- **Context Runtime** returns to **context itself**: instead of siloing memory and RAG, it unifies fragmented signals and dynamically injects the right context at **every execution step** of a long-running workflow.

That is why, after launching the open-source memory project **PowerMem** in 2025, the team upgraded it this year into **PowerContext**.

Seen through the lens of a database engineering team, PowerContext establishes a complete **context data flywheel**:

**Capture & Ingest (Accumulate Value) → Curate & Retrieve → Inject into the Model → Feedback Loop**

Only when this loop closes does the experience generated by humans and agents compound over time instead of evaporating whenever a session ends.

## 03 | Three Core Design Pillars of PowerContext

<figure class="fig" id="fig-powercontext-architecture">
<div class="fig-canvas" style="--fw:960;--fh:524" role="img" aria-label="PowerContext Context Runtime architecture showing multi-agent ingestion, four-stage capture-distill-recall-pack pipeline, SQLite/OceanBase/seekDB hybrid retrieval, governance and traceability, and asynchronous outcome feedback from the next agent.">
<svg viewBox="0 0 960 524">
<path class="fig-wire" d="M204 156 L246 156" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M460 139 L494 139" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M604 182 L604 191 Q604 200 595 200 L362 200 Q356 200 356 206 L356 212" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire" d="M356 312 L356 360" marker-end="url(#fig-arrow)" marker-start="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M460 262 L494 262" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M708 262 L722 262 Q732 262 732 252 L732 189 Q732 180 741 180 L750 180" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire dashed muted" d="M858 132 L858 30 Q858 20 848 20 L230 20 Q220 20 220 30 L220 108 Q220 118 230 118 L246 118" marker-end="url(#fig-arrow-muted)"/>
<path class="fig-wire dashed muted thin" d="M656 306 L656 360" marker-end="url(#fig-arrow-muted)"/>
</svg>
<div class="fig-panel" style="--x:0;--y:40;--w:204;--h:282"><header><b>Agent ecosystem</b></header></div>
<div class="fig-card center" style="--x:14;--y:92;--w:176;--h:64"><b>Coding agents</b><span>Codex · Claude Code</span></div>
<div class="fig-card center" style="--x:14;--y:168;--w:176;--h:64"><b>More agents</b><span>DSH · Hermes · Pi</span></div>
<div class="fig-card center" style="--x:14;--y:244;--w:176;--h:64"><b>Adapters</b><span>CLI · HTTP · MCP</span></div>
<div class="fig-panel outline accent" style="--x:236;--y:40;--w:488;--h:282"><header><b>PowerContext Runtime</b><span>Scoped &amp; versioned</span></header></div>
<div class="fig-box" style="--x:252;--y:96;--w:208;--h:86"><b>1. Capture Sources</b><span>Chats, code, docs, tools</span></div>
<div class="fig-box" style="--x:500;--y:96;--w:208;--h:86"><b>2. Distill Artifacts</b><span>Memory, profiles, skills</span></div>
<div class="fig-box" style="--x:252;--y:218;--w:208;--h:88"><b>3. Recall &amp; Rank</b><span>Hybrid recall &amp; RRF</span></div>
<div class="fig-box accent" style="--x:500;--y:218;--w:208;--h:88"><b>4. Context Pack</b><span>Scoped, bounded, cited</span></div>
<div class="fig-box solid" style="--x:756;--y:132;--w:204;--h:96"><b>Next Agent</b><span>Continues via Handoff</span></div>
<div class="fig-panel" style="--x:0;--y:366;--w:580;--h:156"><header><b>Storage &amp; hybrid retrieval</b></header></div>
<div class="fig-card center" style="--x:16;--y:416;--w:172;--h:42"><b>SQLite</b></div>
<div class="fig-card center" style="--x:204;--y:416;--w:172;--h:42"><b>OceanBase</b></div>
<div class="fig-card center" style="--x:392;--y:416;--w:172;--h:42"><b>seekDB</b></div>
<div class="fig-card center" style="--x:16;--y:468;--w:548;--h:40"><span>Full-text (FTS5 / BM25) + Vector (HNSW) → Hybrid Recall &amp; Rerank</span></div>
<div class="fig-panel" style="--x:604;--y:366;--w:356;--h:156"><header><b>Governance &amp; traceability</b></header></div>
<div class="fig-rows" style="--x:618;--y:416;--w:328;--h:92;--cols:5.4em 1fr"><div><span>Revisions</span><span>Git-like version history</span></div><div><span>Citations</span><span>Exact source spans</span></div><div><span>Controls</span><span>Review, retire &amp; traces</span></div></div>
<span class="fig-label muted small" style="--x:366;--y:336">Store &amp; hybrid recall</span>
<span class="fig-label muted small center" style="--x:540;--y:0">Task outcome &amp; feedback (async)</span>
<span class="fig-label muted small" style="--x:666;--y:336">Audit &amp; citations</span>
</div>
<figcaption>Figure 1: PowerContext Runtime captures multi-agent sources, distills versioned artifacts over hybrid storage, assembles bounded Context Packs for the next agent, and feeds task outcomes and traces back asynchronously (dashed).</figcaption>
</figure>

### Pillar 1: Breaking Multi-Agent Silos—Switch Tools and Just Say "Continue"

If you work across multiple coding agents, this frustration will sound familiar:

You plan half a feature in Claude Code in the morning, then switch to DeepSeek Harness or Codex in the afternoon to continue implementation—only to find that neither tool knows what the other did. You end up hand-writing a long handoff prompt or asking the second agent to dig through old session logs.

PowerContext addresses this directly by providing **one shared context foundation for every agent**.

Different agents plug into the same foundation through hooks and adapters. Beyond sharing underlying memory, each task produces an explicit **Handoff report**. Stop halfway in Claude Code, switch to Codex, and simply type "continue"—it already knows what was finished, what remains open, and picks up seamlessly.

### Pillar 2: A Three-Layer Model with Git-Style Versioned Traceability

To stay extensible across domains while meeting enterprise trust requirements, PowerContext organizes context around three core layers:

**1. Sources — Plugin-Based Ingestion**

Conversations, documents, code, team collaboration records, and external events all enter as Sources. Because ingestion is plugin-based, specialized domains such as embodied AI or vertical enterprise workflows can add a custom Source plugin to bring in domain-specific signals.

**2. Artifacts — Modular Distillation + Git-Style Traceability**

Background processors advance cursors over raw Sources to distill structured Artifacts:

- **Atomic Memory**: Concrete facts distilled from fragmented interactions.
- **Topic Memory**: Evolving state around a specific initiative or ongoing discussion.
- **Knowledge Bases (RAG) and Relationship Graphs**.
- **User Profiles**: Evolving user preferences and habits—improving personalization over time and fitting personal assistants as well as search/recommendation workflows.
- **Handoff Reports**.

One capability matters deeply for enterprise adoption: **Git-like versioning and full traceability**.

Many memory tools behave like black boxes—once a memory is stored, nobody knows where it came from. In PowerContext, every Artifact is versioned and traceable all the way back to the original Source evidence and generation context. **Traceability is the trust baseline for bringing agents into production.**

**3. Context Assembly — Weighting, Freshness, and Provenance**

Before every model turn, PowerContext assembles a task-specific **context package**—just as a person pulls different background material for coding, product design, or incident debugging—drawing on demand from Atomic Memory, Topic Memory, User Profiles, and Knowledge Bases.

During assembly, the runtime automatically balances **relevance weights** and **freshness**—treating yesterday's decision, last week's note, and last year's constraint with distinct decay and retention rules—while keeping full provenance intact.

### Pillar 3: Why the Gateway Must Be Deeply Integrated with the Context Runtime

When discussing context systems, people often overlook the **model gateway**. Gateways have actually evolved through three generations:

- **1st-Generation Gateway**: Model aggregation—a single entry point to choose between models.
- **2nd-Generation Gateway**: Smart routing—sending simple tasks to cheaper models and complex tasks to stronger ones.
- **3rd-Generation Gateway**: **Tightly bound to context**—because agents and models operate through context, the gateway must understand both context structure and model caching behavior.

In production, two cost lessons are deeply counterintuitive:

**First, cheaper models do not always cost less.**

If a strong model paired with accurate context finishes cleanly in 3 steps, while a cheaper model struggles for 30 steps and still fails, the cheaper model ends up costing far more in total. **Accurate context that cuts wasted round trips is the biggest cost saver.**

**Second, one small habit can invalidate your entire prefix cache.**

The cost difference between hitting and missing a model's prefix cache (KV Cache / Prompt Cache) can reach **10x to 100x**. Yet prefix caching relies on strict byte-for-byte prefix matching. Many teams habitually prepend a dynamic timestamp at the top of the context for traceability—and that single timestamp invalidates the entire prefix cache on every request, forcing full, full-price recomputation every time.

By fusing the Gateway with the Context Runtime, PowerContext enforces a **stable-prefix, append-only** injection strategy:

- When the cache is warm, never mutate the existing prefix.
- The moment the gateway detects cache invalidation, it coordinates with the Context Runtime to handle routing and context reassembly.

The goal is simple: **more accurate, faster, and cheaper.**

## 04 | Dogfooding at Scale: PC-Mate and a Cloud-to-Edge Data Foundation

The best test of an architecture is using it on your own team every day.

The PowerContext open-source community ships at a rapid pace—roughly **one release per week**, with anywhere from 50–60 to several hundred PRs in a single week alongside constant questions and feature discussions in community chats.

To keep up, the team built **PC-Mate**, an always-on maintainer agent powered by PowerContext itself:

- Continuously ingests community discussions, knowledge bases, and past troubleshooting experience into PowerContext.
- Answers recurring questions and turns chat discussions into durable project knowledge.
- Connects the loop across **filing issues, shaping requirements, opening PRs, and assisting with code review**.

At the storage and retrieval layer, PowerContext builds directly on the **OceanBase team's database engineering roots**, because the context layer sits closest to data:

- **Server / Large-Scale Deployments (OceanBase)**: Leverages OceanBase's vector, full-text, and hybrid retrieval capabilities for high-precision recall across massive multi-session, multi-team context stores.
- **Edge / Embedded Deployments (seekDB)**: For embodied AI, autonomous driving, and robotics, devices have neither the footprint nor the need for a heavy database server—yet they still require local keyword, full-text, vector, and hybrid search over trajectories and experience. Embedded **seekDB** brings the context foundation directly to edge devices and the physical world.

## 05 | By the Numbers: Even Counting Memory Overhead, Does It Actually Save Tokens?

Engineers care most about measured evidence. Tang Qing shared three sets of benchmark results on stage:

**1. Long-Term Conversational Memory (LoCoMo)**

- Answer accuracy exceeds **90%+** (90.78% in project benchmarks).
- Retrieval latency has been optimized down to **700ms+**.

**2. Real-World Repository Coding Tasks (SWE-bench Pro)**

- In paired runs on Codex (powered by GPT-5.6), enabling PowerContext lifts task resolution from **82% to over 85%** on top of an already strong baseline.

**3. The Crucial Question: Background memory and profile extraction consume tokens too—do you still come out ahead overall?**

The SWE-bench Pro accounting gives a clear answer:

- **Solving phase alone**: Token usage drops by **over 40%**.
- **Including all background memory generation overhead (~2.04M tokens)**: Total end-to-end token usage still drops by a **net 32%+**.
- **Complex, long-horizon debugging tasks**: Because accurate context helps the agent pinpoint root causes far faster—converging in around 35 steps instead of exploring blindly for 100 steps—per-task token savings can reach **up to ~70%**, and combining that with Gateway prefix cache reuse pushes total cost even lower.

## 06 | Connected by a Double Helix: Building Together in Open Source

To close the talk, Tang Qing shared a snapshot of the PowerContext community.

Open-sourced under the **Apache 2.0** license, PowerContext has grown over the past year to **220 community contributors**—including **123 contributors** who have directly submitted pull requests, alongside many others shaping the Context Runtime through issues, real-world feedback, and design discussions.

The PowerContext logo, rendered on stage as a mosaic of contributor avatars, takes the shape of a **double helix**—

> **A symbol of the context handoff bond across sessions, tools, and time—intertwining human judgment, agent execution, and accumulated knowledge so collaboration never has to start from zero.**

## Try PowerContext and Join the Community

If you are building coding agents, long-running personal assistants, or enterprise agent applications, explore PowerContext:

- **GitHub Repository**: [oceanbase/powercontext](https://github.com/oceanbase/powercontext)
- **Documentation**: [PowerContext English Docs](https://powercontext.oceanbase.io/en/docs/)
