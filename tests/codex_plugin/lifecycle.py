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

"""Route the Codex plugin's MCP configuration to a test Server."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tests.lifecycle_support import LifecycleServer
from tests.lifecycle_support import lifecycle_server as lifecycle_server


@pytest.fixture
def codex_server(
    lifecycle_server: LifecycleServer, recall_module, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> LifecycleServer:
    # Codex takes the endpoint only from its installed .mcp.json, even for explicit settings.
    settings = sys.modules[recall_module.CodexPluginSettings.__module__]
    config = json.loads(settings._MCP_CONFIGURATION_PATH.read_text())
    config["mcpServers"]["powercontext"]["url"] = lifecycle_server.url + "/mcp"
    path = tmp_path / ".mcp.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(settings, "_MCP_CONFIGURATION_PATH", path)
    monkeypatch.delenv("POWERCONTEXT_EVAL_TRACE_PATH", raising=False)
    return lifecycle_server
