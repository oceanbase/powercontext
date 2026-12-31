# Atomic Memory selection share

This suite reports which Atomic Memories `POST /v1/context/prepare` selects repeatedly and how much of the selected
bytes each one takes. It reads one or two saved JSONL windows and writes `report.json` and `report.md`. It needs no
Server, database, network, or model, and it does not change recall. [中文说明](README.zh.md)

These counts describe observed Atomic Memory selections and their rendered bytes. They cannot establish relevance,
delivery to an agent, or actual token savings.

## Save the rows

Each row is one preparation: the request Scope and the Atomic Memory items of its receipt. Set
`"include_receipt": true` on each prepare request, and pipe each successful response through this filter with
`SCOPE_ID` set to the Scope of that request. With `"include_reuse": true` the receipt is in `context.receipt`,
which the filter also reads:

```bash
jq -c --arg scope "$SCOPE_ID" '
{scope_id: $scope, receipt: ((.context // .).receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

An authorized diagnostics export with one record per line carries the same fields in `scope_id` and
`receipt_payload`. A SQLite export can store `receipt_payload` as a JSON string, and the filter decodes it. Invalid
JSON, a non-array `selected` and non-object `selected` items pass through as malformed rows, so `jq` never prints
them in an error. The filter drops `failed` and `cancelled` records, because their context never reached the
client. A `ready` or `empty` record without `receipt_payload` is a missing receipt:

```bash
jq -c 'select(.status == "ready" or .status == "empty") | {scope_id, receipt: (.receipt_payload
  | if type == "string" then (try fromjson catch "unreadable") else . end
  | if type == "object" then
    {receipt_id, selected: (.selected | if type == "array" then map(if type != "object" then .
      elif .kind == "atomic-memory" then {kind, artifact_address, rendered_bytes, truncated} else empty end)
    else . end)}
  else . end)}' diagnostics.jsonl >> window-1.jsonl
```

Keep one request Scope per window; filter a mixed export with `select(.scope_id == $scope)` first. Keep the rows
local. They contain raw Scope, artifact, and receipt IDs; complete responses and diagnostics also contain queries,
prepared content, and digests, so never publish them.

## Run

Run from the repository root:

```bash
uv run --frozen python evaluation/memory/selection_share/run.py \
  --window window-1.jsonl --window window-2.jsonl --output .powercontext/selection-share
uv run --frozen pytest evaluation/memory/selection_share/tests -q
```

Pass one `--window` for a single report or two to compare them. The run prints one summary line per window. It exits
1 without writing reports when a row is malformed, a receipt ID repeats with different data, or the request Scopes
differ, and names each problem by window and line number only. It also exits 1, without naming the path, when the
reports cannot be written.

## Counting rules

| Input | Handling |
| --- | --- |
| `receipt` with `selected: []`, or with no Atomic Memory items | A measured request with no selection |
| `receipt: null` or no `receipt` | A missing receipt: counted separately and excluded from measured requests |
| The same `receipt_id` with identical data | Counted once per window; a repeat within a window is reported as a repeated row |
| The same `receipt_id` with different data, in one window or across both | Rejected |
| Different `receipt_id`s for the same question | Separate requests |
| Items whose `kind` is not `atomic-memory` | Ignored |
| An `atomic-memory` item whose `artifact_address.artifact.family` differs | Rejected as malformed |

Memories are grouped by source Scope (`artifact_address.scope_id`) and artifact ID, then by exact revision. Equal
artifact IDs from different source Scopes stay separate. Each memory and revision reports selections, distinct
requests, rendered bytes, and truncated selections. A window's byte total is the sum of `rendered_bytes` over its
Atomic Memory selections, not the size of the prepared context; a byte share is a memory's bytes over that total,
and `null` (`N/A` in Markdown) when the total is zero.

Each window lists the top ten memories by selection count and by bytes. Ties fall to the other measure, then to
alias order. A comparison of two windows of the same request Scope reports each memory's byte change, share change
in percentage points, and the memories present in only one window.

Reports contain no queries, memory text, prepared content, credentials, raw IDs, digests, or timestamps. Scopes are
`S1`, `S2`, … and memories `M1`, `M2`, …, numbered by first appearance with window 1 read first, so a local reader
can map an alias back to its row.

## Fixture

[fixtures/local-server-window-1.jsonl](fixtures/local-server-window-1.jsonl) and
[fixtures/local-server-window-2.jsonl](fixtures/local-server-window-2.jsonl) were captured from a real local Server
with [capture.sh](capture.sh), which needs `uv`, `curl`, `jq`, and `sqlite3`:

```bash
evaluation/memory/selection_share/capture.sh evaluation/memory/selection_share/fixtures
```

The script starts `powercontext server run` with SQLite in a temporary directory, writes four synthetic decisions,
and saves both windows with the filter above. Window 1 asks one question twice, truncates one memory under a
900-byte budget, and has a zero-hit question. A replacement then creates revision 2 of one memory before window 2.
After stopping the Server, the script checks that the diagnostics filter over the Server's
`pc_context_prepare_diagnostics` records yields the same rows, replaces every ID with an alias such as `scope-1`,
and deletes the temporary directory. It refuses to start when another Server already answers on its port
(`PORT`, default 18361) and ignores exported `POWERCONTEXT_*` settings, so recall uses no Embedding provider.

[reports/local-server](reports/local-server/) is the pinned report for these rows, and a test compares it byte for
byte. Regenerate it after changing the fixture or the report format:

```bash
uv run --frozen python evaluation/memory/selection_share/run.py \
  --window evaluation/memory/selection_share/fixtures/local-server-window-1.jsonl \
  --window evaluation/memory/selection_share/fixtures/local-server-window-2.jsonl \
  --output evaluation/memory/selection_share/reports/local-server
```
