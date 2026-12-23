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

"""Immutable limits shared by the scheduler, workers and synchronous Artifact operations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from powercontext.builtin.runtime.config import RuntimeConfig


@dataclass(frozen=True, slots=True)
class WindowLimits:
    """Cumulative allowance at one binding and Source cursor."""

    attempts: int = 3
    requests: int = 512
    tokens: int = 64_000_000

    @classmethod
    def from_runtime(cls, runtime: RuntimeConfig) -> WindowLimits:
        return cls(
            attempts=runtime.artifact_processing_max_window_attempts,
            requests=runtime.artifact_processing_max_window_requests,
            tokens=runtime.artifact_processing_max_window_reserved_tokens,
        )


DEFAULT_WINDOW_LIMITS = WindowLimits()


@dataclass(frozen=True, slots=True)
class ProcessingPolicy:
    """Deployment-wide thresholds, independent of the dependency being called."""

    window_seconds: float
    failure_threshold: int
    min_scopes: int
    initial_cooldown_seconds: float
    max_cooldown_seconds: float
    window_limits: WindowLimits

    @classmethod
    def from_runtime(cls, runtime: RuntimeConfig) -> ProcessingPolicy:
        return cls(
            window_seconds=runtime.artifact_processing_recovery_window_seconds,
            failure_threshold=runtime.artifact_processing_recovery_failure_threshold,
            min_scopes=runtime.artifact_processing_recovery_min_scopes,
            initial_cooldown_seconds=runtime.artifact_processing_recovery_initial_cooldown_seconds,
            max_cooldown_seconds=runtime.artifact_processing_recovery_max_cooldown_seconds,
            window_limits=WindowLimits.from_runtime(runtime),
        )
