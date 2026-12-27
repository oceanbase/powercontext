---
title: Overview
description: PowerContext helps agents and harnesses manage context, take fewer detours, and use fewer tokens while reusing knowledge across sessions, tools, and teams.
---

# Overview

## What is PowerContext?

**PowerContext is an open-source context service that helps AI agents and harnesses manage context, take fewer detours, and use fewer tokens.** It turns conversations, documents, and work records into searchable, updatable, traceable knowledge and brings it to agents when needed.

To finish a task, an agent needs more than the current question: it needs past project decisions, constraints, verified results, and the next step. PowerContext retains this information for later sessions, other agents, and teammates. Combined with code retrieval and working guidance, it helps reduce repeated code exploration, unnecessary reads, and unproductive attempts.

Handoffs, shared memory across agents, company knowledge bases, per-user profiles, Dream self-improvement, Scope isolation, and per-Scope memory rules are available in one service. Connect through Agent integrations, HTTP, MCP, or Python, or embed Core in your application. The project is licensed under Apache 2.0.

## Why use PowerContext?

### Fewer detours and fewer tokens to finish a task

Every model call in an agent loop re-sends the accumulated context. PowerContext focuses on the round trips and total cost of completing the whole task: helping agents find the right code, read the right content, batch independent operations, and run focused tests instead of repeating exploration.

| Capability | How it helps an agent complete a task |
| --- | --- |
| Code retrieval (CodeGraph) | When enabled and configured, locates relevant code, definitions, and relationships in the current repository and checks that evidence still matches the code. |
| Working guidance (Steering) | Sets reading, editing, and validation expectations, guiding targeted searches, bounded reads, batched operations, and focused verification. |
| Project memory (Memory) | Saves project decisions, constraints, and verified experience for recall when later tasks need them. |

![How code retrieval, working guidance, and project memory help agents complete tasks](/docs-assets/readme-capabilities-en.svg)

In the project's own comparison on the same 24 SWE-bench Pro tasks, gateway mode enabled code retrieval, working guidance, and project memory together. Both groups solved the same 16 tasks. Including memory generation, tokens fell from 26,410,221 to 17,808,978, a **32.57%** reduction; solving alone used **40.30%** fewer tokens.

These 24 tasks are a frozen intersection of completed tasks, not a random sample or the full dataset, and the results do not represent a default installation. No non-empty memory injection was observed in this experiment, so the savings cannot be attributed to memory alone. The README's **15.42%** model-cost reduction is an estimate based on extrapolated cache hits, excludes auxiliary costs such as embeddings, and is not an actual bill. See the [benchmark report](https://github.com/oceanbase/powercontext/blob/master/docs/benchmarks/token-savings/README.md) for configuration, per-task results, and methodology.

For usage, see [Repository code retrieval](workflows/repository-code.md) and [Context preparation](workflows/prepare-context-text.md).

### Share knowledge across agents and continue in a new session

Codex, Claude Code, OpenCode, and teammates can connect to the same Scope to share its project decisions, constraints, and progress. A Handoff records the objective, verified progress, blockers, and next steps so the recipient knows where to continue.

For example, after investigating a bug with Claude Code, record the confirmed cause, test results, and unfinished work in a Handoff. A later Codex session reads it and continues the remaining work. Long-term memory in the Scope retains reusable knowledge, while the Handoff preserves progress on this particular task. See [Memory and handoff](workflows/memory-and-handoff.md) and [Scopes and access](workflows/scopes-and-access.md).

### Learn from work and improve through Dream

PowerContext organizes work evidence into several forms of knowledge: [Atomic Memory](workflows/atomic-memory.md) retains facts and constraints, [Topic Memory](workflows/topic-memory.md) updates topic summaries, Experience captures reusable lessons, Skill stores exportable procedures, and Profile accumulates stable background and user information.

[Dream](workflows/review-dream-revisions.md) proposes memory and prompt revisions from existing evidence, taking effect after review. Generated experiences and skills also follow proposal, review, and usage workflows, making effective methods from one task available to later work. See [Experience and Skill lifecycle](workflows/experience-and-skill-lifecycle.md).

### Memory rules for each team, project, and user

Within one PowerContext Server, each Scope can configure prompts for memory extraction, reconciliation, profile generation, and Topic Memory to decide what to retain and how to organize it. Every change has a revision that can be restored; Dream can also propose revisions for review.

![Teams, projects, and users customize memory rules per Scope within one Server](/docs-assets/readme-prompt-rules-en-light.svg)

Scope rules do not change the output structure, tool permissions, evidence boundaries, or sensitive-data safeguards fixed by the Server. With access control enabled, changes require Scope admin rights. Applications can expose this capability to their users through the API; the Dashboard does not yet provide a prompt editor. See [Manage prompts](workflows/manage-prompts.md).

### Knowledge with sources, versioned updates, and access boundaries

PowerContext keeps source evidence and artifact revisions so memories can be traced to exact versions and precise locations in their sources. Outdated memories can be retired while their history remains available. Scopes isolate data and access; generated Experience and Skill proposals become committed artifacts after Candidate review, while other artifact types follow their own write and review policies.

Claude Code, Codex, and OpenCode integrations provide guidance to record task outcomes at actual completion or explicit interruption. Operational logs and telemetry exclude prompts, content, and model responses; the model gateway provides traffic metrics and sampled traces in the reference monitoring stack. See [Candidate review](workflows/review-candidates.md) and [Observability](operate/observability.md).

### Reuse existing subscriptions

If you already subscribe to Codex, Claude Code, GitHub Copilot, Grok, Gemini, Qwen Code, or Kimi Code, you can reuse subscription capabilities within their supported scope:

- **Background generation:** the Server uses the subscription to generate memories, experiences, and profiles without a separate generation model API. Inference protection must be off; this mode does not yet support Topic Memory or Dream, and embeddings still need a separately configured model.
- **Gateway requests:** the agent sends model requests through the gateway, which injects context and captures conversations. With a Codex subscription, memory extraction can also reuse the agent session's prefix cache, counting against the same subscription allowance.

Support differs by subscription. See [Background generation with a subscription](../development/pydantic-ai-inference.md) and [Gateway OAuth subscriptions](https://github.com/oceanbase/powercontext/blob/master/gateway/SUBSCRIPTIONS.md).

## Use cases

| Audience | Scenario | Typical workflow |
| --- | --- | --- |
| Coding agents and development teams | Cross-session handoffs and multi-agent collaboration | Leave verified progress in Claude Code for Codex or a teammate to continue; share decisions and constraints across agents in one Scope. |
| Personal assistants | Long conversations and memory across days | [OpenClaw](integrations/openclaw.md) saves key points before conversation compaction and recalls them in later sessions. |
| Office agents | Reuse procedures that already worked | Turn workflows such as monthly reporting into [experiences and skills](workflows/experience-and-skill-lifecycle.md), then reuse them after review. |
| Team knowledge bases | Let agents search documents | Separately install and configure the [knowledge-base plugin](workflows/knowledge-base.md), import documents, and retrieve passages with precise source references. |
| Business applications | Personalized context for each user | Accumulate [profiles](workflows/use-profiles.md) by business user ID and select them explicitly when preparing context in applications such as LangChain or LangGraph. |
| Domain agents and custom systems | Accumulate case experience and connect business records | Reuse lessons from similar problems, ingest sources such as tickets through [Source and Artifact plugins](develop/plugins.md), and generate custom knowledge types. |

## Product architecture

![Agents and applications connect to PowerContext Server, which organizes evidence into knowledge within Scopes and recalls context for later tasks](/docs-assets/readme-architecture-en-light.svg)

1. **Connect agents and applications.** Use Hooks, MCP, HTTP, or Python to access the Server, or route model requests through the optional Model Gateway for context injection and capture.
2. **Preserve evidence and form knowledge.** The Server stores Sources per Scope. Configured background processing derives artifacts such as memories, topics, profiles, experiences, and skills; supported artifact types can also be created explicitly. Capturing a Source does not mean processing has finished.
3. **Provide context for later work.** Retrieval and context preparation select relevant knowledge. Handoffs are read through the handoff workflow, Skills are exported to a host, and Profiles require explicit selection; not every artifact is automatically injected into every request.
4. **Connect models and storage.** The Server calls generation and embedding models when needed and stores data in SQLite, OceanBase, or SeekDB. Source and Artifact plugins extend the data sources and knowledge types.

See [Architecture and responsibilities](workflows/architecture.md) for component boundaries and how each artifact type is used.

## Integration ecosystem

PowerContext provides integrations for agents including Codex, Claude Code, OpenCode, OpenClaw, Hermes, DeepSeek Harness, Kimi Code, and Pi, as well as Python frameworks such as Pydantic AI, LangChain, and LangGraph. Applications can also use HTTP, MCP, and Python interfaces directly.

Codex is officially maintained; other Agent and Python framework integrations are community-maintained, and Bub is for evaluation only. Capture, recall, gateway, and handoff capabilities vary by host. Consult the integration guides and capability matrix in [Connect Agents](integrations/index.md) before choosing a path.

## Start using PowerContext

Begin with [Agent-assisted installation](get-started/agent-install.md) or [Quick Start](get-started/quickstart.md), then connect your preferred agent.

- **Basic memory:** no separate Server model API is needed. Explicitly save a project decision and recall it in a new session within the same Scope. The Agent still uses its own model.
- **Full memory:** configure generation and embedding models and the relevant processing schedules to try Source capture, automatic extraction, and topic updates.

Supported platforms are macOS and Linux; Windows support is experimental. See [Installation](get-started/install-and-run.md) for prerequisites and version selection, [Develop with APIs](develop/index.md) for application development, and [Deploy and operate](operate/index.md) for service deployment.
