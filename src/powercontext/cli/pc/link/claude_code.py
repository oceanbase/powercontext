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

"""Claude Code: memory tools through MCP only.

Claude Code sends model traffic with the Anthropic Messages API, which the Gateway does not serve.
"""

from __future__ import annotations

import os
from pathlib import Path

from powercontext.cli.pc.link.generic import MCP_SERVER_NAME, Addresses, AgentLink

MESSAGES_API_NOTE = (
    "Claude Code speaks the Anthropic Messages API, which the PowerContext Gateway does not provide; "
    "connect it through MCP only and keep its own model settings."
)


def claude_config_dir() -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def legacy_plugin() -> Path | None:
    """Return the first cached copy of the PowerContext Claude Code plugin, if one is installed."""

    cache = claude_config_dir() / "plugins" / "cache"
    try:
        return next((path for path in sorted(cache.glob(f"*/{MCP_SERVER_NAME}")) if path.is_dir()), None)
    except OSError:
        return None


def mcp_command(addresses: Addresses) -> list[str]:
    return ["claude", "mcp", "add", "--transport", "http", "--scope", "user", MCP_SERVER_NAME, addresses.mcp_url]


def _render(addresses: Addresses, _model: str | None, legacy: Path | None) -> list[str]:
    lines = [
        "# Claude Code speaks the Anthropic Messages API, which the PowerContext Gateway does not provide.",
        "# Connect it through MCP only; keep Claude Code's own model settings as they are.",
    ]
    if legacy is None:
        lines.extend(["# Memory tools through MCP:", " ".join(mcp_command(addresses))])
    else:
        lines.extend([
            f"# The PowerContext Claude Code plugin is installed ({legacy}).",
            f"# It already registers the `{MCP_SERVER_NAME}` MCP server; do not add a second one.",
            "# To use the standard setup instead, remove the plugin first, then run:",
            f"#   {' '.join(mcp_command(addresses))}",
        ])
    return lines


def _describe(addresses: Addresses, _model: str | None, _legacy: Path | None) -> dict[str, object]:
    return {"reason": MESSAGES_API_NOTE}


def _prompt_note(addresses: Addresses) -> str:
    return f"- Claude Code: {MESSAGES_API_NOTE} Run `{' '.join(mcp_command(addresses))}`."


LINK = AgentLink(
    name="claude-code",
    executable="claude",
    model_traffic="none",
    summary="MCP only (Anthropic Messages API is not served by the Gateway)",
    legacy_plugin=legacy_plugin,
    mcp_command=mcp_command,
    render=_render,
    describe=_describe,
    prompt_note=_prompt_note,
)


__all__ = ["LINK", "MESSAGES_API_NOTE", "claude_config_dir", "mcp_command"]
