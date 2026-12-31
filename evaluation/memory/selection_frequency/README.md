# Atomic Memory Selection Frequency Evaluation

Offline Python analyzer that reads one or two JSONL files of `POST /v1/context/prepare` receipts (`receipt.selected`)
or projected diagnostics exports (`receipt_payload.selected`) and reports repeated Atomic Memory selections,
exact revision breakdowns, truncation counts, and rendered-byte shares in Markdown and JSON.

No live database, Server connection, or model credentials are required to run the analyzer.

## Capturing JSONL receipts

Enable `"include_receipt": true` on `POST /v1/context/prepare` requests and project only the fields required by the
analyzer:

```bash
jq -c --arg scope "$SCOPE_ID" '
{scope_id: $scope, receipt: (.receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

For an authorized diagnostics export (one JSON record per line), project `.scope_id` and `.receipt_payload`:

```bash
jq -c '
{scope_id, receipt_payload: (.receipt_payload | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' diagnostics.jsonl > window-1.jsonl
```

Keep raw diagnostics and full preparation responses local. Replace raw IDs with stable aliases before sharing fixtures.

## Running the analyzer

Single window (Markdown):

```bash
uv run python evaluation/memory/selection_frequency/run.py \
  evaluation/memory/selection_frequency/fixtures/window-1.jsonl
```

Two-window comparison (Markdown and JSON):

```bash
uv run python evaluation/memory/selection_frequency/run.py \
  evaluation/memory/selection_frequency/fixtures/window-1.jsonl \
  evaluation/memory/selection_frequency/fixtures/window-2.jsonl

uv run python evaluation/memory/selection_frequency/run.py \
  evaluation/memory/selection_frequency/fixtures/window-1.jsonl \
  evaluation/memory/selection_frequency/fixtures/window-2.jsonl \
  --json
```

Write both `report.md` and `report.json` to a directory:

```bash
uv run python evaluation/memory/selection_frequency/run.py \
  evaluation/memory/selection_frequency/fixtures/window-1.jsonl \
  evaluation/memory/selection_frequency/fixtures/window-2.jsonl \
  --output-dir .powercontext/selection-frequency-report
```

## Bundled fixtures

`fixtures/window-1.jsonl` and `fixtures/window-2.jsonl` are sanitized projections derived from an actual local
PowerContext Server run (SQLite) on synthetic Atomic Memories. They include a repeated question across distinct
receipts, a revision update (`revision: 1` -> `revision: 2`), and valid empty selections (`selected: []`).

## Measurement boundaries

These measurements report observed server-side Atomic Memory selections and rendered bytes only.
They cannot establish relevance, delivery to an agent, or actual token savings.
