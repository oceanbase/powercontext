# Atomic Memory selection concentration

This suite reports how often the same Atomic Memories are selected by `POST /v1/context/prepare` and what share of
the selected items' rendered bytes they take, from receipts saved in one or two observation windows. The report reads
only the given JSONL files and uses the Python 3.11+ standard library: no Server, database, network, model
credentials, or change to recall. Usage notes for operators are in
[Analyze repeated Memory selections](../../../docs/en/docs/workflows/analyze-memory-selections.md)
([中文](../../../docs/zh/docs/workflows/analyze-memory-selections.md)).

## Run

From the repository root:

```bash
suite=evaluation/memory/selection_concentration
python3 "$suite/run.py" "$suite/fixtures/window-1.jsonl"
python3 "$suite/run.py" "$suite/fixtures/window-1.jsonl" "$suite/fixtures/window-2.jsonl" --output .powercontext/selection-report
uv run --locked pytest tests/evaluation/test_memory_selection_concentration.py -q
```

Without `--output` the command prints the Markdown report, or the JSON report with `--json`. With `--output` it
writes `report.md` and `report.json` to that directory. It exits 0 after a report and 1 when the input is rejected;
nothing is written then. The Markdown report is rendered from the JSON payload, so both formats show the same numbers,
and neither contains timestamps, so a replay is byte-identical. The pinned report for the fixtures is in
[reports/local-server](reports/local-server/).

| File | Role |
| --- | --- |
| [run.py](run.py) | Command line for one or two windows |
| [analysis.py](analysis.py) | Row validation, duplicate handling, and per-memory and per-revision tallies |
| [report.py](report.py) | Aliases, rankings, comparison, and the JSON and Markdown renderers |
| [alias.py](alias.py) | Replaces Scope, artifact, and receipt IDs in one or two windows with one shared set of aliases |
| [capture.py](capture.py) | Records the two fixture windows from a disposable local Server |
| [fixtures/](fixtures/) | Aliased windows recorded from a local Server with synthetic memories |

## Input

One UTF-8 JSONL row per preparation. The outer `scope_id` is the request Scope; it is required even when nothing was
selected. Selections come from `receipt.selected` (a prepare response with `include_receipt=true`) or from
`receipt_payload.selected` (a diagnostics record); a row carries one of the two keys. Extra fields are ignored and
never copied into a report.

```json
{"scope_id":"S1","receipt":{"receipt_id":"R1","selected":[{"kind":"atomic-memory","artifact_address":{"scope_id":"S1","artifact":{"family":"atomic-memory","artifact_id":"A1","revision":1}},"rendered_bytes":213,"truncated":false}]}}
```

| Row | Handling |
| --- | --- |
| `receipt` with `selected: []` | A measured request with an empty selection |
| `receipt: null`, `receipt_payload: null`, or neither key | A missing receipt: counted separately and excluded from measured requests |
| Same `receipt_id` and identical Atomic selections | Counted once; the replay is reported as an ignored duplicate |
| Same `receipt_id` with different Atomic selections | Rejected with both line numbers |
| Different `receipt_id` for the same question | A separate request |
| Selection whose `kind` is not `atomic-memory` | Not counted; the number ignored is reported |
| Different request `scope_id` within a window, or between two windows | Rejected |
| Same `receipt_id` in both windows | Counted in each window when identical and reported; rejected when the selections differ |
| Invalid JSON, a wrong type, revision below 1, negative or non-integer `rendered_bytes` | Rejected with the window, the 1-based line, and the field path |

Every problem in a window is listed, up to 20. Messages never include input values: no IDs, digests, queries, or
content.

## Calculations

- A memory is a source Scope (`artifact_address.scope_id`) plus an artifact ID; the same artifact ID in two source
  Scopes is two memories. Each memory is broken down by exact revision.
- Selections, distinct requests, rendered bytes, and truncated selections are counted separately for each memory and
  each revision. Request coverage is distinct requests divided by measured requests.
- The byte-share denominator is the sum of `rendered_bytes` over the window's included Atomic Memory selections, each
  counted once. Revision subtotals are not added again, and the prepared context size (`content_bytes`, `used_bytes`)
  is not used. When the sum is zero, shares and share changes are `null` in JSON and `unavailable` in Markdown.
- Each window lists the top ten memories by selection count (ties by bytes, then alias) and by byte share (ties by
  selections, then alias).
- A comparison subtracts window 1 from window 2 for every memory and revision present in either window, counting an
  absent entry as 0 B. Percentage-point changes are computed from exact shares and rounded once to two decimals.
- Aliases are assigned in first-appearance order for one run: the request Scope is `S1`, other source Scopes follow,
  and memories are `M1`, `M2`, and so on across both windows.

These numbers are observed selections and bytes. They cannot establish relevance, delivery to an agent, or actual
token savings.

## Report reference

`report.json` has `schema_version` (`powercontext.memory-selection-concentration-report.v1`), `request_scope`,
`limitations`, `windows`, and `comparison` (`null` for one window).

| Field | Content |
| --- | --- |
| `windows[]` | `window`, `measured_requests`, `empty_selection_requests`, `missing_receipts`, `duplicate_rows_ignored`, `non_atomic_selections_ignored`, `selections`, `rendered_bytes`, `truncated_selections`, `distinct_memories`, `distinct_revisions`, `top_by_selections`, `top_by_byte_share`, `memories` |
| `windows[].memories[]` | `memory`, `source_scope`, `selections`, `distinct_requests`, `rendered_bytes`, `byte_share_percent`, `truncated_selections`, `request_coverage_percent`, and `revisions[]` with the same counters per `revision` |
| `windows[].top_by_*[]` | `rank` plus the memory's counters and `request_coverage_percent` |
| `comparison.totals[]` | `measure`, `window_1`, `window_2`, `delta` |
| `comparison.memories[]` | `memory`, `source_scope`, `presence` (`both`, `window_1_only`, `window_2_only`), `window_1` and `window_2` counters, `selections_delta`, `rendered_bytes_delta`, `byte_share_delta_pp`, `truncated_selections_delta`, and `revisions[]` with the same fields per `revision` |
| `comparison.window_1_only`, `comparison.window_2_only` | Aliases of memories present in only one window |
| `comparison.receipts_in_both_windows` | Identical receipts found in both windows |

## Fixture provenance

The fixtures were recorded from PowerContext Server 1.6.5 built from this repository, with the default SQLite
storage, full-text recall only, and no inference provider. [capture.py](capture.py) creates a request Scope that
references a second Scope, writes four synthetic memories, and records four prepare requests with
`include_receipt=true` per window: a question asked twice, a second question, and a query with no match. Between the
windows it replaces one memory with a revision longer than the 2,000-byte item limit, which recall truncates, and
writes one new memory. Running it twice on fresh databases produced byte-identical aliased files.

Both windows therefore contain a repeated question, a revision change, a truncated selection, a selection from a
second source Scope, a memory present in only one window, and a valid empty result. They contain no missing receipt:
the Server omits a receipt only when evidence is incomplete or exceeds 8,192 bytes, which this scenario does not
reach. The replay below adds one.

To record the windows again, start a disposable Server in one terminal:

```bash
uv sync --locked
server="$PWD/.venv/bin/powercontext"
demo="$(mktemp -d)"
(cd "$demo" && env -i HOME="$demo" POWERCONTEXT_HOME="$demo" PATH="$PATH" LANG=C.UTF-8 \
  POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1 POWERCONTEXT_SERVER_HTTP_PORT=18748 \
  POWERCONTEXT_SERVER_METRICS_ENABLED=false POWERCONTEXT_SERVER_MCP_ENABLED=false \
  "$server" server run --no-env-file)
```

When `curl -fsS http://127.0.0.1:18748/health/live` succeeds, record and alias the windows in a second terminal,
then stop the Server with Ctrl+C and delete its directory:

```bash
suite=evaluation/memory/selection_concentration
python3 "$suite/capture.py" --url http://127.0.0.1:18748 --output .powercontext/selection-capture
python3 "$suite/alias.py" .powercontext/selection-capture/window-{1,2}.jsonl --output .powercontext/selection-aliased
python3 "$suite/run.py" .powercontext/selection-aliased/window-{1,2}.jsonl
```

`capture.py` writes raw IDs to files readable only by the current user and prints one line per request with its
status and byte totals, never IDs or queries. Compare the aliased files with [fixtures/](fixtures/).

## Replay a duplicate, a missing receipt, and a malformed row

```bash
suite=evaluation/memory/selection_concentration
mkdir -p .powercontext/selection-replay
replay=.powercontext/selection-replay/window-1.jsonl
{ cat "$suite/fixtures/window-1.jsonl"; head -n 1 "$suite/fixtures/window-1.jsonl"
  echo '{"scope_id":"S1","receipt":null}'; } > "$replay"
python3 "$suite/run.py" "$replay" | sed -n '/^## Window 1/,/^### /p'
echo '{"scope_id":"S1","receipt":{"receipt_id":"R9","selected":[{"kind":"atomic-memory"}]}}' >> "$replay"
python3 "$suite/run.py" "$replay"
```

The first report keeps 4 measured requests and 1,593 B and adds 1 ignored duplicate and 1 missing receipt. The second
command exits 1 with
`error: window 1, line 7: receipt.selected[0].artifact_address must be an object` and writes no report.
