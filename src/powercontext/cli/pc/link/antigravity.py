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

from pathlib import Path

from powercontext.cli.pc.link.generic import MCP_SERVER_NAME, Addresses, AgentLink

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


def mcp_command(addresses: Addresses) -> list[str]:
    return ["agy", "mcp", "add", MCP_SERVER_NAME, addresses.mcp_url]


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


__all__ = ["LINK", "MCP_ONLY_NOTE", "mcp_command", "plugin_dir"]
