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

"""Retain completed evidence even when the acceptance process fails to exit."""

import sys

import pytest

from tests.e2e import test_artifact_supervisor_real as acceptance


def test_supervisor_process_timeout_retains_complete_partial_report(tmp_path, monkeypatch):
    monkeypatch.setattr(acceptance, "ACCEPTANCE_PROCESS_TIMEOUT_SECONDS", 2)
    report = '{"status":"PASS","runtime_closed":true,"worker_failures":[]}'
    command = [
        sys.executable,
        "-u",
        "-c",
        "import time; print(" + repr(report) + ", flush=True); time.sleep(60)",
    ]
    with pytest.raises(pytest.fail.Exception, match="Supervisor process exceeded 2s") as failure:
        acceptance._run_acceptance(command, tmp_path)
    assert report in str(failure.value)
    assert (tmp_path / "logs/supervisor-initial.log").read_text(encoding="utf-8") == report + "\n"
