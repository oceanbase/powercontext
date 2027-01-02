---
title: Save and recall Memory
description: Save project decisions, retrieve relevant history, and correct outdated Memory.
---

# Save and recall Memory

Memory keeps durable decisions, constraints, and facts. Each new memory is an independent `atomic-memory` Artifact;
see [Use Atomic Memory](atomic-memory.md) for interfaces, lifecycle and legacy API compatibility. PreparedContext
selects relevant history for one request; it is temporary and does not create another Memory.

## Save, recall, and correct

1. Complete the [Quick Start](../get-started/quickstart.md) and keep the resolved Scope consistent across sessions.
2. Explicitly ask the Agent to save the information. A direct `remember_memory` write does not require a model.
3. Search with `search_memory`, or inspect entries with `list_memory_entries` and `get_memory_entry` where the host
   exposes them. Preserve the exact ArtifactRefs they return; exact history is read as Atomic Memory revisions.
4. Replace content through the generic Artifact API or mark it forgotten through Atomic lifecycle. Content and history
   remain available for restoration. Replacement requires the content ETag; forgetting requires the exact reference and state_version.

Host tool names differ; see [Connect Agents](../integrations/index.md). The
[HTTP API](../develop/http-api.md) exposes the complete request schemas and concurrency requirements.

FTS uses the same query terms for candidate retrieval and admission. Query normalization excludes common English
function words in longer queries and recognizes standalone execution instructions accompanying a question, such as
"Use only supplied context", "Do not call tools, read files, inspect old sessions, or delegate", and "Answer briefly
and cite the artifact reference from the provided context. If no reliable context is present, say so." Those instructions
cannot supply evidence for an unrelated fact. Explicitly quoted terms remain searchable, including function words
used as identifiers such as `"AND" "OR" precedence`. Domain-specific directives and unrecognized wording remain searchable;
this is a conservative lexical rule, not a general intent classifier. The default threshold requires 25% of all
remaining distinct terms, with a minimum of two matches; one- or two-term queries require one match. Direct search and
prepared context share this rule, including when the optional recall gate relaxes the threshold. Stored text and
vector queries are unchanged, and matching words alone do not establish semantic relevance.
When the entire query consists of execution instructions, its terms remain searchable so a caller can find that policy.

## Compare similar memories in Dashboard

Open an active memory and choose **Find similar memories**. Each search or retry uses the text of the selected revision in the current Scope. If it exceeds 8,192 characters, the panel tells you that only the prefix was searched. Text search works without embeddings. Up to five other active memories appear in search order. A result is a suggestion, with no automatic conflict assessment.

Open a linked revision or choose **Compare text**. The left side shows the starting revision with removals struck through. The right side underlines additions. For instance, compare Python 3.11 with Python 3.12 and check any conditions on the surrounding lines. Both IDs, kinds and revision numbers stay visible. Later edits leave the chosen revisions fixed. An unavailable revision requires a new selection. **Back to results** returns to the suggestions. Collapse **Find similar memories** to clear them without changing either memory.

## Automatic context and extraction

Recall hooks ask the Server for bounded PreparedContext. An `empty` result is valid when no relevant information is
available. Returned history does not override current instructions or live project state.

Use [Prepare standard context text](prepare-context-text.md) to choose Memory, Experience, Profile, and Topic Memory
sections, set their order and limits, and configure the total entry limit.

Capturing a prompt creates Source evidence. It does not guarantee Memory extraction. Enable a generation model and
Source processing through [model configuration](../get-started/configure-models.md); configure embeddings only
when [vector or hybrid search](configure-vector-search.md) is needed. Review the host's prompt-capture switch before
recording project input.

Topic Memory has separate processing and retrieval surfaces (`search_topic_memory` and `get_topic_memory` on MCP).
It is not enabled by a basic explicit Memory write; inspect the Topic Memory settings and enabled runtime capabilities
in [Configuration](../operate/configuration.md).

Use [Handoff](memory-and-handoff.md) to transfer the current task boundary, and [Sources](sources.md) to preserve raw evidence.
