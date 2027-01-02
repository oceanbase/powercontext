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

"""Inspect the Server's public MCP tool catalog without executing domain operations."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path

from fastmcp import Client
from mcp.types import Tool

from powercontext.server.app import create_app
from powercontext.server.mcp import create_mcp_server


def list_server_mcp_tools(*, handoff_report_enabled: bool = True) -> tuple[Tool, ...]:
    """List the Server's public MCP tools with configurable opt-in tool flags."""

    async def inspect() -> tuple[Tool, ...]:
        async with Client(create_mcp_server(create_app(handoff_report_enabled=handoff_report_enabled))) as client:
            return tuple(await client.list_tools())

    return asyncio.run(inspect())


@lru_cache(maxsize=1)
def server_mcp_tools() -> tuple[Tool, ...]:
    """List the complete catalog, including opt-in Handoff reporting tools."""
    return list_server_mcp_tools(handoff_report_enabled=True)


def export_tools_list_payload(*, handoff_report_enabled: bool = True) -> dict[str, object]:
    """Build a complete MCP ``tools/list`` JSON-RPC response payload from the Server catalog."""
    tools = server_mcp_tools() if handoff_report_enabled else list_server_mcp_tools(handoff_report_enabled=False)
    serialized_tools = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": serialized_tools,
        },
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export the local PowerContext MCP tools/list catalog to JSON without running domain operations."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write the exported JSON response to this path (defaults to stdout).",
    )
    parser.add_argument(
        "--no-handoff-report",
        action="store_true",
        help="Exclude the opt-in Handoff reporting tools from the exported catalog.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    payload = export_tools_list_payload(handoff_report_enabled=not args.no_handoff_report)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.output is None:
        sys.stdout.write(rendered)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
