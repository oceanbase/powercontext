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

"""Antigravity: memory tools through MCP only, because it cannot send model traffic to a custom address."""

from __future__ import annotations

import subprocess
from pathlib import Path

from powercontext.cli.pc.link.generic import MCP_SERVER_NAME, Addresses, AgentLink
from powercontext.cli.pc.link.ledger import McpCli, Registered, failure

MCP_ONLY_NOTE = (
    "Antigravity cannot send model traffic to a custom address, so it connects to PowerContext through MCP only."
)


def plugin_dir() -> Path:
    """Where the legacy PowerContext plugin for Antigravity is installed."""

    return Path.home() / ".gemini" / "config" / "plugins" / MCP_SERVER_NAME


def legacy_plugin() -> Path | None:
    path = plugin_dir()
    try:
        return path if path.is_dir() else None
    except OSError:
        return None


def _add_arguments(name: str, url: str, token_env: str | None) -> list[str]:
    # Flags must come before the name. Header values end up in Antigravity's own settings in plain text.
    header = [] if token_env is None else ["--header", f"Authorization: Bearer ${token_env}"]
    return ["mcp", "add", *header, name, url]


def _parse_list(name: str, completed: subprocess.CompletedProcess[str]) -> Registered | None:
    """Read the ``NAME  TYPE  STATUS  COMMAND/URL`` table that ``agy mcp list`` prints."""

    if completed.returncode != 0:
        raise failure("agy mcp list", completed)  # noqa: TRY003
    for line in completed.stdout.splitlines():
        columns = line.split()
        if columns and columns[0] == name:
            return Registered(columns[-1] if len(columns) > 1 else None)
    return None


def mcp_command(addresses: Addresses) -> list[str]:
    return ["agy", *_add_arguments(MCP_SERVER_NAME, addresses.mcp_url, None)]


def _render(addresses: Addresses, _model: str | None, legacy: Path | None) -> list[str]:
    lines = [f"# {MCP_ONLY_NOTE}"]
    if legacy is None:
        lines.extend(["# Memory tools through MCP:", " ".join(mcp_command(addresses))])
    else:
        lines.extend([
            f"# The PowerContext Antigravity plugin is installed ({legacy}).",
            f"# It already registers the `{MCP_SERVER_NAME}` MCP server; adding it again would register it twice.",
            "# To use the standard setup instead, remove the plugin first, then run:",
            f"#   {' '.join(mcp_command(addresses))}",
        ])
    return lines


def _describe(addresses: Addresses, _model: str | None, _legacy: Path | None) -> dict[str, object]:
    return {"reason": MCP_ONLY_NOTE}


def _prompt_note(addresses: Addresses) -> str:
    return f"- Antigravity: {MCP_ONLY_NOTE} Run `{' '.join(mcp_command(addresses))}`."


MCP_CLI = McpCli(
    agent="antigravity",
    executable="agy",
    lookup_arguments=lambda _name: ["mcp", "list"],
    parse_lookup=_parse_list,
    # `agy mcp add` also updates an existing entry, so pc only runs it after `agy mcp list` shows the name is free.
    add_arguments=_add_arguments,
    remove_arguments=lambda name: ["mcp", "remove", name],
    token_in_header=True,
    # Antigravity keeps its settings under ~/.gemini, and pc does not move it elsewhere.
    default_root=lambda: Path.home() / ".gemini",
)

LINK = AgentLink(
    name="antigravity",
    executable="agy",
    model_traffic="none",
    summary="MCP only (no custom model address)",
    legacy_plugin=legacy_plugin,
    mcp_command=mcp_command,
    render=_render,
    describe=_describe,
    prompt_note=_prompt_note,
)


__all__ = ["LINK", "MCP_CLI", "MCP_ONLY_NOTE", "mcp_command", "plugin_dir"]
