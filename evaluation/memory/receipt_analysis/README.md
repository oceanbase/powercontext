# Repeated Atomic Memory selections

[中文](README.zh.md)

Which memories keep appearing, which revisions occupy the most bytes, and how often are they truncated?
Analyze one window or compare two windows of saved [prepare receipts](../../../docs/en/docs/workflows/prepare-context-text.md).
The report uses the Python 3.11+ standard library. It needs no Server, database, network or model credentials.

## Run offline

From the repository root, try the sanitized [first](fixtures/before.jsonl) and [second](fixtures/after.jsonl) windows.

```bash
suite=evaluation/memory/receipt_analysis
python3 "$suite/report.py" "$suite/fixtures/before.jsonl" --output .artifacts/one
python3 "$suite/report.py" "$suite/fixtures/before.jsonl" "$suite/fixtures/after.jsonl" --output .artifacts/both
```

Each command writes `report.md` and `report.json` under `--output`, replacing existing reports after validation.
Malformed rows and conflicting receipts stop the run with a nonzero status, window number and one-based line number.

| Observed in the local Server fixtures | Window 1 | Window 2 |
| --- | ---: | ---: |
| Measured requests, including one empty result in each | 4 | 3 |
| Atomic Memory selections | 4 | 2 |
| Rendered bytes | 1,571 | 538 |
| S1/M1 bytes | 426 at revision 1 + 935 at revision 2 | 335 at revision 2 |
| S1/M1 share | 86.63% | 62.27% |
| Truncated selections | 0 | 1 |

S1/M1 fell by 1,026 B and 24.37 percentage points. The calculation uses unrounded shares.
S1/M2 appeared only in window 1 and S1/M3 only in window 2.

## Save one row per request

Use an authorized client to send `POST /v1/context/prepare` with `"include_receipt": true`.
Set `SCOPE_ID` to the request Scope. Pipe each successful response into this filter, changing the destination
when the window changes. For an authorized diagnostics JSONL export with `receipt_payload`, the same filter
uses the record's own `scope_id` instead.

```bash
umask 077
jq -ce --arg scope "${SCOPE_ID:-}" '
  def project:
    if . == null then null else
      {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
        {kind, artifact_address, rendered_bytes, truncated}]}
    end;
  if has("receipt_payload") then {scope_id, receipt_payload: (.receipt_payload | project)}
  else {scope_id: $scope, receipt: (.receipt | project)} end
' >> window-1.jsonl
```

Keep these files local. They contain IDs. Never share full responses or diagnostics. Replace Scope, Artifact
and receipt IDs consistently across both files before sharing a fixture. Independently assigned aliases can
make unrelated entries look identical. Reports omit raw IDs, queries, bodies, prepared content, credentials and digests.

Use UTF-8 JSONL with a positive integer revision, nonnegative integer `rendered_bytes` and boolean `truncated`.
Here is one projected row.

```json
{"scope_id":"local","receipt":{"receipt_id":"R1","selected":[{"kind":"atomic-memory","artifact_address":{"scope_id":"local","artifact":{"family":"atomic-memory","artifact_id":"A","revision":1}},"rendered_bytes":213,"truncated":false}]}}
```

## Read the report

- Use a single request Scope across all rows, including empty results and missing receipts. The report labels
  it `S1` and assigns aliases in encounter order across both windows. In `S2/M3`, `S2` is the source Scope.
  Each pair of source Scope and Artifact ID has its own memory alias. Aliases are local to one run.
- A receipt with `selected: []` counts toward `measured_requests`. A missing or null receipt, possible under
  evidence or size limits, increments `missing_receipts` only. A receipt must have an ID and a selection array.
  Identical ordered Atomic Memory projections count once per receipt ID per window. Conflicting projections
  fail even across files. Repeating a question with a new receipt ID counts again.
- `distinct_requests` counts receipts containing the selection at that level. Multiple occurrences in a request
  each contribute a selection, its rendered bytes and its truncation flag. Each window ranks up to ten memories
  by selection count and by byte share, breaking ties by first appearance in that window. The JSON rankings
  reference `memories`, which includes all memories and exact revisions.
- Each share divides by the sum of Atomic Memory `rendered_bytes` once per selection. Full context bytes and
  revision subtotals never enter that denominator. Changes are window 2 minus window 1. An absent entry contributes
  zero bytes. A zero denominator makes shares and affected percentage-point changes unavailable (`null` in JSON).
- These observations cannot establish relevance, delivery to an agent or actual token savings.

## Reproduce the live capture

Only this optional step writes synthetic data. In a first terminal, start a disposable SQLite Server
on an unused loopback port with no model settings. Run both terminals from the repository root.

```bash
uv sync --locked
server="$PWD/.venv/bin/powercontext"
demo="$(mktemp -d)"
(
  cd "$demo" || exit 1
  env -i HOME="$demo" POWERCONTEXT_HOME="$demo" PATH="$PATH" LANG=C.UTF-8 \
    POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1 POWERCONTEXT_SERVER_HTTP_PORT=18080 \
    POWERCONTEXT_SERVER_METRICS_ENABLED=false POWERCONTEXT_SERVER_MCP_ENABLED=false \
    "$server" server run
)
```

After the Server is ready, use a second terminal. The [capture helper](fixtures/capture.py) creates three
synthetic memories in a new Scope, repeats a query, replaces the first memory with an ETag check, and captures
two budgets (8,000 B and 700 B) with an empty result in each window. It saves only aliased projections.

```bash
suite=evaluation/memory/receipt_analysis
uv run --locked python "$suite/fixtures/capture.py" 18080 .artifacts/capture
```

Stop the Server with Ctrl+C in the first terminal. In the second terminal, compare the files and check the
byte totals directly on these unique receipts. The temporary Server directory can now be discarded.

```bash
python3 "$suite/report.py" .artifacts/capture/{before,after}.jsonl --output .artifacts/replay
for file in .artifacts/capture/{before,after}.jsonl; do
  jq -s '[.[].receipt.selected[] | select(.kind == "atomic-memory") | .rendered_bytes] | add // 0' "$file"
done
uv run --locked pytest -q tests/evaluation/test_receipt_analysis.py
```
