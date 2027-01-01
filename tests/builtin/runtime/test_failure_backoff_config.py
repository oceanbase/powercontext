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

"""Tests for configurable background failure backoff ceiling."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from powercontext.builtin.runtime.config import RuntimeConfig
from powercontext.builtin.runtime.processing_schedule import retry_delay_seconds


def test_failure_backoff_max_seconds_config_and_schedule_cap() -> None:
    assert RuntimeConfig().failure_backoff_max_seconds == 600.0
    custom = RuntimeConfig(failure_backoff_max_seconds=60.0)
    assert custom.failure_backoff_max_seconds == 60.0

    # High failure count is capped at the configured failure_backoff_max_seconds (default 600s).
    default_capped = retry_delay_seconds("scp_test", 10, cap_seconds=RuntimeConfig().failure_backoff_max_seconds)
    assert default_capped == 600.0
    custom_capped = retry_delay_seconds("scp_test", 10, cap_seconds=custom.failure_backoff_max_seconds)
    assert custom_capped == 60.0


@pytest.mark.parametrize("value", [0, -1, True, float("inf"), float("nan")])
def test_invalid_failure_backoff_cap(value: float) -> None:
    with pytest.raises(ValidationError):
        RuntimeConfig(failure_backoff_max_seconds=value)
