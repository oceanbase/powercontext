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
from powercontext.server.settings import HandoffReportConfig

DEFAULT_HANDOFF_REPORT_ENABLED = HandoffReportConfig().enabled


@lru_cache(maxsize=1)
def server_mcp_tools() -> tuple[Tool, ...]:
    """List the complete catalog, including Handoff reporting tools."""

    async def inspect() -> tuple[Tool, ...]:
        async with Client(create_mcp_server(create_app(handoff_report_enabled=True))) as client:
            return tuple(await client.list_tools())

    return asyncio.run(inspect())


def export_tools_list_response(*, handoff_report_enabled: bool = DEFAULT_HANDOFF_REPORT_ENABLED) -> dict[str, Any]:
    """Build a complete JSON-RPC tools/list response matching the Server's MCP wire format.

    Defaults to the Server's Handoff reporting setting (enabled).
    """

    async def inspect() -> list[dict[str, Any]]:
        async with Client(create_mcp_server(create_app(handoff_report_enabled=handoff_report_enabled))) as client:
            tools = await client.list_tools()
            return [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]

    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": asyncio.run(inspect()),
        },
    }


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export a complete local PowerContext MCP tools/list JSON response without executing domain operations."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write the exported JSON response to this file instead of stdout.",
    )
    parser.add_argument(
        "--handoff-report-enabled",
        action=argparse.BooleanOptionalAction,
        default=DEFAULT_HANDOFF_REPORT_ENABLED,
        help=(
            "Include Handoff reporting tools (get_handoff_report) in the exported catalog "
            "(enabled by default to match Server defaults; pass --no-handoff-report-enabled to omit them)."
        ),
    )
    args = parser.parse_args(argv)
    payload = export_tools_list_response(handoff_report_enabled=args.handoff_report_enabled)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if args.output is None:
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is not None:
            sys.stdout.flush()
            buffer.write(serialized.encode("utf-8"))
            buffer.flush()
        else:
            sys.stdout.write(serialized)
            sys.stdout.flush()
    else:
        args.output.write_text(serialized, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
