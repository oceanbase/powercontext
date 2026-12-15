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

"""Standard settings for any agent, and the shapes every ``pc link`` target shares.

Every target only renders text from :class:`Addresses`; none of them writes a file or runs the agent's CLI.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from powercontext.cli.pc import endpoints

LOCAL_API_KEY = "local"
GATEWAY_API_KEY_ENV = "PC_GATEWAY_API_KEY"
# Only this explicit command prints the Gateway's access key; every other output refers to it.
PRINT_KEY_COMMAND = ("pc", "link", "--print-key")
SHELL_KEY = f'"$({" ".join(PRINT_KEY_COMMAND)})"'
MCP_SERVER_NAME = "powercontext"
GATEWAY_PROTOCOLS = ("chat", "responses")


@dataclass(frozen=True)
class Addresses:
    """Where agents on this machine reach PowerContext, plus whether the Gateway expects its own key."""

    core: endpoints.Endpoint
    core_running: bool
    gateway: endpoints.Endpoint
    gateway_env: Path
    gateway_configured: bool
    gateway_key_required: bool

    @property
    def mcp_url(self) -> str:
        return endpoints.mcp_url(self.core.url)

    @property
    def model_url(self) -> str:
        return endpoints.gateway_model_url(self.gateway.url)

    @property
    def api_key(self) -> str | None:
        """The literal key an agent sends to the Gateway, or ``None`` when it must come from ``pc link --print-key``."""

        return None if self.gateway_key_required else LOCAL_API_KEY

    def shell_api_key(self) -> str:
        """The key as a shell word that can be pasted as is; a set Gateway key is fetched, never spelled out."""

        return SHELL_KEY if self.gateway_key_required else shlex.quote(LOCAL_API_KEY)

    def api_key_hint(self) -> str:
        return (
            f"the Gateway checks its access key; `{' '.join(PRINT_KEY_COMMAND)}` prints it from {self.gateway_env}"
            if self.gateway_key_required
            else "the Gateway does not check this key on this machine, but agents need a non-empty value"
        )


def shell_assignments(values: dict[str, str | None], addresses: Addresses) -> list[str]:
    """``NAME=value`` words for a shell; a missing value is the Gateway key, fetched when the command runs."""

    return [
        f"{name}={addresses.shell_api_key() if value is None else shlex.quote(value)}" for name, value in values.items()
    ]


@dataclass(frozen=True)
class AgentLink:
    """One ``pc link`` target."""

    name: str
    # The agent's CLI on PATH, or ``None`` when there is no single CLI to look for.
    executable: str | None
    # "gateway" when model traffic can go through the Gateway; "none" when only MCP applies.
    model_traffic: str
    summary: str
    legacy_plugin: Callable[[], Path | None]
    # The agent's own command that registers the MCP server, or ``None`` when there is none.
    mcp_command: Callable[[Addresses], list[str] | None]
    render: Callable[[Addresses, str | None, Path | None], list[str]]
    describe: Callable[[Addresses, str | None, Path | None], dict[str, object]]
    prompt_note: Callable[[Addresses], str]


def mcp_config(addresses: Addresses) -> dict[str, object]:
    """The ``mcpServers`` JSON that most agents accept for a streamable-HTTP server."""

    return {"mcpServers": {MCP_SERVER_NAME: {"type": "http", "url": addresses.mcp_url}}}


def environment(addresses: Addresses) -> dict[str, str | None]:
    return {"OPENAI_BASE_URL": addresses.model_url, "OPENAI_API_KEY": addresses.api_key}


def _render(addresses: Addresses, _model: str | None, _legacy: Path | None) -> list[str]:
    lines = [
        "# Any agent that speaks the OpenAI Chat Completions or Responses API.",
        "# Model traffic through the PowerContext Gateway. Set these only in the shell that starts the agent.",
        "# Do not put OPENAI_BASE_URL in a global shell profile such as ~/.zshrc or ~/.bashrc: every program started",
        "# from a shell would pick it up, including PowerContext Core, which could then send its own model calls to",
        "# the Gateway.",
        *(f"export {assignment}" for assignment in shell_assignments(environment(addresses), addresses)),
    ]
    lines.append(f"# OPENAI_API_KEY: {addresses.api_key_hint()}.")
    lines.extend([
        "",
        "# Memory tools through MCP (streamable HTTP), in the agent's MCP configuration:",
        json.dumps(mcp_config(addresses), separators=(",", ":")),
    ])
    return lines


def _describe(addresses: Addresses, _model: str | None, _legacy: Path | None) -> dict[str, object]:
    return {"environment": environment(addresses), "mcp_config": mcp_config(addresses)}


def _prompt_note(addresses: Addresses) -> str:
    return (
        "- For model traffic, point the agent's OpenAI-compatible provider at the model API above. "
        "If the agent cannot use a custom model address, connect the memory tools only."
    )


LINK = AgentLink(
    name="generic",
    executable=None,
    model_traffic="gateway",
    summary="OpenAI-compatible model API + MCP",
    legacy_plugin=lambda: None,
    mcp_command=lambda _addresses: None,
    render=_render,
    describe=_describe,
    prompt_note=_prompt_note,
)


__all__ = [
    "GATEWAY_API_KEY_ENV",
    "GATEWAY_PROTOCOLS",
    "LINK",
    "LOCAL_API_KEY",
    "MCP_SERVER_NAME",
    "PRINT_KEY_COMMAND",
    "Addresses",
    "AgentLink",
    "environment",
    "mcp_config",
    "shell_assignments",
]
