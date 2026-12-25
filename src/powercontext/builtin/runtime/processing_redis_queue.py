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

"""The processing queue kept in Redis, which every node of a deployment can pop."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import cast

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from typing_extensions import override

from powercontext.builtin.runtime.processing_queue import ArtifactProcessingQueue, QueuedScope

_KEY_PREFIX = "powercontext:processing-queue:"
# A call that cannot reach Redis fails within this time, without retries of its own; the Supervisor tries again at
# its next interval.
_TIMEOUT_SECONDS = 2.0
# Put times are naive UTC database times.
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC).replace(tzinfo=None)
_MICROSECOND = timedelta(microseconds=1)


class RedisArtifactProcessingQueue(ArtifactProcessingQueue):
    """One sorted set per binding. A member is ``<scope_id>:<report_generation>``, scored by the put time in microseconds.

    The generation is part of the member, so a Scope that is put again under another generation while it is still
    queued gets a second message. The older one is dropped when it is claimed. Each method is one Redis command:
    ``ZADD NX`` to put, ``ZPOPMIN`` to pop and ``ZCARD`` for the size.
    """

    shared = True

    def __init__(self, url: str, *, key_prefix: str = _KEY_PREFIX) -> None:
        # Options in the URL's query string take precedence over these keywords.
        self._client = Redis.from_url(
            url,
            decode_responses=True,
            socket_timeout=_TIMEOUT_SECONDS,
            socket_connect_timeout=_TIMEOUT_SECONDS,
            retry=Retry(NoBackoff(), 0),
        )
        self._key_prefix = key_prefix

    @override
    async def put(self, binding_name: str, items: Sequence[QueuedScope], put_at: datetime) -> None:
        if not items:
            return
        score = (put_at - _EPOCH) // _MICROSECOND
        await self._client.zadd(
            self._key(binding_name), {f"{item.scope_id}:{item.report_generation}": score for item in items}, nx=True
        )

    @override
    async def pop(self, binding_name: str, limit: int) -> tuple[QueuedScope, ...]:
        if limit <= 0:
            return ()
        popped = await self._client.zpopmin(self._key(binding_name), limit)
        taken = []
        for member, score in popped:
            # The client decodes replies, so a member is a str.
            scope_id, _, generation = cast(str, member).rpartition(":")
            taken.append(QueuedScope(scope_id, int(generation), _EPOCH + int(score) * _MICROSECOND))
        return tuple(taken)

    @override
    async def size(self, binding_name: str) -> int:
        return int(await self._client.zcard(self._key(binding_name)))

    @override
    async def close(self) -> None:
        await self._client.aclose()

    def _key(self, binding_name: str) -> str:
        return self._key_prefix + binding_name
