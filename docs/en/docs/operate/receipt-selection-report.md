---
title: Analyze receipt selection frequency and byte share
description: Run offline Markdown and JSON reports from saved prepare receipts to inspect repeated Atomic Memory selections, revision shares, truncations, and two-window changes.
---

# Analyze receipt selection frequency and byte share

After adjusting recall settings or revising frequently recalled notes, operators can inspect saved preparation
receipts offline to see which Atomic Memory entries appear most often, which exact revisions consume the largest share
of rendered bytes, and how often selections are truncated.

The offline analyzer lives under `evaluation/memory/receipt_selection/` in the repository. It uses only the Python
standard library and requires no live database, network connection, model credentials, or recall behavior changes.

## Save preparation receipts locally

Each JSONL line represents one preparation request. The outer `scope_id` records the request Scope (required even when
no items are selected), and each selected item's `artifact_address.scope_id` identifies the source Scope.

### Project responses from `POST /v1/context/prepare`

Enable `"include_receipt": true` in your prepare requests (see [Prepare standard context text](../workflows/prepare-context-text.md)).
Pipe each successful JSON response through `jq` with `SCOPE_ID` set to the request Scope so only the fields required
by the analyzer are written locally:

```bash
jq -c --arg scope "$SCOPE_ID" '
{scope_id: $scope, receipt: (.receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

Keep the resulting JSONL file local, and replace raw Scope, Receipt, and Artifact IDs with stable aliases before
sharing any fixture.

### Project an authorized diagnostics export

When starting from an authorized diagnostics JSONL export (one record per line), project `.scope_id` and
`.receipt_payload` instead:

```bash
jq -c '
{scope_id: .scope_id, receipt_payload: (.receipt_payload | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' diagnostics.jsonl > window-1.jsonl
```

Never publish raw diagnostics exports or complete preparation responses.

## Run the offline report

Run from the repository root with no Server or database connection required:

```bash
# Single window
uv run python -m evaluation.memory.receipt_selection \
  --window window-1.jsonl \
  --output /tmp/receipt-selection-single

# Compare two windows for the same request Scope
uv run python -m evaluation.memory.receipt_selection \
  --window window-1.jsonl \
  --compare window-2.jsonl \
  --output /tmp/receipt-selection-compare
```

Use `--json-out PATH` or `--markdown-out PATH` to write individual files, or omit output file flags and pass
`--format markdown` or `--format json` to print directly to stdout. Custom window labels can be set with
`--window-label` and `--compare-label`.

### Reproduce with the sanitized local-Server fixtures

The repository includes sanitized two-window fixtures under `evaluation/memory/receipt_selection/fixtures/` captured
from a disposable local SQLite Server on synthetic memories:

```bash
# Replay the committed sanitized fixtures offline
uv run python -m evaluation.memory.receipt_selection \
  --window evaluation/memory/receipt_selection/fixtures/window-1.jsonl \
  --compare evaluation/memory/receipt_selection/fixtures/window-2.jsonl \
  --output /tmp/receipt-selection-demo

# Regenerate the sanitized fixtures from a disposable local Server
uv run python evaluation/memory/receipt_selection/capture_demo.py \
  --output-dir /tmp/receipt-selection-capture
```

## Counting, comparison, and validation rules

| Rule | Behavior |
| --- | --- |
| Family filter | Reads only `atomic-memory` selections (`kind == "atomic-memory"` and `artifact.family == "atomic-memory"`). Other families (`topic-memory`, `experience`, `profile`, `code`) are ignored. |
| Empty vs. missing receipt | A valid receipt with `selected: []` (or zero Atomic Memory selections) counts as a measured request. A missing receipt (`receipt: null` or `receipt_payload: null`) is reported separately and excluded from measured requests. |
| Grouping | Groups by `(source_scope_id, artifact_id)`, then by exact `revision`. Matching Artifact IDs from different source Scopes are never merged. |
| Per-entry metrics | Tracks selection count, distinct request count, rendered bytes, and truncated selection count separately at both memory and exact-revision levels. |
| Deduplication and conflicts | Identical repeated `receipt_id` rows within a window do not inflate totals. Distinct `receipt_id` rows for the same question count separately. Conflicting duplicate `receipt_id` rows are rejected with line numbers. |
| Rankings and byte share | Reports the top ten memories by selection count and by byte share for each window. Sums `rendered_bytes` over included Atomic Memory selections once (never adding revision subtotals again or using full prepared-context size). Reports share as `unavailable` (`null` in JSON) when the sum is zero. |
| Two-window comparison | Compares two windows for the same request Scope using consistent aliases, reporting absolute byte deltas, percentage-point (`pp`) share deltas, exact revision changes, and entries present in only one window. Rejects mismatched request Scopes. |
| Malformed rows | Identifies malformed JSONL lines by line number and exits non-zero without echoing row contents. |

## Privacy and measurement limitations

- **No sensitive content in outputs or errors**: Queries, memory bodies, prepared content, credentials, raw IDs, and
  digests are excluded from both JSON and Markdown reports and from validation error messages. Scopes and memories are
  shown only as deterministic aliases (`scope-1`, `memory-1`, and so on).
- **Observed selections and bytes only**: This report measures observed Atomic Memory selections and `rendered_bytes`
  from saved preparation receipts. It cannot establish relevance, delivery to an agent, or actual token savings.
