---
title: Prepare standard context text
description: Choose Memory, Experience, Profile, and Topic Memory sections, order, limits, and visible metadata for prepared context.
---

# Prepare standard context text

Add `assembly` to `POST /v1/context/prepare` to receive Markdown organized by Artifact family. You can select Memory,
approved Experience, committed Profile snapshots, and Topic Memory, arrange their sections, set entry limits, and display retrieval
rank and confidence status.
Use an existing Scope that you can read; reading referenced Scopes also requires permission.

## Preview in the Dashboard

With the Dashboard enabled, sign in and choose **Observation → Context preview** for the current Scope.
Enter a non-blank question of at most 8,192 Unicode characters, select at least one family, and choose an integer
budget from 512 to 32,768 UTF-8 bytes. The form starts with Atomic Memory only, up to two Memory items, and 4,096 bytes.
Each selected family has its own limit: 1–8 items for Memory, Profile and Topic Memory, and 1–2 for Experience; other
newly selected families start at one. These are preview-form choices, not changes to Server defaults.

The fixed request order is Atomic Memory (`memory`), Experience (`experience`), Profile (`profile`), then Topic Memory
(`topic-memory`). Section limits cap output entries, not retrieval work, model calls or fees. Profile reads committed
snapshots; it does not generate a profile. When the built-in Runtime exposes its assembly limit, the page shows the
sum of selected limits and the deployment limit (`context_assembly_max_entries`). If the sum exceeds that limit,
validation warns before submission; use the explicit **Fit to deployment limit** button to reduce later families in
the fixed order, unchecking later families only when needed. If the sum is below the limit, **Fill in order**
increases earlier families in the fixed order until the total reaches the limit or every selected family reaches its
cap. Both buttons only update the visible family choices and limits; they send no request, are never replaced by a
silent server rewrite, and submission sends the exact limits shown without automatic retry. When the built-in Runtime
exposes an assembly limit below two, the form defaults Memory to one item. If the page cannot read the deployment
limit (for example, an embedded injected mount), fill and fit are unavailable; an over-limit request is still rejected
by the Server with an error.

Click **Prepare preview** to run one preparation. Opening the page, editing fields and choosing the 4,096- or 512-byte
shortcut do not prepare context. Preparation may perform retrieval, incur model usage and create diagnostic records.
It does not generate an answer, deliver context to a session or change defaults. Requests use the Dashboard sign-in
session; credentials do not belong in page scripts.

The result shows the returned text as plain text, its actual UTF-8 byte count and the submitted budget. Copying
reproduces only the original text, preserving whitespace and line endings. Clipboard failures are reported.
A valid receipt shows each selected item's source Scope, Artifact ID, exact revision, rendered bytes and truncation
status, plus omission groups with their reported reasons and counts. When the Dashboard has a reader page for a
selected family, the source links directly to that exact revision and preserves the preview page's language, period
and explicit theme. A missing or invalid receipt leaves valid text
readable and copyable; omission details remain unknown.

An empty response means **No context was returned**. Receipt reasons such as `no_fitting_truncation` can explain a
budget omission. `not_retrieved` says that the family supplied no candidates in that preparation; it does not count
missing database records or prove a successful zero-hit search. Do not add omission counts together as a total of
unique memories. Without a valid receipt, the cause remains unknown. Denied access and service failure are shown
separately from a successful empty response.

### Editing, navigation and recovery

The page retains one latest successful result with its Scope, question, families, entry limits and budget. Editing
marks it stale; copying an earlier result still copies only its original text. A new successful result replaces it.
A failed request leaves the previous result visible with its own parameters and a separate failure notice.

You may edit during preparation, but cannot submit again until that request finishes or you click **Stop waiting**.
Stopping ends this page's wait, ignores the stopped request's late responses and keeps the previous successful result.
It does not confirm cancellation or completion in the background and sends no retry. Submitting again is a new request
and may incur usage again. Editing invalidates both its
success and error responses, even if you subsequently restore the original inputs. Switching Scope clears inputs,
results and errors immediately. Late responses cannot repopulate the view. Back and Forward history restores cancel
earlier workspace requests, and superseded restores cannot replace the latest Scope or clear its draft. If Scope
navigation fails or is cancelled and the original page remains, its selector returns to the original Scope and
the address bar returns to the original page before submission becomes available after any pending preparation
finishes; recovery never prepares automatically. Leaving and returning clears old results and form inputs and
invalidates earlier requests, including when the browser restores the same page instance from bfcache.

The Dashboard applies a 20-second deadline to its internal API call; the browser-side `fetch` has no separate timeout,
so this is not an absolute limit on the complete browser wait. A timeout or lost response cannot establish whether
preparation completed in the background. There is no automatic retry; submitting again is a new request and may incur
usage again.
Duplicate-submit protection applies to the current waiting page, not across tabs or navigation. Questions and results
stay in page memory rather than the URL or browser local storage. The Server may retain ordinary preparation diagnostics.

In-process Dashboard API forwarding shares the outer HTTP admission slot while still running full HTTP body limits,
authentication, authorization and the 20-second internal call deadline. A single-concurrency limit
(`max_concurrent_requests=1`) can therefore serve a signed-in preview request without rejecting its inner preparation
call for a second slot. Other
dynamic requests still follow the same limit. GET/HEAD requests for packaged `/dashboard/static/` assets use no
business admission slot, allowing concurrent script and stylesheet loading even with this limit; body limits remain
in force. Plugin routes are not exempt.

### Reproduce the budget comparison

1. Use an isolated Scope containing two Atomic Memories: a short release step such as
   `Project release: run make test before publishing a signed tag`, and a longer rollback convention such as
   `Project rollback: restore the last stable release, verify database compatibility and check service metrics`,
   extended with the actual rollback steps for the example. Keep the records unchanged during the comparison.
2. With access control enabled, sign in through the Dashboard and select that Scope. Enter
   `How do we release this project?`, select Atomic Memory only and keep its limit at two.
3. Submit with 4,096 bytes. Record the returned text, byte count and exact revisions. Verify that copying reproduces
   the returned string, including leading/trailing whitespace and newlines.
4. Choose 512 bytes. Observe the old result marked stale without a preparation request, then submit explicitly.
   Record actual truncation, whole-item omissions or an empty result and receipt reasons; no particular truncation
   pattern is required. The preparations are independent: data or retrieval can change too, so this comparison alone
   does not prove the budget was the only cause.
5. Separately use a clearly labelled simulated response with valid text and no receipt. Verify that text remains
   copyable and the page invents no omission details. Mark this as simulation rather than real-Service evidence.

Screenshots or a recording should distinguish real Server/browser comparison from simulated missing-receipt and failure
cases. SQLite checks do not establish OceanBase behavior; local retrieval does not establish real-model or host acceptance.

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
