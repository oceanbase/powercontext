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

"""Count model requests dispatched by one work attempt across all request paths."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(slots=True)
class DispatchCount:
    """Requests that have crossed a transport boundary within one attempt."""

    requests: int = 0


_CURRENT: ContextVar[DispatchCount | None] = ContextVar("powercontext_model_dispatches", default=None)


@contextmanager
def count_dispatches() -> Iterator[DispatchCount]:
    """Count sent requests across nested work, including fallback request paths."""

    current = _CURRENT.get()
    if current is not None:
        yield current
        return
    count = DispatchCount()
    token = _CURRENT.set(count)
    try:
        yield count
    finally:
        _CURRENT.reset(token)


def record_dispatch() -> None:
    """Record one request after admission, immediately before it leaves Core."""

    current = _CURRENT.get()
    if current is not None:
        current.requests += 1


__all__ = ["DispatchCount", "count_dispatches", "record_dispatch"]
