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

# ruff: noqa: TRY003
"""MiniMax connection rules shared by setup and offline inspection."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from powercontext.cli.authorization import normalize_authorization
from powercontext.cli.installation import SetupError
from powercontext.transport import normalize_client_url


def installation_filename(data_dir: Path) -> str:
    return hashlib.sha256(str(data_dir).encode()).hexdigest() + ".json"


def private_enabled(private: dict[str, Any] | None) -> bool:
    """A disabled private connection leaves the plugin entry active."""
    return private is not None and private.get("enabled", True)


def mcp_entry(config: dict[str, Any], *, required: bool = False) -> dict[str, Any] | None:
    entry = parse_mcp_entry(config, required=required)
    if entry:
        for key, value in entry.get("headers", {}).items():
            if key.lower() == "authorization":
                normalize_authorization(value)
    return entry


def parse_mcp_entry(config: dict[str, Any], *, required: bool = False) -> dict[str, Any] | None:
    """Validate the entry structure separately from the health of its literal Authorization header."""
    servers = config.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise SetupError("MiniMax mcpServers must be a JSON object")
    entry = servers.get("powercontext")
    if entry is None and not required:
        return None
    if not isinstance(entry, dict) or entry.get("type") != "streamable-http":
        raise SetupError("MiniMax powercontext MCP entry must use streamable-http")
    if not isinstance(entry.get("enabled", True), bool):
        raise SetupError("MiniMax MCP enabled must be a boolean")
    endpoint_url(entry)
    headers = entry.get("headers", {})
    if not isinstance(headers, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()
    ):
        raise SetupError("MiniMax MCP headers must be a string-valued object")
    if any("${" in value for value in headers.values()):
        raise SetupError("MiniMax private MCP headers must contain literal values")
    authorization = [value for key, value in headers.items() if key.lower() == "authorization"]
    if len(authorization) > 1:
        raise SetupError("MiniMax MCP has duplicate Authorization headers")
    return entry


def endpoint_url(entry: dict[str, Any]) -> str:
    value = entry.get("url")
    if not isinstance(value, str) or "${" in value:
        raise SetupError("MiniMax MCP URL must be a literal HTTP(S) endpoint")
    endpoint = normalize_client_url(value)
    if not endpoint.endswith("/mcp"):
        raise SetupError("MiniMax powercontext MCP URL must end in /mcp")
    return endpoint.removesuffix("/mcp")
