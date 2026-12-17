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

"""Lifecycle helpers for speculative lexical reads running beside query inference."""

from __future__ import annotations

import asyncio
from typing import TypeVar

T = TypeVar("T")


async def settle_prefetch(task: asyncio.Task[T] | None) -> T | None:
    """Wait for a prefetch result, treating a prefetch failure as unavailable."""

    if task is None:
        return None
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await cancel_prefetch(task)
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
        return None
    except Exception:
        return None


async def cancel_prefetch(task: asyncio.Task[object] | None) -> None:
    """Cancel and drain a prefetch task without leaking it or masking cancellation."""

    if task is None:
        return
    if not task.done():
        task.cancel()
    while True:
        try:
            await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.done():
                break
            task.cancel()
        except Exception:
            break
