# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Inspect the Server's public MCP tool catalog without executing domain operations.

Run as a script to save a complete ``tools/list`` response for offline measurement with
``scripts/generate_mcp_tool_size_report.py``. The export lists tools and never calls one.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from mcp.shared.exceptions import McpError
from mcp.types import Tool

from powercontext.server.app import create_app
from powercontext.server.mcp import create_mcp_server


@lru_cache(maxsize=1)
def server_mcp_tools() -> tuple[Tool, ...]:
    """List the complete catalog, including opt-in Handoff reporting tools."""

    async def inspect() -> tuple[Tool, ...]:
        async with Client(create_mcp_server(create_app(handoff_report_enabled=True))) as client:
            return tuple(await client.list_tools())

    return asyncio.run(inspect())


HANDOFF_REPORT_TOOL = "get_handoff_report"
PLUGIN_TOOL_SEPARATOR = "__"
MAX_PAGES = 1000


async def _list_all_tools(client: Client[Any]) -> list[Tool]:
    """Follow every ``nextCursor`` so the export is never a single page of a longer catalog."""
    tools: list[Tool] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(MAX_PAGES):
        page = await client.list_tools_mcp(cursor=cursor)
        tools.extend(page.tools)
        # An empty string is a valid cursor; only a missing one ends the list.
        if page.nextCursor is None:
            return tools
        if page.nextCursor in seen:
            message = "the server repeated a tools/list cursor, so the catalog cannot be exported completely"
            raise RuntimeError(message)
        seen.add(page.nextCursor)
        cursor = page.nextCursor
    message = f"tools/list did not finish within {MAX_PAGES} pages"
    raise RuntimeError(message)


def tools_list_response(tools: list[Tool]) -> dict[str, Any]:
    """Shape tools as one complete JSON-RPC ``tools/list`` response, serialized as the MCP SDK sends it."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"tools": [tool.model_dump(by_alias=True, mode="json", exclude_none=True) for tool in tools]},
    }


async def _export(url: str | None, token: str | None, *, handoff_report_enabled: bool) -> list[Tool]:
    if url is None:
        target: Any = create_mcp_server(create_app(handoff_report_enabled=handoff_report_enabled))
    else:
        headers = {"Authorization": f"Bearer {token}"} if token else None
        target = StreamableHttpTransport(url, headers=headers)
    async with Client(target) as client:
        return await _list_all_tools(client)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Save a complete MCP tools/list response as JSON without calling tools."
    )
    parser.add_argument("--output", type=Path, required=True, help="file to write; use - for standard output")
    parser.add_argument("--url", help="MCP endpoint of a running Server, such as http://127.0.0.1:8000/mcp/")
    parser.add_argument(
        "--token-env",
        metavar="NAME",
        help="environment variable holding the Bearer token for --url; the token is never written to the export",
    )
    parser.add_argument(
        "--without-handoff-report",
        action="store_true",
        help="in-process export only: omit the optional Handoff reporting tool, as on a Server that disables it",
    )
    args = parser.parse_args(argv)
    if args.url is None and args.token_env is not None:
        parser.error("--token-env requires --url")
    if args.url is not None and args.without_handoff_report:
        parser.error("--without-handoff-report applies to in-process export; a running Server uses its own config")
    token = None
    if args.token_env is not None:
        token = os.environ.get(args.token_env)
        if not token:
            parser.error(f"environment variable {args.token_env} is empty or unset")

    try:
        tools = asyncio.run(_export(args.url, token, handoff_report_enabled=not args.without_handoff_report))
    except httpx.HTTPStatusError as error:
        hint = "; pass --token-env with the Server's Bearer token" if error.response.status_code == 401 else ""
        print(f"error: {args.url} answered HTTP {error.response.status_code}{hint}", file=sys.stderr)
        return 1
    except (httpx.HTTPError, McpError, RuntimeError) as error:
        print(f"error: cannot list tools from {args.url or 'the in-process Server'}: {error}", file=sys.stderr)
        return 1
    data = json.dumps(tools_list_response(tools), ensure_ascii=False, indent=2) + "\n"
    if str(args.output) == "-":
        sys.stdout.buffer.write(data.encode("utf-8"))
    else:
        args.output.write_text(data, encoding="utf-8")

    names = [tool.name for tool in tools]
    plugin_tools = [name for name in names if PLUGIN_TOOL_SEPARATOR in name]
    source = args.url or "in-process Server catalog"
    print(f"Exported {len(names)} tools from {source}.", file=sys.stderr)
    print(
        f"Optional Handoff reporting tool: {'present' if HANDOFF_REPORT_TOOL in names else 'absent'}", file=sys.stderr
    )
    print(f"Plugin tools: {', '.join(plugin_tools) if plugin_tools else 'none'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
