---
title: Measure MCP tool catalog size
description: Export an MCP tools/list catalog and run an offline size and exclusion preview report.
---

# Measure MCP tool catalog size

Use `scripts/mcp_catalog.py` to measure which MCP tool definitions account for most of a `tools/list` payload and
preview the size reduction of excluding specific tool names on an in-memory copy.

Export and offline analysis are separate steps:

- **`export`**: saves a complete `tools/list` JSON-RPC response from the repository catalog helper.
- **`report`**: runs completely offline with Python 3.11+ and the standard library only—no credentials, network calls,
  PowerContext imports, or tool execution.

Running `report` leaves the input file, live Server registration, permissions, and host configuration unchanged.

## 1. Export a complete `tools/list` response

Choose either the repository catalog helper or a running local PowerContext Server.

### From the repository catalog helper

Export the complete catalog including the opt-in `get_handoff_report` tool:

```bash
uv run python scripts/mcp_catalog.py export --output mcp-tools-list.json
```

Pass `--no-handoff-report` to omit `get_handoff_report` and match a default Server where Handoff Report is disabled:

```bash
uv run python scripts/mcp_catalog.py export --no-handoff-report --output mcp-tools-list.json
```

### From a local PowerContext Server

Send a `tools/list` JSON-RPC request to the Server's `/mcp/` endpoint and extract the JSON payload from the Streamable
HTTP response:

```bash
curl -sS -X POST http://127.0.0.1:8000/mcp/ \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' \
  | sed -n 's/^data: //p' > mcp-tools-list.json
```

When Server authentication is enabled, add `-H "Authorization: Bearer $POWERCONTEXT_TOKEN"` to the `curl` command.
Record which optional tools or plugins were enabled on that Server so later comparisons remain reproducible.

## 2. Run the offline report

Run `report` with plain `python3` against the saved JSON file (or pass `-` to read UTF-8 JSON from stdin):

```bash
python3 scripts/mcp_catalog.py report mcp-tools-list.json
```

Preview exclusions by exact tool name using repeatable `--exclude` flags, `--exclude-file` (one tool name per line;
blank lines and `#` comments are ignored), or both:

```bash
python3 scripts/mcp_catalog.py report mcp-tools-list.json \
  --exclude revise_candidate \
  --exclude acknowledge_handoff
```

Emit matching machine-readable JSON with `--json`:

```bash
python3 scripts/mcp_catalog.py report mcp-tools-list.json \
  --exclude revise_candidate \
  --json
```

## Measurement rules and token estimate

| Aspect | Rule |
| --- | --- |
| Compact serialization | Serializes `result.tools` and each tool object as compact UTF-8 JSON (`ensure_ascii=False`, `separators=(",", ":")`) including every field present in the input. |
| Top 10 ranking | Lists up to the 10 largest tool definitions by compact UTF-8 byte length, breaking equal-size ties lexicographically by tool name. |
| Exclusion preview | Filters a copy of `result.tools` and re-serializes the remaining array so JSON brackets and commas are counted accurately. An empty array `[]` occupies 2 UTF-8 bytes. |
| Unknown and repeated names | Flags names not found in the catalog under `unknown_names`. Counts repeated exclusions only once and lists them under `duplicate_exclusions`. |
| Token estimate | `ceil(compact_utf8_bytes / 4)` (`method: utf8_bytes_div_4_ceil`), labeled as a rough heuristic in both text and JSON output. |

> [!NOTE]
> Token figures are heuristic estimates only, not measured model usage or billing savings. Actual context consumption
> depends on how each MCP host loads tools, wraps tool definitions, and tokenizes prompts.

## Input validation and output redaction

| Condition | Behavior |
| --- | --- |
| Complete `result.tools` array (including empty `[]` or Unicode names/descriptions) | Accepted; tool count and byte sizes are derived directly from the supplied definitions. |
| `result.nextCursor` present and non-null | Rejected with exit code `2`; merge all pages into a single complete response first. |
| Malformed JSON, JSON-RPC `error` response, missing `result.tools`, invalid tool object, blank or duplicate tool names | Rejected with exit code `2` and an actionable error on stderr. |
| Descriptions, `inputSchema`, `outputSchema`, annotations, and extra fields | Included in byte measurements, never printed in text output, JSON output, or diagnostics. Output contains only tool names, measurements, and diagnostics. |
