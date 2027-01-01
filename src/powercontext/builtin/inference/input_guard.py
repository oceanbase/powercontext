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

"""Revalidate a generation window when a model adapter resends its history."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_Check = Callable[[], Awaitable[object]]
_retry_check: ContextVar[_Check | None] = ContextVar("model_retry_input_check", default=None)


@contextmanager
def recheck_model_retries(check: _Check) -> Iterator[None]:
    """Preserve the domain failure across SDK and model-provider exception mapping."""
    failure = None

    async def validate() -> None:
        nonlocal failure
        try:
            await check()
        except Exception as error:
            failure = error
            raise

    token = _retry_check.set(validate)
    try:
        yield
    except Exception:
        if failure is not None:
            raise failure from None
        raise
    finally:
        _retry_check.reset(token)


async def check_retry_inputs() -> None:
    check = _retry_check.get()
    if check is not None:
        await check()
