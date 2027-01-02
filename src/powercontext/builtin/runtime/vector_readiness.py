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

"""Immutable recall snapshots, published only after durable backfill commits."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from powercontext.builtin.persistence.vector_backfill import BackfillState, VectorFamily
from powercontext.errors import PowerContextError

VectorStatus = Literal["absent", "running", "verifying", "failed", "ready"]


class VectorNotReadyError(PowerContextError):
    """Explicit vector recall cannot search an incomplete historical index."""

    code = "vector_not_ready"

    def __init__(self, family: VectorFamily) -> None:
        self.family = family
        super().__init__(f"Historical vectors for {family} are not ready")


@dataclass(frozen=True)
class FamilyVectorReadiness:
    status: VectorStatus
    last_error_code: str | None = None

    @property
    def pending(self) -> bool:
        return self.status in {"running", "verifying", "failed"}


@dataclass(frozen=True)
class VectorReadinessSnapshot:
    atomic_memory: FamilyVectorReadiness
    topic_memory: FamilyVectorReadiness
    experience: FamilyVectorReadiness

    def family(self, family: VectorFamily) -> FamilyVectorReadiness:
        if family == "experience":
            return self.experience
        return self.atomic_memory if family == "atomic-memory" else self.topic_memory

    def as_dict(self) -> dict[str, dict[str, str | None]]:
        return {
            family: {"status": state.status, "last_error_code": state.last_error_code}
            for family, state in (
                ("atomic-memory", self.atomic_memory),
                ("topic-memory", self.topic_memory),
                ("experience", self.experience),
            )
        }


class VectorReadiness:
    """One owner swaps the snapshot; readers keep their captured value across awaits."""

    def __init__(self, *, enabled: bool) -> None:
        initial = FamilyVectorReadiness("ready" if enabled else "absent")
        self._snapshot = VectorReadinessSnapshot(initial, initial, initial)
        self._captured: ContextVar[VectorReadinessSnapshot | None] = ContextVar("vector_readiness", default=None)

    @property
    def snapshot(self) -> VectorReadinessSnapshot:
        return self._captured.get() or self._snapshot

    @contextmanager
    def capture(self):
        """Keep one invocation's recall decisions stable across model/DB awaits."""
        token = self._captured.set(self.snapshot)
        try:
            yield self.snapshot
        finally:
            self._captured.reset(token)

    def publish(self, state: BackfillState) -> None:
        value = FamilyVectorReadiness(
            "ready" if state.status == "completed" else state.status,
            state.last_error_code if state.status == "failed" else None,
        )
        previous = self._snapshot
        self._snapshot = VectorReadinessSnapshot(
            value if state.family == "atomic-memory" else previous.atomic_memory,
            value if state.family == "topic-memory" else previous.topic_memory,
            value if state.family == "experience" else previous.experience,
        )
