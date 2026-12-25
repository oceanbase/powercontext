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

"""Codex SessionStart hooks."""

from __future__ import annotations

import pytest

from tests.codex_plugin.lifecycle import codex_server as codex_server
from tests.codex_plugin.lifecycle import lifecycle_server as lifecycle_server
from tests.lifecycle_bootstrap import BootstrapContract, Hooks
from tests.lifecycle_support import BIND, RESOLVE, LifecycleServer, run_hook


@pytest.fixture
def hooks(codex_server: LifecycleServer, session_binding_module, recall_module) -> Hooks:
    return Hooks(
        session_binding_module,
        recall_module,
        session_binding_module.CODEX.bootstrap_state,
        "codex",
        "POWERCONTEXT_CODEX_",
        codex_server,
    )


class TestCodexBootstrap(BootstrapContract):
    @pytest.fixture(params=["startup", "resume", "clear", "compact", "restore", "fork"])
    def lifecycle(self, request) -> str:
        return request.param


def test_session_start_without_lifecycle_still_persists_session_binding(hooks: Hooks, tmp_path) -> None:
    assert run_hook(hooks.start, {"session_id": "session-1", "cwd": str(tmp_path)}) == ("", "")
    lookup, binding = hooks.server.requests
    assert lookup.path == RESOLVE
    session, shared, legacy = lookup.body["binding_keys"]
    assert session == {"integration": "codex", "kind": "session", "external_id": "session-1"}
    assert shared["integration"] == "shared" and legacy["integration"] == "codex"
    assert shared["external_id"] == legacy["external_id"] != str(tmp_path)
    assert not shared["external_id"].startswith("scp_")
    assert (binding.method, binding.path, binding.body) == ("PUT", BIND, {"key": session, "scope_id": "scope:test"})
