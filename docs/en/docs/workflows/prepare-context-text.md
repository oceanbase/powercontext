---
title: Prepare standard context text
description: Choose Memory, Experience, Profile, and Topic Memory sections, order, limits, and visible metadata for prepared context.
---

# Prepare standard context text

Add `assembly` to `POST /v1/context/prepare` to receive Markdown organized by Artifact family. You can select Memory,
approved Experience, committed Profile snapshots, and Topic Memory, arrange their sections, set entry limits, and display retrieval
rank and confidence status.
Use an existing Scope that you can read; reading referenced Scopes also requires permission.

## Select and order sections

Save this request as `prepare.json`, replacing `scope_id` with your Scope ID:

```json
{
  "scope_id": "project:demo",
  "query": "How should we fix a client mismatch after an OpenAPI change?",
  "max_bytes": 8000,
  "assembly": {
    "format": "markdown",
    "sections": [
      {"family": "experience", "limit": 2},
      {"family": "memory", "limit": 5}
    ],
    "show": ["confidence", "recall_rank"]
  }
}
```

Export the actual text from an unauthenticated local Server. Write the response to a temporary file first and replace
the destination only after both the HTTP request and response validation succeed. This preserves an existing
`context.md` when the request fails:

```bash
set -euo pipefail
tmp_context="$(mktemp "${TMPDIR:-/tmp}/powercontext-context.XXXXXX")"
trap 'rm -f "$tmp_context"' EXIT
curl --fail-with-body -sS http://127.0.0.1:8000/v1/context/prepare \
  -H 'Content-Type: application/json' --data-binary @prepare.json \
  | jq -er 'if .status == "empty" then "" elif .status == "ready" and (.content | type) == "string" then .content else error("unexpected prepare response") end' \
  > "$tmp_context"
mv "$tmp_context" context.md
```

Authenticated Servers require the same Authorization header as other API calls. The HTTP envelope carries
`schema`, `status`, `content` and `content_bytes`. Write or inject `content` directly. It is already the final
text, including the historical-evidence notice, section headings, literal bodies, exact citations, and
truncation flags. An empty result has `status: "empty"`, `content: null`, and `content_bytes: 0`. HTTP 4xx/5xx
responses or invalid response shapes leave the previous file untouched and return a non-zero exit code.

For diagnostics, set `"include_receipt": true`. A successful receipt adds `receipt` beside the four
injection fields. It identifies selected exact Artifact revisions and code line ranges in injection order,
summarizes retrieval modes, rerank configuration, omissions and stage timings, and hashes the normalized
query and final UTF-8 content. For example, `receipt.retrieval.searches` distinguishes ordinary `fts`
from `fts` after `inference_timeout` or `inference_unavailable`, which also covers a query that is too
long for the Embedding model; `receipt.omitted` distinguishes a zero-hit search from an item dropped by
the byte budget. An empty context has `content_digest: null`.
The receipt never contains the query or evidence bodies. It is an ephemeral diagnostic, not model
input or a durable read key: inspect selected revisions through the existing authorized exact-read
APIs. If assembly cannot provide complete evidence or exceeds 8192 serialized UTF-8 bytes, the
response still delivers the original context without `receipt` and records a content-free diagnostic.
Omitting `include_receipt`, setting it to `false`, or sending `null` keeps the four-field response
that official host validators expect; automatic host recall never requests the receipt.

### Analyze repeated memory selections offline

To summarize which Atomic Memories appear repeatedly across requests and what share of included Atomic Memory
`rendered_bytes` they occupy, save one JSONL row per request from `POST /v1/context/prepare` (`"include_receipt": true`)
or from an authorized prepare-diagnostics export (`receipt_payload`), then run the offline report tool under
`evaluation/memory/receipt_selection_report/`.

Project a `POST /v1/context/prepare` response to one content-free JSONL row with `jq`:

```bash
SCOPE_ID="project:demo"
curl --fail-with-body -sS http://127.0.0.1:8000/v1/context/prepare \
  -H 'Content-Type: application/json' --data-binary @prepare.json \
  | jq -c --arg scope_id "$SCOPE_ID" '{
      scope_id: $scope_id,
      receipt: (
        if .receipt == null then null
        else {
          receipt_id: .receipt.receipt_id,
          selected: [
            .receipt.selected[]
            | select(.kind == "atomic-memory")
            | {kind, artifact_address, rendered_bytes, truncated}
          ]
        }
        end
      )
    }' >> window1.jsonl
```

For an authorized prepare-diagnostics JSONL export (`scope_id` and `receipt_payload`), project each row with:

```bash
jq -c '{
  scope_id,
  receipt_payload: (
    if .receipt_payload == null then null
    else {
      receipt_id: .receipt_payload.receipt_id,
      selected: [
        .receipt_payload.selected[]
        | select(.kind == "atomic-memory")
        | {kind, artifact_address, rendered_bytes, truncated}
      ]
    }
    end
  )
}' diagnostics.jsonl > window1.jsonl
```

Run the offline report for one or two observation windows of the same request Scope (no live Server, database, or
model credentials required):

```bash
uv run --locked python -m evaluation.memory.receipt_selection_report \
  --window1 window1.jsonl \
  --window2 window2.jsonl \
  --output .powercontext/receipt-selection-report
```

The report counts `kind == "atomic-memory"` selections only, excludes missing-receipt rows (`receipt: null` or
`receipt_payload: null`) from measured requests while reporting them separately, counts valid `selected: []` receipts as
measured requests, deduplicates identical `receipt_id` entries, rejects conflicting duplicates or malformed rows by
1-based line number, and replaces raw Scope and Artifact identifiers with deterministic aliases (`S1`, `M1`, ...).
Queries, memory bodies, prepared content, credentials, raw IDs, and digests are excluded from outputs and errors.
Observed selections and byte shares cannot establish memory relevance, delivery to an agent, or actual token savings.

## Interpret citations during concurrent writes

Atomic Memory and Topic Memory read independent snapshots within a single `prepare` call. If writes commit
between the reads, the evidence can reflect different points in time. For example, Topic Memory reads
revision 1 of a rollback policy. A writer then publishes revision 2 and records an Atomic Memory stating
that the new policy is in effect. If Atomic Memory reads after those commits, the same context can include
both the new fact and revision 1 of the policy.

When recall expands across rounds and admits several revisions of the same Topic Memory or Experience
in one Scope, only the highest admitted revision competes for context space. Its text and citation stay
together. This rule cannot recover a revision that no round retrieved. Explicit reads of a historical
revision still return the requested version.

Each citation identifies the revision used for that item's text. Revision numbers from different Artifacts
do not establish chronology. If the evidence conflicts, use the citations to inspect the original text.
If an action depends on the current policy, read its latest published revision before acting.

## Migrate from `explain` and `reason`

This is a breaking change for callers upgrading from PowerContext 1.4.1: `explain` is no longer accepted in
prepare requests, and the top-level `reason` response field has been removed. A request that still sends
`explain` receives HTTP 422 (`invalid_request`). Replace `"explain": true` with `"include_receipt": true`, then
read each search's fallback from `receipt.retrieval.searches[]`, together with its `family`, `round`, `mode`,
and `fallback_reason`. Check that `receipt` is present before reading it: Receipt construction can fail open or
exceed its 8192-byte limit, in which case the original prepared context is returned without a Receipt.

The equivalent Python request uses the shared Client:

```python
import asyncio
import json
from pathlib import Path

from powercontext.client import PowerContextClient
from powercontext.http import PrepareContextRequest

async def export_context() -> None:
    request = PrepareContextRequest.model_validate(json.loads(Path("prepare.json").read_text(encoding="utf-8")))
    async with PowerContextClient("http://127.0.0.1:8000") as client:
        prepared = await client.prepare_context(request)
    Path("context.md").write_text(prepared.content or "", encoding="utf-8")

asyncio.run(export_context())
```

## Choose the output policy

| Setting | Behavior |
| --- | --- |
| Omit `assembly` | Preserve legacy output and selection. |
| `"assembly": {}` | Markdown, Memory up to 6 entries followed by Experience up to 2, no optional metadata. |
| `"assembly": {"sections": []}` | Return an empty result after request and current-Scope checks; perform no candidate recall. |
| One `memory` section | Recall only Memory; its limit is 1–8. |
| One `experience` section | Recall only approved Experience; its limit is 1–2. |
| One `profile` section | Read the latest committed Profile snapshot from each selected Scope; its limit is 1–8. |
| One `topic-memory` section | Search Topic Memory in the current Scope; its limit is 1–8. |
| Two to four sections | Their order controls both presentation and byte-budget priority. Limits must total at most the configured `context_assembly_max_entries` (default 8). |
| `show: ["recall_rank"]` | Display each entry's position in its family's deduplicated candidate list. |
| `show: ["confidence"]` | Display `unknown (not assessed)`; no numerical confidence has been assessed. |

Default prepare requests without `assembly` also recall Topic Memory from the current Scope when available.
With explicit `assembly`, select `topic-memory` to include it. `assembly: {}` still selects only Memory and Experience.

Topic recall skips query Embedding when the Scope has no current Topics. During context preparation, Topic recall
reuses the Memory query vector when both use the same embedding model and the query fits Topic search (64 distinct
terms and 8,192 characters); otherwise it embeds its own query. That attempt waits only for what Memory recall left of
the preparation's `recall_embedding_timeout_seconds` budget (500 ms by default), so a second embedding round trip has
to fit in the same budget, and falls back to FTS when the budget runs out. The same prepare request reuses that
FTS choice in recall-gate expansion rounds; a subsequent request can try Embedding again. A slow optional provider does not
hold up already retrieved Memory. Direct Topic search keeps the configured provider timeout.

Entries retain retrieval order within a family. Existing Memory reranking remains authoritative. Rank can have gaps
when an earlier entry cannot fit. An excluded family is not recalled. Duplicate families, invalid limits, unsupported
fields such as `sort_by` or `min_confidence`, and explicit `assembly: null` return HTTP 422.

`max_bytes` is the UTF-8 budget for the complete server text: 512–32768, default 8000. Each body is capped at 2000
bytes. When space is insufficient, the Server shortens a body or skips it while retaining complete citations and
boundaries. It may return fewer entries than requested. Hosts must validate the envelope and budget and preserve
the returned text; they must not trim it again. Hosts may add their own notice outside it.

## Configure the combined entry limit

Set the Server environment variable and restart the Server to allow a larger combined selection:

```dotenv
POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES=16
```

The value must be a positive integer and defaults to 8. Embedded runtimes can set
`BuiltinConfig(runtime=RuntimeConfig(context_assembly_max_entries=16))`.
The receiving Runtime validates the sum before recall; exceeding its configured limit returns HTTP 422.
Each section still allows 1–8 entries, except Experience at 1–2, so the four families can request at most
26 entries combined. This setting does not expand per-family recall pools or the byte budget.
When lowering it below 8, provide explicit section limits whose sum fits: `assembly: {}` still requests
Memory 6 plus Experience 2 and is rejected if that total exceeds the policy. `sections: []` remains valid.
Requests that omit `assembly` retain the legacy selection and eight-entry cap.

## Include Profile snapshots

Select Profile explicitly to put the current Scope's preferences before task memories:

```json
{
  "sections": [
    {"family": "profile", "limit": 1},
    {"family": "memory", "limit": 6}
  ]
}
```

Use this object as `assembly` or as a plugin's context assembly setting. Profile is excluded when `assembly` is
omitted or `{}`. Each Profile item is one complete Scope snapshot before the usual body and total-byte limits
are applied. `limit` counts snapshots, not individual preferences. A missing snapshot contributes no item;
`limit: 1` selects the first available snapshot in current-Scope then direct-Context-Reference order.

The Server reads the latest committed `family=profile, artifact_id=profile` revision in each selected Scope.
It does not generate a new Profile, search it using `query`, or include pending/rejected Candidates. It does not
traverse indirect references or subject bindings. Every referenced Scope requires read permission. Revision
citations remain exact after replacements, and a truncated snapshot is marked `Truncated: yes`.
`recall_rank` is its position in the Profile candidate list, not a relevance or confidence score.

## Combine Topic Memory and Profile

Use the following `assembly` to place preferences before relevant topics and other evidence:

```json
{
  "sections": [
    {"family": "profile", "limit": 1},
    {"family": "topic-memory", "limit": 2},
    {"family": "memory", "limit": 3},
    {"family": "experience", "limit": 2}
  ]
}
```

Topic Memory uses the existing query-based search in the current Scope. It does not search Context References
or generate new topics during prepare. Each item contains its title, summary, and optional matching snippet,
with the Scope and exact Artifact revision. The full detail remains available through `POST /v1/topic-memory/get`
using that citation. Retrieval order, section limits, optional metadata, and the shared UTF-8 budget apply.

## Enable automatic plugin recall

For Codex, set the JSON object before starting a new session:

```bash
export POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY='{"sections":[{"family":"experience","limit":2},{"family":"memory","limit":5}],"show":["confidence","recall_rank"]}'
codex
```

The same request object is available through these integration settings:

| Integration | Setting |
| --- | --- |
| Codex | `POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY` |
| Claude Code | `POWERCONTEXT_CLAUDE_CONTEXT_ASSEMBLY` |
| WorkBuddy | `POWERCONTEXT_WORKBUDDY_CONTEXT_ASSEMBLY` |
| DeepSeek Harness | `POWERCONTEXT_DSH_CONTEXT_ASSEMBLY` or plugin `contextAssembly` |
| OpenCode | `POWERCONTEXT_OPENCODE_CONTEXT_ASSEMBLY` |
| Pi | `POWERCONTEXT_PI_CONTEXT_ASSEMBLY` |
| Hermes | `POWERCONTEXT_HERMES_CONTEXT_ASSEMBLY` or provider `context_assembly` |
| LangChain | `POWERCONTEXT_LANGCHAIN_CONTEXT_ASSEMBLY` or settings `context_assembly` |
| LangGraph | `POWERCONTEXT_LANGGRAPH_CONTEXT_ASSEMBLY` or settings `context_assembly` |
| Pydantic AI | `POWERCONTEXT_PYDANTIC_AI_CONTEXT_ASSEMBLY` or settings `context_assembly` |
| Bub | `POWERCONTEXT_BUB_CONTEXT_ASSEMBLY` or settings `context_assembly` |
| OpenClaw | `plugins.entries.memory-powercontext.config.contextAssembly` as an object |

Environment values are JSON strings; object settings take the equivalent object. Remove the setting to return to
legacy output. Upgrade the Server and relevant integration before enabling it. Older Servers reject `assembly`;
plugins report the failure through their existing diagnostics and do not retry with a broader selection.

The LangChain, LangGraph, and Pydantic AI adapters can use `powercontext==0.2.0` for legacy recall when
`context_assembly` is unset. Enabling it requires a core Client and Server that support text assembly; an older
Client raises a settings validation error. From a checkout containing this feature, install the core and the adapter
together, choosing the adapter directory you use:

```bash
uv pip install ".[client]" ./integrations/langchain
uv pip install ".[client]" ./integrations/langgraph
uv pip install ".[client]" ./integrations/pydantic-ai
```

Hermes applies the configured assembly to automatic recall, the `powercontext_prepare_context` tool, and
`/pc call prepare_context`. Explicit request values override the configured defaults.

LangGraph and Hermes include assembly settings and the byte budget in cache identity. Changing the policy cannot
reuse a prepared result from a different selection or budget. The feature adds no database table or HTTP endpoint.
