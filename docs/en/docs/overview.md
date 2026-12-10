---
title: Overview
description: Learn what PowerContext does, where to use it, and how it turns work into reusable context for AI agents.
---

# Overview

## What is PowerContext?

PowerContext is an open-source context service for AI agents. It turns conversations, documents, and work records into knowledge that agents can search, update, and trace to its sources. Project decisions, constraints, and task progress remain available when you start a new session or switch agents.

For example, after investigating a bug with Claude Code, you can save the verified findings and prepare a Handoff. In a later Codex session connected to the same Scope, you can read that Handoff and continue from the recorded next step. You do not have to reconstruct the investigation from chat history.

PowerContext serves coding agents, personal assistants, and applications built by teams. You can run it as a service accessed through Agent integrations, MCP, HTTP, or Python, or embed Core in your application. The project is licensed under Apache 2.0.

## Typical use cases

| Scenario | How PowerContext helps | Learn more |
| --- | --- | --- |
| Continue work across sessions | Record the task objective, verified progress, blockers, and next steps in a Handoff. | [Memory and handoff](workflows/memory-and-handoff.md) |
| Share project knowledge across agents | Connect agents and teammates to the same Scope to reuse decisions and constraints within its access rules. | [Scopes and access](workflows/scopes-and-access.md) |
| Build an assistant that remembers | Preserve useful facts and evolving topics beyond a single conversation. | [OpenClaw integration](integrations/openclaw.md) |
| Search team documents | Install the knowledge-base plugin to import documents and retrieve relevant passages with source references. | [Knowledge-base plugin](workflows/knowledge-base.md) |
| Personalize an application | Maintain profiles for business users and explicitly select them when preparing context. | [Profiles](workflows/use-profiles.md) |
| Reuse proven procedures | Turn work evidence into reviewed experiences and exportable skills. | [Experience and Skill lifecycle](workflows/experience-and-skill-lifecycle.md) |

## Core capabilities

### Persistent memory and task continuity

[Atomic Memory](workflows/atomic-memory.md) stores individual facts and constraints. [Topic Memory](workflows/topic-memory.md) organizes evolving evidence into topic summaries with progressive detail. Handoffs preserve the state needed to continue a particular task. These forms of context serve different needs: remembering a project rule, understanding a long-running discussion, or resuming unfinished work.

### Relevant context for the current task

PowerContext searches saved artifacts and prepares context for an agent's current request. [Repository code retrieval](workflows/repository-code.md) helps locate relevant code when enabled and configured, while [context preparation](workflows/prepare-context-text.md) assembles selected knowledge for use by a model. This can reduce repeated exploration and unnecessary context; actual token savings depend on the task, integration, and configuration.

### Traceable knowledge and controlled updates

Sources preserve original evidence, and saved artifacts have revisions that can be referenced precisely. You can inspect where knowledge came from and which revision was used. Generated Experience and Skill proposals go through [Candidate review](workflows/review-candidates.md) before they become committed artifacts. Other artifact families have their own write and review policies.

### Rules for each project, team, or user

A [Scope](workflows/scopes-and-access.md) groups data and defines its access boundary. Each Scope can have its own [memory-processing prompts](workflows/manage-prompts.md), with revision history. [Dream](workflows/review-dream-revisions.md) proposes memory and prompt revisions from existing evidence for review. Prompt configuration is available through APIs; the Dashboard does not yet provide a prompt editor.

### Integrations and extensions

Connect supported agents through their integration guides, use MCP for tools, or build applications with HTTP and Python. Integration capabilities vary by host; consult [Connect Agents](integrations/index.md) before choosing a path. [Source and Artifact plugins](develop/plugins.md) extend ingestion and the types of knowledge PowerContext manages. The knowledge-base plugin adds document ingestion and retrieval and requires separate installation and configuration.

## How it works

PowerContext keeps evidence, reusable knowledge, and request context distinct:

1. **Capture evidence.** An integration, application, or Source plugin records conversations, documents, or work results as Sources in a Scope.
2. **Form reusable knowledge.** Configured background processing derives artifacts such as memories, topics, and profiles. Supported artifact types can also be written explicitly. Capturing a Source does not mean processing has finished.
3. **Review and retain revisions.** Proposals that require review become committed artifacts after approval. Revisions preserve the history of saved knowledge.
4. **Use knowledge in the next task.** Recall and context preparation select relevant artifacts. Handoffs are read through the work-continuity workflow, Skills are exported to a host, and Profiles require explicit selection; not every artifact is automatically injected into every request.

The Server owns APIs, access control, and background processing. It uses configured generation and embedding models when needed and stores data in SQLite, OceanBase, or SeekDB. An optional Model Gateway connects model traffic to context injection and capture. See [Architecture and responsibilities](workflows/architecture.md) for component boundaries.

## Start using PowerContext

Choose the setup that fits your first workflow:

| Setup | What you can try | Requirements |
| --- | --- | --- |
| Basic memory | Explicitly save a project decision and recall it in a new session. | No separate Server model API is needed; the Agent still uses its own model. |
| Full memory | Capture Sources and automatically derive memory, including topic updates. | Configure Generation and Embedding credentials and the relevant processing schedules. |

Start with [Quick Start](get-started/quickstart.md), connect your agent through [Connect Agents](integrations/index.md), then verify a save-and-recall or Source-processing workflow in the same Scope. For application development, see [Develop with APIs](develop/index.md); for service deployment, see [Deploy and operate](operate/index.md).

Supported platforms are macOS and Linux; Windows support is experimental. See [Installation](get-started/install-and-run.md) for current prerequisites and version selection.
