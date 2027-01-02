---
title: Measure MCP tool catalog size
description: Measure serialized MCP tools/list catalog bytes offline and preview smaller tool sets without changing the Server.
---

# Measure MCP tool catalog size

Use `powercontext mcp-catalog-report` (or `python -m powercontext.mcp_catalog_report`) to inspect the serialized size of an offline MCP `tools/list` JSON export and preview the byte impact of excluding specific tool names.

Export generation and offline analysis stay strictly separate:

- The report command works completely offline without credentials, network access, or tool execution.
- It leaves the input file, live tool registration, official profiles, permissions, plugin behavior, and host diagnostics unchanged.
- Output contains only tool names, measurements, and structural diagnostics; tool descriptions, `inputSchema`, `outputSchema`, and other definition bodies are never emitted.

## Step 1: Save a complete `tools/list` JSON export

Choose either a running local PowerContext Server or a local repository checkout.

### Option A: Export from a running local PowerContext Server

PowerContext exposes Streamable HTTP MCP at `/mcp/` and returns an SSE `data:` frame containing the JSON-RPC response:

```bash
curl -sS -X POST http://127.0.0.1:8000/mcp/ \
  -H 'Accept: application/json, text/event-stream' \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' \
  | sed -n 's/^data: //p' > tools-list.json
```

If Server authentication is enabled, include `-H "Authorization: Bearer $POWERCONTEXT_SERVER_AUTH_TOKEN"`.

### Option B: Export locally without starting a Server

From a repository checkout, use `scripts/mcp_catalog.py` to write a complete JSON-RPC `tools/list` payload matching the Server's wire representation:

```bash
# Handoff reporting on (Server default, includes get_handoff_report)
uv run python scripts/mcp_catalog.py --output tools-list.json

# Handoff reporting off (omits get_handoff_report)
uv run python scripts/mcp_catalog.py --no-handoff-report-enabled --output tools-list-no-handoff-report.json
```

## Step 2: Run the offline size report

Run the report against the saved file:

```bash
powercontext mcp-catalog-report tools-list.json
```

Or invoke the standard-library module directly (requires no extra CLI dependencies):

```bash
python -m powercontext.mcp_catalog_report tools-list.json
```

To emit matching JSON output, pass `--format json` or `--json`:

```bash
powercontext mcp-catalog-report tools-list.json --format json
powercontext mcp-catalog-report tools-list.json --json
```

## Step 3: Preview a smaller tool set

Pass `--exclude` (repeatable or comma-separated) to preview removing specific tool names:

```bash
powercontext mcp-catalog-report tools-list.json \
  --exclude continue_handoff \
  --exclude commit_handoff

powercontext mcp-catalog-report tools-list.json \
  --exclude continue_handoff,commit_handoff \
  --format json
```

Preview behavior:

- Re-serializes the remaining `tools` array as compact JSON so array brackets and commas are counted accurately (removing every tool yields `[]`, which is `2` UTF-8 bytes).
- Reports `removed_tools` and `retained_tools` (sorted ascending), before/after tool counts and UTF-8 bytes, byte difference, percentage reduction, and estimated token difference.
- Deduplicates repeated exclusion names so each tool is counted once and records duplicates under `duplicate_exclusions`.
- Flags unknown exclusion names under `unknown_exclusions` without failing.

## Measurement rules and input validation

| Aspect | Behavior |
| --- | --- |
| Serialization | Compact UTF-8 JSON using `separators=(",", ":")` and `ensure_ascii=False`, including every field present in each tool definition. |
| Largest tools | Top 10 tools ordered by descending compact UTF-8 byte size, with ascending tool `name` as the deterministic tie-breaker. |
| Optional tools | Count and sizes are derived strictly from the definitions present in `result.tools`, including optional tools when exported. |
| Empty catalog | `result.tools: []` is valid and measures `0` tools and `2` UTF-8 bytes (`[]`). |
| Unicode | Non-ASCII tool names and descriptions are serialized without `\uXXXX` escaping, measured in exact UTF-8 bytes, and written as UTF-8 in both text and JSON modes regardless of the redirected stream's default encoding. |
| Rejected inputs | Fails with exit code `2` and an actionable error on unreadable files, malformed JSON, non-standard JSON constants (`NaN`/`Infinity`), JSON-RPC error responses, missing or invalid `result.tools`, tool definitions missing a non-empty string `name` or JSON object `inputSchema`, duplicate tool names, or incomplete paginated responses (non-null, non-empty `result.nextCursor`). |

## Token estimate disclaimer

Both text and JSON outputs include a heuristic token estimate labeled with `method: "utf8_bytes_div_4_ceil"`, `bytes_per_token: 4`, and `formula: "ceil(utf8_bytes / 4)"`.

> [!NOTE]
> Token numbers in this report are local heuristic estimates only. They are not measured model token usage or billing savings. Actual context consumption depends on how an MCP host loads tools, formats prompts, and tokenizes definitions for a specific model.

## JSON output fields

| Field | Description |
| --- | --- |
| `catalog.total_tools` | Total number of tool definitions in `result.tools`. |
| `catalog.total_utf8_bytes` | Exact UTF-8 byte length of the compact serialized `result.tools` array. |
| `catalog.estimated_tokens` | Heuristic token estimate (`ceil(total_utf8_bytes / 4)`). |
| `serialization` | Serialization parameters (`format`, `separators`, `ensure_ascii`). |
| `token_estimate` | Estimate metadata (`method`, `bytes_per_token`, `formula`, `is_estimate`, `caveat`). |
| `largest_tools` | Up to 10 largest tools (`name`, `utf8_bytes`, `estimated_tokens`). |
| `preview` | `null` when `--exclude` is not used; otherwise contains `requested_exclusions`, `duplicate_exclusions`, `unknown_exclusions`, `removed_tools`, `retained_tools`, `before`, `after`, and `delta` (`removed_tools`, `saved_utf8_bytes`, `reduction_percent`, `saved_estimated_tokens`). |
