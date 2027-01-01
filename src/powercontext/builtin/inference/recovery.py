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

"""Admission at logical model boundaries, shared by inline and spawned Source consumers."""

from __future__ import annotations

import asyncio
import json
import math
import socket
import ssl
import struct
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from powercontext.builtin.dependency_outcomes import (
    MODEL_INTERRUPTION_KINDS,
    AdmissionDenial,
    CallResult,
    DependencyFailureKind,
)
from powercontext.builtin.inference.errors import (
    InferenceBudgetExceededError,
    InferencePrivacyError,
    InferenceUnavailableError,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection


class DependencyInterrupted(InferenceUnavailableError):
    """A confirmed interruption, including denial before an outbound request."""

    def __init__(
        self,
        reason: DependencyFailureKind | AdmissionDenial,
        *,
        stage: str | None = None,
        capability: str | None = None,
        attempt_id: str | None = None,
    ) -> None:
        self.reason = reason
        self.stage = stage
        self.capability = capability
        self.attempt_id = attempt_id
        super().__init__("embed" if capability == "embedding" else "generate")


def _shared_limit(body: object) -> bool:
    """Only explicit per-project, per-model rate quotas on the Google RPC error contract."""
    if not isinstance(body, dict):
        return False
    error = body.get("error", body)
    if not isinstance(error, dict) or error.get("status") != "RESOURCE_EXHAUSTED":
        return False
    details = error.get("details")
    if not isinstance(details, list):
        return False
    for detail in details:
        if not isinstance(detail, dict) or detail.get("@type") != "type.googleapis.com/google.rpc.QuotaFailure":
            continue
        violations = detail.get("violations")
        if not isinstance(violations, list):
            continue
        for violation in violations:
            if isinstance(violation, dict) and violation.get("quotaId") in (
                "GenerateRequestsPerMinutePerProjectPerModel",
                "GenerateRequestsPerMinutePerProjectPerModel-FreeTier",
                "GenerateContentInputTokensPerModelPerMinute-FreeTier",
            ):
                return True
    return False


def _retry_after(header: str) -> float:
    if header.isascii() and header.isdecimal():
        return float(header)
    with suppress(ValueError, TypeError, OverflowError, OSError):
        deadline = parsedate_to_datetime(header)
        if deadline.tzinfo:
            return max(0, deadline.timestamp() - time.time())
    return 0


def _status(current: Any) -> tuple[DependencyFailureKind, float]:
    from pydantic_ai.exceptions import ModelHTTPError, ModelQuotaExceededError

    if isinstance(current, ModelHTTPError):
        status = current.status_code
        body = current.body
        code = current.provider_error_code
        delay = current.retry_after
    else:
        status = current.response.status_code
        body = None
        code = None
        if current.response.is_stream_consumed:
            with suppress(ValueError, RuntimeError, RecursionError):
                body = current.response.json()
        delay = _retry_after(current.response.headers.get("retry-after", "").strip())
    delay = min(1800, delay) if delay and math.isfinite(delay) and delay > 0 else 0
    detail = body.get("error", body) if isinstance(body, dict) else None
    if status == 429:
        if isinstance(detail, dict):
            code = code or detail.get("code") or detail.get("type")
        if code in ("insufficient_quota", "billing_hard_limit_reached", "user_rate_limit_exceeded"):
            return DependencyFailureKind.HTTP, 0
        if _shared_limit(body):
            return DependencyFailureKind.SHARED, delay
        if isinstance(current, ModelQuotaExceededError):
            return DependencyFailureKind.HTTP, delay
        return DependencyFailureKind.RATE_LIMIT, delay
    # Limit 5xx backoff to known statuses. A 504 can leave the upstream outcome unknown.
    if status not in (500, 502, 503):
        return DependencyFailureKind.HTTP, delay
    if (
        isinstance(detail, dict)
        and detail.get("code") == "deployment_unavailable"
        and detail.get("scope") == "deployment"
    ):
        return DependencyFailureKind.SHARED, delay
    return DependencyFailureKind.SERVER_ERROR, delay


def classify(error: BaseException) -> tuple[DependencyFailureKind, float]:
    """Inspect typed causes, never a provider message or a normalized unavailable code."""
    import httpx2
    from pydantic_ai.exceptions import ModelHTTPError

    connecting = False
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        # A protected response can be withheld because of a disconnect. Preserve that decision.
        if isinstance(current, (InferencePrivacyError, ssl.SSLError)):
            return DependencyFailureKind.OTHER, 0
        if isinstance(current, (ModelHTTPError, httpx2.HTTPStatusError)):
            return _status(current)
        if isinstance(current, socket.gaierror):
            if current.errno == socket.EAI_AGAIN:
                return DependencyFailureKind.TRANSPORT, 0
            return DependencyFailureKind.OTHER, 0
        if isinstance(
            current,
            (ConnectionError, httpx2.ConnectTimeout, httpx2.ReadError, httpx2.WriteError, httpx2.RemoteProtocolError),
        ):
            return DependencyFailureKind.TRANSPORT, 0
        connecting |= isinstance(current, httpx2.ConnectError)
        current = current.__cause__ or (current.__context__ if connecting else None)
    return (DependencyFailureKind.TRANSPORT if connecting else DependencyFailureKind.OTHER), 0


class Control(Protocol):
    async def request(self, op: str, **data: Any) -> dict[str, Any]: ...


class _WorkerControl:
    """One framed, bounded exchange per command on the private duplex result channel."""

    def __init__(self, channel: socket.socket) -> None:
        self.channel = channel
        self.lock = asyncio.Lock()
        self.closed = False

    async def _read(self, size: int) -> bytearray:
        if not 0 < size <= 65536:
            raise EOFError
        data = bytearray()
        while len(data) < size:
            part = await asyncio.get_running_loop().sock_recv(self.channel, size - len(data))
            if not part:
                raise EOFError
            data.extend(part)
        return data

    async def request(self, op: str, **data: Any) -> dict[str, Any]:
        async with self.lock:
            if self.closed:
                raise DependencyInterrupted(AdmissionDenial.CONTROL_UNAVAILABLE)
            window = _window.get()
            if window is None or window.admission is None:
                return await self._exchange(op, data)

            # A failed batch cancels its siblings. Drain an in-flight reply before
            # reusing the socket for the final stage report. Never shield a model call.
            exchange = asyncio.create_task(self._exchange(op, data))
            try:
                return await asyncio.shield(exchange)
            except asyncio.CancelledError:
                with suppress(DependencyInterrupted):
                    reply = await exchange
                    if op == "prepare" and "token" in reply:
                        await self._exchange(
                            "finish", {"token": reply["token"], "trial": None, "result": "unused", "retry_after": 0}
                        )
                raise

    async def _exchange(self, op: str, data: dict[str, Any]) -> dict[str, Any]:
        encoded = json.dumps({"op": op, **data}, allow_nan=False).encode()
        if len(encoded) > 65536:
            raise DependencyInterrupted(AdmissionDenial.CONTROL_UNAVAILABLE)
        previous = self.channel.gettimeout()
        try:
            self.channel.setblocking(False)
            async with asyncio.timeout(5):
                frame = struct.pack("!Q", len(encoded) | (1 << 63)) + encoded
                await asyncio.get_running_loop().sock_sendall(self.channel, frame)
                (size,) = struct.unpack("!Q", await self._read(8))
                reply = json.loads(await self._read(size))
            if "denied" in reply:
                denied = reply["denied"]
                reason = (
                    DependencyFailureKind.DATABASE
                    if denied == DependencyFailureKind.DATABASE
                    else AdmissionDenial(denied)
                )
                raise DependencyInterrupted(reason, stage=reply.get("stage"), capability=reply.get("capability"))
        except asyncio.CancelledError:
            self.closed = True
            raise
        except (ValueError, EOFError, OSError) as exc:
            self.closed = True
            raise DependencyInterrupted(AdmissionDenial.CONTROL_UNAVAILABLE) from exc
        finally:
            self.channel.settimeout(previous)
        return reply


_child: ContextVar[Control | None] = ContextVar("processing_child_control", default=None)
_active: ContextVar[Control | None] = ContextVar("processing_recovery", default=None)
_stage: ContextVar[Permit | None] = ContextVar("processing_stage", default=None)


@contextmanager
def bind_child(channel: socket.socket) -> Iterator[_WorkerControl]:
    control = _WorkerControl(channel)
    token = _child.set(control)
    try:
        yield control
    finally:
        _child.reset(token)


@asynccontextmanager
async def processing_calls(database: object) -> AsyncIterator[None]:
    """Only Source consumption opts in. Dream, reads and explicit generation stay outside."""
    token = _active.set(_child.get() or getattr(database, "processing_recovery", None))
    try:
        yield
    finally:
        _active.reset(token)


@dataclass(slots=True)
class _Window:
    admission: asyncio.Lock | None
    identity: str = field(default_factory=lambda: uuid4().hex)
    results: dict[tuple[str, str], CallResult] = field(default_factory=dict)
    epochs: dict[tuple[str, str], int] = field(default_factory=dict)


_window: ContextVar[_Window | None] = ContextVar("processing_topic_window", default=None)


@asynccontextmanager
async def topic_window(*, parallel: bool = False) -> AsyncIterator[None]:
    window = _Window(asyncio.Lock() if parallel else None)
    token = _window.set(window)
    active = _active.set(_child.get() or _active.get())
    try:
        yield
    finally:
        _window.reset(token)
        control = _active.get()
        _active.reset(active)
        if control:
            for (capability, stage), result in window.results.items():
                with suppress(DependencyInterrupted):
                    await control.request(
                        "stage",
                        capability=capability,
                        stage=stage,
                        window=window.identity,
                        result=result,
                        epoch=window.epochs[(capability, stage)],
                    )


async def preflight(stage: str, *, capability: str = "generation") -> None:
    if control := _active.get() or _child.get():
        await control.request("check", capability=capability, stage=stage, background=_child.get() is not None)


@dataclass(slots=True)
class Permit:
    control: Control | None
    capability: str
    stage: str | None
    data: dict[str, Any]
    used: bool = False
    trial: str | None = None

    async def reserve(self, connection: AsyncConnection) -> None:
        """Claim inside the worker's existing transaction, with no parent round trip."""
        if self.control is None or not self.data:
            return
        if "key" in self.data:
            from powercontext.builtin.persistence.dependency_recovery import claim_trial

            row, _, won = await claim_trial(connection, self.data["key"], self.data["identity"], self.data["duration"])
            if not won:
                raise DependencyInterrupted(AdmissionDenial.PAUSED, stage=self.stage, capability=self.capability)
            self.trial = row.identity
        elif time.monotonic() >= self.data["until"]:
            raise DependencyInterrupted(AdmissionDenial.PAUSED, stage=self.stage, capability=self.capability)

    async def finish(self, result: CallResult, delay: float = 0) -> None:
        if self.control is None or not self.data:
            return
        window = _window.get()
        if window and self.stage:
            key = (self.capability, self.stage)
            window.epochs.setdefault(key, self.data["stage_epoch"])
            if window.results.get(key) in (None, "success", "unused"):
                window.results[key] = result
        # A failed report must never turn an already completed inference into another send.
        with suppress(DependencyInterrupted):
            await self.control.request(
                "finish", token=self.data["token"], trial=self.trial, result=result, retry_after=delay
            )


async def _prepare(capability: str, stage: str | None, batches: int) -> Permit:
    control = _active.get()
    window = _window.get()
    data = {}
    if control is not None:
        data = await control.request(
            "prepare",
            capability=capability,
            stage=stage,
            batches=batches,
            window=window.identity if window else None,
            background=_child.get() is not None,
        )
    return Permit(control, capability, stage, data)


@asynccontextmanager
async def topic_stage(
    stage: str,
    *,
    capability: str = "generation",
    batches: int = 1,
    reserve: Callable[[Permit], Awaitable[None]] | None = None,
) -> AsyncIterator[Permit]:
    window = _window.get()
    async with AsyncExitStack() as admission:
        # Parallel batches share one attempt. Let its first reservation commit and
        # finish updating the in-memory budget before another batch can start.
        if window and window.admission is not None and reserve is not None:
            await admission.enter_async_context(window.admission)
        try:
            permit = await _prepare(capability, stage, batches)
        except DependencyInterrupted:
            # An earlier batch cannot establish the health of an unfinished stage.
            if window and window.results.get((capability, stage)) == "success":
                window.results[capability, stage] = "unused"
            raise
        token = _stage.set(permit)
        try:
            if reserve is not None:
                await reserve(permit)
            # Healthy calls can overlap. A sibling denied by an active trial
            # would cancel the trial itself when the parallel group unwinds.
            if not permit.data.get("exclusive"):
                await admission.aclose()
            yield permit
        finally:
            _stage.reset(token)
            if not permit.used:
                await permit.finish("unused")


@dataclass(slots=True)
class _PrefixWindow:
    operation: str
    unsent: Permit | None = None


_prefix: ContextVar[_PrefixWindow | None] = ContextVar("processing_prefix", default=None)


@asynccontextmanager
async def fitting_window(operation: str) -> AsyncIterator[None]:
    """Keep a trial scoped to one Source window while the caller shrinks an unsent request."""
    window = _PrefixWindow(operation)
    token = _prefix.set(window)
    try:
        yield
    finally:
        _prefix.reset(token)
        if window.unsent is not None:
            await window.unsent.finish("unused")


async def _admit_call(capability: str, batches: int, window: _PrefixWindow | None) -> Permit:
    permit = _stage.get()
    if window is not None and window.unsent is not None:
        permit, window.unsent = window.unsent, None
    elif permit is None or permit.capability != capability or permit.used:
        permit = await _prepare(capability, None, batches)
    if not permit.data or permit.control is None:
        return permit
    reused = permit.used
    permit.used = True
    try:
        # Another call can close the local gate while the caller shrinks the prefix.
        if reused or permit.stage or "key" in permit.data or time.monotonic() >= permit.data["until"]:
            reply = await permit.control.request(
                "verify", token=permit.data["token"], trial=permit.trial, batches=batches
            )
            permit.trial = reply.get("trial")
    except BaseException:
        await permit.finish("unused")
        raise
    return permit


@asynccontextmanager
async def model_call(capability: str, *, batches: int = 1, operation: str = "") -> AsyncIterator[None]:
    """Count the final result once, outside SDK retries, corrections and vector batches."""
    if _active.get() is None or operation in {"memory.rerank", "memory.write-gate", "prompt_demonstrations"}:
        yield
        return
    window = _prefix.get() if capability == "generation" and _stage.get() is None else None
    if window is not None and window.operation != operation:
        window = None
    permit = await _admit_call(capability, batches, window)
    if not permit.data or permit.control is None:
        yield
        return
    try:
        yield
    except asyncio.CancelledError:
        await permit.finish("unknown")
        raise
    except InferenceBudgetExceededError as error:
        if window is not None and not error.requests_sent and error.decision.phase in {"selection", "initial_dispatch"}:
            window.unsent = permit
        else:
            await permit.finish(DependencyFailureKind.OTHER)
        raise
    except Exception as error:
        result, delay = classify(error)
        await permit.finish(result, delay)
        if result in MODEL_INTERRUPTION_KINDS:
            interruption = DependencyInterrupted(result, stage=permit.stage, capability=capability)
            interruption.usage = getattr(error, "usage", None)
            raise interruption from error
        raise
    else:
        await permit.finish("success")
