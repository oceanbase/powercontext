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
"""The queue between the node that discovers pending Scopes and the nodes that process them.

A queue may lose or duplicate messages. The intent row decides what runs: a
node claims the row before it starts a Worker, and discovery puts a pending
Scope again on a later scan.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import ClassVar

from typing_extensions import override

# Held Scopes map to whether a healthy peer can serve them. The cutoff is in
# database time, the same clock that stamped the enqueued messages.
HoldCheck = Callable[[Sequence[str]], Awaitable[tuple[dict[str, bool], datetime | None]]]


@dataclass(frozen=True, slots=True)
class QueuedScope:
    """One Scope to process. A message carries nothing else."""

    scope_id: str
    # ``report_generation`` of the intent row when the Scope was put.
    report_generation: int
    # Database time of the put. Callers of ``put`` leave it unset.
    put_at: datetime | None = None


class ArtifactProcessingQueue(ABC):
    """Pending Scopes per binding, oldest first.

    Every method may fail. The caller records the failure and tries again at
    its next interval.
    """

    # Whether other processes can pop what this process puts.
    shared: ClassVar[bool]

    @abstractmethod
    async def put(self, binding_name: str, items: Sequence[QueuedScope], put_at: datetime) -> None:
        """Add the Scopes that are not queued yet, best effort. A queued message keeps its time and generation."""

    @abstractmethod
    async def pop(self, binding_name: str, limit: int) -> tuple[QueuedScope, ...]:
        """Remove and return up to ``limit`` of the oldest messages without waiting."""

    async def pop_during_pause(self, binding_name: str, limit: int, check: HoldCheck) -> tuple[QueuedScope, ...]:
        """Shared queues can inspect the head before removing fresh work a peer can serve."""
        items = await self.pop(binding_name, limit)
        if not items:
            return ()
        held, _ = await check([item.scope_id for item in items])
        return tuple(item for item in items if item.scope_id not in held)

    @abstractmethod
    async def size(self, binding_name: str) -> int:
        """Return the number of queued messages."""

    async def close(self) -> None:  # noqa: B027 - optional hook
        """Release resources held by the queue."""


class InMemoryArtifactProcessingQueue(ArtifactProcessingQueue):
    """A queue that only the process holding it can pop."""

    shared = False

    def __init__(self) -> None:
        self._queues: dict[str, dict[str, QueuedScope]] = {}

    @override
    async def put(self, binding_name: str, items: Sequence[QueuedScope], put_at: datetime) -> None:
        queue = self._queues.setdefault(binding_name, {})
        for item in items:
            queue.setdefault(item.scope_id, replace(item, put_at=put_at))

    @override
    async def pop(self, binding_name: str, limit: int) -> tuple[QueuedScope, ...]:
        queue = self._queues.get(binding_name, {})
        taken = tuple(queue[scope_id] for scope_id in tuple(queue)[: max(limit, 0)])
        for item in taken:
            del queue[item.scope_id]
        return taken

    @override
    async def size(self, binding_name: str) -> int:
        return len(self._queues.get(binding_name, {}))
