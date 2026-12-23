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

"""Durable allowances for a single Source cursor across retries and worker changes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pydantic import TypeAdapter

from powercontext.builtin.processing_policy import WindowLimits

_REPLENISH = timedelta(minutes=30)


@dataclass(frozen=True, slots=True)
class WindowPolicy:
    """Snapshot limits when the cursor first spends an allowance. Totals never roll back."""

    limits: WindowLimits
    base_requests: int = 0
    base_tokens: int = 0

    def encode(self) -> bytes:
        return _POLICY.dump_json(self)

    @staticmethod
    def from_row(row: Mapping[Any, Any]) -> WindowPolicy | None:
        payload = row.get("window_policy")
        return None if payload is None else _POLICY.validate_json(payload)

    def exceeds(self, requests: int, tokens: int) -> bool:
        return requests - self.base_requests > self.limits.requests or tokens - self.base_tokens > self.limits.tokens

    def _refill_at(self, row: Mapping[Any, Any], first_tokens: int = 0) -> datetime | None:
        anchor = row["finished_at"] or row["started_at"]
        # An interrupted attempt has no settlement to mark the remaining
        # balance insufficient. Check the actual next dispatch in that case.
        required = first_tokens if first_tokens and row["finished_at"] is None else 1
        if anchor is not None and (
            row["failure_code"] == "window_provider_budget_exceeded"
            or self.exceeds(row["requests"] + 1, row["tokens"] + required)
        ):
            return anchor + _REPLENISH
        return None

    def retry_at(self, row: Mapping[Any, Any]) -> datetime | None:
        """A missed settlement uses the start time. The claim still fences active work."""
        anchor = row["finished_at"] or row["started_at"]
        if anchor is None:
            return None
        if (refill := self._refill_at(row)) is not None:
            return refill
        if row["last_error_code"] == "head_conflict":
            return None
        extra = row["attempts"] - self.limits.attempts
        if extra < 0:
            return None
        return anchor + timedelta(minutes=min(30, 5 * 2 ** min(extra, 3)))

    def renew(
        self, row: Mapping[Any, Any], now: datetime, configured: WindowLimits, *, first_tokens: int = 0
    ) -> WindowPolicy:
        """Refill only after a full resource cooldown, without resetting attempts."""
        if (due := self._refill_at(row, first_tokens)) is not None and now >= due:
            # An operator can correct a period too small to finish a window.
            # Retain the attempt schedule and all historical reservations.
            limits = WindowLimits(self.limits.attempts, configured.requests, configured.tokens)
            return WindowPolicy(limits, row["requests"], row["tokens"])
        return self


_POLICY = TypeAdapter(WindowPolicy)
