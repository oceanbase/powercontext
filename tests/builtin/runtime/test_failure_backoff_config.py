"""Tests for configurable background failure backoff ceiling."""

from __future__ import annotations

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
