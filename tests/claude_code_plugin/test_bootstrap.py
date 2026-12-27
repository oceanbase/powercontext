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

"""Claude Code SessionStart hooks."""

from __future__ import annotations

import pytest

from tests.lifecycle_bootstrap import START, BootstrapContract, Hooks
from tests.lifecycle_support import LifecycleServer, run_hook
from tests.lifecycle_support import lifecycle_server as lifecycle_server


@pytest.fixture
def hooks(lifecycle_server: LifecycleServer, session_start_module, hook_module, monkeypatch) -> Hooks:
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_SERVER_URL", lifecycle_server.url)
    return Hooks(
        session_start_module,
        hook_module,
        session_start_module.CLAUDE_CODE.bootstrap_state,
        "claude-code",
        "POWERCONTEXT_CLAUDE_",
        lifecycle_server,
    )


class TestClaudeBootstrap(BootstrapContract):
    @pytest.fixture(params=["startup", "resume", "clear", "compact", "fork"])
    def lifecycle(self, request) -> str:
        return request.param


def test_unsupported_source_sends_nothing(hooks: Hooks) -> None:
    assert run_hook(hooks.start, dict(START, source="restore")) == ("", "")
    assert not hooks.server.requests
