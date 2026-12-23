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

"""Bind adapter charges to one cursor and fence publication with the same attempt."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy.ext.asyncio import AsyncConnection
from typing_extensions import override

from powercontext.builtin.inference.budget import hard_limit_decision
from powercontext.builtin.inference.errors import InferenceBudgetExceededError, ProcessingPaused
from powercontext.builtin.inference.window_reservations import window_reservation
from powercontext.builtin.persistence.topic_memory_budget import SourceWindowWorkBudget
from powercontext.builtin.persistence.window_policy import WindowPolicy
from powercontext.builtin.processing_diagnostics import ProcessingStage, diagnostics_of
from powercontext.builtin.runtime.processing_recovery import Group, current_invocation


def _deferred_code(error: Exception, deferred_stages: Callable[[], Mapping[Group, str]]) -> str | None:
    if isinstance(error, ProcessingPaused):
        return deferred_stages().get(error.requested, "model_paused")
    # A provider can impose a wait on the last call itself. Remember
    # its stage before a retry spends another attempt on earlier work.
    invocation = current_invocation.get()
    if invocation is not None:
        stages = deferred_stages()
        for group, stage in stages.items():
            if invocation.retry_group(group[0]) == group:
                return stage
        # This failure can itself pause the deployment when the invocation
        # settles, even if the provider gave no Retry-After.
        diagnostics = diagnostics_of(error)
        if invocation.calls and diagnostics is not None and diagnostics.stage is ProcessingStage.EMBEDDING:
            last = invocation.calls[-1]
            if last.kind == "embedding" and last.result in {"unavailable", "rate_limit", "configuration"}:
                return stages.get((last.kind, last.contract))
    return None


class WindowDispatch(SourceWindowWorkBudget):
    """Open an attempt only after the first complete request passes local admission."""

    _started = False

    @staticmethod
    @override
    def _error(
        reason: str, row: Mapping[Any, Any], *, extra_requests: int = 0, extra_tokens: int = 0
    ) -> InferenceBudgetExceededError:
        policy = WindowPolicy.from_row(row)
        if policy is None:
            raise ValueError("Unregistered source window policy")  # noqa: TRY003
        limits = policy.limits
        attempts = reason == "window_attempt_limit"
        tokens = row["tokens"] - policy.base_tokens + extra_tokens
        token_limit = not attempts and tokens >= limits.tokens
        return InferenceBudgetExceededError(
            hard_limit_decision(
                operation="source_window",
                stage=reason,
                dimension="work_tokens" if token_limit else "request_count",
                estimated_value=row["attempts"]
                if attempts
                else tokens
                if token_limit
                else row["requests"] - policy.base_requests + extra_requests,
                limit_value=limits.attempts if attempts else limits.tokens if token_limit else limits.requests,
                unit="tokens" if token_limit else "requests",
            )
        )

    @asynccontextmanager
    async def track(
        self,
        *,
        deferred_stages: Callable[[], Mapping[Group, str]] = dict,
        retry_stages: Mapping[str, str] | None = None,
    ) -> AsyncIterator[None]:
        # An Atomic extraction can fan out. Only one dispatch creates the attempt.
        lock = asyncio.Lock()

        async def check_previous(code: str) -> None:
            invocation = current_invocation.get()
            if invocation is not None:
                code = (retry_stages or {}).get(code, code)
                for group, stage in deferred_stages().items():
                    if stage == code:
                        await invocation.admit(*group)

        async def charge(tokens: int) -> None:
            async with lock:
                if self._started:
                    await self.reserve(requests=1, tokens=tokens)
                else:
                    await self.begin(check_previous=check_previous, first_tokens=tokens)
                    self._started = True

        token = window_reservation.set(charge)
        try:
            yield
        except Exception as error:
            # Workers leave ordinary failures to the scheduler.
            if self._started:
                code = _deferred_code(error, deferred_stages)
                if code is not None or self.claim_token is None:
                    await self.record_failure(code or type(error).__name__[:64])
            raise
        finally:
            window_reservation.reset(token)

    @override
    async def complete(self, connection: AsyncConnection) -> None:
        if self._started:
            await super().complete(connection)
        else:
            await self.discard(connection)
