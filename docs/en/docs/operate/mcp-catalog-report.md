---
title: Measure MCP tool catalog size offline
description: Export a complete MCP tools/list catalog, measure compact UTF-8 sizes, and preview tool exclusions offline.
---

# Measure MCP tool catalog size offline

`scripts/mcp_catalog_report.py` reports which tool definitions account for most of an MCP `tools/list` catalog and
previews the catalog after excluding tools by name. Export and analysis are separate steps. The report reads a saved
JSON file, uses only the Python standard library, needs no credentials or network access, and changes neither the
input file nor the Server.

## Export a complete `tools/list` response

### From the repository catalog helper

The helper lists the in-process Server catalog without HTTP transport or a database:

```bash
# Server default: Handoff Report enabled
uv run python scripts/mcp_catalog.py --output /tmp/mcp-tools-list.json

# Handoff Report disabled (POWERCONTEXT_SERVER_HANDOFF_REPORT_ENABLED=false)
uv run python scripts/mcp_catalog.py --no-handoff-report --output /tmp/mcp-tools-list-no-handoff.json
```

The helper prints the tool count and the Handoff Report setting to standard error. Record that setting with the
results, because it decides whether `get_handoff_report` is in the catalog. The helper loads no plugins, so its
catalog has no plugin tools; export from a local Server to measure them.

### From a local Server

With a Server running at `http://127.0.0.1:8000`, request `tools/list` from `/mcp/`. The Python step unwraps a
`text/event-stream` response and also accepts plain JSON:

```bash
curl --fail --silent --show-error \
  --request POST \
  --header 'Content-Type: application/json' \
  --header 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' \
  http://127.0.0.1:8000/mcp/ \
| python3 -c '
import json, sys
raw = sys.stdin.read().strip()
for line in raw.splitlines():
    if line.startswith("data:"):
        raw = line[5:].strip()
        break
print(json.dumps(json.loads(raw), indent=2, ensure_ascii=False))
' > /tmp/mcp-tools-list.json
```

If the Server requires bearer authentication, add `--header "Authorization: Bearer ${POWERCONTEXT_CLIENT_API_TOKEN}"`.

`result.nextCursor` must be absent or `null`. Even an empty string indicates another page. Fetch all pages
and merge the tools into one `result.tools` array before running the report.

## Run the report

Use Python 3.11 or later. No virtual environment or `powercontext` installation is needed:

```bash
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json --json
```

Pass `-` to read the catalog from standard input. Input is read as UTF-8 and output is written as UTF-8.

| Field | Meaning |
| --- | --- |
| `tool_count` | Number of tool definitions in `result.tools`, including optional tools when present |
| `total_bytes` | UTF-8 bytes of the `result.tools` array serialized with `separators=(",", ":")` and `ensure_ascii=False`, with every field included; `[]` is 2 bytes |
| `largest_tools` | Up to 10 largest tool definitions by the same measure, ties ordered by `name` |
| `token_estimate` | Heuristic token estimate with its method, assumptions, and caveat |
| `exclusion_preview` | Removed and retained names and counts, the retained array size `after_bytes`, its byte difference from `total_bytes` and percentage reduction, and unknown and repeated names |

The report accepts a JSON-RPC 2.0 success response with a string or integer `id`, or a JSON object containing
only `result`. If present, `result._meta` must be an object.

Each tool needs a unique, non-empty `name` and an `inputSchema`. Both `inputSchema` and the optional
`outputSchema` must declare `"type": "object"` at the root. At that level, `properties` must map names to
object or boolean schemas and `required` must be an array of unique strings. Both fields are optional.
The report also checks the types of `title`, `description`, `annotations`, `icons`, `_meta`, and `execution`
when present. Invalid or incomplete exports produce an error and exit code 1.

## Preview exclusions

Repeat `--exclude`, or pass a UTF-8 text file to `--exclude-file` with one name per line. The report ignores blank
lines and lines starting with `#`. It rejects lines starting with `{` or `[` so a catalog supplied by mistake
cannot appear in the list of unknown names.

```bash
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json \
  --exclude revise_candidate \
  --exclude acknowledge_handoff \
  --json
```

The preview works on an in-memory copy and re-serializes the retained array, so brackets and commas are counted
exactly. Excluding every tool leaves `[]`, which is 2 bytes. A name given more than once is counted once and listed in
`duplicate_exclusions`. A name absent from the catalog is listed in `unknown_names` and does not stop the preview.

## Token estimate and output

The estimate uses `character:weighted@1`: `ceil((ascii_chars + 4 * non_ascii_chars) / 4)` over the compact tools
array, roughly four ASCII characters or one non-ASCII character per token. It is not measured model usage or billing
savings. Actual context usage depends on how the host loads tools, how it formats them, and how the target model
tokenizes them.

Both outputs contain only tool names, measurements, and diagnostics. Descriptions, `inputSchema` and `outputSchema`
bodies, annotations, and other fields count toward the sizes but never appear in the report.
