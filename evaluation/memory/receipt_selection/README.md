# Receipt selection and context-byte share

This offline Python tool reads one or two JSONL files of saved preparation receipts and produces deterministic
Markdown and JSON reports showing repeated Atomic Memory selections, exact revision counts, rendered byte shares,
truncation counts, and two-window comparisons.

It uses only the Python standard library and requires no live database, network connection, model credentials, or
changes to recall behavior.

## Capture receipts

### From `POST /v1/context/prepare`

Enable `"include_receipt": true` in each prepare request from an authorized client, then project each successful JSON
response to one local JSONL row with `SCOPE_ID` set to the request Scope:

```bash
jq -c --arg scope "$SCOPE_ID" '
{scope_id: $scope, receipt: (.receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

Keep the captured file local and replace raw IDs with stable aliases before sharing any fixture. A missing receipt
(`"receipt": null`, for example when the Server omits a receipt due to evidence or 8192-byte size limits) is kept
distinct from a valid empty receipt (`"selected": []`).

### From an authorized diagnostics export

For a diagnostics JSONL export containing one record per line, project `.scope_id` and `.receipt_payload`:

```bash
jq -c '
{scope_id: .scope_id, receipt_payload: (.receipt_payload | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' diagnostics.jsonl > window-1.jsonl
```

Never publish raw diagnostics exports or full preparation responses.

### Reproduce the sanitized local-Server fixtures

`fixtures/window-1.jsonl` and `fixtures/window-2.jsonl` were captured from a disposable local SQLite PowerContext
Server using synthetic memories (no model credentials):

```bash
uv run python evaluation/memory/receipt_selection/capture_demo.py \
  --output-dir evaluation/memory/receipt_selection/fixtures
```

The capture script starts a temporary local Server on `127.0.0.1`, executes Window 1 (including a repeated question
with two distinct receipt IDs, a >2,000-byte entry that triggers real Server truncation, and a valid empty selection),
updates one memory to revision 2, forgets the oversized entry, adds a Window-2-only memory, executes Window 2, shuts
down the Server, and writes deterministically aliased fixtures.

## Run offline analysis

Run from the repository root (with no Server running):

```bash
# Single window (writes report.json and report.md)
uv run python -m evaluation.memory.receipt_selection \
  --window evaluation/memory/receipt_selection/fixtures/window-1.jsonl \
  --output /tmp/receipt-selection-single

# Two-window comparison (writes report.json and report.md)
uv run python -m evaluation.memory.receipt_selection \
  --window evaluation/memory/receipt_selection/fixtures/window-1.jsonl \
  --compare evaluation/memory/receipt_selection/fixtures/window-2.jsonl \
  --output /tmp/receipt-selection-compare

# Print Markdown or JSON directly to stdout
uv run python -m evaluation.memory.receipt_selection \
  --window evaluation/memory/receipt_selection/fixtures/window-1.jsonl \
  --compare evaluation/memory/receipt_selection/fixtures/window-2.jsonl \
  --format markdown
```

## Counting and safety rules

- **Atomic Memory only**: Only selections with `kind == "atomic-memory"` and `artifact.family == "atomic-memory"` are
  counted. Non-atomic selections (`topic-memory`, `experience`, `profile`, `code`) are ignored.
- **Empty selections vs. missing receipts**: A valid receipt with `selected: []` (or zero Atomic Memory selections)
  counts as a measured request. Missing receipts (`receipt: null` or `receipt_payload: null`) are counted separately
  and excluded from measured requests.
- **Grouping**: Entries are grouped by `(source_scope_id, artifact_id)`, then by exact `revision`. Matching artifact
  IDs from different source Scopes are never merged.
- **Deduplication and conflicts**: Identical repeated `receipt_id` rows within a window are deduplicated without
  inflating totals. Distinct `receipt_id` rows for the same question count separately. Conflicting duplicate
  `receipt_id` rows, mismatched request Scopes, and malformed lines fail closed with line numbers and sanitized
  diagnostics.
- **Byte share**: `total_rendered_bytes` sums `rendered_bytes` over included Atomic Memory selections once (never
  double-counting revision subtotals or using full prepared-context `used_bytes`/`content_bytes`). When the sum is
  zero, byte share is reported as `unavailable` (`null` in JSON).
- **Redaction**: Queries, memory bodies, prepared content, credentials, raw IDs, and digests are excluded from reports
  and error messages. All Scope and Artifact identities appear only as deterministic aliases (`scope-1`, `memory-1`,
  etc.).

## Measurement scope and limitations

This tool reports observed Atomic Memory selections and `rendered_bytes` from saved preparation receipts only. These
measurements cannot establish relevance, delivery to an agent, or actual token savings.

## Validation

```bash
uv run pytest tests/evaluation/test_receipt_selection.py -v
```
