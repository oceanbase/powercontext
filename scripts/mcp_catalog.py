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

"""Inspect and export the Server's public MCP tool catalog without executing domain operations."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastmcp import Client
from mcp.types import Tool

from powercontext.server.app import create_app
from powercontext.server.mcp import create_mcp_server


def list_server_mcp_tools(*, handoff_report_enabled: bool = False) -> tuple[Tool, ...]:
    """List the Server's public MCP tools without executing domain operations."""

    async def inspect() -> tuple[Tool, ...]:
        async with Client(create_mcp_server(create_app(handoff_report_enabled=handoff_report_enabled))) as client:
            return tuple(await client.list_tools())

    return asyncio.run(inspect())


@lru_cache(maxsize=1)
def server_mcp_tools() -> tuple[Tool, ...]:
    """List the complete catalog, including opt-in Handoff reporting tools."""

    return list_server_mcp_tools(handoff_report_enabled=True)


def build_tools_list_response(tools: Sequence[Tool]) -> dict[str, Any]:
    """Serialize MCP Tool definitions as a complete ``tools/list`` JSON-RPC response."""

    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools],
        },
    }


def export_tools_list(output_path: Path | None, *, handoff_report_enabled: bool = False) -> dict[str, Any]:
    """Export the Server's MCP ``tools/list`` response to a file or stdout."""

    payload = build_tools_list_response(list_server_mcp_tools(handoff_report_enabled=handoff_report_enabled))
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if output_path is None:
        sys.stdout.write(serialized)
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(serialized, encoding="utf-8")
    return payload


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export PowerContext's MCP tools/list catalog as JSON without executing tools."
    )
    parser.add_argument(
        "--output",
        default="-",
        help="Destination JSON file path, or '-' to write to stdout (default: '-').",
    )
    parser.add_argument(
        "--include-handoff-report",
        action="store_true",
        help="Include opt-in Handoff reporting tools (handoff_report_enabled=True).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for exporting a complete MCP ``tools/list`` JSON snapshot."""

    args = _build_parser().parse_args(argv)
    output_path = None if args.output == "-" else Path(args.output)
    export_tools_list(output_path, handoff_report_enabled=args.include_handoff_report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
