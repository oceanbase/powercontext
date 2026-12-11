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

"""Focused regressions for real local Server startup failures."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from powercontext.service.model import ServiceError
from tests.e2e.test_local_model_persistence_e2e import (
    _build_live_workspace,
    _unused_port,
)


def test_real_server_start_failure_retains_reason_and_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    python = fake_bin / "python"
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o700)
    powercontext = fake_bin / "powercontext"
    powercontext.write_text(
        "#!/bin/sh\necho 'fixture startup marker' >&2\nexit 3\n",
        encoding="utf-8",
    )
    powercontext.chmod(0o700)
    monkeypatch.setattr(sys, "executable", str(python))

    _target, adapter, _ops, _data, _env, _url = _build_live_workspace(
        tmp_path, "failing-start", _unused_port(), start_immediately=False
    )
    with pytest.raises(ServiceError) as failure:
        adapter.start(reload_definition=False)
    assert getattr(adapter, "start_error", None) == str(failure.value)
    assert "Server exited unexpectedly" in str(failure.value)
    assert "fixture startup marker" in str(failure.value)
