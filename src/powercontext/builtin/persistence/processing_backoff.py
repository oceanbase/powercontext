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

"""Connection recovery for processing tasks sharing an async database pool."""

from __future__ import annotations

import asyncio
import random
import time
from typing import TYPE_CHECKING

from powercontext.builtin.persistence.errors import is_database_interruption

if TYPE_CHECKING:
    from powercontext.builtin.persistence.database import AsyncDatabase


class ProcessingDatabaseBackoff:
    """Only processing and recovery consult this gate. API transactions keep their own deadlines.

    All users are tasks on the pool's event loop. The first error closes the gate,
    and only the owner of the next probe can reset it or advance the delay.
    """

    def __init__(self) -> None:
        self.revision = 0
        self._retry_at = 0.0
        self._delay = 0
        self._probing = False

    @property
    def blocked(self) -> bool:
        return self._delay != 0

    @property
    def remaining(self) -> float:
        # While another task probes, avoid a tight loop on a past deadline.
        return 0.1 if self._probing else max(0.0, self._retry_at - time.monotonic())

    def fail(self) -> None:
        if not self.blocked:
            self.revision += 1
            self._wait()

    def _wait(self) -> None:
        self._delay = min(30, self._delay * 2 or 1)
        self._retry_at = time.monotonic() + random.uniform(0.8, 1.0) * self._delay  # noqa: S311

    async def ready(self, database: AsyncDatabase) -> bool:
        if not self.blocked:
            return True
        if self.remaining:
            return False
        self._probing = True
        try:
            async with asyncio.timeout(2):
                await database.ping()
        except Exception as error:
            if isinstance(error, TimeoutError) or is_database_interruption(error):
                self._wait()
                return False
            self._delay = 0
            raise
        finally:
            self._probing = False
        self._delay = 0
        return True
