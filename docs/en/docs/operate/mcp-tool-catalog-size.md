---
title: Measure the MCP tool catalog
description: Save a complete MCP tools/list response, find the largest tool definitions, and preview a smaller tool set offline.
---

# Measure the MCP tool catalog

A host receives every tool definition from `tools/list` before it calls a tool. This guide shows which definitions
account for most of that catalog and how much a smaller tool set would remove. Run it from a source checkout.

The work has two separate steps:

1. **Export** saves one complete `tools/list` response to a file. It lists tools and never calls one.
2. **Report** reads that file offline. It needs no credentials, network access, or running Server, and it uses only
   the Python standard library.

The report does not change the input file, the Server, its tool registration, or any host configuration.

## Export a catalog

Choose the source that matches what you want to measure.

| Source | Command | Optional tools included |
| --- | --- | --- |
| Repository catalog | `uv run python scripts/mcp_catalog.py --output catalog.json` | The Handoff reporting tool `get_handoff_report`, as on a default Server |
| Repository catalog without Handoff reporting | `uv run python scripts/mcp_catalog.py --output catalog.json --without-handoff-report` | None, as with `POWERCONTEXT_SERVER_HANDOFF_REPORT_ENABLED=false` |
| Running local Server | `uv run python scripts/mcp_catalog.py --url http://127.0.0.1:8000/mcp/ --output catalog.json` | Whatever that Server enables, including plugin tools |

The repository catalog builds the Server's MCP projection in process. It has no plugins loaded, so plugin tools
appear only in an export from a running Server.

If the Server requires Bearer authentication, put the token in an environment variable and pass its name. The
token is sent only to `--url` and is never written to the export.

```bash
export PC_TOKEN="<server token>"
uv run python scripts/mcp_catalog.py --url http://127.0.0.1:8000/mcp/ --token-env PC_TOKEN --output catalog.json
```

The exporter follows every `nextCursor`, so the file always holds the complete catalog. It then prints the tool
count and the optional tools it found. Record those lines with your measurements:

```text
Exported 63 tools from http://127.0.0.1:8000/mcp/.
Optional Handoff reporting tool: present
Plugin tools: none
```

> [!NOTE]
> Any MCP client can produce the input instead. Save the JSON-RPC response object, for example
> `{"jsonrpc":"2.0","id":1,"result":{"tools":[...]}}`. For a paginated catalog, request every page, merge the tools
> into one `result.tools` array, and remove `nextCursor`. The export contains full descriptions and schemas, so
> keep it private.

## Report sizes

```bash
python3 scripts/generate_mcp_tool_size_report.py catalog.json
```

The report shows:

- **Tools**: the number of definitions in `result.tools`, including any optional tools present.
- **Tools array**: the UTF-8 byte length of the whole `result.tools` array, including brackets and commas.
- **Largest tool definitions**: the ten largest definitions by size, with their share of the array. Ties sort by name.
- **Estimated tokens**: a heuristic described in [Token estimate](#token-estimate).

Every size uses compact JSON: no whitespace between tokens, and non-ASCII characters written as UTF-8 rather than
`\u` escapes. Each definition is measured with all its fields, including fields the report does not display. The
compact empty array `[]` is two bytes.

## Preview exclusions

Pass exact tool names with `--exclude`, or put one name per line in a file and pass `--exclude-file`. In that file,
blank lines and lines starting with `#` are skipped.

```bash
python3 scripts/generate_mcp_tool_size_report.py catalog.json --exclude revise_candidate --exclude get_handoff_report
```

The report removes those names from a copy of the catalog and serializes the remaining array again, so the
delimiters are counted correctly. The preview lists:

- **Removed** and **Retained** names, in catalog order, with both counts.
- **Tools array** size before and after, the bytes removed, and the percentage reduction.
- **Unknown exclusions**: names that are not in the catalog. They remove nothing.
- **Repeated exclusions**: names given more than once. Each counts once.

Without exclusions, the preview equals the catalog. Excluding every tool leaves a two-byte array.

## JSON output

Add `--format json` for the same measurements in machine-readable form:

| Field | Meaning |
| --- | --- |
| `catalog` | `tool_count`, `array_bytes`, and `estimated_tokens` for the input catalog |
| `largest_tools` | Up to ten entries with `rank`, `name`, `bytes`, and `share_percent` |
| `preview.requested_exclusions` | Distinct requested names, in the order given |
| `preview.repeated_exclusions`, `preview.unknown_exclusions` | Names flagged as described above |
| `preview.removed`, `preview.retained` | Tool names, in catalog order |
| `preview.before`, `preview.after` | `tool_count`, `array_bytes`, and `estimated_tokens` for each array |
| `preview.bytes_removed`, `preview.reduction_percent` | Byte difference and its percentage of the input array, rounded to two decimals |
| `token_estimate` | The estimate's `label`, `method`, and `assumptions` |
| `note` | How the host affects actual context usage |

The text and JSON outputs contain only tool names, measurements, and diagnostics. They never include descriptions,
schemas, or other definition content.

## Token estimate

The report labels its token figure **Estimated tokens (heuristic, not measured)** and computes it as
`ceil(UTF-8 bytes / 4)`. It assumes:

- One token per four UTF-8 bytes on average. Real tokenizers differ by model and content.
- Non-ASCII text uses more bytes per character, so the ratio can over- or underestimate its tokens.
- Only the tools array is counted. Host wrapping, instructions, and tools from other servers are not.

Actual context usage depends on how the host loads, formats, and tokenizes tool definitions, including whether it
defers or filters tools. Use the report to compare tool sets, not to measure model usage or billing.

## Input errors

The report exits with status `2` and an `error:` message on standard error when it cannot measure the input.
Messages name the problem and the fix without quoting file content.

| Input | Fix |
| --- | --- |
| Invalid JSON, `NaN` or `Infinity`, a number too long or out of range to measure, a repeated object key, or non-UTF-8 text | Export the catalog again |
| A JSON-RPC `error` response, or no `result.tools` array | Save a successful, complete `tools/list` response |
| A `result.nextCursor` other than `null`, including an empty string, or a `result.resultType` other than `complete` | Finish the request, merge every page into one `result.tools` array and remove `nextCursor` |
| A malformed tool definition, as described below | Fix the definition on the server, then export the catalog again |
| Two definitions with the same name | Export a catalog with unique names; a host cannot load both |

Every definition is checked before anything is measured. The message gives the tool's index and field, such as
`result.tools[3].inputSchema.type`. The checks follow the MCP specification's `Tool` type:

- `name` is a non-empty string, and `inputSchema` is an object whose `type` is exactly `"object"`.
- `outputSchema`, when present, is an object. Its `type` is optional and can be any JSON Schema type.
- In both schemas, `properties` maps names to schemas, `required` is an array of strings, and `$schema` is a string.
- `title`, `description`, `annotations`, `icons`, `execution`, and `_meta`, when present, have the types that MCP
  defines.

Additional fields and JSON Schema keywords are accepted and measured. Schemas nested inside `properties` or other
keywords are not validated further.

## Reproduce a measurement

Export the repository catalog, then serialize it independently with a different serializer. The script prints the
largest definition's name and the array sizes before and after removing it:

```bash
uv run python scripts/mcp_catalog.py --output /tmp/catalog.json
uv run python - <<'PY'
import json
from pydantic_core import to_json

tools = json.load(open("/tmp/catalog.json", encoding="utf-8"))["result"]["tools"]
largest = min(tools, key=lambda tool: (-len(to_json(tool)), tool["name"]))
print(largest["name"], len(to_json(tools)), len(to_json([tool for tool in tools if tool is not largest])))
PY
```

Run the report with that name. Its `preview.before.array_bytes` and `preview.after.array_bytes` match the two sizes:

```bash
python3 scripts/generate_mcp_tool_size_report.py /tmp/catalog.json --exclude "<largest name>" --format json
```
