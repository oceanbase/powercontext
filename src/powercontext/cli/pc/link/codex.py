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

"""Codex: model traffic through the Gateway's Responses route with a separate profile, memory tools through MCP.

The profile lives in its own ``$CODEX_HOME/powercontext-gateway.config.toml`` so ``config.toml`` stays untouched.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from powercontext.cli.pc.link.generic import MCP_SERVER_NAME, Addresses, AgentLink, shell_assignments

PROFILE_NAME = "powercontext-gateway"
PROVIDER_NAME = "powercontext-gateway"
KEY_ENV = "PC_GATEWAY_KEY"
MODEL_PLACEHOLDER = "<model>"
# Turn off the legacy plugin's prompt-time recall and capture so the Gateway alone adds context.
LEGACY_PLUGIN_ENVIRONMENT = {
    "POWERCONTEXT_CODEX_PROMPT_RECALL": "false",
    "POWERCONTEXT_CODEX_CAPTURE_PROMPTS": "false",
}


def codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def profile_path() -> Path:
    return codex_home() / f"{PROFILE_NAME}.config.toml"


def legacy_plugin() -> Path | None:
    """Return the first cached copy of the PowerContext Codex plugin, if one is installed."""

    cache = codex_home() / "plugins" / "cache"
    try:
        return next((path for path in sorted(cache.glob(f"*/{MCP_SERVER_NAME}")) if path.is_dir()), None)
    except OSError:
        return None


def profile(addresses: Addresses, model: str | None) -> str:
    return "\n".join([
        f"model = {json.dumps(model or MODEL_PLACEHOLDER)}",
        f'model_provider = "{PROVIDER_NAME}"',
        "",
        f"[model_providers.{PROVIDER_NAME}]",
        'name = "PowerContext gateway"',
        f"base_url = {json.dumps(addresses.model_url)}",
        'wire_api = "responses"',
        f'env_key = "{KEY_ENV}"',
    ])


def environment(addresses: Addresses, legacy: Path | None) -> dict[str, str | None]:
    """Variables for the Codex process; the key is ``None`` when it comes from ``pc link --print-key``."""

    values: dict[str, str | None] = dict(LEGACY_PLUGIN_ENVIRONMENT) if legacy is not None else {}
    values[KEY_ENV] = addresses.api_key
    return values


def launch_command(addresses: Addresses, legacy: Path | None) -> str:
    prefix = " ".join(shell_assignments(environment(addresses, legacy), addresses))
    return f"{prefix} codex --profile {PROFILE_NAME}"


def mcp_command(addresses: Addresses) -> list[str]:
    return ["codex", "mcp", "add", MCP_SERVER_NAME, "--url", addresses.mcp_url]


def _render(addresses: Addresses, model: str | None, legacy: Path | None) -> list[str]:
    lines = [
        "# Codex: model traffic through the PowerContext Gateway (Responses API), memory tools through MCP.",
        f"# Your {codex_home() / 'config.toml'} is not changed. Save this profile as {profile_path()}:",
        profile(addresses, model),
    ]
    if model is None:
        lines.append(f"# Replace {MODEL_PLACEHOLDER} with a model your upstream AI API serves, or rerun with --model.")
    lines.extend(["", "# Start Codex with the profile:", launch_command(addresses, legacy)])
    lines.append(f"# {KEY_ENV}: {addresses.api_key_hint()}.")
    lines.append("")
    if legacy is None:
        lines.extend(["# Memory tools through MCP:", " ".join(mcp_command(addresses))])
    else:
        lines.extend([
            f"# The PowerContext Codex plugin is installed ({legacy}).",
            f"# It already registers the `{MCP_SERVER_NAME}` MCP server, so do not add a second one.",
            "# The two POWERCONTEXT_CODEX_* settings above stop the plugin from adding memory to prompts as well,",
            "# so memory is not injected twice while the Gateway handles it.",
        ])
    lines.extend(["", "# Codex uses the Responses API, so your upstream AI API must support it."])
    return lines


def _describe(addresses: Addresses, model: str | None, legacy: Path | None) -> dict[str, object]:
    return {
        "wire_api": "responses",
        "profile_name": PROFILE_NAME,
        "profile_path": str(profile_path()),
        "profile": profile(addresses, model),
        "model": model,
        "environment": environment(addresses, legacy),
        "launch_command": launch_command(addresses, legacy),
    }


def _prompt_note(addresses: Addresses) -> str:
    return (
        f"- Codex: put the model provider in a separate profile file `$CODEX_HOME/{PROFILE_NAME}.config.toml` "
        f'(`wire_api = "responses"`, `env_key = "{KEY_ENV}"`) and start Codex with `--profile {PROFILE_NAME}`; '
        f"do not edit `config.toml` for the model. Add memory tools with `{' '.join(mcp_command(addresses))}`."
    )


LINK = AgentLink(
    name="codex",
    executable="codex",
    model_traffic="gateway",
    summary="models through the Gateway (Responses) + MCP",
    legacy_plugin=legacy_plugin,
    mcp_command=mcp_command,
    render=_render,
    describe=_describe,
    prompt_note=_prompt_note,
)


__all__ = ["LEGACY_PLUGIN_ENVIRONMENT", "LINK", "PROFILE_NAME", "codex_home", "mcp_command", "profile_path"]
