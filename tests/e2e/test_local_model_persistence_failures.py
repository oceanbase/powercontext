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

"""Focused regression tests for local model persistence E2E failure diagnostics."""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

import httpx
import pytest

import tests.e2e.test_local_model_persistence_e2e as live_test
from powercontext.service.model import ServiceError
from tests.e2e.test_local_model_persistence_e2e import (
    _build_live_workspace,
    _http_failure,
    _plan_step,
    _step_failure,
    _unused_port,
)
from tests.test_ops import _apply_request, _request

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="Subprocess Server launcher requires POSIX shell script shim",
)


def _install_failing_powercontext_shim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    marker: str,
    exit_code: int,
) -> None:
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    fake_python = fake_bin / "python"
    if not fake_python.exists():
        fake_python.symlink_to(sys.executable)
    fake_cli = fake_bin / "powercontext"
    fake_cli.write_text(
        f"#!/bin/sh\necho {shlex.quote(marker)} >&2\nexit {exit_code}\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o700)
    monkeypatch.setattr(sys, "executable", str(fake_python))


def test_real_server_adapter_retains_start_error_and_log_marker_on_nonzero_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = "LIVE_SERVER_FAIL_MARKER: bind failed on test port"
    _install_failing_powercontext_shim(tmp_path, monkeypatch, marker=marker, exit_code=17)

    _target, adapter, _ops, _data_dir, _env_file, _endpoint = _build_live_workspace(
        tmp_path,
        "ws-direct",
        _unused_port(),
        start_immediately=False,
    )
    assert adapter.start_error is None
    assert f"<cannot read {adapter.log_path}:" in adapter.failure_detail()

    with pytest.raises(ServiceError) as exc_info:
        adapter.start(reload_definition=False)

    assert adapter.start_error is not None
    assert str(exc_info.value) == adapter.start_error
    assert "exit=17" in adapter.start_error
    assert adapter.failure_detail().count(marker) == 1
    assert marker in adapter.log_path.read_text(encoding="utf-8")


def test_step_failure_formats_full_ops_result_start_error_and_log_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = "OPS_STEP_FAIL_MARKER: startup crash"
    _install_failing_powercontext_shim(tmp_path, monkeypatch, marker=marker, exit_code=23)

    _target, adapter, ops, _data_dir, _env_file, _endpoint = _build_live_workspace(
        tmp_path,
        "ws-ops",
        _unused_port(),
        start_immediately=False,
    )

    result = ops.handle(_apply_request(_plan_step(ops, adapter, "start"), "start-fail"))
    assert result["outcome"] != "succeeded"

    detail = _step_failure("start-fail", result, adapter)
    expected_result_json = json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False, default=str)

    assert type(detail) is str
    assert "start-fail" in detail
    assert expected_result_json in detail
    assert adapter.start_error is not None
    assert adapter.start_error in detail
    assert marker in detail


def test_first_preflight_failure_includes_adapter_diagnostics(tmp_path: Path) -> None:
    _, adapter, ops, *_ = _build_live_workspace(tmp_path, "ws-preflight", _unused_port(), start_immediately=False)
    adapter.start_error = "previous startup failed"
    adapter.log_path.write_text("server log marker\n", encoding="utf-8")
    options = {"invalid_option": True}
    result = ops.handle(_request("preflight", operation="start", options=options))
    assert result["error"]["code"] == "invalid_request"

    with pytest.raises(AssertionError) as exc_info:
        _plan_step(ops, adapter, "start", **options)

    (detail,) = exc_info.value.args
    assert isinstance(detail, str)
    assert "preflight:start" in detail
    assert json.dumps(result, indent=2, sort_keys=True) in detail
    assert "previous startup failed" in detail
    assert "server log marker" in detail


def test_startup_timeout_terminates_process_and_reports_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_failing_powercontext_shim(tmp_path, monkeypatch, marker="unused", exit_code=17)
    _, adapter, *_ = _build_live_workspace(tmp_path, "ws-timeout", _unused_port(), start_immediately=False)
    monkeypatch.setattr(live_test, "SERVER_STARTUP_TIMEOUT_SECONDS", 0.0)

    with pytest.raises(ServiceError, match=r"readiness timeout \(0s\)"):
        adapter.start(reload_definition=False)

    assert adapter.process is None
    assert "readiness timeout (0s)" in adapter.failure_detail()


def test_failed_start_diagnostics_survive_successful_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = "original startup failure"
    _install_failing_powercontext_shim(tmp_path, monkeypatch, marker=marker, exit_code=17)
    _, adapter, *_ = _build_live_workspace(tmp_path, "ws-rollback", _unused_port(), start_immediately=False)

    with pytest.raises(ServiceError):
        adapter.start(reload_definition=False)

    def rollback_start() -> None:
        with adapter.log_path.open("a", encoding="utf-8") as log:
            log.write("rollback started\n")

    monkeypatch.setattr(adapter, "_start_server", rollback_start)
    adapter.start(reload_definition=False)
    detail = adapter.failure_detail()
    assert "exit=17" in detail
    assert detail.count(marker) == 1


def test_http_failure_reports_response_and_workspace_log(tmp_path: Path) -> None:
    _, adapter, *_ = _build_live_workspace(tmp_path, "ws-http", _unused_port(), start_immediately=False)
    adapter.log_path.write_text("workspace log marker\n", encoding="utf-8")
    response = httpx.Response(503, text="response marker")

    detail = _http_failure(response, adapter)
    assert "503" in detail
    assert "response marker" in detail
    assert "workspace log marker" in detail
