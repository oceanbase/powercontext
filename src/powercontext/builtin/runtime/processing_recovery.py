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

"""Runtime-local admission for the configured generation and embedding deployments.

Each Runtime owns one fixed configuration per capability. Only processing invocations
bind this controller. Neither optional telemetry nor a worker's exit code is evidence
that a provider was called.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace

from powercontext._logging import log_safely
from powercontext.builtin.inference.errors import InferenceUnavailableError
from powercontext.builtin.inference.processing_calls import CallKind, CallResult, bind_processing_calls
from powercontext.builtin.runtime.config import MAX_MODEL_RECOVERY_SAMPLES, RuntimeConfig

logger = logging.getLogger(__name__)
# Empty contract identifies a deployment. Invalid output is isolated to a particular contract.
Group = tuple[CallKind, str]
_MAX_GROUPS = 256
_MAX_SCOPES = 4096


class ProcessingPaused(InferenceUnavailableError):
    """Local deferral. The original accepted request still owns the work."""

    def __init__(self, group: Group, *, requested: Group | None = None) -> None:
        # A deployment pause can lift before the contract pause or vice versa.
        # Remember which call must be admitted before retrying this work.
        self.group = group
        self.requested = requested or group
        super().__init__("generate" if group[0] == "generation" else "embed")


@dataclass(frozen=True, slots=True)
class Call:
    kind: CallKind
    contract: str
    result: CallResult | None
    retry_after: float | None
    at: float


@dataclass(slots=True)
class Invocation:
    """One task's immutable admission snapshot and bounded, content-free outcomes."""

    paused: frozenset[Group]
    calls: deque[Call] = field(default_factory=lambda: deque(maxlen=MAX_MODEL_RECOVERY_SAMPLES))
    awaiting_worker_report: bool = False

    def check(self, kind: CallKind, contract: str) -> None:
        for key in ((kind, ""), (kind, contract)):
            if key in self.paused:
                raise ProcessingPaused(key, requested=(kind, contract))

    def before(self, kind: CallKind, contract: str) -> Callable[[], None]:
        self.check(kind, contract)
        # A cancelled or inconclusive call cannot restore a trial. Keep the marker
        # until we have an attributable outcome, also across the spawn boundary.
        self.calls.append(Call(kind, contract, None, None, time.monotonic()))
        return lambda: self._discard_pending(kind, contract)

    def _discard_pending(self, kind: CallKind, contract: str) -> None:
        for call in reversed(self.calls):
            if call.kind == kind and call.contract == contract and call.result is None:
                self.calls.remove(call)
                break

    def observe(self, kind: CallKind, contract: str, result: CallResult, retry_after: float | None) -> None:
        self._discard_pending(kind, contract)
        self.calls.append(Call(kind, contract, result, retry_after, time.monotonic()))

    @contextmanager
    def bind(self) -> Iterator[None]:
        token = current_invocation.set(self)
        try:
            with bind_processing_calls(self.observe, before=self.before):
                yield
        finally:
            current_invocation.reset(token)


current_invocation: ContextVar[Invocation | None] = ContextVar("processing_invocation", default=None)


def reject_generated_output(call: Call | None = None) -> None:
    """Count a typed response rejected by its generating stage once, excluding publication failures."""
    invocation = current_invocation.get()
    if not invocation or not invocation.calls:
        return
    calls = invocation.calls
    if call is None:
        call = calls[-1]
    if call.kind == "generation" and call.result == "success":
        # Batch admission may run after later calls. Never substitute a newer
        # observation if the original was already rejected or aged out.
        for index in reversed(range(len(calls))):
            if calls[index] is call:
                calls[index] = replace(call, result="invalid_output")
                break


@dataclass(slots=True)
class _Pause:
    reason: CallResult
    until: float
    delay: float
    probing: bool = False


def _transition(group: Group, reason: CallResult, *, paused: bool) -> None:
    log_safely(
        logger,
        logging.WARNING if paused else logging.INFO,
        "Local model processing paused" if paused else "Local model processing resumed",
        extra={
            "event": "artifact_processing.model.paused" if paused else "artifact_processing.model.resumed",
            "stage": group[0],
            "reason": reason,
            "outcome": "paused" if paused else "resumed",
        },
    )


class ProcessingRecovery:
    """Shared by the Supervisors and synchronous paths of one Runtime on its event loop."""

    def __init__(self, runtime: RuntimeConfig | None = None) -> None:
        # Snapshot the policy so later config mutations cannot change a live sample's size.
        runtime = runtime or RuntimeConfig()
        self._window_seconds = runtime.model_recovery_window_seconds
        self._failure_threshold = runtime.model_recovery_failure_threshold
        self._min_scopes = runtime.model_recovery_min_scopes
        self._initial_cooldown = runtime.model_recovery_initial_cooldown_seconds
        self._max_cooldown = runtime.model_recovery_max_cooldown_seconds
        self._recent: OrderedDict[Group, list[tuple[Call, str]]] = OrderedDict()
        self._paused: dict[Group, _Pause] = {}
        self._recovered_at: OrderedDict[Group, float] = OrderedDict()
        self._retry_after: OrderedDict[tuple[str, CallKind], float] = OrderedDict()

    def waiting(self, scope: str, group: Group) -> bool:
        now = time.monotonic()
        if self._retry_after.get((scope, group[0]), 0) > now:
            return True
        for key in ((group[0], ""), group):
            pause = self._paused.get(key)
            if pause is not None and (pause.probing or pause.until > now):
                return True
        return False

    @contextmanager
    def invocation(self, scope: str) -> Iterator[None]:
        if current_invocation.get() is not None:
            # A managed worker or nested operation already owns this invocation.
            yield
            return
        now = time.monotonic()
        blocked = set(self._paused)
        for kind in ("generation", "embedding"):
            if self._retry_after.get((scope, kind), 0) > now:
                blocked.add((kind, ""))
        trials: dict[Group, _Pause] = {}
        for key, pause in self._paused.items():
            if not pause.probing and pause.until <= now and self._retry_after.get((scope, key[0]), 0) <= now:
                pause.probing = True
                trials[key] = pause
                blocked.discard(key)
        invocation = Invocation(frozenset(blocked))
        try:
            with invocation.bind():
                yield
        finally:
            self._finish(scope, invocation, trials)

    def _finish(self, scope: str, invocation: Invocation, trials: dict[Group, _Pause]) -> None:
        now = time.monotonic()
        reports: dict[Group, list[Call]] = {}
        for call in invocation.calls:
            if call.result is None:
                continue
            if call.retry_after:
                self._retry_after[scope, call.kind] = max(
                    self._retry_after.get((scope, call.kind), 0), call.at + call.retry_after
                )
                self._retry_after.move_to_end((scope, call.kind))
                if len(self._retry_after) > _MAX_SCOPES:
                    self._retry_after.popitem(last=False)
            reports.setdefault((call.kind, ""), []).append(call)
            if call.contract:
                # A provider failure also interrupts a run of invalid responses for this contract.
                reports.setdefault((call.kind, call.contract), []).append(call)
        for group, calls in reports.items():
            self._record(scope, group, calls, now)
        self._settle_trials(invocation, trials, now)

    def _settle_trials(self, invocation: Invocation, trials: dict[Group, _Pause], now: float) -> None:
        for group, pause in trials.items():
            if self._paused.get(group) is not pause:
                continue
            pause.probing = False
            results = [c for c in invocation.calls if c.kind == group[0] and (not group[1] or c.contract == group[1])]
            # A lost child cannot attest that it skipped the dependency. Back off
            # the trial without manufacturing a provider failure for the sample.
            if not results and not invocation.awaiting_worker_report:
                continue
            if not invocation.awaiting_worker_report and all(c.result == "success" for c in results):
                del self._paused[group]
                # Workers report batches. Use the successful call's time, not the
                # report's arrival, so genuinely newer failures still count.
                self._recovered_at[group] = max(c.at for c in results)
                self._recovered_at.move_to_end(group)
                if len(self._recovered_at) > _MAX_GROUPS:
                    # Keep both deployment boundaries: configuration errors never age out.
                    del self._recovered_at[next(key for key in self._recovered_at if key[1])]
                _transition(group, pause.reason, paused=False)
            else:
                pause.delay = min(self._max_cooldown, 2 * pause.delay)
                pause.until = now + max(pause.delay, max((c.retry_after or 0 for c in results), default=0))

    def _record(self, scope: str, group: Group, calls: list[Call], now: float) -> None:
        if group in self._paused:
            return
        recovered_at = self._recovered_at.get(group, 0)
        incoming = []
        for call in calls:
            if call.at < recovered_at:
                continue
            if call.result == "configuration" and not group[1]:
                self._pause(group, call, now)
                return
            if now - call.at <= self._window_seconds:
                incoming.append((call, scope))
        if not incoming:
            return
        # A late worker can report both a failure and the success that broke its streak.
        # Decide once, after merging the whole report in completion order.
        merged = [*self._recent.get(group, ()), *incoming]
        merged.sort(key=lambda sample: sample[0].at)
        samples = self._recent[group] = merged[-self._failure_threshold :]
        self._recent.move_to_end(group)
        if len(self._recent) > _MAX_GROUPS:
            self._recent.popitem(last=False)
        latest = samples[-1][0]
        if (
            len(samples) == self._failure_threshold
            and latest.result in ({"invalid_output"} if group[1] else {"unavailable", "rate_limit"})
            and all(now - sample.at <= self._window_seconds and sample.result == latest.result for sample, _ in samples)
            and len({owner for _, owner in samples}) >= self._min_scopes
        ):
            self._pause(group, latest, now)

    def _pause(self, group: Group, call: Call, now: float) -> None:
        if call.result is None or (group[1] and len(self._paused) >= _MAX_GROUPS):
            return
        delay = max(self._initial_cooldown, call.retry_after or 0)
        self._recent.pop(group, None)
        self._paused[group] = _Pause(call.result, now + delay, delay)
        _transition(group, call.result, paused=True)
