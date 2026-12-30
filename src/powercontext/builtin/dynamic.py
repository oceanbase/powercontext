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

"""Pin the host's immutable values for the duration of one operation.

SDK and standalone jobs have no binding, and keep their explicit constructor settings.
Only scalar and structured business settings are read here. No Server or storage dependency.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection

Values = Mapping[str, Any]
DynamicSource = Callable[[], Values]
RefreshConfiguration = Callable[[], Awaitable[bool]]
RetentionReader = Callable[["AsyncConnection"], Awaitable[int | None]]
T = TypeVar("T")
_pinned: ContextVar[Values] = ContextVar("powercontext_configuration", default=MappingProxyType({}))


@contextmanager
def pin_configuration(values: Values) -> Iterator[None]:
    token = _pinned.set(values)
    try:
        yield
    finally:
        _pinned.reset(token)


def option(name: str, fallback: T) -> T:
    return _pinned.get().get(name, fallback)


def request_values() -> Values:
    return _pinned.get()
