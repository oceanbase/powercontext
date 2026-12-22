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
from powercontext.builtin.runtime.processing_schedule import RETRY_BASE_SECONDS, RETRY_CAP_SECONDS

logger = logging.getLogger(__name__)
# Empty contract identifies a deployment. Invalid output is isolated to a particular contract.
Group = tuple[CallKind, str]
_MAX_GROUPS = 256
_MAX_SCOPES = 4096
_WINDOW_SECONDS = 60
_SAMPLE_SIZE = 5
_MIN_SCOPES = 3


class ProcessingPaused(InferenceUnavailableError):
    """Local deferral. The original accepted request still owns the work."""

    def __init__(self, group: Group) -> None:
        self.group = group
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
    calls: deque[Call] = field(default_factory=lambda: deque(maxlen=128))
    awaiting_worker_report: bool = False

    def check(self, kind: CallKind, contract: str) -> None:
        for key in ((kind, ""), (kind, contract)):
            if key in self.paused:
                raise ProcessingPaused(key)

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


def reject_generated_output() -> None:
    """Count a typed response rejected by its generating stage once, excluding publication failures."""
    invocation = current_invocation.get()
    if invocation and invocation.calls:
        call = invocation.calls[-1]
        if call.kind == "generation" and call.result == "success":
            invocation.calls[-1] = replace(call, result="invalid_output")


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

    def __init__(self) -> None:
        self._recent: OrderedDict[Group, deque[tuple[float, str, CallResult]]] = OrderedDict()
        self._paused: dict[Group, _Pause] = {}
        self._retry_after: OrderedDict[tuple[str, CallKind], float] = OrderedDict()

    def waiting(self, scope: str, group: Group) -> bool:
        now = time.monotonic()
        pause = self._paused.get(group)
        return self._retry_after.get((scope, group[0]), 0) > now or (
            pause is not None and (pause.probing or pause.until > now)
        )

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
        for call in invocation.calls:
            if call.result is None:
                continue
            key = (call.kind, "")
            if call.retry_after:
                self._retry_after[scope, call.kind] = max(
                    self._retry_after.get((scope, call.kind), 0), call.at + call.retry_after
                )
                self._retry_after.move_to_end((scope, call.kind))
                if len(self._retry_after) > _MAX_SCOPES:
                    self._retry_after.popitem(last=False)
            if call.result == "configuration" and key not in self._paused:
                self._pause(key, call, now)
            else:
                self._record(scope, key, call, now)
            if call.contract:
                # A provider failure also interrupts a run of invalid responses for this contract.
                self._record(scope, (call.kind, call.contract), call, now)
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
                _transition(group, pause.reason, paused=False)
            else:
                pause.delay = min(RETRY_CAP_SECONDS, 2 * pause.delay)
                pause.until = now + max(pause.delay, max((c.retry_after or 0 for c in results), default=0))

    def _record(self, scope: str, group: Group, call: Call, now: float) -> None:
        if call.result is None or group in self._paused or now - call.at > _WINDOW_SECONDS:
            return
        samples = self._recent.setdefault(group, deque(maxlen=_SAMPLE_SIZE))
        self._recent.move_to_end(group)
        if len(self._recent) > _MAX_GROUPS:
            self._recent.popitem(last=False)
        sample = (call.at, scope, call.result)
        if samples and samples[-1][0] > call.at:
            # Workers return batches. Late reports must not displace more recent successes.
            samples = self._recent[group] = deque(sorted((*samples, sample), key=lambda s: s[0]), maxlen=_SAMPLE_SIZE)
        else:
            samples.append(sample)
        if (
            len(samples) == _SAMPLE_SIZE
            and call.result in ({"invalid_output"} if group[1] else {"unavailable", "rate_limit"})
            and all(now - at <= _WINDOW_SECONDS and result == call.result for at, _, result in samples)
            and len({owner for _, owner, _ in samples}) >= _MIN_SCOPES
        ):
            self._pause(group, call, now)

    def _pause(self, group: Group, call: Call, now: float) -> None:
        if call.result is None or (group[1] and len(self._paused) >= _MAX_GROUPS):
            return
        delay = max(RETRY_BASE_SECONDS, call.retry_after or 0)
        self._recent.pop(group, None)
        self._paused[group] = _Pause(call.result, now + delay, delay)
        _transition(group, call.result, paused=True)
