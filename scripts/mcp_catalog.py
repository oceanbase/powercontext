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

"""Inspect or export the Server's public MCP tool catalog without executing domain operations."""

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


def _list_tools(*, handoff_report_enabled: bool) -> list[Tool]:
    async def inspect() -> list[Tool]:
        async with Client(create_mcp_server(create_app(handoff_report_enabled=handoff_report_enabled))) as client:
            return await client.list_tools()

    return asyncio.run(inspect())


@lru_cache(maxsize=1)
def server_mcp_tools() -> tuple[Tool, ...]:
    """List the complete catalog, including opt-in Handoff reporting tools."""
    return tuple(_list_tools(handoff_report_enabled=True))


def export_mcp_tools_list(*, handoff_report_enabled: bool = True) -> dict[str, Any]:
    """Return a complete JSON-RPC tools/list response in the Server's MCP wire format."""
    tools = _list_tools(handoff_report_enabled=handoff_report_enabled)
    dumped = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
    return {"jsonrpc": "2.0", "id": 1, "result": {"tools": dumped}}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export the Server's MCP tools/list response without HTTP transport.")
    parser.add_argument("--output", type=Path, help="Write the response to this UTF-8 file instead of stdout.")
    parser.add_argument(
        "--handoff-report",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include Handoff Report tools, which the Server enables by default.",
    )
    arguments = parser.parse_args(argv)
    payload = export_mcp_tools_list(handoff_report_enabled=arguments.handoff_report)
    rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if arguments.output is None:
        sys.stdout.buffer.write(rendered.encode())
    else:
        arguments.output.write_text(rendered, encoding="utf-8")
        print(
            f"Exported {len(payload['result']['tools'])} tools "
            f"(handoff_report_enabled={arguments.handoff_report}) to {arguments.output}",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
