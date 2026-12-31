---
title: Analyze repeated Memory selections
description: Measure how often the same Atomic Memories are selected and what share of rendered bytes they take, from saved prepare receipts.
---

# Analyze repeated Memory selections

After changing recall settings, check whether the same Atomic Memories still appear on most requests, which revisions
take the most space, and how often they are truncated. Save the receipts of the preparations you want to measure, one
file per observation window, and run an offline report on one window or compare two. The report reads only those
files: it needs Python 3.11 or later, and no Server, database, network, or model credentials. It does not change
recall.

## Save one row per request

Add `"include_receipt": true` to each `POST /v1/context/prepare` request, as described in
[Prepare standard context text](prepare-context-text.md). Pipe each successful response to this filter, with
`SCOPE_ID` set to the Scope used for that request. Use a new file for each window.

```sh
jq -c --arg scope "$SCOPE_ID" '
{scope_id: $scope, receipt: (.receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

For an authorized diagnostics export with one record per line, take the Scope and receipt from each record:

```sh
jq -c '
{scope_id, receipt_payload: (.receipt_payload | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' diagnostics.jsonl > window-1.jsonl
```

Each row keeps only the request Scope, the receipt ID, and the Atomic Memory selections with their exact revision,
`rendered_bytes`, and `truncated` flag:

```json
{"scope_id":"S1","receipt":{"receipt_id":"R1","selected":[{"kind":"atomic-memory","artifact_address":{"scope_id":"S1","artifact":{"family":"atomic-memory","artifact_id":"A1","revision":1}},"rendered_bytes":213,"truncated":false}]}}
```

- A receipt with `"selected": []` is a valid empty result and counts as a measured request.
- The Server omits the receipt when its evidence is incomplete or larger than 8,192 bytes. The filter then saves
  `"receipt": null`. The report counts such rows as missing receipts and excludes them from measured requests.
- Save each request Scope in its own windows; the report rejects a window that mixes request Scopes.
- The files contain raw IDs. Keep them local, and never share complete prepare responses or diagnostics records.
  Before sharing a fixture, replace the IDs in both windows with one shared set of aliases:

```bash
python3 evaluation/memory/selection_concentration/alias.py window-1.jsonl window-2.jsonl --output shared
```

## Run the report

Run from a checkout of the repository:

```bash
python3 evaluation/memory/selection_concentration/run.py window-1.jsonl
python3 evaluation/memory/selection_concentration/run.py window-1.jsonl window-2.jsonl --output report
```

Without `--output`, the command prints the Markdown report, or the JSON report with `--json`. With `--output`, it
writes `report.md` and `report.json` to the directory. Both formats show the same numbers.

The command exits with status 1 and writes nothing when a row is malformed, when one receipt ID repeats with
different selections, or when the request Scopes do not match. Each error names the window, the line, and the field,
for example `error: window 1, line 7: receipt.selected[0].rendered_bytes must be a non-negative integer`. Errors and
reports never repeat input values.

## Read the report

- **Memories.** A memory is an artifact ID within its source Scope, the `scope_id` of the selected item. The same
  artifact ID in two source Scopes is reported as two memories. Each memory is broken down by exact revision.
- **Counts.** Selections, distinct requests, rendered bytes, and truncated selections are counted separately. A
  receipt ID saved twice with identical data counts once and is reported as an ignored duplicate. Two receipt IDs for
  the same question are two requests. Selections from other families are not counted.
- **Request coverage.** The share of measured requests that selected the memory.
- **Byte share.** A memory's rendered bytes divided by the sum of `rendered_bytes` over all included Atomic Memory
  selections in the window. The size of the full prepared context is not used. When that sum is 0, the share is
  `unavailable` in Markdown and `null` in JSON.
- **Rankings.** Each window lists the top ten memories by selection count and by byte share.
- **Comparison.** For each memory and revision, the report shows window 2 minus window 1 in bytes and in percentage
  points, and marks entries present in only one window. An absent entry counts as 0 B.
- **Aliases.** The request Scope is `S1`; other source Scopes and memories (`M1`, `M2`, ...) are numbered in order of
  first appearance across both windows. The same alias names the same memory in both windows of one report.

The report counts observed selections and bytes only. It cannot establish whether a memory was relevant, whether the
context reached an agent, or how many tokens were actually saved.

## Example

The repository includes two aliased windows recorded from a local Server with synthetic memories:

```bash
suite=evaluation/memory/selection_concentration
python3 "$suite/run.py" "$suite/fixtures/window-1.jsonl" "$suite/fixtures/window-2.jsonl"
```

Between the windows, memory `M1` received a revision longer than the 2,000-byte item limit:

```text
| Memory | Source Scope | Presence | Selections | Requests | Rendered bytes | Byte change | Byte share | Share change | Truncated |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `M1` | `S1` | both | 2 → 3 | 2 → 3 | 426 B → 6,525 B | +6,099 B | 26.74% → 84.78% | +58.04 pp | 0 → 3 |
| `M5` | `S1` | window 2 only | 0 → 1 | 0 → 1 | 0 B → 207 B | +207 B | 0.00% → 2.69% | +2.69 pp | 0 → 0 |
| `M4` | `S1` | window 1 only | 1 → 0 | 1 → 0 | 203 B → 0 B | -203 B | 12.74% → 0.00% | -12.74 pp | 0 → 0 |
| `M2` | `S2` | both | 2 → 2 | 2 → 2 | 544 B → 544 B | 0 B | 34.15% → 7.07% | -27.08 pp | 0 → 0 |
| `M3` | `S1` | both | 2 → 2 | 2 → 2 | 420 B → 420 B | 0 B | 26.37% → 5.46% | -20.91 pp | 0 → 0 |
```

See the
[suite README](https://github.com/oceanbase/powercontext/blob/master/evaluation/memory/selection_concentration/README.md)
for the complete field reference, how the fixtures were recorded, and a replay with a duplicate row, a missing
receipt, and a malformed row.
