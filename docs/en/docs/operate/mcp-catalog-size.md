---
title: Measure MCP tool catalog size
description: Export a complete MCP tools/list snapshot and preview tool exclusions offline.
---

# Measure MCP tool catalog size

Use `scripts/check_mcp_catalog_size.py` to inspect how large a complete MCP `tools/list` catalog is and preview what changes if selected tool names are excluded. Export and offline analysis are separate steps so the report never calls a live Server, needs credentials, executes tools, or modifies the input file.

## Export a complete `tools/list` catalog

### Option 1: Export from the repository catalog helper

Run `scripts/mcp_catalog.py` to inspect the Server's public MCP catalog without executing domain operations:

```bash
uv run --locked python scripts/mcp_catalog.py --output mcp-tools-list.json
```

By default, opt-in Handoff reporting tools are omitted (`handoff_report_enabled=False`). Pass `--include-handoff-report` to include them:

```bash
uv run --locked python scripts/mcp_catalog.py --include-handoff-report --output mcp-tools-list.json
```

### Option 2: Export from a running local PowerContext Server

Send a standard MCP `tools/list` JSON-RPC request to your local Server's `/mcp` endpoint (with your deployment's authentication headers if enabled) and save the complete JSON response containing `result.tools`. If the response is paginated (a non-empty `result.nextCursor`), fetch all pages and merge their items into a single `result.tools` array before running the offline report.

## Run the offline report

The analyzer uses only the Python standard library and works offline:

```bash
python3 scripts/check_mcp_catalog_size.py mcp-tools-list.json
```

Preview excluding one or more tool names (repeated names are counted once and flagged; unknown names are flagged and ignored):

```bash
python3 scripts/check_mcp_catalog_size.py mcp-tools-list.json \
  --exclude search_memory \
  --exclude get_scope
```

You can also read exclusions from a UTF-8 file (one tool name per line; blank lines and `#` comments are ignored) and emit structured JSON:

```bash
python3 scripts/check_mcp_catalog_size.py mcp-tools-list.json \
  --exclude-file exclusions.txt \
  --format json
```

Text and JSON outputs are rendered from the same report object and include identical counts, byte sizes, percentages, token estimates, and diagnostics. Neither format outputs tool descriptions, schemas, or other definition bodies—only tool names, measurements, and diagnostics.

## Measurement rules and validation

- Compact JSON size is measured as `len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))`.
- Every field in each tool definition is included in the measurement even though the report hides definition bodies.
- The top 10 largest tools are ranked by descending UTF-8 bytes with an ascending `name` tie-break.
- Remaining tools are re-serialized as a full array so array delimiters are counted accurately. An empty array `[]` occupies `2` bytes.
- Malformed JSON, non-object roots, missing `result.tools`, non-object tool entries, missing or empty tool names, duplicate tool names, and incomplete paginated responses (non-empty `result.nextCursor`) fail with exit code `2` and an actionable error message on stderr.

## Token estimate limitations

The report includes a heuristic token estimate (`method: utf8_bytes_div_4_ceil`), assuming roughly `1` token per `4` UTF-8 bytes of compact JSON (rounded up). This is a rough heuristic only—not measured model usage or billing savings. Actual context usage depends on host tool loading, prompt formatting, and model tokenization.
