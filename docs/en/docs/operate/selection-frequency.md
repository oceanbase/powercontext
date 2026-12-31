---
title: Analyze repeated memory selections
description: Measure repeated Atomic Memory selections, revision breakdowns, and rendered-byte shares offline from preparation receipts.
---

# Analyze repeated memory selections

After adjusting recall settings, you can measure whether the same Atomic Memories appear across most
`POST /v1/context/prepare` requests, which revisions consume the largest share of rendered bytes, and how often
selections are truncated.

The offline analyzer under `evaluation/memory/selection_frequency/` reads one or two JSONL files (one per observation
window) without a live database, Server connection, or model credentials.

## Save preparation receipts

Enable `"include_receipt": true` when calling `POST /v1/context/prepare`. Pipe each successful JSON response through
`jq` to keep only the outer request Scope, receipt ID, and Atomic Memory selection metadata:

```bash
jq -c --arg scope "$SCOPE_ID" '
{scope_id: $scope, receipt: (.receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

If you start from an authorized diagnostics export (one JSON record per line), project `scope_id` and
`receipt_payload` instead:

```bash
jq -c '
{scope_id, receipt_payload: (.receipt_payload | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' diagnostics.jsonl > window-1.jsonl
```

Never publish raw diagnostics or full preparation responses. A missing receipt (`"receipt": null`) can occur due to
Server evidence or size limits; keep it distinct from a valid empty selection (`"selected": []`).

## Run the offline report

Analyze a single window as Markdown:

```bash
uv run python evaluation/memory/selection_frequency/run.py window-1.jsonl
```

Compare two observation windows for the same request Scope in Markdown or JSON:

```bash
uv run python evaluation/memory/selection_frequency/run.py window-1.jsonl window-2.jsonl
uv run python evaluation/memory/selection_frequency/run.py window-1.jsonl window-2.jsonl --json
```

Write both `report.md` and `report.json` to a directory:

```bash
uv run python evaluation/memory/selection_frequency/run.py \
  window-1.jsonl window-2.jsonl \
  --output-dir .powercontext/selection-frequency-report
```

You can also run the bundled sanitized fixtures directly:

```bash
uv run python evaluation/memory/selection_frequency/run.py \
  evaluation/memory/selection_frequency/fixtures/window-1.jsonl \
  evaluation/memory/selection_frequency/fixtures/window-2.jsonl
```

## Counting and safety rules

- **Atomic Memory only**: Non-`atomic-memory` selections are ignored. A valid empty selection (`selected: []`) still
  counts as a measured request.
- **Missing receipts**: Rows with `receipt: null` or `receipt_payload: null` are counted separately and excluded from
  measured requests.
- **Deduplication and validation**: Identical duplicate `receipt_id` rows within a window are deduplicated without
  inflating totals. Conflicting duplicates and malformed rows fail with line numbers and never echo raw row contents
  or IDs.
- **Grouping and byte share**: Entries are grouped by `(source_scope_id, artifact_id)` and then by exact `revision`.
  Matching artifact IDs from different source Scopes are never merged. Total `rendered_bytes` is summed once across
  included Atomic Memory selections; when that sum is zero, byte share is reported as `unavailable`.
- **Aliasing and redaction**: All Scope IDs and Artifact IDs are replaced with consistent aliases (`scope-1`,
  `memory-1`, ...) across compared windows. Queries, memory bodies, prepared content, credentials, raw IDs, and digests
  are excluded from reports and errors.

## Measurement boundaries

These measurements report observed server-side Atomic Memory selections and rendered bytes only.
They cannot establish relevance, delivery to an agent, or actual token savings.
