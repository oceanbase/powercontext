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
"""When a pending Scope may run again, derived from the report on its intent row.

Every node computes the same answer from the same row, so discovery on any
node and the status interface agree without shared memory.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.processing_intents import ProcessingReport
from powercontext.builtin.persistence.supervision import database_utc_now

RETRY_BASE_SECONDS = 30.0
RETRY_CAP_SECONDS = 1800.0
BLOCKED_CHECK_SECONDS = 300.0


async def cursor_time(connection: AsyncConnection) -> int:
    """Use the same UTC clock for origin retry deadlines on every worker."""
    return int((await database_utc_now(connection)).replace(tzinfo=UTC).timestamp())


def retry_jitter(scope_id: str, failures: int) -> float:
    """Return a factor in [0.8, 1.2) fixed by the Scope and its failure count."""

    digest = hashlib.sha256(f"{failures}:{scope_id}".encode()).digest()
    return 0.8 + int.from_bytes(digest[:8], "big") / 2**64 * 0.4


def retry_delay_seconds(
    scope_id: str,
    failures: int,
    *,
    base_seconds: float = RETRY_BASE_SECONDS,
    cap_seconds: float = RETRY_CAP_SECONDS,
    jitter: Callable[[str, int], float] = retry_jitter,
) -> float:
    return min(cap_seconds, base_seconds * 2 ** min(failures - 1, 20) * jitter(scope_id, failures))


def next_attempt_at(
    report: ProcessingReport,
    scope_id: str,
    *,
    base_seconds: float = RETRY_BASE_SECONDS,
    cap_seconds: float = RETRY_CAP_SECONDS,
    blocked_check_seconds: float = BLOCKED_CHECK_SECONDS,
    jitter: Callable[[str, int], float] = retry_jitter,
) -> datetime:
    """Return the database time from which the Scope may be put again.

    New requests do not shorten the wait; only a manual disposition or an accepted Dream request that clears the
    report lifts a block earlier.
    """

    if report.category == "blocked":
        return report.blocked_at + timedelta(seconds=blocked_check_seconds)
    delay = retry_delay_seconds(
        scope_id, report.failures, base_seconds=base_seconds, cap_seconds=cap_seconds, jitter=jitter
    )
    return report.failed_at + timedelta(seconds=delay)
