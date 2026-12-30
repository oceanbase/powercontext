# Copyright (c) 2026 OceanBase.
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

"""Serializable, domain-independent Scope invocation and Worker contracts."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from powercontext.builtin.dynamic import Values
from powercontext.builtin.inference.observability import ProviderObservationReport
from powercontext.builtin.processing_diagnostics import ProcessingDiagnostics, processing_error_code

if TYPE_CHECKING:
    from powercontext.builtin.runtime.config import BuiltinConfig


@dataclass(frozen=True, slots=True)
class WorkerParameters:
    """Business values pinned at dispatch, including when reusing a child."""

    recall_fts_weight: float
    recall_vector_weight: float
    topic_memory_generation_concurrency: int
    options: tuple[tuple[str, float | int | None], ...] = ()
    cached_input_ratio: float | None = None

    @classmethod
    def from_values(cls, values: Values) -> WorkerParameters:
        # Never forward arbitrary Server settings, headers or credentials to a task.
        keys = (
            "memory_rerank_candidate_limit",
            "source_window_limit",
            "profile_max_sources_per_window",
            "topic_memory_source_window_limit",
            "topic_memory_history_max_candidates",
            "topic_memory_history_min_candidates",
            "topic_memory_history_rrf_threshold",
            "atomic_memory_related_max_distance",
            "atomic_memory_related_page_size",
            "atomic_memory_comparison_batch_size",
            "atomic_memory_restore_retry_budget",
            "atomic_memory_preview_ttl_seconds",
            "decision_observation_retention_days",
        )
        return cls(
            values["recall_fts_weight"],
            values["recall_vector_weight"],
            values["topic_memory_generation_concurrency"],
            tuple((name, values[name]) for name in keys),
            values["prefix_extraction_cached_input_ratio"],
        )

    def apply(self, config: BuiltinConfig) -> BuiltinConfig:
        # Keep resources, credentials and the loaded static settings of the parent.
        runtime = config.runtime.model_copy(
            update={
                **dict(self.options),
                "recall_fts_weight": self.recall_fts_weight,
                "recall_vector_weight": self.recall_vector_weight,
                "topic_memory_generation_concurrency": self.topic_memory_generation_concurrency,
            }
        )
        inference = config.inference
        if self.cached_input_ratio is not None:
            inference = inference.model_copy(update={"prefix_extraction_cached_input_ratio": self.cached_input_ratio})
        return config.model_copy(update={"runtime": runtime, "inference": inference})


class ArtifactProcessingWorkerOutcome(StrEnum):
    """Terminal control results; domain conflicts are safe to reschedule."""

    SUCCEEDED = "succeeded"
    CURSOR_CONFLICT = "cursor_conflict"
    HEAD_CONFLICT = "head_conflict"
    LEADERSHIP_LOST = "leadership_lost"


@dataclass(frozen=True, slots=True)
class ArtifactProcessingModelUsageDelta:
    """Bounded loss counters returned by one completed child Worker."""

    dropped_records: int = 0
    write_failures: int = 0

    def __post_init__(self) -> None:
        if (
            type(self.dropped_records) is not int
            or type(self.write_failures) is not int
            or self.dropped_records < 0
            or self.write_failures < 0
        ):
            raise ValueError("model usage delta counters must be nonnegative integers")  # noqa: TRY003


@dataclass(frozen=True, slots=True)
class ArtifactProcessingWorkAssignment:
    """One accepted Scope invocation, independent of its processor's inputs."""

    binding_name: str
    scope_id: str
    artifact_family: str
    claimed_request_generation: int
    # Also the claim token on the intent row: every commit of the invocation requires it.
    worker_id: str
    # The group of the Supervisor that started the Worker, for log correlation only.
    supervisor_group: str = "global"
    parameters: WorkerParameters | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class ArtifactProcessingBlock:
    """A domain-owned durable rejection, independent of invocation generation.

    Details contain operational counters only, never input or provider data.
    The opaque key identifies the progress frontier within one ProcessingKey.
    """

    key: str
    stage: str
    error_code: str
    details: tuple[tuple[str, int], ...] = ()


class ArtifactProcessingBlockedError(RuntimeError):
    """A Worker encountered a durable rejection after the admission check."""

    def __init__(self, block: ArtifactProcessingBlock) -> None:
        super().__init__(block.error_code)
        self.block = block
        self.stage = block.stage
        self.error_code = block.error_code


@dataclass(frozen=True, slots=True)
class ArtifactProcessingWorkerFailure:
    """Sanitized metadata safe to return across a child process boundary.

    The child records cancellation independently of the diagnostic exception type.
    """

    stage: str
    error_code: str
    exception_type: str
    traceback: str
    block: ArtifactProcessingBlock | None = None
    cancelled: bool = False
    model_usage: ArtifactProcessingModelUsageDelta | None = None
    diagnostics: ProcessingDiagnostics | None = None
    provider_observations: ProviderObservationReport | None = None


@dataclass(frozen=True, slots=True)
class ArtifactProcessingWorkerCompletion:
    """Control result; success still requires durable acknowledgement."""

    outcome: ArtifactProcessingWorkerOutcome = ArtifactProcessingWorkerOutcome.SUCCEEDED
    held_count: int = 0
    hold_codes: tuple[str, ...] = ()
    model_usage: ArtifactProcessingModelUsageDelta | None = None
    noop: bool = False
    provider_observations: ProviderObservationReport | None = None


class ArtifactProcessingWorkerHandle(Protocol):
    """One child whose termination completes only after its exit is observed."""

    async def wait(self) -> ArtifactProcessingWorkerCompletion: ...

    async def terminate(self) -> None: ...


class ArtifactProcessingWorkerLauncher(Protocol):
    """Launch a child, reclaiming partially started resources on cancellation."""

    async def start(self, assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerHandle: ...


WorkerEntrypoint = Callable[[ArtifactProcessingWorkAssignment], ArtifactProcessingWorkerCompletion | None]


class ReusableWorkerWrapper(ABC):
    """Opt in to a child lifetime with replaceable per-assignment context.

    Only the first wrapper is spawned. Its stable configuration must be shared
    across the binding. Subsequent jobs replace the entire context, even if empty.
    """

    worker_context: dict[str, str]

    @abstractmethod
    def reuse_session(self) -> AbstractContextManager[None]: ...


@runtime_checkable
class WorkerInitializerPreparation(Protocol):
    """Own per-launch resources through spawn or cancellation cleanup.

    The context yields a picklable callable that runs inside the new child.
    """

    def prepare(self) -> AbstractContextManager[Callable[[], None]]: ...


__all__ = [
    "ArtifactProcessingBlock",
    "ArtifactProcessingBlockedError",
    "ArtifactProcessingModelUsageDelta",
    "ArtifactProcessingWorkAssignment",
    "ArtifactProcessingWorkerCompletion",
    "ArtifactProcessingWorkerFailure",
    "ArtifactProcessingWorkerHandle",
    "ArtifactProcessingWorkerLauncher",
    "ArtifactProcessingWorkerOutcome",
    "ReusableWorkerWrapper",
    "WorkerEntrypoint",
    "WorkerInitializerPreparation",
    "processing_error_code",
]
