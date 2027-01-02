---
title: Measure MCP tool catalog size offline
description: Export a complete MCP tools/list payload and preview the size impact of excluding selected tools offline.
---

# Measure MCP tool catalog size offline

Use `scripts/mcp_catalog_report.py` to inspect which MCP tool definitions account for most of a `tools/list` catalog and preview how excluding selected tool names changes the compact array size.

Catalog export and offline analysis are separate steps:

- Export produces a complete MCP `tools/list` JSON response (`result.tools`).
- Offline analysis reads that JSON file using only the Python standard library, with no credentials, network calls, Server imports, or tool execution.

## 1. Export a complete `tools/list` catalog

### Option A: Use the repository catalog helper

Export the in-process Server catalog (including optional Handoff reporting tools by default):

```bash
uv run python scripts/mcp_catalog.py --output /tmp/mcp-tools-list.json
```

To export without optional Handoff reporting tools:

```bash
uv run python scripts/mcp_catalog.py --no-handoff-report --output /tmp/mcp-tools-list.json
```

### Option B: Save a `tools/list` response from a local PowerContext MCP endpoint

If you are inspecting a running local PowerContext Server, save its complete JSON-RPC `tools/list` response (ensuring all pages are merged and `result.nextCursor` is absent or `null`) to a `.json` file whose `result.tools` field contains the full array of tool definitions.

## 2. Run the offline size report

```bash
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json
```

Preview excluding one or more tools by name (repeatable `--exclude`, or `--exclude-file`):

```bash
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json \
  --exclude query_code \
  --exclude handoff_current_work
```

Emit matching machine-readable JSON output:

```bash
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json \
  --exclude query_code \
  --json
```

## Notes on measurement and privacy

- Sizes are measured as UTF-8 bytes of compact JSON (`ensure_ascii=False`, `separators=(",", ":")`) over every field in each tool definition.
- Exclusion previews re-serialize the retained tool array so array delimiters (including `[]` = 2 bytes when empty) are counted accurately.
- Token counts are clearly labeled heuristic estimates (`ceil(utf8_bytes / 4)`), not measured model usage or billing savings. Actual context usage depends on host loading, formatting, and model tokenization.
- Reports output only tool names, measurements, and diagnostics; tool descriptions, schema bodies, and other source content are never emitted, and the input file is never modified.
