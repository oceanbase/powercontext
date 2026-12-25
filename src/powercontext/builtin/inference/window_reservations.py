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

"""Reserve a Source window's shared allowance at the adapter's dispatch boundary."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar

from powercontext.builtin.inference.budget import EmbeddingBudget
from powercontext.builtin.inference.tokens import character_token_estimator, resolve_token_estimator

window_reservation: ContextVar[Callable[[int], Awaitable[None]] | None] = ContextVar("window_reservation", default=None)


async def reserve_dispatch(tokens: int) -> None:
    if reserve := window_reservation.get():
        await reserve(max(1, tokens))


async def reserve_embedding_batch(budget: EmbeddingBudget | None, batch: tuple[str, ...]) -> None:
    if reserve := window_reservation.get():
        estimator = character_token_estimator() if budget is None else resolve_token_estimator(budget.estimator)
        await reserve(max(1, sum(estimator.estimate(text) for text in batch)))
