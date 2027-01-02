# Atomic Memory receipt selection report

Analyze repeated Atomic Memory selections, exact revision breakdowns, rendered byte shares, and truncation counts offline from saved `POST /v1/context/prepare` receipts (with `include_receipt=true`) or projected authorized diagnostics records (`receipt_payload`).

No database connection, model credentials, running Server, or recall-behavior change is required for analysis.

## Capture receipt rows

For an authorized prepare client, enable `"include_receipt": true` and project only the fields needed for analysis before saving locally:

```sh
jq -c --arg scope "$SCOPE_ID" '
. as $row
| ($row.receipt // $row.context.receipt) as $receipt
| {scope_id: $scope, receipt: ($receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

For an authorized diagnostics export (one record per line), replace `$scope` with `.scope_id` and `$receipt` with `.receipt_payload`. Never commit raw diagnostics exports or full prepare responses. Keep missing receipts (`receipt: null`) distinct from valid empty selections (`selected: []`).

## Run offline analysis

```bash
# Single window (Markdown to stdout)
uv run python -m evaluation.memory.receipt_selection_report \
  evaluation/memory/receipt_selection_report/fixtures/window-1.jsonl

# Two windows with JSON and Markdown output files
uv run python -m evaluation.memory.receipt_selection_report \
  evaluation/memory/receipt_selection_report/fixtures/window-1.jsonl \
  evaluation/memory/receipt_selection_report/fixtures/window-2.jsonl \
  --json-out /tmp/receipt-report.json \
  --markdown-out /tmp/receipt-report.md
```

## Regenerate synthetic local-Server fixtures

`capture_demo.py` launches a disposable loopback SQLite Server on an ephemeral port with synthetic Atomic Memories (no external model credentials), captures two windows (including a repeated question with distinct receipt IDs, a valid empty selection, and a revision 1 → revision 2 change), writes aliased fixtures, and stops the Server:

```bash
uv run python -m evaluation.memory.receipt_selection_report.capture_demo
```

## Output guarantees and limitations

- Only `atomic-memory` selections are measured; `rendered_bytes` is summed once over included selections (never adding revision subtotals again or using full prepared-context size).
- Identical repeated `receipt_id` rows are deduplicated; conflicting duplicates, mismatched request Scopes, and malformed rows fail with line numbers without echoing raw content or raw IDs.
- Matching `artifact_id` values from different source Scopes are never merged.
- Reports and errors omit queries, memory bodies, prepared content, credentials, raw IDs, and digests.
- **Limitations:** These measurements report observed selections and rendered UTF-8 bytes only. They cannot establish recall relevance, delivery to an agent, or actual token savings.
