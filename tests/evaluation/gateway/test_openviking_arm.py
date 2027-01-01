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
"""Body-free observations from the managed compaction adapter."""

import asyncio
from types import SimpleNamespace

import pytest
from openviking_arm import observe_cuts, preflight


def test_missing_checkout_fails_before_model_start(tmp_path, monkeypatch):
    monkeypatch.setenv("OV", str(tmp_path / "absent"))
    with pytest.raises(FileNotFoundError):
        preflight()


def test_failed_summary_preserving_previous_cut_is_not_adoption():
    events = []

    async def compact(kernel, request, *, failed):
        if failed:
            request.metrics["compaction_failed"] = "summary_empty"
        else:
            request.index += 1

    def report(**fields):
        events.append(fields)

    observed = observe_cuts(compact, lambda request: request.index, report)
    request = SimpleNamespace(index=-1, capture_chain=["anchor1", "anchor2"], metrics={})
    for failed in (False, False, True):
        asyncio.run(observed(None, request, failed=failed))
    assert events == [
        {"cut": 1, "applied": True, "failed": False},
        {"cut": 2, "applied": True, "failed": False},
        {"cut": 2, "applied": False, "failed": True},
    ]
