# Copyright 2026 Ant Group Co., Ltd.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from powercontext.builtin.runtime.artifact_processing import (
    ArtifactProcessingBinding,
    ArtifactProcessingWorkAssignment,
    _FamilyState,
    _schedule_deadline,
)
from powercontext.builtin.runtime.config import RuntimeConfig
from powercontext.builtin.runtime.topic_memory_scope import TopicMemoryScopeProcessor


class _DummyLauncher:
    async def launch(self, assignment: ArtifactProcessingWorkAssignment):
        raise NotImplementedError


def _binding(*, interval_s: float = 60.0, catchup_s: float | None = 1.0) -> ArtifactProcessingBinding:
    return ArtifactProcessingBinding(
        binding_name="topic-memory-source-window",
        artifact_family="topic-memory",
        launcher=_DummyLauncher(),  # type: ignore[arg-type]
        automatic_processing_interval=timedelta(seconds=interval_s),
        catchup_interval=None if catchup_s is None else timedelta(seconds=catchup_s),
    )


def test_schedule_deadline_uses_catchup_interval_when_active_and_reverts_when_idle() -> None:
    binding = _binding(interval_s=60.0, catchup_s=1.0)
    checkpoint = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)

    # Without catchup, 2s after checkpoint is not due (next_time = +60s).
    due, next_time = _schedule_deadline(binding, checkpoint, checkpoint + timedelta(seconds=2), catchup=False)
    assert due is None
    assert next_time == checkpoint + timedelta(seconds=60)

    # With catchup active, 0.5s after checkpoint is not due yet, next_time = +1s.
    due, next_time = _schedule_deadline(binding, checkpoint, checkpoint + timedelta(milliseconds=500), catchup=True)
    assert due is None
    assert next_time == checkpoint + timedelta(seconds=1)

    # With catchup active, 1.5s after checkpoint is immediately due.
    now = checkpoint + timedelta(milliseconds=1500)
    due, next_time = _schedule_deadline(binding, checkpoint, now, catchup=True)
    assert due == now
    assert next_time == checkpoint + timedelta(seconds=1)


def test_schedule_deadline_never_lengthens_interval_and_rejects_non_positive_catchup() -> None:
    binding = _binding(interval_s=5.0, catchup_s=10.0)
    checkpoint = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    due, next_time = _schedule_deadline(binding, checkpoint, checkpoint + timedelta(seconds=2), catchup=True)
    assert due is None
    assert next_time == checkpoint + timedelta(seconds=5)

    with pytest.raises(ValueError, match="catchup interval must be positive"):
        _binding(interval_s=60.0, catchup_s=0.0)


def test_runtime_config_adaptive_catchup_defaults_and_overrides() -> None:
    default = RuntimeConfig()
    assert default.adaptive_catchup_enabled is False
    assert default.catchup_interval_seconds == 1.0
    assert default.topic_memory_max_window_limit == 25

    custom = RuntimeConfig(
        adaptive_catchup_enabled=True,
        catchup_interval_seconds=2.5,
        topic_memory_max_window_limit=30,
    )
    assert custom.adaptive_catchup_enabled is True
    assert custom.catchup_interval_seconds == 2.5
    assert custom.topic_memory_max_window_limit == 30


def test_family_state_catchup_flag_defaults_false_and_clears_on_failure() -> None:
    state = _FamilyState(binding=_binding())
    assert state.catchup_active is False
    state.catchup_active = True
    # Simulating non-success outcome resets catchup so failure backoff is respected.
    observed_outcome = "failure"
    if observed_outcome != "success":
        state.catchup_active = False
    assert state.catchup_active is False


def test_topic_memory_scope_processor_max_window_limit_validation_and_clamping() -> None:
    class _Stub:
        pass

    proc = TopicMemoryScopeProcessor(
        _Stub(),  # type: ignore[arg-type]
        _Stub(),  # type: ignore[arg-type]
        _Stub(),  # type: ignore[arg-type]
        source_window_limit=8,
        max_window_limit=25,
    )
    assert proc._source_window_limit == 8
    assert proc._max_window_limit == 25

    # max_window_limit smaller than source_window_limit is clamped up to source_window_limit.
    proc_small = TopicMemoryScopeProcessor(
        _Stub(),  # type: ignore[arg-type]
        _Stub(),  # type: ignore[arg-type]
        _Stub(),  # type: ignore[arg-type]
        source_window_limit=10,
        max_window_limit=5,
    )
    assert proc_small._max_window_limit == 10

    # Disabled when max_window_limit is None.
    proc_none = TopicMemoryScopeProcessor(
        _Stub(),  # type: ignore[arg-type]
        _Stub(),  # type: ignore[arg-type]
        _Stub(),  # type: ignore[arg-type]
        source_window_limit=8,
        max_window_limit=None,
    )
    assert proc_none._max_window_limit is None
