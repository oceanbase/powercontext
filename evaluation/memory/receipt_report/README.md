# Atomic Memory selections in preparation receipts

[中文说明](README.zh.md)

Run from the repository root. Keep live collection separate from offline analysis. The checked-in
`fixtures/window-*.jsonl` files were projected from a real local PowerContext Server running in-process
through ASGI with a temporary SQLite database, synthetic facts, no model and no external clients.
The collector asks the same question twice, then requests an empty match. It replaces the fact with
an ETag check before the second window. It copies only selected measures and replaces all identifiers
with consistent example aliases. Write to a fresh directory.

```bash
suite=evaluation/memory/receipt_report
uv run --locked python "$suite/collect_example.py" .powercontext/receipt-example
# The Server has stopped. Both commands below use only the Python standard library.
python "$suite/report.py" "$suite/fixtures/window-1.jsonl"
python "$suite/report.py" .powercontext/receipt-example/window-{1,2}.jsonl --json
```

With an authorized client, set `include_receipt=true` on each `POST /v1/context/prepare` request.
Set `SCOPE_ID` to the corresponding request Scope. Pipe each successful JSON response through this filter
once, writing a different local file per window. Keep these files private. An authorized diagnostics
projection can instead supply `scope_id` and `receipt_payload` in the same shape.

```bash
jq -c --arg scope "$SCOPE_ID" '
  {scope_id: $scope, receipt: (.receipt | if . == null then null else
    {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
      {kind, artifact_address, rendered_bytes, truncated}]}
  end)}' >> window-1.jsonl
```

Each nonempty file covers one request Scope. The report counts a valid empty selection as a request.
Missing receipts are counted separately. Per window, identical receipt IDs with identical ordered Atomic
Memory selections count once. Conflicting projections or malformed rows stop the report with a line number.
Distinct receipts count separately even if their query was identical.

The two rankings list up to ten memories by selection count and byte share, breaking ties by alias.
Source Scope and artifact ID together define one memory. Each report assigns local aliases across both
windows. Revision rows break down their parent and do not add to the denominator. Percentages use the sum of
Atomic Memory `rendered_bytes`. Zero bytes makes shares and percentage-point changes unavailable.
Changes subtract the first window from the second, treating an absent entry as zero bytes. These observations
cannot establish relevance, delivery to an agent or token savings.
