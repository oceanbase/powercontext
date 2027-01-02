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

"""Typer CLI command for offline MCP tool catalog size reporting."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Literal

import typer

from powercontext.mcp_catalog_report import (
    McpCatalogReportError,
    analyze_mcp_catalog_file,
    parse_exclude_arguments,
    render_report,
    resolve_output_format,
    write_utf8_line,
)


def mcp_catalog_report(
    context: typer.Context,
    input_file: Annotated[
        Path,
        typer.Argument(help="Path to a complete MCP tools/list JSON response file containing result.tools."),
    ],
    exclude: Annotated[
        list[str] | None,
        typer.Option(
            "--exclude",
            help="Tool name to exclude in the preview. Repeat or separate multiple names with commas.",
        ),
    ] = None,
    output_format: Annotated[
        Literal["text", "json"] | None,
        typer.Option("--format", help="Output format: text (default) or json."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Shorthand for --format json."),
    ] = False,
) -> None:
    """Measure an offline MCP tools/list JSON export and preview excluding tool names."""

    overrides = context.meta.get("powercontext.client.overrides")
    parent_json = bool(getattr(overrides, "json_output", False))
    try:
        resolved_format = resolve_output_format(output_format, json_flag=json_output or parent_json)
        excludes = parse_exclude_arguments(exclude)
        report = analyze_mcp_catalog_file(input_file, exclude=excludes)
    except McpCatalogReportError as error:
        write_utf8_line(f"error: {error}", stream=sys.stderr)
        raise typer.Exit(code=2) from None
    write_utf8_line(render_report(report, resolved_format))
