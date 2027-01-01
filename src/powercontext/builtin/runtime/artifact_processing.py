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

"""Fair, recoverable Scope scheduling and owned child-Worker lifecycles."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import socket
import struct
import sys
import time
import traceback as traceback_module
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import Context
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from multiprocessing.context import SpawnProcess, get_spawning_popen
from multiprocessing.process import BaseProcess
from multiprocessing.reduction import ForkingPickler
from typing import TYPE_CHECKING, Protocol, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.ext.asyncio import AsyncConnection
from typing_extensions import override

if sys.platform == "win32":
    from multiprocessing.popen_spawn_win32 import Popen as SpawnPopen
else:
    from multiprocessing.popen_spawn_posix import Popen as SpawnPopen

from powercontext._blas import set_default_openblas_threads
from powercontext._logging import error_category, is_inference_failure_code, log_context, log_safely
from powercontext.builtin.dependency_outcomes import MODEL_INTERRUPTION_KINDS, AdmissionDenial, DependencyFailureKind
from powercontext.builtin.inference.observability import (
    ProviderObservationCollector,
    ProviderObservationReport,
    bind_provider_observer,
)
from powercontext.builtin.inference.recovery import DependencyInterrupted, bind_child
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import (
    ArtifactProcessingClaimLostError,
    ArtifactProcessingLeadershipLostError,
    is_database_interruption,
)
from powercontext.builtin.persistence.processing_intents import (
    ArtifactProcessingIntentRepository,
    BlockedReport,
    FailureReport,
    ProcessingReport,
    StoredProcessingSchedule,
)
from powercontext.builtin.persistence.supervision import (
    ArtifactProcessingBindingStateRepository,
    ArtifactProcessingFence,
    ArtifactProcessingLeaseMode,
    ArtifactProcessingLeaseRepository,
    database_utc_now,
)
from powercontext.builtin.processing_diagnostics import (
    MIGRATION_FAILURE_CODES,
    ProcessingDiagnostics,
    allow_processing_failure_log,
    classify_block_code,
    processing_exception_code,
    safe_classify_processing_error,
    safe_error_attribute,
    safe_log_fields,
)
from powercontext.builtin.runtime.observations import DurationObservations, DurationObservationSnapshot
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingBlock,
    ArtifactProcessingBlockedError,
    ArtifactProcessingModelUsageDelta,
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerCompletion,
    ArtifactProcessingWorkerFailure,
    ArtifactProcessingWorkerHandle,
    ArtifactProcessingWorkerLauncher,
    ArtifactProcessingWorkerOutcome,
    ReusableWorkerWrapper,
    WorkerEntrypoint,
    WorkerInitializerPreparation,
    processing_error_code,
)
from powercontext.builtin.runtime.processing_database_queue import DatabaseArtifactProcessingQueue
from powercontext.builtin.runtime.processing_deferred import DeferredQueue, remember_deferred, remember_stopped
from powercontext.builtin.runtime.processing_queue import (
    ArtifactProcessingQueue,
    InMemoryArtifactProcessingQueue,
    QueuedScope,
)
from powercontext.builtin.runtime.processing_schedule import (
    BLOCKED_CHECK_SECONDS,
    RETRY_BASE_SECONDS,
    RETRY_CAP_SECONDS,
    next_attempt_at,
    retry_delay_seconds,
    retry_jitter,
)
from powercontext.builtin.runtime.protocols import RuntimeSpan, RuntimeTracing
from powercontext.builtin.runtime.worker_observability import (
    WorkerModelUsageCollector,
    worker_model_usage_collector,
)
from powercontext.builtin.statistics.models import ProcessingObservation

if TYPE_CHECKING:
    from powercontext.builtin.runtime.recovery import RecoveryController

logger = logging.getLogger(__name__)
_OCEANBASE_TICK_SECONDS = 1.0
_OCEANBASE_LEASE_SECONDS = 15.0
_SCAN_INTERVAL_SECONDS = 1.0
_POP_INTERVAL_SECONDS = 1.0
_QUEUE_LIMIT = 100
_ADMISSION_PROBE_TIMEOUT_SECONDS = 2.0
# A claim outlives the Worker timeout by this much, so a node that is still terminating its Worker keeps the row.
_CLAIM_GRACE_SECONDS = 60.0
# After a cursor or head conflict the claim is kept this long, so the Scope is not dispatched again in a tight loop.
_CONTROL_CONFLICT_RETRY_SECONDS = 0.1
_DISCOVERY_PAGE_SIZE = 100
_PENDING_OBSERVATION_LIMIT = 1000
_DISCOVERY_PAGE_DELAY_SECONDS = 0.01
_DISCOVERY_TIMEOUT_SECONDS = 2.0
_DISCOVERY_DEGRADE_THRESHOLD = 3
_DISCOVERY_RECOVER_THRESHOLD = 2
_SPAWN_SIGTERM_GRACE_SECONDS = 1.0
_WORKER_SHUTDOWN_TIMEOUT_SECONDS = 5.0
ProcessingKey = tuple[str, str]


class ArtifactProcessingSupervisorStatus(StrEnum):
    DISABLED = "disabled"
    LEADER = "leader"
    STANDBY = "standby"
    DEGRADED = "degraded"


class ArtifactProcessingPendingProvider(Protocol):
    """Reconcile a bounded page of domain progress without doing business work."""

    async def reconcile(self, after_scope_id: str | None, limit: int, *, fence: ArtifactProcessingFence) -> str | None:
        """Return the next keyset position, or None when this pass is complete."""
        ...


@dataclass(frozen=True, slots=True)
class ArtifactProcessingBinding:
    """Startup registration of one Family and its independently budgeted Worker."""

    binding_name: str
    artifact_family: str
    launcher: ArtifactProcessingWorkerLauncher
    max_workers: int = 1
    worker_timeout_seconds: float = 600.0
    automatic_processing_interval: timedelta | None = None
    cron: str | None = None
    timezone: str = "Asia/Shanghai"
    config_prefix: str | None = None
    pending_provider: ArtifactProcessingPendingProvider | None = None
    # Only automatic admission is filtered; already accepted requests retain
    # their own Worker authorization and domain completion semantics.
    automatic_scope_filter: Callable[[AsyncConnection, tuple[str, ...]], Awaitable[frozenset[str]]] | None = None
    # Applies to every invocation, including explicit requests and retries.
    # Domains inspect durable metadata here; they retain their Worker guards.
    work_block: Callable[[AsyncConnection, str, str], Awaitable[ArtifactProcessingBlock | None]] | None = None
    # Hot-managed definitions can revoke a Scope even for an older accepted request.
    invocation_scope_filter: Callable[[AsyncConnection, tuple[str, ...]], Awaitable[frozenset[str]]] | None = None
    # Receives one fixed telemetry summary after every worker execution attempt.
    # It must not affect domain scheduling or completion semantics.
    worker_model_usage_observer: Callable[[ArtifactProcessingModelUsageDelta | None], None] | None = None
    work_failure: Callable[[AsyncConnection, str, str, str], Awaitable[None]] | None = None
    worker_provider_observer: Callable[[ProviderObservationReport | None], None] | None = None

    def __post_init__(self) -> None:
        if not self.binding_name or self.binding_name != self.binding_name.strip():
            raise ValueError("binding_name must be nonempty and trimmed")  # noqa: TRY003
        if re.fullmatch(r"[a-z][a-z0-9-]*", self.artifact_family) is None:
            raise ValueError("artifact_family must be a canonical Family name")  # noqa: TRY003
        prefix = self.config_prefix or self.artifact_family.replace("-", "_").upper()
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", prefix) is None:
            raise ValueError("config_prefix must be an uppercase configuration prefix")  # noqa: TRY003
        object.__setattr__(self, "config_prefix", prefix)
        if type(self.max_workers) is not int or self.max_workers < 1:
            raise ValueError("max_workers must be a positive integer")  # noqa: TRY003
        if self.worker_timeout_seconds <= 0:
            raise ValueError("worker_timeout_seconds must be positive")  # noqa: TRY003
        if self.automatic_processing_interval is not None:
            if self.automatic_processing_interval.total_seconds() <= 0:
                raise ValueError("automatic interval must be positive")  # noqa: TRY003
            if self.cron is not None:
                raise ValueError("interval and cron cannot both be enabled")  # noqa: TRY003
        if self.cron is not None:
            CronTrigger.from_crontab(self.cron, timezone=ZoneInfo(self.timezone))


_RESULT_LENGTH = struct.Struct("!Q")
_RESULT_READ_SIZE = 64 * 1024
# The child can exchange bounded control messages before its single terminal report.
# The high bit distinguishes them from the existing length-prefixed report.
_CONTROL_REQUEST = 1 << 63
_MAX_CONTROL_BYTES = 64 * 1024
# Worker reports carry control metadata, not the durable artifact itself.
_MAX_RESULT_BYTES = 64 * 1024 * 1024
_POST_EXIT_RESULT_DRAIN_SECONDS = 1.0


class _InvalidWorkerResultSize(ValueError):
    pass


def _check_worker_result_size(size: int) -> None:
    if not 0 < size <= _MAX_RESULT_BYTES:
        raise _InvalidWorkerResultSize


class _WorkerResultSender:
    """Write one framed report over the private socket shared with the parent."""

    def __init__(self, channel: socket.socket) -> None:
        self._channel = channel
        self._channel.setblocking(True)
        self.control_lost = False

    @override
    def __reduce__(self) -> tuple[object, tuple[object, ...]]:
        if sys.platform == "win32":
            popen = get_spawning_popen()
            if popen is None:
                raise RuntimeError("Worker results are shared only during spawn")  # noqa: TRY003
            # Share directly with the spawned process. The default Windows
            # socket reducer retains a writer in the parent's resource sharer
            # until the child unpickles it, which it may never get to do.
            return _restore_worker_result_sender, (self._channel.share(popen.pid),)
        return type(self), (self._channel,)

    def send(self, result: object) -> None:
        self.control_lost = isinstance(result, ArtifactProcessingWorkerCompletion) and result.control_lost
        payload = ForkingPickler.dumps(result)
        _check_worker_result_size(len(payload))
        self._channel.sendall(_RESULT_LENGTH.pack(len(payload)))
        self._channel.sendall(payload)

    def close(self) -> None:
        self._channel.close()


if sys.platform == "win32":

    def _restore_worker_result_sender(shared: bytes) -> _WorkerResultSender:
        return _WorkerResultSender(socket.fromshare(shared))


async def _read_worker_result(channel: socket.socket, recovery: RecoveryController | None = None) -> bytearray:
    loop = asyncio.get_running_loop()

    async def read_exactly(size: int) -> bytearray:
        data = bytearray()
        while len(data) < size:
            try:
                chunk = await loop.sock_recv(channel, min(size - len(data), _RESULT_READ_SIZE))
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError) as error:
                # An abruptly exited worker can reset the private socket rather than send EOF.
                raise EOFError from error
            if not chunk:
                raise EOFError
            data.extend(chunk)
        return data

    while True:
        (size,) = _RESULT_LENGTH.unpack(await read_exactly(_RESULT_LENGTH.size))
        if not size & _CONTROL_REQUEST:
            _check_worker_result_size(size)
            return await read_exactly(size)
        size ^= _CONTROL_REQUEST
        if recovery is None or not 0 < size <= _MAX_CONTROL_BYTES:
            raise _InvalidWorkerResultSize
        request = await read_exactly(size)
        # A failed control round trip denies admission. Do not send exception text
        # or lose the child's final report when coordination is unavailable.
        response = b""
        with suppress(Exception):
            async with asyncio.timeout(4):
                response = await recovery.respond(bytes(request))
        if len(response) > _MAX_CONTROL_BYTES:
            response = b""
        try:
            await loop.sock_sendall(channel, _RESULT_LENGTH.pack(len(response)) + response)
        except OSError as error:
            raise EOFError from error


def _decode_worker_result(payload: bytearray) -> object:
    try:
        return ForkingPickler.loads(payload)
    except Exception as error:
        return _invalid_worker_result(type(error).__name__)


def _worker_crash() -> ArtifactProcessingWorkerFailure:
    return ArtifactProcessingWorkerFailure("worker_process", "worker_crash", "WorkerProcessExit", "")


def _invalid_worker_result(exception_type: str) -> ArtifactProcessingWorkerFailure:
    return ArtifactProcessingWorkerFailure(
        stage="worker_process",
        error_code="invalid_worker_result",
        exception_type=exception_type,
        traceback="",
    )


def _verify_worker_socket_pair(receiver: socket.socket, sender: socket.socket) -> None:
    # On Windows socketpair uses TCP. Verify both endpoints before sharing either socket.
    if receiver.getpeername() != sender.getsockname() or sender.getpeername() != receiver.getsockname():
        raise ConnectionError("Worker result socket peers do not match")  # noqa: TRY003


@dataclass(slots=True)
class _SpawnStartOwner:
    """Retain Popen ownership before BaseProcess can publish the handle."""

    popen: SpawnPopen | None = None


_spawn_start_owners: dict[int, _SpawnStartOwner] = {}


class _OwnedSpawnPopen(SpawnPopen):
    """Publish this Popen before its initializer can create a child or fail."""

    def __new__(cls, process_obj: BaseProcess) -> _OwnedSpawnPopen:
        popen = object.__new__(cls)
        _spawn_start_owners[id(process_obj)].popen = popen
        return popen


class _OwnedSpawnProcess(SpawnProcess):
    @staticmethod
    @override
    def _Popen(process_obj: BaseProcess) -> SpawnPopen:
        return _OwnedSpawnPopen(process_obj)


def _start_owned_spawn_process(process: _OwnedSpawnProcess, owner: _SpawnStartOwner) -> None:
    process_id = id(process)
    _spawn_start_owners[process_id] = owner
    try:
        process.start()
    finally:
        _spawn_start_owners.pop(process_id, None)


_DEFAULT_REUSE_MAX_JOBS = 128


class SpawnArtifactProcessingWorkerLauncher:
    """Launch a picklable Worker entrypoint in a spawned child process.

    With Linux reuse enabled, successful assignments can leave idle children.
    The Supervisor drains directly bound instances on binding removal or shutdown.
    Direct callers and owners of custom wrappers must stop dispatch, finish or
    terminate active assignments, then await the underlying launcher's
    `drain_idle()` when removing the binding or shutting down.
    """

    def __init__(
        self,
        entrypoint: WorkerEntrypoint,
        *,
        initializer: Callable[[], None] | WorkerInitializerPreparation | None = None,
        entrypoint_wrapper: Callable[[WorkerEntrypoint], WorkerEntrypoint] | None = None,
        collect_model_usage: bool = False,
        collect_provider_observations: bool = False,
        reuse: bool = False,
        max_jobs: int = _DEFAULT_REUSE_MAX_JOBS,
        recovery: RecoveryController | None = None,
    ) -> None:
        if max_jobs < 1:
            raise ValueError("max_jobs must be positive")  # noqa: TRY003
        self.recovery = recovery
        self._idle: list[_ReusableHandle] = []
        self._reuse = reuse
        self._max_jobs = max_jobs if reuse else 1
        self._entrypoint = entrypoint
        self._initializer = initializer
        self._entrypoint_wrapper = entrypoint_wrapper
        self._collect_model_usage = collect_model_usage
        self._collect_provider_observations = collect_provider_observations

    async def start(self, assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerHandle:
        entrypoint = self._entrypoint
        if self._entrypoint_wrapper is not None:
            with suppress(Exception):
                entrypoint = self._entrypoint_wrapper(entrypoint)
        reuse = self._reuse and sys.platform == "linux"
        wrapper = None
        if reuse:
            wrapper = entrypoint if isinstance(entrypoint, ReusableWorkerWrapper) else None
            reuse = entrypoint is self._entrypoint or wrapper is not None
            if reuse and (idle := await self._checkout(assignment, wrapper)) is not None:
                return idle
        with ExitStack() as launch_resources, ExitStack() as socket_resources:
            initializer = self._initializer
            if isinstance(initializer, WorkerInitializerPreparation):
                initializer = launch_resources.enter_context(initializer.prepare())
            receiver, child_socket = socket.socketpair()
            socket_resources.enter_context(receiver)
            socket_resources.enter_context(child_socket)
            if sys.platform == "win32":
                _verify_worker_socket_pair(receiver, child_socket)
            receiver.setblocking(False)
            sender = _WorkerResultSender(child_socket)
            process = _OwnedSpawnProcess(
                target=_worker_loop if reuse else _run_spawned_worker,
                kwargs={"max_jobs": self._max_jobs} if reuse else {},
                args=(
                    entrypoint,
                    sender,
                    assignment,
                    initializer,
                    self._collect_model_usage,
                    self._collect_provider_observations,
                    self.recovery is not None,
                ),
                name=f"powercontext-artifact-worker-{assignment.worker_id}",
                daemon=False,
            )
            owner = _SpawnStartOwner()
            start_task = asyncio.create_task(
                asyncio.to_thread(_start_owned_spawn_process, process, owner),
                name=f"powercontext-artifact-worker-start-{assignment.worker_id}",
            )
            try:
                await asyncio.shield(start_task)
            except asyncio.CancelledError:
                cleanup_task = asyncio.create_task(
                    _cleanup_cancelled_spawn_start(start_task, process, owner, receiver, sender),
                    name=f"powercontext-artifact-worker-cleanup-{assignment.worker_id}",
                )
                await _complete_cleanup(cleanup_task)
                raise
            except BaseException:
                cleanup_task = asyncio.create_task(
                    _cleanup_failed_spawn_start(owner, receiver, sender),
                    name=f"powercontext-artifact-worker-cleanup-{assignment.worker_id}",
                )
                await _complete_cleanup(cleanup_task)
                raise
            handle = (
                _ReusableHandle(process, receiver, self._idle, assignment, self._max_jobs, type(wrapper), self.recovery)
                if reuse
                else _SpawnedWorkerHandle(process, receiver, self.recovery)
            )
            sender.close()
            try:
                # Own the launch resources until the handle can be handed off.
                # A failing initializer exit must not strand the child or receiver.
                launch_resources.close()
            except BaseException:
                cleanup_task = asyncio.create_task(
                    handle.terminate(),
                    name=f"powercontext-artifact-worker-cleanup-{assignment.worker_id}",
                )
                await _complete_cleanup(cleanup_task, propagate_cancellation=True)
                raise
            socket_resources.pop_all()  # The handle owns the receiver; the parent writer is closed.
            return handle

    async def _checkout(
        self, assignment: ArtifactProcessingWorkAssignment, wrapper: ReusableWorkerWrapper | None
    ) -> _ReusableHandle | None:
        while self._idle:
            idle = self._idle.pop()
            if idle.available(assignment, type(wrapper)):
                try:
                    await idle.assign(assignment, wrapper.worker_context if wrapper is not None else None)
                except BaseException:
                    await _complete_cleanup(asyncio.create_task(idle.terminate()))
                    raise
                return idle
            await _complete_cleanup(asyncio.create_task(idle.retire()), propagate_cancellation=True)
        return None

    async def drain_idle(self) -> None:
        while self._idle:
            await _complete_cleanup(asyncio.create_task(self._idle.pop().retire()))


async def _cleanup_cancelled_spawn_start(
    start_task: asyncio.Task[None],
    process: BaseProcess,
    owner: _SpawnStartOwner,
    receiver: socket.socket,
    sender: _WorkerResultSender,
) -> None:
    """Own and reap a partially-started child before cancellation returns."""

    try:
        await start_task
    except BaseException:
        await _cleanup_failed_spawn_start(owner, receiver, sender)
        return
    sender.close()
    await _SpawnedWorkerHandle(process, receiver).terminate()


async def _complete_cleanup(cleanup_task: asyncio.Task[None], *, propagate_cancellation: bool = False) -> None:
    """Keep cleanup running across repeated outer cancellation, then optionally deliver it."""

    cancellation: asyncio.CancelledError | None = None
    while not cleanup_task.done():
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError as exc:
            if propagate_cancellation and cancellation is None:
                cancellation = exc
    cleanup_task.result()
    if cancellation is not None:
        raise cancellation


async def _cleanup_failed_spawn_start(
    owner: _SpawnStartOwner,
    receiver: socket.socket,
    sender: _WorkerResultSender,
) -> None:
    """Terminate a child whose Popen exists but was never published by BaseProcess."""

    receiver.close()
    sender.close()
    popen = owner.popen
    if popen is None:
        return
    try:
        if hasattr(popen, "pid") and popen.poll() is None:
            popen.terminate()
            await asyncio.to_thread(_wait_for_spawn_popen_exit, popen, _SPAWN_SIGTERM_GRACE_SECONDS)
        if hasattr(popen, "pid") and popen.poll() is None:
            popen.kill()
        if hasattr(popen, "pid"):
            await asyncio.to_thread(popen.wait)
    finally:
        with suppress(AttributeError):
            popen.close()
        owner.popen = None


def _wait_for_spawn_popen_exit(popen: SpawnPopen, timeout_seconds: float) -> None:
    deadline = time.monotonic() + timeout_seconds
    while popen.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)


class _SpawnedWorkerHandle:
    def __init__(
        self, process: BaseProcess, receiver: socket.socket, recovery: RecoveryController | None = None
    ) -> None:
        self._recovery = recovery
        self._process = process
        self._receiver = receiver
        # Reaping has its own thread so it cannot starve another launch.
        # Result reads use cancellable event-loop I/O, not executor threads.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=process.name)
        self._closed = False
        self._close_lock = asyncio.Lock()
        self._join_future: asyncio.Future[None] | None = None
        self._result_future: asyncio.Task[bytearray] | None = None
        self._decode_future: asyncio.Future[object] | None = None

    async def wait(self) -> ArtifactProcessingWorkerCompletion:
        join = self._start_join()
        result: object
        try:
            payload = await self._receive_result(join)
            result = await self._decode_result_after_join(join, payload)
        except EOFError:
            result = _worker_crash()
        except _InvalidWorkerResultSize:
            # The body was not drained, so the sender may be blocked in sendall.
            await self.terminate()
            raise _WorkerExecutionError(_invalid_worker_result("WorkerResultSize")) from None
        await asyncio.shield(join)
        await self._close()
        if isinstance(result, ArtifactProcessingWorkerFailure):
            raise _WorkerExecutionError(result)
        if not isinstance(result, ArtifactProcessingWorkerCompletion):
            raise _WorkerExecutionError(_invalid_worker_result(type(result).__name__))
        return result

    async def _decode_result_after_join(self, join: asyncio.Future[None], payload: bytearray) -> object:
        # Reuse the handle's join thread after it has reaped the child.
        # Decoding owns neither the process nor the socket and does not run
        # on the Server event loop or its default executor.
        await asyncio.shield(join)
        if self._decode_future is None:
            if self._closed:
                raise EOFError
            self._decode_future = asyncio.get_running_loop().run_in_executor(
                self._executor, _decode_worker_result, payload
            )
        return await asyncio.shield(self._decode_future)

    async def _receive_result(self, join: asyncio.Future[None] | None) -> bytearray:
        if self._result_future is None:
            self._result_future = asyncio.create_task(
                _read_worker_result(self._receiver)
                if self._recovery is None
                else _read_worker_result(self._receiver, self._recovery),
                name=f"{self._process.name}-result",
            )
        receive = self._result_future
        # Drain while the child is alive, since sending a large frame can block.
        if join is None:
            # A reusable worker stays alive after reporting. Poll its exit status
            # independently of descriptors that a descendant may have inherited.
            while not receive.done() and self._process.is_alive():
                await asyncio.wait((receive,), timeout=0.1)
        else:
            await asyncio.wait((receive, join), return_when=asyncio.FIRST_COMPLETED)
        if not receive.done():
            # The child is gone. Let buffered data finish draining without
            # waiting indefinitely for another writer to close.
            if join is not None:
                await asyncio.shield(join)
            await asyncio.wait((receive,), timeout=_POST_EXIT_RESULT_DRAIN_SECONDS)
            if not receive.done():
                receive.cancel()
                await asyncio.wait((receive,))
        if receive.cancelled():
            raise EOFError
        return receive.result()

    async def terminate(self) -> None:
        async with self._close_lock:
            if self._closed:
                return
            if self._process.is_alive():
                self._process.terminate()
                try:
                    async with asyncio.timeout(_SPAWN_SIGTERM_GRACE_SECONDS):
                        await asyncio.shield(self._start_join())
                except TimeoutError:
                    pass
            if self._process.is_alive():
                self._process.kill()
            await asyncio.shield(self._start_join())
            if self._result_future is not None:
                # After reaping, a completion can no longer be used on this
                # path. Abort the read even if a writer is still open or left
                # a partial report, then close the socket after I/O stops.
                self._result_future.cancel()
                await asyncio.wait((self._result_future,))
                if not self._result_future.cancelled():
                    self._result_future.exception()
            self._close_resources()

    def _start_join(self) -> asyncio.Future[None]:
        # Retain one join owner through cancellation and shutdown so it can
        # publish the exit status before the Process is closed.
        if self._join_future is None:
            self._join_future = asyncio.get_running_loop().run_in_executor(self._executor, self._process.join)
        return self._join_future

    async def _close(self) -> None:
        async with self._close_lock:
            if not self._closed:
                self._close_resources()

    def _close_resources(self) -> None:
        self._receiver.close()
        self._process.close()
        self._executor.shutdown(wait=False)
        self._closed = True


class _ReusableHandle(_SpawnedWorkerHandle):
    """One assignment owns the child until it fails, retires or hands off to the idle list."""

    def __init__(
        self,
        process: BaseProcess,
        receiver: socket.socket,
        idle: list[_ReusableHandle],
        assignment: ArtifactProcessingWorkAssignment,
        remaining_jobs: int,
        wrapper_type: type,
        recovery: RecoveryController | None = None,
    ) -> None:
        super().__init__(process, receiver, recovery)
        self._idle = idle
        self._key = (assignment.binding_name, assignment.artifact_family, assignment.supervisor_group)
        self._completion: ArtifactProcessingWorkerCompletion | None = None
        self._wrapper_type = wrapper_type
        self._remaining_jobs = remaining_jobs
        self._assignment = assignment

    def available(self, assignment: ArtifactProcessingWorkAssignment, wrapper_type: type) -> bool:
        return (
            self._wrapper_type is wrapper_type
            and self._key == (assignment.binding_name, assignment.artifact_family, assignment.supervisor_group)
            and self._process.is_alive()
        )

    async def assign(self, assignment: ArtifactProcessingWorkAssignment, context: dict[str, str] | None) -> None:
        payload = ForkingPickler.dumps((assignment, context))
        _check_worker_result_size(len(payload))
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(self._receiver, _RESULT_LENGTH.pack(len(payload)))
        await loop.sock_sendall(self._receiver, payload)
        self._assignment = assignment

    async def retire(self) -> None:
        # EOF releases a worker waiting for another assignment. Give normal
        # interpreter shutdown (including telemetry flush) a bounded head start.
        with suppress(OSError):
            self._receiver.shutdown(socket.SHUT_WR)
        with suppress(TimeoutError):
            async with asyncio.timeout(_SPAWN_SIGTERM_GRACE_SECONDS):
                await asyncio.shield(self._start_join())
        await super().terminate()

    @override
    async def terminate(self) -> None:
        # A completed handle still owning the child is awaiting durable
        # acknowledgement. Preserve its logs if verification is interrupted.
        if self._completion is not None and not self._closed:
            await self.retire()
        else:
            await super().terminate()

    @override
    async def wait(self, *, defer_reuse: bool = False) -> ArtifactProcessingWorkerCompletion:
        if self._completion is not None:
            return self._completion
        if self._closed or self._result_future is not None:
            raise RuntimeError("worker result unavailable")  # noqa: TRY003
        try:
            try:
                payload = await self._receive_result(None)
            except EOFError as error:
                raise _WorkerExecutionError(_worker_crash()) from error
            except _InvalidWorkerResultSize as error:
                raise _WorkerExecutionError(_invalid_worker_result("WorkerResultSize")) from error
            result = await asyncio.get_running_loop().run_in_executor(self._executor, _decode_worker_result, payload)
            # A full report can precede the final log export, including on failure.
            # Retire before validation raises so pending records can flush.
            if (
                not isinstance(result, ArtifactProcessingWorkerCompletion)
                or result.outcome is not ArtifactProcessingWorkerOutcome.SUCCEEDED
                or result.control_lost
                or self._remaining_jobs <= 1
            ):
                await _complete_cleanup(asyncio.create_task(self.retire()), propagate_cancellation=True)
            elif not defer_reuse:
                self.release()
            completion = _validated_completion(result)
        except BaseException:
            await _complete_cleanup(asyncio.create_task(self.terminate()))
            raise
        else:
            self._completion = completion
            return completion

    def release(self) -> None:
        if self._closed:
            return
        successor = _ReusableHandle(
            self._process,
            self._receiver,
            self._idle,
            self._assignment,
            self._remaining_jobs - 1,
            self._wrapper_type,
            self._recovery,
        )
        self._closed = True
        self._executor.shutdown(wait=False)
        self._idle.append(successor)


def _validated_completion(result: object) -> ArtifactProcessingWorkerCompletion:
    if isinstance(result, ArtifactProcessingWorkerFailure):
        raise _WorkerExecutionError(result)
    if not isinstance(result, ArtifactProcessingWorkerCompletion):
        raise _WorkerExecutionError(_invalid_worker_result(type(result).__name__))
    return result


def _worker_loop(
    entrypoint: WorkerEntrypoint,
    sender: _WorkerResultSender,
    assignment: ArtifactProcessingWorkAssignment,
    initializer: Callable[[], None] | None,
    collect_model_usage: bool,
    collect_provider_observations: bool,
    recovery_enabled: bool = False,
    *,
    max_jobs: int,
) -> None:
    # Each job opens its own domain resources in a fresh context.
    wrapper = entrypoint if isinstance(entrypoint, ReusableWorkerWrapper) else None
    channel = sender._channel

    def read_exact(size: int) -> bytearray:
        data = bytearray()
        while len(data) < size:
            chunk = channel.recv(min(size - len(data), _RESULT_READ_SIZE))
            if not chunk:
                raise EOFError
            data.extend(chunk)
        return data

    try:
        with wrapper.reuse_session() if wrapper is not None else nullcontext():
            for i in range(max_jobs):
                if i:
                    (size,) = _RESULT_LENGTH.unpack(read_exact(_RESULT_LENGTH.size))
                    _check_worker_result_size(size)
                    assignment, context = ForkingPickler.loads(read_exact(size))
                    if wrapper is not None:
                        wrapper.worker_context = context
                report = _WorkerResultSender(channel.dup())
                Context().run(
                    _run_spawned_worker,
                    entrypoint,
                    report,
                    assignment,
                    initializer if i == 0 else None,
                    collect_model_usage,
                    collect_provider_observations,
                    recovery_enabled,
                )
                if report.control_lost:
                    return
    except (EOFError, ConnectionResetError):
        return
    finally:
        sender.close()


async def _drain_idle(binding: ArtifactProcessingBinding) -> None:
    if isinstance(binding.launcher, SpawnArtifactProcessingWorkerLauncher):
        await binding.launcher.drain_idle()


class _WorkerExecutionError(RuntimeError):
    def __init__(self, failure: ArtifactProcessingWorkerFailure) -> None:
        super().__init__(failure.error_code)
        self.failure = failure


class _WorkerTerminationError(RuntimeError):
    def __init__(self, handle: ArtifactProcessingWorkerHandle, outcome: BaseException | None = None) -> None:
        super().__init__("Worker exit could not be confirmed")
        self.handle = handle
        # What the attempt itself ended with. It is settled once the exit is confirmed.
        self.outcome = outcome


@dataclass(slots=True)
class _RunningWorker:
    assignment: ArtifactProcessingWorkAssignment
    started_at: float
    report_generation: int
    pending_sequence: int
    task: asyncio.Task[ArtifactProcessingWorkerCompletion] = field(init=False)
    trace_id: str | None = None
    queue_wait_ms: float | None = None
    # The report found on the row when it was claimed. Only the claim holder writes it.
    previous: ProcessingReport | None = None
    # A Worker process whose exit could not be confirmed; the slot and the claim are kept for it.
    unreaped: ArtifactProcessingWorkerHandle | None = None
    # What that attempt ended with, settled once its exit is confirmed.
    outcome: BaseException | None = None
    # An orphan that still holds its claim, ended once its exit is confirmed.
    holds_claim: bool = False
    # A successful child can exit while the parent cannot read the acknowledgement.
    verify_after_reconnect: bool = False


@dataclass(frozen=True, slots=True)
class _PendingRelease:
    assignment: ArtifactProcessingWorkAssignment
    report: Callable[[datetime], ProcessingReport] | None = None
    before: Callable[[AsyncConnection], Awaitable[None]] | None = None
    hold_seconds: float | None = None
    deferred: ArtifactProcessingWorkerCompletion | None = None
    report_generation: int = 0
    stopped: bool = False


@dataclass(frozen=True, slots=True)
class _DependencyHint:
    generation: int
    report_generation: int
    capability: str | None
    stage: str | None
    retry_at: float


@dataclass(frozen=True, slots=True)
class ProcessingObservationSnapshot:
    """Process-local bounded observations; reading never performs domain work."""

    attempt_durations: tuple[DurationObservationSnapshot, ...]
    discovery_durations: tuple[DurationObservationSnapshot, ...]
    error_counts: tuple[tuple[str, int], ...]
    retry_counts: tuple[tuple[str, int], ...]
    admission_blocks: int


@dataclass(slots=True)
class _FamilyState:
    binding: ArtifactProcessingBinding
    deferred: DeferredQueue = field(init=False)
    running: dict[str, _RunningWorker] = field(default_factory=dict)
    # Produce side, meaningful only while this node holds the term.
    queue_size: int = 0
    next_depth_check_at: float = 0
    # When the claims held after control conflicts end. A scan before then keeps the earliest as its deadline.
    conflict_holds: list[float] = field(default_factory=list)
    # Scopes the request scan skipped, by reason: counts of the last full pass and of the pass in progress.
    scan_counts: dict[str, int] = field(default_factory=dict)
    round_counts: dict[str, int] = field(default_factory=dict)
    # The request scan in progress: its number, and the highest pending sequence when it started, where it ends.
    scan_round: int = 0
    round_upper: int | None = None
    # The round in which each observed Scope was last scanned. Bounded like the observations it belongs to.
    pending_round: dict[str, int] = field(default_factory=dict)
    automatic_pending: bool = True
    # Consume side. At most one batch of locally popped hints is awaiting its claims.
    claiming: set[str] = field(default_factory=set)
    consume_pending: bool = True
    next_pop_at: float = 0.0
    # Retry the original settlement after reconnect. A successor's token fences out a late retry.
    unreleased: dict[str, _PendingRelease] = field(default_factory=dict)
    # Local suppression of repeated interruptions, and a standby's own delayed messages.
    hints: OrderedDict[str, _DependencyHint] = field(default_factory=OrderedDict)
    next_resume_at: float = 0.0
    queue_turn: bool = False
    next_release_at: float = 0.0
    # The last error of a block recheck per Scope, so this node reports a repeated one once. Bounded.
    recheck_errors: dict[str, tuple[str, str]] = field(default_factory=dict)
    requested_after: int = 0
    requested_read_ahead: int = 0
    scan_after: int = 0
    scan_generation: int = 0
    scan_in_progress: bool = False
    reconcile_after: str | None = None
    reconcile_complete: bool = False
    notification_at_start: int = 0
    discovery_pending: bool = True
    next_schedule_at: float | None = None
    next_discovery_at: float = 0.0
    degraded: bool = False
    discovery_consecutive_failures: int = 0
    discovery_consecutive_successes: int = 0
    completed: int = 0
    failed: int = 0
    timeouts: int = 0
    unacknowledged: int = 0
    discovery_seconds: float = 0
    invocation_seconds: float = 0
    last_error: str = ""
    last_error_stage: str = ""
    last_error_at: str = ""
    last_success_at: str = ""
    last_acknowledgement_timestamp_seconds: float = 0
    requested_snapshot_timestamp_seconds: float = 0
    next_pending_observation_at: float = 0
    pending_observation_failures: int = 0
    pending_observed: dict[str, tuple[int, float]] = field(default_factory=dict)
    attempt_durations: DurationObservations = field(default_factory=DurationObservations)
    discovery_durations: DurationObservations = field(default_factory=DurationObservations)
    error_counts: dict[str, int] = field(default_factory=dict)
    retry_counts: dict[str, int] = field(default_factory=dict)
    admission_blocks: int = 0
    discovered_at: float = 0
    pending_since: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.deferred = DeferredQueue(self.binding.binding_name)

    def forget_old_hint(self, scope: str, generation: int | None) -> None:
        hint = self.hints.get(scope)
        if hint is not None and hint.generation != generation:
            self.hints.pop(scope)


class ArtifactProcessingSupervisor:
    """One Lease, with independent Worker capacity for each Family."""

    def __init__(
        self,
        *,
        database: AsyncDatabase,
        bindings: Sequence[ArtifactProcessingBinding],
        lease_mode: ArtifactProcessingLeaseMode,
        supervisor_group: str = "global",
        intents: ArtifactProcessingIntentRepository | None = None,
        leases: ArtifactProcessingLeaseRepository | None = None,
        binding_states: ArtifactProcessingBindingStateRepository | None = None,
        holder_id: str | None = None,
        oceanbase_tick_seconds: float = _OCEANBASE_TICK_SECONDS,
        oceanbase_lease_seconds: float = _OCEANBASE_LEASE_SECONDS,
        retry_base_seconds: float = RETRY_BASE_SECONDS,
        retry_cap_seconds: float = RETRY_CAP_SECONDS,
        retry_jitter: Callable[[str, int], float] = retry_jitter,
        blocked_check_seconds: float = BLOCKED_CHECK_SECONDS,
        queue: ArtifactProcessingQueue | None = None,
        queue_limit: int = _QUEUE_LIMIT,
        scan_interval_seconds: float = _SCAN_INTERVAL_SECONDS,
        pop_interval_seconds: float = _POP_INTERVAL_SECONDS,
        pending_observation_interval_seconds: float = 30.0,
        discovery_page_size: int = _DISCOVERY_PAGE_SIZE,
        discovery_page_delay_seconds: float = _DISCOVERY_PAGE_DELAY_SECONDS,
        discovery_timeout_seconds: float = _DISCOVERY_TIMEOUT_SECONDS,
        admission_probe_timeout_seconds: float = _ADMISSION_PROBE_TIMEOUT_SECONDS,
        tracing: RuntimeTracing | None = None,
        processing_observer: Callable[[str, str, float], None] | None = None,
        recovery: RecoveryController | None = None,
    ) -> None:
        self._recovery = recovery
        for attribute in ("binding_name", "artifact_family", "config_prefix"):
            names = [getattr(binding, attribute) for binding in bindings]
            if len(names) != len(set(names)):
                raise ValueError(f"artifact processing {attribute} values must be unique")  # noqa: TRY003
        if supervisor_group != "global" and (
            len(bindings) != 1 or supervisor_group != f"artifact:{bindings[0].artifact_family}"
        ):
            raise ValueError("dedicated Supervisor must own exactly its named Family")  # noqa: TRY003
        self._database = database
        self._backoff = database.processing_backoff
        self._database_revision = self._backoff.revision
        self._families = {binding.binding_name: _FamilyState(binding) for binding in bindings}
        self._lease_mode = lease_mode
        self._supervisor_group = supervisor_group
        self._intents = intents or ArtifactProcessingIntentRepository()
        self._leases = leases or ArtifactProcessingLeaseRepository()
        self._binding_states = binding_states or ArtifactProcessingBindingStateRepository()
        self.holder_id = holder_id or str(uuid4())
        self._tick = oceanbase_tick_seconds
        self._lease_seconds = oceanbase_lease_seconds
        self._next_lease_probe_at: float | None = None
        self._retry_base = retry_base_seconds
        self._retry_cap = retry_cap_seconds
        # Every node must derive the same due time from the same report, so the factor is a function of the row.
        self._jitter = retry_jitter
        if queue_limit < 1 or scan_interval_seconds <= 0 or pop_interval_seconds <= 0:
            raise ValueError("queue limit, scan interval and pop interval must be positive")  # noqa: TRY003
        self._queue = queue or InMemoryArtifactProcessingQueue()
        self._queue_limit = queue_limit
        self._scan_interval = scan_interval_seconds
        self._pop_interval = pop_interval_seconds
        # The terms the Lease row can still show if no other node acquired it since this node last held it.
        self._own_terms: set[tuple[str, int]] = set()
        if blocked_check_seconds <= 0:
            raise ValueError("blocked check interval must be positive")  # noqa: TRY003
        self._blocked_check_seconds = blocked_check_seconds
        if pending_observation_interval_seconds <= 0:
            raise ValueError("pending observation interval must be positive")  # noqa: TRY003
        self._pending_observation_interval = pending_observation_interval_seconds
        if (
            discovery_page_size < 1
            or not math.isfinite(discovery_timeout_seconds)
            or discovery_timeout_seconds <= 0
            or not math.isfinite(admission_probe_timeout_seconds)
            or admission_probe_timeout_seconds <= 0
        ):
            raise ValueError(  # noqa: TRY003
                "discovery page size, discovery timeout and admission probe timeout must be finite and positive"
            )
        if not math.isfinite(discovery_page_delay_seconds) or discovery_page_delay_seconds < 0:
            raise ValueError("discovery page delay must be finite and non-negative")  # noqa: TRY003
        self._discovery_page_size = discovery_page_size
        self._discovery_page_delay_seconds = discovery_page_delay_seconds
        self._discovery_timeout_seconds = discovery_timeout_seconds
        self._admission_probe_timeout_seconds = admission_probe_timeout_seconds
        self._tracing = tracing
        self._processing_observer = processing_observer
        self._fence: ArtifactProcessingFence | None = None
        self._status = ArtifactProcessingSupervisorStatus.STANDBY
        self._wake = asyncio.Event()
        self._discovery_wake = asyncio.Event()
        self._discovery_task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._started = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._renew_task: asyncio.Task[None] | None = None
        self._notifications = 0
        self._rotation = 0
        self._lease_lost = False
        # Workers that outlived their binding before their exit was confirmed. Each keeps counting against its
        # Family's Workers, under any later binding of that Family, until it is reaped here, once.
        self._orphans: list[_RunningWorker] = []
        self._binding_changes: asyncio.Queue[tuple[str, ArtifactProcessingBinding | None, asyncio.Future[None]]] = (
            asyncio.Queue()
        )

    @property
    def status(self) -> ArtifactProcessingSupervisorStatus:
        if not self._families:
            return ArtifactProcessingSupervisorStatus.DISABLED
        if not self._database_ready or (
            self._fence is not None and any(state.degraded for state in self._families.values())
        ):
            return ArtifactProcessingSupervisorStatus.DEGRADED
        return self._status

    @property
    def fence(self) -> ArtifactProcessingFence | None:
        return self._fence

    @property
    def family_status(self) -> dict[str, dict[str, int | float | str]]:
        return {
            state.binding.artifact_family: {
                "status": "degraded" if state.degraded or not self._database_ready else self._status.value,
                "supervisor_running": self._task is not None and not self._task.done(),
                "supervisor_role": "leader" if self._fence is not None and not self._lease_lost else "standby",
                "supervisor_alive": int(self._task is not None and not self._task.done()),
                "leader": int(self._fence is not None and not self._lease_lost),
                "degraded": int(state.degraded or not self._database_ready),
                "discovered_timestamp_seconds": state.discovered_at,
                "unacknowledged_observed_timestamp_seconds": state.requested_snapshot_timestamp_seconds,
                "last_success_timestamp_seconds": (
                    datetime.fromisoformat(state.last_success_at).timestamp() if state.last_success_at else 0
                ),
                "oldest_observed_pending_timestamp_seconds": min(state.pending_since.values(), default=0),
                "blocked": state.scan_counts.get("blocked", 0),
                "max_workers": state.binding.max_workers,
                "automatic_processing_enabled": (
                    state.binding.automatic_processing_interval is not None or state.binding.cron is not None
                ),
                "used_workers": self._used_workers(state),
                "available_workers": max(0, state.binding.max_workers - self._used_workers(state)),
                "unacknowledged_requests": state.unacknowledged,
                "discovery_seconds": state.discovery_seconds,
                "last_invocation_seconds": state.invocation_seconds,
                "ready": state.queue_size,
                "retry_wait": state.scan_counts.get("retry_wait", 0),
                "completed": state.completed,
                "failed": state.failed,
                "timeouts": state.timeouts,
                "last_error": state.last_error,
                "last_error_stage": state.last_error_stage,
                "last_error_at": state.last_error_at,
                "last_success_at": state.last_success_at,
                "last_acknowledgement_timestamp_seconds": state.last_acknowledgement_timestamp_seconds,
                "requested_snapshot_timestamp_seconds": state.requested_snapshot_timestamp_seconds,
                "oldest_observed_pending_age_seconds": max(
                    0.0, time.monotonic() - min(observed for _, observed in state.pending_observed.values())
                )
                if state.pending_observed
                else 0.0,
                "pending_observation_failures": state.pending_observation_failures,
                "observed_pending_scopes": len(state.pending_observed),
                "blocked_wait": state.scan_counts.get("blocked", 0),
            }
            for state in self._families.values()
        }

    @property
    def processing_observations(self) -> dict[str, ProcessingObservationSnapshot]:
        return {
            state.binding.artifact_family: ProcessingObservationSnapshot(
                state.attempt_durations.snapshot(),
                state.discovery_durations.snapshot(),
                tuple(sorted(state.error_counts.items())),
                tuple(sorted(state.retry_counts.items())),
                state.admission_blocks,
            )
            for state in self._families.values()
        }

    @property
    def binding_families(self) -> dict[str, str]:
        """The Family each registered binding processes, including plugin bindings."""

        return {name: state.binding.artifact_family for name, state in self._families.items()}

    async def __aenter__(self) -> ArtifactProcessingSupervisor:
        await self.start()
        return self

    async def __aexit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        await self.close()

    def observe_scope(self, scope_id: str) -> tuple[ProcessingObservation, ...]:
        """Sample what only this process knows about a Scope: its own running Workers and first sightings.

        The scheduling state of a Scope is derived from its intent row, which every node can read.
        """
        if self._task is None or self._task.done():
            return ()
        now = asyncio.get_running_loop().time()
        observed_at = datetime.now(UTC)
        observations = []
        for state in self._families.values():
            running = state.running.get(scope_id)
            pending = state.pending_since.get(scope_id)
            if running is None and pending is None:
                continue
            observations.append(
                ProcessingObservation(
                    binding=state.binding.binding_name,
                    family=state.binding.artifact_family,
                    state="idle" if running is None else "running",
                    reason="idle" if running is None else "executing",
                    observed_at=observed_at,
                    scheduler_observed=True,
                    pending_since=None if pending is None else datetime.fromtimestamp(pending, UTC),
                    running_seconds=None if running is None else max(0, now - running.started_at),
                    worker_id=None if running is None else running.assignment.worker_id,
                    attempt_generation=None if running is None else running.assignment.claimed_request_generation,
                )
            )
        return tuple(observations)

    async def start(self) -> None:
        if self._task is None:
            # Control tasks inherit this context too, including lease renewal and reaping.
            with log_context({"request_id": None, "scope": None}):
                self._task = asyncio.create_task(self._run(), name=f"artifact-supervisor-{self._supervisor_group}")
            await self._started.wait()

    def wake(self, binding_name: str | None = None) -> None:
        self._notifications += 1
        for name, state in self._families.items():
            if binding_name is None or binding_name == name:
                state.discovery_pending = True
                state.consume_pending = True
        if not self._backoff.blocked:
            self._discovery_wake.set()
            self._wake.set()

    async def replace_binding(self, name: str, binding: ArtifactProcessingBinding | None) -> None:
        """Change one global binding at a scheduling boundary and reap its old children."""

        if self._supervisor_group != "global" or self._task is None or self._stop.is_set():
            raise ValueError("hot registration requires a running global Supervisor")  # noqa: TRY003
        if binding is not None and binding.binding_name != name:
            raise ValueError("replacement binding identity must match")  # noqa: TRY003
        done = asyncio.get_running_loop().create_future()
        self._binding_changes.put_nowait((name, binding, done))
        self._wake.set()
        await asyncio.shield(done)

    async def _apply_binding_changes(self) -> None:
        if not self._binding_changes.empty():
            await self._stop_discovery()
        while not self._binding_changes.empty():
            name, binding, done = self._binding_changes.get_nowait()
            try:
                state = self._families.get(name)
                if state is not None:
                    await self._stop_workers((state,), revoke_unconfirmed=True)
                    del self._families[name]
                    if not self._queue.shared:
                        # Other nodes may still run this binding and pop what a shared queue holds.
                        with suppress(Exception):
                            while await self._queue.pop(name, self._discovery_page_size):
                                pass
                if binding is not None:
                    if any(item.binding.artifact_family == binding.artifact_family for item in self._families.values()):
                        raise ValueError("an Artifact family already has a binding")  # noqa: TRY003, TRY301
                    self._families[name] = _FamilyState(binding)
                done.set_result(None)
            except BaseException as error:
                done.set_exception(error)
                if isinstance(error, (asyncio.CancelledError, _WorkerTerminationError)):
                    raise

    async def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            with suppress(asyncio.CancelledError):
                await _complete_cleanup(self._task)
            self._task = None
        # Its connections only; a shared queue keeps its messages for the other nodes.
        with suppress(Exception):
            await self._queue.close()
        unconfirmed = self._unconfirmed()
        if unconfirmed:
            raise _WorkerTerminationError(unconfirmed[0])

    async def _run(self) -> None:
        try:
            while not self._stop.is_set():
                self._wake.clear()
                try:
                    await self._apply_binding_changes()
                    if await self._backoff.ready(self._database):
                        await self._prepare_leadership()
                    # Even while the database is down we must reap workers and retain their results.
                    await self._cycle()
                except asyncio.CancelledError:
                    raise
                except ArtifactProcessingLeadershipLostError:
                    await self._lose_leadership()
                except Exception as error:
                    self._record_failure(None, error, "supervisor")
                    if not self._backoff.blocked:
                        await self._lose_leadership()
                    self._status = ArtifactProcessingSupervisorStatus.DEGRADED
                    self._log_failure(None, None, error, "supervisor")
                finally:
                    self._started.set()
                if self._wake.is_set():
                    continue
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=max(self._next_wake_seconds(), 0.001))
        finally:
            while not self._binding_changes.empty():
                _, _, done = self._binding_changes.get_nowait()
                done.set_exception(RuntimeError("Supervisor stopped before applying the binding"))
            cleanup = asyncio.create_task(
                self._shutdown(), name=f"artifact-supervisor-cleanup-{self._supervisor_group}"
            )
            await _complete_cleanup(cleanup)

    @property
    def _database_ready(self) -> bool:
        return not self._backoff.blocked and self._database_revision == self._backoff.revision

    @property
    def _can_dispatch(self) -> bool:
        return self._database_ready and not self._lease_lost and (self._fence is not None or self._queue.shared)

    async def _prepare_leadership(self) -> None:
        if self._database_revision != self._backoff.revision:
            await self._reconnect()
        if self._lease_lost:
            await self._lose_leadership()
        if self._fence is None and self._database_ready:
            await self._acquire()
        if self._queue.shared and self._families and self._fence is not None and self._discovery_task is None:
            self._discovery_task = asyncio.create_task(
                self._run_discovery(), name=f"artifact-discovery-{self._supervisor_group}"
            )

    async def _reconnect(self) -> None:
        # A common ping admits one check per scheduling group. A successful ping
        # alone cannot restore a term that expired or changed during the outage.
        await self._stop_discovery()
        revision = self._backoff.revision
        fence = self._fence
        if fence is not None:
            resume_renewal = self._lease_lost and self._lease_mode == "oceanbase"
            async with self._database.transaction() as connection:
                if resume_renewal:
                    await self._leases.renew(connection, fence, self._lease_seconds)
                else:
                    await self._leases.require_fence(connection, fence)
            if resume_renewal:
                self._lease_lost = False
                if self._renew_task is None or self._renew_task.done():
                    self._renew_task = asyncio.create_task(
                        self._renew(), name=f"artifact-lease-{self._supervisor_group}"
                    )
            self._status = ArtifactProcessingSupervisorStatus.LEADER
        self._database_revision = revision
        for state in self._families.values():
            state.next_release_at = 0
            state.discovery_pending = True
            state.consume_pending = True

    async def _shutdown(self) -> None:
        await self._lose_leadership()
        await self._stop_workers(tuple(self._families.values()))

    async def _stay_standby(self) -> bool:
        """A shared queue consumer can skip an election while another node holds a live term."""

        if not self._queue.shared or self._lease_mode != "oceanbase":
            return False
        loop = asyncio.get_running_loop()
        async with self._database.transaction() as connection:
            # This unlocked read can only defer an election. Acquisition checks the term again under lock.
            current = await self._leases.load(connection, self._supervisor_group)
            if current is None:
                return False
            checked_at = loop.time()
            delay = self._tick
            if current.lease_expires_at is not None:
                remaining = (current.lease_expires_at - await database_utc_now(connection)).total_seconds()
                if remaining <= 0:
                    return False
                delay = min(delay, remaining)
        self._next_lease_probe_at = checked_at + delay
        return True

    async def _acquire(self) -> None:
        # A Worker exit or queue notification still runs the consumption cycle immediately.
        if self._next_lease_probe_at is not None and asyncio.get_running_loop().time() < self._next_lease_probe_at:
            return
        self._next_lease_probe_at = None
        await self._reap_orphans()
        if self._unconfirmed():
            # A running Worker's exit is confirmed by its own reaping in the next cycle.
            self._status = ArtifactProcessingSupervisorStatus.DEGRADED
            return
        if await self._stay_standby():
            self._status = ArtifactProcessingSupervisorStatus.STANDBY
            return
        async with self._database.transaction() as connection:
            # Only a local queue needs to know which term it replaces to decide whether to clear claims.
            replaced = None
            if not self._queue.shared:
                replaced = await self._leases.load(connection, self._supervisor_group, for_update=True)
            if self._lease_mode == "single-process":
                acquired = await self._leases.start_single_process_term(
                    connection, self.holder_id, supervisor_group=self._supervisor_group
                )
            else:
                acquired = await self._leases.try_acquire(
                    connection, self.holder_id, self._lease_seconds, supervisor_group=self._supervisor_group
                )
            continued = replaced is not None and (replaced.holder_id, replaced.supervisor_generation) in self._own_terms
            if acquired is not None and not self._queue.shared and not continued:
                # Only this process can pop a queue that is not shared, so a claim left by an earlier term has no
                # Worker that a new put could reach. Unless this process held the term last, drop them with the
                # acquisition: the interrupted Scopes are put again at once, and a Worker still running under one
                # fails its next commit. Plugin bindings join the global Supervisor only after they load, so it
                # drops theirs too.
                await self._intents.clear_claims(
                    connection, tuple(self._families), plugin_bindings=self._supervisor_group == "global"
                )
        if acquired is None:
            # Worker completions wake the consumer, not the election. Otherwise a
            # busy standby takes the same Lease lock after every batch.
            self._next_lease_probe_at = asyncio.get_running_loop().time() + min(self._tick, self._lease_seconds / 3)
            self._status = ArtifactProcessingSupervisorStatus.STANDBY
            return
        fence = acquired.fence(self._lease_mode)
        self._own_terms = {(fence.holder_id, fence.supervisor_generation)}
        self._fence = fence
        self._lease_lost = False
        self._status = ArtifactProcessingSupervisorStatus.LEADER
        for state in self._families.values():
            state.deferred = DeferredQueue(state.binding.binding_name)
            state.next_depth_check_at = 0
            state.next_resume_at = 0
            state.discovery_pending = True
            state.automatic_pending = True
            state.next_pending_observation_at = 0
            state.reconcile_complete = False
            state.reconcile_after = None
        if self._lease_mode == "oceanbase":
            self._renew_task = asyncio.create_task(self._renew(), name=f"artifact-lease-{self._supervisor_group}")

    async def _renew(self) -> None:
        try:
            while self._fence is not None:
                await asyncio.sleep(self._lease_seconds / 3)
                fence = self._require_current_fence()
                async with self._database.transaction() as connection:
                    await self._leases.renew(connection, fence, self._lease_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._record_failure(None, error, "lease_renewal")
            self._log_failure(None, None, error, "lease_renewal")
            self._lease_lost = True
            if self._discovery_task is not None:
                self._discovery_task.cancel()
            self._wake.set()

    async def _stop_discovery(self) -> None:
        task, self._discovery_task = self._discovery_task, None
        if task is not None:
            # An inner discovery timeout temporarily holds a cancel request during cleanup;
            # always add our outer cancellation so timeout.__aexit__ cannot clear it.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run_discovery(self) -> None:
        """One producer per shared-queue leader. Only the consumer owns Worker slots and claims."""

        current = asyncio.current_task()
        states = tuple(self._families.values())
        try:
            while not self._stop.is_set() and self._discovery_task is current:
                self._discovery_wake.clear()
                for state in states:
                    if self._stop.is_set() or self._discovery_task is not current:
                        return
                    if not self._database_ready:
                        break
                    self._require_current_fence()
                    await self._discover_if_due(state, owner=current)
                if self._stop.is_set() or self._discovery_task is not current:
                    return
                if not self._database_ready:
                    # Only the supervisor probes the database and revalidates the term.
                    # It starts a fresh producer on reconnect, retaining the existing lease.
                    self._discovery_task = None
                    self._wake.set()
                    return
                states = states[1:] + states[:1]
                delay = self._next_discovery_seconds(asyncio.get_running_loop().time())
                with suppress(TimeoutError):
                    async with asyncio.timeout(max(delay, 0.001)):
                        await self._discovery_wake.wait()
        except ArtifactProcessingLeadershipLostError:
            pass
        except Exception as error:
            self._record_failure(None, error, "supervisor")
            self._log_failure(None, None, error, "supervisor")
        finally:
            # A failed producer cannot leave a silent leader renewing its lease indefinitely.
            # An intentional stop detaches the task before cancelling and joining it.
            if self._discovery_task is current:
                self._lease_lost = True
                self._wake.set()

    async def _discover_if_due(self, state: _FamilyState, *, owner: asyncio.Task[None] | None = None) -> None:
        now = asyncio.get_running_loop().time()
        if state.discovery_pending or now >= state.next_discovery_at:
            await self._produce_with_health(state, now)
        if owner is not None and (self._stop.is_set() or self._discovery_task is not owner):
            return
        await self._observe_pending_requests(state)

    async def _cycle(self) -> None:
        await self._reap_orphans()
        states = tuple(self._families.values())
        if not states:
            return
        ordered = states[self._rotation :] + states[: self._rotation]
        self._rotation = (self._rotation + 1) % len(states)
        for state in ordered:
            await self._reap(state)
            if not self._database_ready:
                continue
            now = asyncio.get_running_loop().time()
            if state.unreleased and now >= state.next_release_at:
                await self._release_unreleased(state)
            if not self._queue.shared and self._can_dispatch:
                await self._discover_if_due(state)
            if not self._can_dispatch:
                continue
            try:
                await self._consume(state)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # The queue and the claim are retried at the next interval; nothing was started.
                self._record_failure(state, error, "work_claim")
                self._log_failure(state, None, error, "work_claim")

    async def _produce_with_health(self, state: _FamilyState, started_at: float) -> bool:
        outcome = "success"
        state.discovery_pending = False
        holding = [until for until in state.conflict_holds if until > started_at]
        if state.requested_after == 0:
            # Only a scan from the start reaches every held Scope. A hold that ended while the scan was on a later
            # page is kept until then; the wrap of that scan starts the next one.
            state.conflict_holds = holding
        state.next_discovery_at = min((started_at + self._scan_interval, *holding))
        try:
            async with asyncio.timeout(self._discovery_timeout_seconds):
                await self._produce(state)
        except ArtifactProcessingLeadershipLostError:
            outcome = "leadership_lost"
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as error:
            outcome = "failure"
            state.discovery_consecutive_failures += 1
            state.discovery_consecutive_successes = 0
            if state.discovery_consecutive_failures >= _DISCOVERY_DEGRADE_THRESHOLD:
                state.degraded = True
            state.automatic_pending = True
            self._record_failure(state, error, "scope_discovery")
            self._log_failure(state, None, error, "scope_discovery")
            return False
        else:
            state.discovery_consecutive_failures = 0
            if state.degraded:
                state.discovery_consecutive_successes += 1
                if state.discovery_consecutive_successes >= _DISCOVERY_RECOVER_THRESHOLD:
                    state.degraded = False
                    state.discovery_consecutive_successes = 0
            state.discovered_at = time.time()
            return True
        finally:
            state.discovery_seconds = asyncio.get_running_loop().time() - started_at
            with suppress(Exception):
                state.discovery_durations.record(outcome, state.discovery_seconds)

    async def _observe_pending_requests(self, state: _FamilyState) -> None:
        # Independent of worker capacity: a stalled worker must not freeze the
        # pending snapshot. Rate-limit aggregate reads, including after failures.
        now = asyncio.get_running_loop().time()
        if not self._can_dispatch or now < state.next_pending_observation_at:
            return
        state.next_pending_observation_at = now + self._pending_observation_interval
        try:
            async with asyncio.timeout(self._discovery_timeout_seconds):
                async with self._database.transaction(consistent_snapshot=True) as connection:
                    observation = await self._intents.pending_observation(connection, state.binding.binding_name)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if is_database_interruption(error):
                self._backoff.fail()
            state.pending_observation_failures += 1
            self._log_failure(state, None, error, "pending_observation")
            return
        state.unacknowledged = observation.pending_count
        state.requested_snapshot_timestamp_seconds = observation.observed_at.replace(tzinfo=UTC).timestamp()
        if not state.unacknowledged:
            state.pending_observed.clear()

    async def _produce(self, state: _FamilyState) -> None:
        """Put the Scopes that may run now. Only the node holding the term produces."""

        binding = state.binding
        loop = asyncio.get_running_loop()
        if not state.reconcile_complete and binding.pending_provider is not None:
            state.reconcile_after = await binding.pending_provider.reconcile(
                state.reconcile_after, self._discovery_page_size, fence=self._require_current_fence()
            )
            state.reconcile_complete = state.reconcile_after is None
            if not state.reconcile_complete:
                state.next_discovery_at = loop.time() + self._discovery_page_delay_seconds
        else:
            state.reconcile_complete = True
        automatic = (
            state.automatic_pending
            or state.scan_in_progress
            or (state.next_schedule_at is not None and loop.time() >= state.next_schedule_at)
        )
        # After a failed pass the requested Scopes go first, so an automatic scan that keeps failing or timing out
        # does not hold them up. Otherwise the Scopes the scan admits are put in the same pass.
        requested_first = state.discovery_consecutive_failures > 0
        if requested_first and self._can_dispatch:
            await self._put_requested(state)
        if automatic and self._can_dispatch:
            await self._discover_automatic(state)
        if not requested_first and self._can_dispatch:
            await self._put_requested(state)

    def _blocked(self, state: _FamilyState, scope: str, *, local: bool) -> bool:
        if self._recovery is None or (hint := state.hints.get(scope)) is None or not hint.capability:
            return False
        return self._recovery.blocked(
            state.binding.artifact_family,
            local=local,
            capability=hint.capability,
            stage=hint.stage,
        )

    def _paused_names(self, state: _FamilyState, *, local: bool) -> dict[str, bool]:
        """Map paused queue namespaces to whether a peer can still serve them."""
        paused = {}
        if self._recovery is not None:
            family = state.binding.artifact_family
            for (capability, stage), name in state.deferred.names.items():
                if not capability:
                    continue
                if self._recovery.blocked(family, local=False, capability=capability, stage=stage):
                    paused[name] = False
                elif local and self._recovery.blocked(family, local=True, capability=capability, stage=stage):
                    paused[name] = True
        return paused

    def _due(self, state: _FamilyState, row: StoredProcessingSchedule, now: datetime, counts: dict[str, int]) -> bool:
        if self._claim_in_flight(state, row, now):
            counts["claimed"] = counts.get("claimed", 0) + 1
            return False
        if row.report is not None and self._next_attempt_at(row) > now:
            category = "blocked" if row.report.category == "blocked" else "retry_wait"
            counts[category] = counts.get(category, 0) + 1
            return False
        # A family alone cannot establish that this Scope needs a model.
        if not state.hints or row.scope_id not in state.hints:
            return True
        state.forget_old_hint(row.scope_id, row.requested_generation)
        return not self._blocked(state, row.scope_id, local=not self._queue.shared)

    def _stocked(self, state: _FamilyState) -> bool:
        # Only coalesce vacancies in an unfinished scan. Keep at least a full
        # dispatch available, even for a small queue or a wide worker pool.
        batch = min(self._discovery_page_size, self._queue_limit // 2)
        return (
            state.requested_after != 0
            and state.queue_size >= state.binding.max_workers
            and self._queue_limit - state.queue_size < batch
        )

    def _wake_consumer(self, state: _FamilyState) -> None:
        state.consume_pending = True
        if self._queue.shared:
            self._wake.set()

    async def _refill_capacity(self, state: _FamilyState) -> int:
        loop = asyncio.get_running_loop()
        # Frequent worker completions should not each count a nearly full shared
        # queue. A cached depth can only defer a refill, never authorize a put.
        if loop.time() < state.next_depth_check_at and self._stocked(state):
            return 0
        previous_depth = state.queue_size
        state.queue_size = await self._queue.size(state.binding.binding_name)
        # Make progress after a peer wins a pop without spinning on a message
        # deliberately left for a healthy peer.
        if 0 < state.queue_size < previous_depth:
            self._wake_consumer(state)
        if self._stocked(state):
            # A short pop may have invalidated this snapshot while size() was in flight.
            if not state.discovery_pending:
                state.next_depth_check_at = loop.time() + min(self._scan_interval, self._pop_interval)
            return 0
        state.next_depth_check_at = 0
        return self._queue_limit - state.queue_size

    async def _put_requested(self, state: _FamilyState) -> None:
        """Put the next page of requested Scopes that may run now."""

        binding = state.binding
        capacity = await self._refill_capacity(state)
        if capacity <= 0 or not self._can_dispatch:
            return
        limit = self._discovery_page_size
        if state.requested_after:
            limit = min(limit, capacity + state.requested_read_ahead)
        # A plain read: a stale row only produces a message that the claim rejects.
        async with self._database.transaction() as connection:
            now = await database_utc_now(connection)
            upper = state.round_upper
            if upper is None:
                # The round ends at the newest request when it starts. Later requests wait for the next round,
                # so a steady arrival of new Scopes cannot keep the scan from coming back to earlier ones.
                upper = state.round_upper = await self._intents.max_sequence(connection, binding.binding_name)
            rows = await self._intents.scan_schedule(
                connection,
                binding.binding_name,
                after_sequence=state.requested_after,
                limit=limit,
                upper_sequence=upper,
            )
            # A restarted producer has no hints, and a peer may have made the
            # interruption durable. Probe only this page and only during a pause.
            paused = self._paused_names(state, local=not self._queue.shared) if rows else {}
            held = await state.deferred.held_requests(connection, rows, paused)
        ready: list[QueuedScope] = []
        examined = 0
        next_after = state.requested_after
        counts = state.round_counts.copy()
        for row in rows:
            if len(ready) >= capacity:
                break
            examined += 1
            next_after = row.pending_sequence
            self._observe_pending(state, row.scope_id, row.requested_generation)
            if self._due(state, row, now, counts) and row.scope_id not in held:
                ready.append(QueuedScope(row.scope_id, row.report_generation))
        if ready:
            if not self._can_dispatch:
                return
            self._require_current_fence()
            await self._queue.put(binding.binding_name, ready, now)
        # A failed put must retry this page, without counting its skipped Scopes twice.
        # Once published, keep the progress even if reading the new queue depth fails.
        state.requested_after = next_after
        state.round_counts = counts
        # Grow through runs of held Scopes. Decay gradually after a hit so alternating
        # held and ready Scopes don't force another query per slot.
        if ready:
            state.requested_read_ahead = max(examined - len(ready), state.requested_read_ahead // 2)
            await self._after_put(state, ready)
        else:
            state.requested_read_ahead = min(2 * examined, self._discovery_page_size)
        self._finish_requested_page(state, complete=(examined == len(rows) and examined < limit) or next_after >= upper)

    def _finish_requested_page(self, state: _FamilyState, *, complete: bool) -> None:
        if complete:
            # One pass over the pending Scopes is complete; the next scan starts over, at once if a conflict hold
            # ended while this pass was beyond its Scope.
            state.requested_after = 0
            state.requested_read_ahead = 0
            state.round_upper = None
            state.next_discovery_at = min((state.next_discovery_at, *state.conflict_holds))
            state.scan_counts, state.round_counts = state.round_counts, {}
            retained = {key for key, seen in state.pending_round.items() if seen == state.scan_round}
            retained |= state.running.keys()
            state.scan_round += 1
            state.pending_observed = {key: seen for key, seen in state.pending_observed.items() if key in retained}
            state.pending_since = {key: since for key, since in state.pending_since.items() if key in retained}
            state.pending_round = {key: seen for key, seen in state.pending_round.items() if key in retained}
        else:
            state.next_discovery_at = asyncio.get_running_loop().time() + self._discovery_page_delay_seconds
            if not self._queue.shared:
                self._wake.set()

    async def _after_put(self, state: _FamilyState, ready: Sequence[QueuedScope]) -> None:
        binding = state.binding
        self._wake_consumer(state)
        # A Scope already queued keeps its one message, so count the queue rather than the Scopes offered.
        state.queue_size = await self._queue.size(binding.binding_name)
        # On the first page a consumer can lose its pop before the producer even
        # knows the depth. Retry once if the wake was consumed while counting.
        if self._queue.shared and state.queue_size and not state.consume_pending:
            self._wake_consumer(state)
        self._log_queued(binding, ready)

    def _claim_in_flight(self, state: _FamilyState, row: StoredProcessingSchedule, now: datetime) -> bool:
        if row.claim_token is not None and row.claim_expires_at is not None and row.claim_expires_at > now:
            return True
        if not self._queue.shared:
            return False
        # A local pop can overlap this snapshot. Avoid requeuing the batch while it claims or a stale
        # unclaimed generation it already started. Peers can still take newer requests and expired claims.
        local = state.running.get(row.scope_id)
        return row.scope_id in state.claiming or (
            local is not None
            and row.claim_token is None
            and row.requested_generation <= local.assignment.claimed_request_generation
        )

    @staticmethod
    def _log_queued(binding: ArtifactProcessingBinding, items: Sequence[QueuedScope]) -> None:
        with log_context({"request_id": None}):
            for item in items:
                log_safely(
                    logger,
                    logging.INFO,
                    "Artifact processing Scope queued",
                    extra={
                        "event": "artifact_processing.queued",
                        "operation": "process_artifact_scope",
                        "unit": "background",
                        "stage": "queued",
                        "scope": item.scope_id,
                        "family": binding.artifact_family,
                        "binding": binding.binding_name,
                    },
                )

    def _next_attempt_at(self, row: StoredProcessingSchedule) -> datetime:
        return next_attempt_at(
            cast(ProcessingReport, row.report),
            row.scope_id,
            base_seconds=self._retry_base,
            cap_seconds=self._retry_cap,
            blocked_check_seconds=self._blocked_check_seconds,
            jitter=self._jitter,
        )

    async def _discover_automatic(self, state: _FamilyState) -> None:  # noqa: C901 - bounded admission state
        """Advance the automatic scan. Admitted Scopes become requested and are found by the request scan."""

        binding = state.binding
        # Publish RAM progress only after the transaction commits. Advancing a
        # page cursor before admit/finish/commit succeeds would skip rolled-back
        # rows on the next discovery pass of this same persisted generation.
        scan_after = state.scan_after
        scan_generation = state.scan_generation
        scan_in_progress = False
        next_schedule_at = state.next_schedule_at
        next_discovery_at = state.next_discovery_at
        async with self._database.transaction() as connection:
            await self._leases.require_fence(connection, self._require_current_fence())
            persisted = await self._binding_states.load(connection, binding.binding_name, for_update=True)
            enabled = binding.automatic_processing_interval is not None or binding.cron is not None
            if not enabled:
                if persisted is not None and persisted.scan_in_progress:
                    await self._binding_states.finish_scan(connection, binding.binding_name)
                next_schedule_at = None
                scan_after = 0
            else:
                now = await database_utc_now(connection)
                if persisted is None or not persisted.scan_in_progress:
                    checkpoint = None if persisted is None else persisted.last_schedule_checkpoint_at
                    due, next_time = _schedule_deadline(binding, checkpoint, now)
                    next_schedule_at = asyncio.get_running_loop().time() + max(0, (next_time - now).total_seconds())
                    if due is not None:
                        persisted = await self._binding_states.start_scan(connection, binding.binding_name, due)
                        scan_after = 0
                if persisted is not None and persisted.scan_in_progress:
                    scan_in_progress = True
                    if scan_generation != persisted.scan_generation:
                        scan_generation = persisted.scan_generation
                        scan_after = 0
                    rows = await self._intents.scan(
                        connection,
                        binding.binding_name,
                        after_sequence=scan_after,
                        limit=self._discovery_page_size,
                        dirty_only=True,
                        upper_sequence=persisted.scan_upper_pending_sequence,
                    )
                    candidates = tuple(
                        row.scope_id
                        for row in rows
                        if row.scope_id not in state.running
                        and row.last_auto_scan_generation != persisted.scan_generation
                    )
                    if candidates and binding.automatic_scope_filter is not None:
                        eligible = await binding.automatic_scope_filter(connection, candidates)
                        candidates = tuple(scope for scope in candidates if scope in eligible)
                    if candidates:
                        await self._intents.admit_many(connection, candidates, binding.binding_name, scan_generation)
                    # Advance past the whole page even when no Scope qualified.
                    if rows:
                        scan_after = rows[-1].pending_sequence
                    scan_in_progress = len(rows) == self._discovery_page_size
                    if not scan_in_progress:
                        await self._binding_states.finish_scan(connection, binding.binding_name)
                        scan_after = 0
                        # Starting a scan established its checkpoint, so a
                        # completed page must not restart the interval here.
                        _, next_time = _schedule_deadline(binding, persisted.last_schedule_checkpoint_at, now)
                        next_schedule_at = asyncio.get_running_loop().time() + max(0, (next_time - now).total_seconds())
                    else:
                        next_discovery_at = asyncio.get_running_loop().time() + self._discovery_page_delay_seconds
        state.scan_after = scan_after
        state.scan_generation = scan_generation
        state.scan_in_progress = scan_in_progress
        state.next_schedule_at = next_schedule_at
        # Reaping a conflicting Worker may have brought the next scan forward during the transaction.
        state.next_discovery_at = min(state.next_discovery_at, next_discovery_at)
        state.automatic_pending = False
        if scan_in_progress and not self._queue.shared:
            self._wake.set()

    @staticmethod
    def _observe_pending(state: _FamilyState, scope: str, generation: int) -> None:
        previous = state.pending_observed.get(scope)
        if previous is None and len(state.pending_observed) >= _PENDING_OBSERVATION_LIMIT:
            return
        if previous is None or previous[0] != generation:
            state.pending_observed[scope] = (generation, time.monotonic())
        state.pending_since.setdefault(scope, time.time())
        state.pending_round[scope] = state.scan_round

    def _yield_to_peer(self, state: _FamilyState, scope: str, generation: int | None) -> bool:
        state.forget_old_hint(scope, generation)
        return self._blocked(state, scope, local=True) and not self._blocked(state, scope, local=False)

    async def _resume_one(self, state: _FamilyState, now: float) -> None:
        if self._fence is not None:
            # Only the leader pages through durable copies. Shared-queue peers
            # can still retry their own interruptions without polling that index.
            item = await state.deferred.next_message(
                self._database,
                now,
                shared=self._queue.shared,
                blocked=lambda capability, stage: (
                    self._recovery is not None
                    and self._recovery.blocked(
                        state.binding.artifact_family, local=True, capability=capability, stage=stage
                    )
                ),
            )
            if item is None or self._runs_locally(state, item.scope_id) or not self._can_dispatch:
                return
            hint = state.hints.get(item.scope_id)
            if hint and (hint.retry_at > now or self._blocked(state, item.scope_id, local=True)):
                return
            await self._claim_batch(state, (item,))
            return
        # No queries while paused. Check each distinct gate at most once per sweep,
        # even if many Scopes were interrupted by the same dependency.
        blocked = set()
        for scope, hint in state.hints.items():
            if hint.retry_at > now:
                break
            key = (hint.capability, hint.stage)
            if key in blocked or self._runs_locally(state, scope):
                continue
            if self._blocked(state, scope, local=True):
                blocked.add(key)
                continue
            # A peer may have completed, failed or blocked the work. Reuse the original
            # report version so the normal claim rejects stale messages under the row lock.
            await self._dispatch(state, QueuedScope(scope, hint.report_generation))
            if (
                scope not in state.running
                and state.hints.get(scope) is hint
                and self._can_dispatch
                and not self._blocked(state, scope, local=True)
            ):
                state.hints.pop(scope)
            return
        state.next_resume_at = now + self._pop_interval

    async def _consume(self, state: _FamilyState) -> None:
        """Pop pending Scopes, claim each on its intent row, and start a Worker for the claimed ones."""

        binding = state.binding
        loop = asyncio.get_running_loop()
        free = binding.max_workers - self._used_workers(state)
        now = loop.time()
        if free <= 0 or (not state.consume_pending and now < state.next_pop_at):
            return
        state.consume_pending = False
        state.next_pop_at = now + self._pop_interval
        # Reserve at most one free slot. When only one is free, alternate with
        # the ordinary FIFO rather than letting either backlog starve the other.
        resume = state.deferred.due(now) if self._fence is not None else bool(state.hints)
        if resume and not state.queue_turn and now >= state.next_resume_at:
            await self._resume_one(state, now)
            free = binding.max_workers - self._used_workers(state)
            if free <= 0:
                state.queue_turn = True
                return
            if not self._can_dispatch or loop.time() - now >= self._discovery_timeout_seconds:
                return
        state.queue_turn = False
        await self._consume_queue(state, free)

    async def _queue_holds(
        self, state: _FamilyState, paused: dict[str, bool], scopes: Sequence[str]
    ) -> tuple[dict[str, bool], datetime | None]:
        async with self._database.transaction() as connection:
            held = await state.deferred.held_messages(paused, connection, scopes)
            cutoff = (
                await database_utc_now(connection) - timedelta(seconds=self._pop_interval)
                if any(held.values())
                else None
            )
        # A standby never discovers new requests. A hint whose durable copy
        # no longer matches the current intent must not block its successor.
        for scope in scopes:
            if scope not in held and self._blocked(state, scope, local=True):
                state.hints.pop(scope, None)
        return held, cutoff

    async def _consume_queue(self, state: _FamilyState, free: int) -> None:
        binding = state.binding
        paused = self._paused_names(state, local=True) if self._queue.shared else {}
        # A stale hint alone must not disable the healthy SKIP LOCKED path.
        if paused and isinstance(self._queue, DatabaseArtifactProcessingQueue):
            items = await self._queue.pop(
                binding.binding_name,
                free,
                yield_to_peer=partial(self._yield_to_peer, state) if state.hints else None,
                held_messages=partial(state.deferred.held_messages, paused),
                grace_seconds=self._pop_interval,
            )
        elif paused:
            items = await self._queue.pop_during_pause(
                binding.binding_name, free, partial(self._queue_holds, state, paused)
            )
        else:
            items = await self._queue.pop(binding.binding_name, free)
        # The room they leave lets the next scan page follow its short delay.
        if items and state.queue_size >= self._queue_limit:
            self._discovery_wake.set()
        state.queue_size = max(0, state.queue_size - len(items))
        stocked = self._stocked(state)
        if (state.next_depth_check_at or (self._queue.shared and stocked)) and (len(items) < free or not stocked):
            # A shared producer can still be reading the depth when a peer wins the pop.
            # Recheck even if no worker will wake the producer.
            state.next_depth_check_at = 0
            state.discovery_pending = True
            if self._queue.shared:
                self._discovery_wake.set()
            else:
                self._wake.set()
        if items:
            await self._claim_batch(state, items)
        if len(items) == free:
            # The queue may hold more than this node had room for or could claim.
            state.consume_pending = True
            if self._used_workers(state) < binding.max_workers:
                self._wake.set()

    async def _claim_batch(self, state: _FamilyState, items: Sequence[QueuedScope]) -> None:
        if self._discovery_task is not None:
            state.claiming.update(item.scope_id for item in items)
        try:
            loop = asyncio.get_running_loop()
            # Claims and block checks of one pass share this allowance, so slow checks yield to the other
            # Families. It only decides whether the next message is started; each check keeps its own timeout.
            deadline = loop.time() + self._discovery_timeout_seconds
            for item in items:
                if loop.time() >= deadline or not self._can_dispatch:
                    # The remaining messages are dropped; the next scan puts their Scopes again. A Scope whose check
                    # found a block is not put again before its recheck time, so it cannot keep the rest waiting.
                    break
                if self._blocked(state, item.scope_id, local=True):
                    continue
                if self._runs_locally(state, item.scope_id):
                    # A Worker of this node has not exited yet, even if it already ended its claim. Drop the message;
                    # the scan that its exit wakes puts the Scope again.
                    continue
                await self._dispatch(state, item)
        finally:
            state.claiming.clear()

    async def _dispatch(self, state: _FamilyState, item: QueuedScope) -> None:
        running = await self._claim(state, item)
        if running is None:
            return
        binding = state.binding
        if self._can_dispatch and binding.work_block is not None and not await self._pass_block_check(state, running):
            return
        if not self._can_dispatch or self._blocked(state, item.scope_id, local=True):
            await self._release(state, _PendingRelease(running.assignment))
            return
        running.task = asyncio.create_task(
            self._execute(binding, running), name=f"artifact-worker-{running.assignment.worker_id}"
        )
        running.task.add_done_callback(lambda _: self._wake.set())
        state.running[item.scope_id] = running

    async def _claim(self, state: _FamilyState, item: QueuedScope) -> _RunningWorker | None:
        """Claim the intent row for one message, or drop the message."""

        binding = state.binding
        scope = item.scope_id
        assignment = None
        try:
            async with self._database.transaction() as connection:
                # Domain rows first, the intent row last, as content writes lock them.
                allowed = binding.invocation_scope_filter
                if allowed is not None and scope not in await allowed(connection, (scope,)):
                    return None
                row = await self._intents.schedule(connection, scope, binding.binding_name, for_update=True)
                now = await database_utc_now(connection)
                if row is None or row.requested_generation <= row.handled_generation:
                    state.pending_observed.pop(scope, None)
                    state.pending_since.pop(scope, None)
                    state.pending_round.pop(scope, None)
                    return None
                if row.claim_token is not None and row.claim_expires_at is not None and row.claim_expires_at > now:
                    return None
                # The message is valid only while the report it was put under is unchanged.
                if row.report_generation != item.report_generation:
                    return None
                state.forget_old_hint(scope, row.requested_generation)
                if not self._can_dispatch or self._blocked(state, scope, local=True):
                    return None
                worker_id = str(uuid4())
                assignment = ArtifactProcessingWorkAssignment(
                    binding_name=binding.binding_name,
                    scope_id=scope,
                    artifact_family=binding.artifact_family,
                    claimed_request_generation=row.requested_generation,
                    worker_id=worker_id,
                    supervisor_group=self._supervisor_group,
                )
                await self._intents.claim(
                    connection,
                    scope,
                    binding.binding_name,
                    worker_id,
                    now + timedelta(seconds=binding.worker_timeout_seconds + _CLAIM_GRACE_SECONDS),
                )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._record_failure(state, error, "work_claim")
            if assignment is not None and self._backoff.blocked:
                # The commit response could have been lost. Release only our own token.
                state.unreleased[scope] = _PendingRelease(assignment)
            self._log_failure(state, None, error, "work_claim")
            return None
        self._observe_pending(state, scope, row.requested_generation)
        running = _RunningWorker(
            assignment, asyncio.get_running_loop().time(), item.report_generation, row.pending_sequence
        )
        if item.put_at is not None:
            running.queue_wait_ms = max(0.0, (now - item.put_at).total_seconds()) * 1000
        running.previous = row.report
        return running

    async def _pass_block_check(self, state: _FamilyState, running: _RunningWorker) -> bool:
        """Run the domain block check as the claim holder. Return whether a Worker may start."""

        binding = state.binding
        assignment = running.assignment
        work_block = cast(
            Callable[[AsyncConnection, str, str], Awaitable[ArtifactProcessingBlock | None]], binding.work_block
        )
        try:
            # Each probe owns its full I/O allowance. Earlier Scopes'
            # work must not turn this check into a spurious timeout.
            async with (
                asyncio.timeout(self._admission_probe_timeout_seconds),
                self._database.transaction() as connection,
            ):
                # The check locks its domain rows and may write; the intent row is locked after them.
                # A lost claim rolls the check's writes back with the transaction.
                block = await work_block(connection, assignment.scope_id, assignment.binding_name)
                if block is None:
                    # The invocation keeps the generation it claimed. A request made after the claim, such as a
                    # retry that cleared the block, stays pending and is run by a later invocation.
                    await self._intents.require_claim(
                        connection, assignment.scope_id, assignment.binding_name, assignment.worker_id
                    )
                else:
                    await self._intents.release(
                        connection,
                        assignment.scope_id,
                        assignment.binding_name,
                        assignment.worker_id,
                        report=_blocked_report(running, block, await database_utc_now(connection)),
                    )
        except asyncio.CancelledError:
            raise
        except ArtifactProcessingClaimLostError:
            return False
        except Exception as error:
            await self._settle_check_error(state, running, error)
            return False
        state.recheck_errors.pop(assignment.scope_id, None)
        if block is None:
            return True
        state.admission_blocks += 1
        state.retry_counts["blocked"] = state.retry_counts.get("blocked", 0) + 1
        self._log_block(state, assignment, block, running.previous)
        return False

    async def _settle_check_error(self, state: _FamilyState, running: _RunningWorker, error: Exception) -> None:
        """End the claim after the block check itself failed."""

        if (deferred := _deferred(error)) is not None:
            await self._settle_deferred(state, running, deferred)
            return
        previous = running.previous
        if previous is None or previous.category != "blocked":
            await self._settle_failure(state, running, error, "work_admission")
            return
        # A check that could not run says nothing new about a Scope that is known to be blocked. Keep the
        # block and its failure count, and check again after the usual interval, not after a growing backoff.
        assignment = running.assignment
        probe_error = (type(error).__name__, _local_log_error_code(error))
        if state.recheck_errors.get(assignment.scope_id) != probe_error:
            if assignment.scope_id in state.recheck_errors or len(state.recheck_errors) < _PENDING_OBSERVATION_LIMIT:
                state.recheck_errors[assignment.scope_id] = probe_error
            log_safely(
                logger,
                logging.WARNING,
                "Artifact processing block recheck failed; retaining the last observed block",
                extra={
                    "event": "artifact_processing.block_recheck_failed",
                    "stage": "work_admission",
                    "binding": assignment.binding_name,
                    "family": assignment.artifact_family,
                    "scope": assignment.scope_id,
                    "request_generation": assignment.claimed_request_generation,
                    "exception_type": probe_error[0],
                    "error_code": probe_error[1],
                    "retry_delay_seconds": self._blocked_check_seconds,
                },
            )
        await self._release(
            state,
            _PendingRelease(
                assignment,
                lambda now: previous.model_copy(
                    update={"blocked_at": now, "request_generation": assignment.claimed_request_generation}
                ),
            ),
        )
        state.retry_counts["blocked"] = state.retry_counts.get("blocked", 0) + 1

    def _log_block(
        self,
        state: _FamilyState,
        assignment: ArtifactProcessingWorkAssignment,
        block: ArtifactProcessingBlock,
        previous: ProcessingReport | None,
        *,
        trace_id: str | None = None,
        diagnostics: ProcessingDiagnostics | None = None,
    ) -> None:
        if (
            previous is not None
            and previous.category == "blocked"
            and (previous.block_code, previous.stage) == (block.error_code, block.stage)
        ):
            # The same block was reported when it was first found.
            return
        failure = _unresolved_failure(previous)
        if diagnostics is None:
            diagnostics = classify_block_code(block.stage, block.error_code)
        log_safely(
            logger,
            logging.WARNING,
            "Artifact processing blocked; operator remediation required",
            extra={
                **dict(block.details),
                **safe_log_fields(diagnostics),
                "event": "artifact_processing.blocked",
                "stage": block.stage,
                "error_code": block.error_code,
                "binding": assignment.binding_name,
                "family": assignment.artifact_family,
                "scope": assignment.scope_id,
                "request_generation": assignment.claimed_request_generation,
                "worker_id": assignment.worker_id,
                "trace_id": trace_id,
                "last_error_code": None if failure is None else failure.error_code,
                "last_error_stage": None if failure is None else failure.stage,
                "last_error_at": None if failure is None else failure.failed_at.replace(tzinfo=UTC).isoformat(),
                "last_error_worker_id": None if failure is None else failure.worker_id,
                "last_error_trace_id": None if failure is None else failure.trace_id,
                "supervisor_group": self._supervisor_group,
                "retry_delay_seconds": self._blocked_check_seconds,
                "operation": "process_artifact_scope",
                "unit": "background",
                "outcome": "blocked",
                "error_category": "blocked",
            },
        )

    async def _release(self, state: _FamilyState, pending: _PendingRelease) -> bool:
        """End this node's claim, with a report when the attempt failed or was blocked.

        With ``hold_seconds`` the claim is kept that much longer instead. ``before`` runs in the same
        transaction ahead of the intent row lock, so its writes are kept only if the claim is still held.
        Retain the original outcome through a database interruption. An acknowledgement
        or a successor clears or replaces the claim token, making a late repeat harmless.
        """

        assignment = pending.assignment
        error: BaseException | None = None
        for _ in range(2):
            if self._backoff.blocked:
                break
            try:
                async with (
                    asyncio.timeout(self._admission_probe_timeout_seconds),
                    self._database.transaction() as connection,
                ):
                    await self._commit_release(connection, pending)
            except asyncio.CancelledError:
                raise
            except ArtifactProcessingClaimLostError:
                # A prior commit can have succeeded before its response was lost.
                # Rediscover the durable copy without republishing under a stale token.
                state.deferred.discover_at = 0
                return True
            except Exception as failed:
                error = failed
                if is_database_interruption(failed):
                    self._backoff.fail()
                    break
            else:
                if pending.deferred is not None:
                    state.deferred.published(
                        pending.deferred.capability,
                        pending.deferred.stage,
                        asyncio.get_running_loop().time() + self._pop_interval,
                    )
                return True
        if self._backoff.blocked:
            state.unreleased[assignment.scope_id] = pending
            return False
        log_safely(
            logger,
            logging.WARNING,
            "Failed to release a processing claim; it stays until it expires",
            extra={
                "event": "artifact_processing.claim_release_failed",
                "family": state.binding.artifact_family,
                "binding": state.binding.binding_name,
                "scope": assignment.scope_id,
                "worker_id": assignment.worker_id,
                "exception_type": type(error).__name__,
            },
        )
        return False

    async def _commit_release(self, connection: AsyncConnection, pending: _PendingRelease) -> None:
        assignment = pending.assignment
        deferred = pending.deferred
        if pending.before is not None:
            await pending.before(connection)
        if deferred is not None and deferred.attempt_id is not None and assignment.artifact_family == "topic-memory":
            from powercontext.builtin.persistence.topic_memory_budget import record_topic_memory_interruption

            await record_topic_memory_interruption(
                connection,
                assignment.scope_id,
                assignment.binding_name,
                claim_token=assignment.worker_id,
                attempt_id=deferred.attempt_id,
                stage=deferred.stage,
            )
        if pending.hold_seconds is not None:
            await self._intents.defer_claim(
                connection,
                assignment.scope_id,
                assignment.binding_name,
                assignment.worker_id,
                await database_utc_now(connection) + timedelta(seconds=pending.hold_seconds),
            )
        else:
            await self._intents.release(
                connection,
                assignment.scope_id,
                assignment.binding_name,
                assignment.worker_id,
                report=None if pending.report is None else pending.report(await database_utc_now(connection)),
            )
            if deferred is not None:
                await remember_deferred(
                    connection,
                    assignment.binding_name,
                    QueuedScope(assignment.scope_id, pending.report_generation),
                    deferred.capability,
                    deferred.stage,
                    requested_generation=assignment.claimed_request_generation,
                )
            elif pending.stopped and self._queue.shared:
                # The producer may already be far beyond this row. Leave a
                # durable hint alongside the release, without a failure report.
                await remember_stopped(
                    connection, assignment.binding_name, QueuedScope(assignment.scope_id, pending.report_generation)
                )

    async def _settle_deferred(
        self,
        state: _FamilyState,
        running: _RunningWorker,
        completion: ArtifactProcessingWorkerCompletion,
    ) -> None:
        assignment = running.assignment
        if completion.reason == DependencyFailureKind.DATABASE:
            self._backoff.fail()
        hints = state.hints
        # The local cache is only an optimization. All waiters are durable.
        if len(hints) < _PENDING_OBSERVATION_LIMIT or assignment.scope_id in hints:
            hints[assignment.scope_id] = _DependencyHint(
                assignment.claimed_request_generation,
                running.report_generation,
                completion.capability,
                completion.stage,
                asyncio.get_running_loop().time() + self._pop_interval,
            )
            hints.move_to_end(assignment.scope_id)
        else:
            state.deferred.remember_gate(
                running.pending_sequence,
                assignment.claimed_request_generation,
                running.report_generation,
                completion.capability,
                completion.stage,
            )
        await self._release(
            state, _PendingRelease(assignment, deferred=completion, report_generation=running.report_generation)
        )

    async def _settle_failure(
        self, state: _FamilyState, running: _RunningWorker, error: BaseException, stage: str
    ) -> None:
        """Report one real failure of the claim holder and end its claim."""

        assignment = running.assignment
        failures = 1 if running.previous is None else running.previous.failures + 1
        delay = retry_delay_seconds(
            assignment.scope_id,
            failures,
            base_seconds=self._retry_base,
            cap_seconds=self._retry_cap,
            jitter=self._jitter,
        )
        code, failure_stage = _processing_failure(error, stage)
        work_failure = state.binding.work_failure if stage == "worker" else None
        worker_code = _worker_error_code(error)
        trace_id = running.trace_id

        async def record(connection: AsyncConnection) -> None:
            if work_failure is not None:
                await work_failure(connection, assignment.scope_id, assignment.binding_name, worker_code)

        await self._release(
            state,
            _PendingRelease(
                assignment,
                lambda now: FailureReport(
                    failures=failures,
                    failed_at=now,
                    request_generation=assignment.claimed_request_generation,
                    error_code=code,
                    stage=failure_stage,
                    worker_id=assignment.worker_id,
                    trace_id=trace_id,
                ),
                before=record,
            ),
        )
        state.retry_counts["failure"] = state.retry_counts.get("failure", 0) + 1
        self._log_failure(state, assignment, error, stage, failures, delay)

    async def _execute(  # noqa: C901 - worker lifecycle owns setup, result and cleanup boundaries
        self, binding: ArtifactProcessingBinding, running: _RunningWorker
    ) -> ArtifactProcessingWorkerCompletion:
        assignment = running.assignment
        state = self._families[binding.binding_name]
        if not self._can_dispatch or self._blocked(state, assignment.scope_id, local=True):
            return ArtifactProcessingWorkerCompletion(
                ArtifactProcessingWorkerOutcome.DEFERRED, reason=AdmissionDenial.PAUSED
            )
        started_at = time.perf_counter()
        attempt_outcome = "failure"
        attributes = {
            "powercontext.artifact_processing.family": binding.artifact_family,
            "powercontext.scope.id": assignment.scope_id,
        }
        background = (
            nullcontext()
            if self._tracing is None
            else self._tracing.background(
                "artifact_processing.worker", operation="process_artifact_scope", attributes=attributes
            )
        )
        model_usage: ArtifactProcessingModelUsageDelta | None = None
        provider_observations: ProviderObservationReport | None = None
        with log_context(_worker_log_fields(assignment)), background as span, _observe_worker_error(span):
            # Optional adapter capability; unconfigured/custom SDK tracing stays valid.
            with suppress(Exception):
                trace_id = getattr(span, "trace_id", None)
                if isinstance(trace_id, str) and re.fullmatch(r"[0-9a-f]{32}", trace_id) and int(trace_id, 16):
                    running.trace_id = trace_id
            log_safely(
                logger,
                logging.INFO,
                "Artifact processing invocation dispatched",
                extra={
                    "event": "artifact_processing.dispatched",
                    "stage": "dispatched",
                    "queue_wait_ms": running.queue_wait_ms,
                },
            )
            handle: ArtifactProcessingWorkerHandle | None = None
            try:
                async with asyncio.timeout(binding.worker_timeout_seconds):
                    with (
                        nullcontext()
                        if self._tracing is None
                        else self._tracing.stage("artifact_processing.worker.start", attributes=attributes)
                    ):
                        handle = await binding.launcher.start(assignment)
                    with (
                        (
                            nullcontext()
                            if self._tracing is None
                            else self._tracing.stage("artifact_processing.worker.wait", attributes=attributes)
                        ) as wait_span,
                        _observe_worker_error(wait_span),
                    ):
                        if isinstance(handle, _ReusableHandle):
                            completion = await handle.wait(defer_reuse=True)
                        else:
                            completion = await handle.wait()
                    model_usage = completion.model_usage
                    provider_observations = completion.provider_observations
                    if completion.outcome is ArtifactProcessingWorkerOutcome.LEADERSHIP_LOST:
                        raise ArtifactProcessingClaimLostError(  # noqa: TRY301
                            assignment.binding_name, assignment.scope_id, assignment.worker_id
                        )
                    if completion.held_count:
                        self._log_completion_hold(binding, assignment, completion)
                        if span is not None:
                            span.set_attributes({
                                "powercontext.artifact_processing.held_count": completion.held_count,
                                "powercontext.artifact_processing.hold_codes": ",".join(completion.hold_codes),
                            })
                    if completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED:
                        # A successful process exit is not a successful invocation.
                        # Check the durable acknowledgement before finishing the trace.
                        with (
                            (
                                nullcontext()
                                if self._tracing is None
                                else self._tracing.stage(
                                    "artifact_processing.worker.acknowledge", attributes=attributes
                                )
                            ) as acknowledgement_span,
                            _observe_worker_error(acknowledgement_span),
                        ):
                            try:
                                await self._verify_acknowledgement(assignment)
                            except Exception as error:
                                if not is_database_interruption(error):
                                    raise
                                self._backoff.fail()
                                running.verify_after_reconnect = True
                        if isinstance(handle, _ReusableHandle):
                            handle.release()
                        if running.verify_after_reconnect:
                            attempt_outcome = "deferred"
                            return completion
                        log_safely(
                            logger,
                            logging.INFO,
                            "Artifact processing invocation acknowledged",
                            extra={
                                "event": "artifact_processing.worker.acknowledged",
                                "outcome": "hold"
                                if completion.held_count
                                else "noop"
                                if completion.noop
                                else "success",
                            },
                        )
                    attempt_outcome = (
                        ("hold" if completion.held_count else "noop" if completion.noop else "success")
                        if completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
                        else completion.outcome.value
                    )
                    if span is not None:
                        span.set_outcome(attempt_outcome)
                    return completion
            except BaseException as error:
                deferred = _deferred(error)
                if deferred is not None:
                    if handle is not None:
                        await self._terminate_after_error(handle, error)
                    attempt_outcome = "deferred"
                    return deferred
                attempt_outcome, category = _attempt_failure_observation(error)
                if category:
                    state.error_counts[category] = state.error_counts.get(category, 0) + 1
                if isinstance(error, _WorkerExecutionError) and error.failure.model_usage is not None:
                    model_usage = error.failure.model_usage
                if isinstance(error, _WorkerExecutionError):
                    provider_observations = error.failure.provider_observations
                if isinstance(error, (asyncio.CancelledError, TimeoutError)):
                    log_safely(
                        logger,
                        logging.INFO if isinstance(error, asyncio.CancelledError) else logging.ERROR,
                        "Artifact processing invocation interrupted",
                        extra={
                            "event": "artifact_processing.worker.interrupted",
                            "stage": "interrupted",
                            "duration_ms": max(asyncio.get_running_loop().time() - running.started_at, 0) * 1000,
                            "queue_wait_ms": running.queue_wait_ms,
                            "outcome": "cancelled" if isinstance(error, asyncio.CancelledError) else "failure",
                            "error_code": "worker_cancelled"
                            if isinstance(error, asyncio.CancelledError)
                            else "worker_timeout",
                        },
                    )
                if span is not None:
                    span.set_attributes({"powercontext.artifact_processing.failure": _worker_failure_category(error)})
                if handle is not None:
                    await self._terminate_after_error(handle, error)
                raise
            finally:
                with suppress(Exception):
                    state.attempt_durations.record(attempt_outcome, max(0.0, time.perf_counter() - started_at))
                if binding.worker_model_usage_observer is not None:
                    with suppress(Exception):
                        binding.worker_model_usage_observer(model_usage)
                if binding.worker_provider_observer is not None:
                    with suppress(Exception):
                        binding.worker_provider_observer(provider_observations)

    def _log_completion_hold(
        self,
        binding: ArtifactProcessingBinding,
        assignment: ArtifactProcessingWorkAssignment,
        completion: ArtifactProcessingWorkerCompletion,
    ) -> None:
        log_safely(
            logger,
            logging.INFO,
            "Artifact processing worker reported a held Memory write",
            extra={
                "event": "artifact_processing.worker.memory_hold",
                "outcome": "hold",
                "code": completion.hold_codes[0] if len(completion.hold_codes) == 1 else None,
                "held_count": completion.held_count,
                "hold_codes": completion.hold_codes,
                "family": binding.artifact_family,
                "binding": assignment.binding_name,
            },
        )

    async def _verify_acknowledgement(self, assignment: ArtifactProcessingWorkAssignment) -> None:
        async with self._database.transaction() as connection:
            row = await self._intents.load(connection, assignment.scope_id, assignment.binding_name)
        if row is None or row.handled_generation < assignment.claimed_request_generation:
            raise _WorkerExecutionError(
                ArtifactProcessingWorkerFailure("completion", "missing_durable_acknowledgement", "RuntimeError", "")
            )

    async def _terminate_after_error(self, handle: ArtifactProcessingWorkerHandle, error: BaseException) -> None:
        try:
            await _complete_cleanup(asyncio.create_task(self._terminate_worker(handle)))
        except _WorkerTerminationError as termination:
            termination.outcome = error
            raise

    async def _terminate_worker(self, handle: ArtifactProcessingWorkerHandle) -> None:
        try:
            async with asyncio.timeout(_WORKER_SHUTDOWN_TIMEOUT_SECONDS):
                await handle.terminate()
        except BaseException as error:
            if isinstance(error, asyncio.CancelledError):
                raise
            raise _WorkerTerminationError(handle) from error

    async def _reap(self, state: _FamilyState) -> None:  # noqa: C901
        for scope, running in tuple(state.running.items()):
            if running.unreaped is not None:
                # The process could not be confirmed dead. Keep its slot and claim until it is.
                try:
                    await self._terminate_worker(running.unreaped)
                except _WorkerTerminationError as error:
                    self._log_failure(state, running.assignment, error, "worker_termination")
                    continue
                running.unreaped = None
            elif not running.task.done():
                continue
            state.invocation_seconds = asyncio.get_running_loop().time() - running.started_at
            retain_slot = False
            observed_outcome = "failure"
            diagnostic_code = None
            assignment = running.assignment
            try:
                if running.outcome is not None:
                    # The exit is confirmed now. Settle what the attempt itself ended with, once.
                    completion = _deferred(running.outcome)
                    if completion is None:
                        raise running.outcome  # noqa: TRY301
                else:
                    completion = running.task.result()
                if running.verify_after_reconnect:
                    if not self._database_ready:
                        retain_slot = True
                        continue
                    try:
                        await self._verify_acknowledgement(assignment)
                    except Exception as error:
                        if not is_database_interruption(error):
                            raise
                        self._backoff.fail()
                        retain_slot = True
                        continue
                if completion.outcome is ArtifactProcessingWorkerOutcome.DEFERRED:
                    observed_outcome = "deferred"
                    diagnostic_code = _deferred_error_code(completion)
                    await self._settle_deferred(state, running, completion)
                    continue
                if completion.outcome in {
                    ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT,
                    ArtifactProcessingWorkerOutcome.HEAD_CONFLICT,
                }:
                    # A control conflict is not a failure: keep the stored report, and keep the claim briefly so
                    # the Scope is not dispatched again at once. Other Scopes run meanwhile.
                    observed_outcome = "conflict"
                    diagnostic_code = completion.outcome.value
                    state.retry_counts["conflict"] = state.retry_counts.get("conflict", 0) + 1
                    await self._release(
                        state, _PendingRelease(assignment, hold_seconds=_CONTROL_CONFLICT_RETRY_SECONDS)
                    )
                    continue
                state.completed += 1
                observed_outcome = "success"
                state.last_success_at = datetime.now(UTC).isoformat()
                state.last_acknowledgement_timestamp_seconds = time.time()
                state.pending_observed.pop(scope, None)
                state.pending_since.pop(scope, None)
                state.pending_round.pop(scope, None)
            except ArtifactProcessingClaimLostError:
                # A successor holds the row. It owns the outcome; this node only frees its slot.
                observed_outcome = "leadership_lost"
            except _WorkerTerminationError as error:
                retain_slot = True
                observed_outcome = "leadership_lost"
                running.unreaped = error.handle
                running.outcome = error.outcome
                self._log_failure(state, assignment, error, "worker_termination")
            except asyncio.CancelledError:
                if not running.task.cancelled() and running.outcome is None:
                    raise
                # Cancelled by shutdown or a binding change, which release the claim themselves.
                observed_outcome = "cancelled"
            except Exception as error:
                if self._stop.is_set():
                    # Shutdown wins over whatever the Worker returned: a restart is not a failure of the Scope.
                    observed_outcome = "cancelled"
                    await self._release(
                        state, _PendingRelease(assignment, report_generation=running.report_generation, stopped=True)
                    )
                    continue
                block = (
                    error.failure.block
                    if isinstance(error, _WorkerExecutionError)
                    else error.block
                    if isinstance(error, ArtifactProcessingBlockedError)
                    else None
                )
                if block is not None:
                    observed_outcome = "blocked"
                    diagnostic_code = block.error_code
                    diagnostics = (
                        error.failure.diagnostics
                        if isinstance(error, _WorkerExecutionError)
                        else safe_classify_processing_error(error)
                    )
                    await self._release(state, _PendingRelease(assignment, partial(_blocked_report, running, block)))
                    state.retry_counts["blocked"] = state.retry_counts.get("blocked", 0) + 1
                    self._log_block(
                        state, assignment, block, running.previous, trace_id=running.trace_id, diagnostics=diagnostics
                    )
                    continue
                if isinstance(error, TimeoutError):
                    observed_outcome = "timeout"
                elif isinstance(error, _WorkerExecutionError) and error.failure.cancelled:
                    observed_outcome = "cancelled"
                await self._settle_failure(state, running, error, "worker")
                state.failed += 1
                if isinstance(error, TimeoutError):
                    state.timeouts += 1
                # The attempt counted its own error when it ended.
                counted = error is running.outcome or error is running.task.exception()
                self._record_failure(state, error, "worker", count_error=not counted)
                diagnostic_code, _ = _processing_failure(error, "worker")
            finally:
                if not retain_slot:
                    log_safely(
                        logger,
                        logging.INFO,
                        "Artifact processing attempt finalized",
                        extra={
                            **_worker_log_fields(assignment),
                            "event": "artifact_processing.attempt.completed",
                            "stage": "completion",
                            "outcome": observed_outcome,
                            "duration_ms": state.invocation_seconds * 1000,
                            "queue_wait_ms": running.queue_wait_ms,
                            "trace_id": running.trace_id,
                            "error_code": diagnostic_code,
                        },
                    )
                if not retain_slot and self._processing_observer is not None:
                    with suppress(Exception):
                        self._processing_observer(
                            state.binding.artifact_family, observed_outcome, state.invocation_seconds
                        )
                if not retain_slot:
                    state.running.pop(scope, None)
                    # A freed slot may take another message, and the Scope may already be due again.
                    state.consume_pending = True
                    if observed_outcome != "deferred":
                        state.hints.pop(scope, None)
                    if observed_outcome == "conflict":
                        # Its claim is held briefly: scan for it when that ends, not at once.
                        held_until = asyncio.get_running_loop().time() + _CONTROL_CONFLICT_RETRY_SECONDS
                        state.conflict_holds.append(held_until)
                        state.next_discovery_at = min(state.next_discovery_at, held_until)
                        self._discovery_wake.set()
                        self._wake.set()
                    elif observed_outcome != "deferred":
                        self.wake(state.binding.binding_name)

    async def _lose_leadership(self) -> None:
        """Stop producing. Workers that this node started keep their claims and run to their end."""

        await self._stop_discovery()
        fence, self._fence = self._fence, None
        self._status = ArtifactProcessingSupervisorStatus.STANDBY
        self._lease_lost = False
        if self._renew_task is not None:
            self._renew_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._renew_task
            self._renew_task = None
        if fence is not None and not self._backoff.blocked:
            revoked = (str(uuid4()), fence.supervisor_generation + 1)
            # Whether or not the revocation commits, the Lease row then holds one of these two terms
            # until another node acquires it.
            self._own_terms = {(fence.holder_id, fence.supervisor_generation), revoked}
            try:
                async with self._database.transaction() as connection:
                    await self._leases.revoke(connection, fence, revoked[0])
            except Exception as error:
                if is_database_interruption(error):
                    self._backoff.fail()
                self._log_failure(None, None, error, "term_revocation")
        for state in self._families.values():
            await _drain_idle(state.binding)
            if not self._queue.shared:
                state.hints.clear()
                state.queue_turn = False
                state.next_resume_at = 0
                # Nothing else can pop these messages, and the next term puts pending Scopes again.
                with suppress(Exception):
                    while await self._queue.pop(state.binding.binding_name, self._discovery_page_size):
                        pass
            state.queue_size = 0
            state.conflict_holds.clear()
            state.scan_counts = {}
            state.round_counts = {}
            state.round_upper = None
            state.pending_round.clear()
            # First sightings belong to the scans of the term that made them.
            state.pending_observed.clear()
            state.pending_since.clear()
            state.discovered_at = 0
            state.requested_after = state.scan_after = state.scan_generation = 0
            state.requested_read_ahead = 0
            state.scan_in_progress = False
            state.automatic_pending = True
            state.discovery_pending = True
            state.next_discovery_at = 0
            state.degraded = False
            state.discovery_consecutive_failures = 0
            state.discovery_consecutive_successes = 0

    async def _stop_workers(  # noqa: C901 - one pass settles each Worker's slot and claim
        self, states: Sequence[_FamilyState], *, revoke_unconfirmed: bool = False
    ) -> None:
        """Terminate this node's Workers and end their claims, so another node can take the Scopes at once.

        A Worker whose exit cannot be confirmed keeps its claim until it expires, unless ``revoke_unconfirmed``:
        a binding change then ends that claim too, so the Worker cannot commit. The Worker becomes an orphan that
        keeps counting against its Family until its exit is confirmed. A binding change whose claims could not
        all be ended raises; those claims are retried until they end, also when the change is not.
        """

        tasks = [worker.task for state in states for worker in state.running.values() if worker.unreaped is None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for state in states:
            if revoke_unconfirmed:
                await self._release_unreleased(state)
            for scope, running in tuple(state.running.items()):
                task = running.task
                failed = None if task.cancelled() else task.exception()
                if running.unreaped is None and isinstance(failed, _WorkerTerminationError):
                    running.unreaped = failed.handle
                    running.outcome = failed.outcome
                if running.unreaped is not None:
                    # The process may still be running.
                    if revoke_unconfirmed and not await self._release(state, _PendingRelease(running.assignment)):
                        # The Worker could still commit. Its slot stays until its exit is confirmed.
                        state.unreleased.setdefault(scope, _PendingRelease(running.assignment))
                        continue
                    running.holds_claim = not revoke_unconfirmed
                    self._orphans.append(state.running.pop(scope))
                    continue
                ended = task.result() if not task.cancelled() and failed is None else None
                deferred = ended if ended and ended.outcome is ArtifactProcessingWorkerOutcome.DEFERRED else None
                pending = _PendingRelease(
                    running.assignment,
                    deferred=deferred,
                    report_generation=running.report_generation,
                    # An exception can win the race with cancel(). As in _reap,
                    # shutdown releases either outcome without a failure report.
                    stopped=ended is None and not revoke_unconfirmed,
                )
                released = isinstance(failed, ArtifactProcessingClaimLostError) or await self._release(state, pending)
                if not released and revoke_unconfirmed:
                    state.unreleased.setdefault(scope, pending)
                state.running.pop(scope)
            await _drain_idle(state.binding)
        await self._reap_orphans()
        if revoke_unconfirmed and any(state.unreleased for state in states):
            raise RuntimeError("binding change is incomplete: a claim of its Workers could not be ended")  # noqa: TRY003

    async def _release_unreleased(self, state: _FamilyState) -> None:
        """Settle stopped work under its original token before admitting new work."""

        for scope, pending in tuple(state.unreleased.items()):
            if self._backoff.blocked:
                break
            if await self._release(state, pending):
                del state.unreleased[scope]
                if pending.deferred is None:
                    self.wake(state.binding.binding_name)
        state.next_release_at = asyncio.get_running_loop().time() + self._scan_interval

    async def _reap_orphans(self) -> None:
        """Confirm the exit of Workers that outlived their binding. Each is finalized once, here."""

        for orphan in tuple(self._orphans):
            try:
                await self._terminate_worker(cast(ArtifactProcessingWorkerHandle, orphan.unreaped))
            except _WorkerTerminationError as error:
                self._log_failure(None, orphan.assignment, error, "worker_termination")
                continue
            self._orphans.remove(orphan)
            state = self._families.get(orphan.assignment.binding_name)
            if orphan.holds_claim and state is not None:
                # Its exit is confirmed, so another node may take the Scope at once. Without a report: the
                # attempt was stopped, not failed. A successor's claim is left alone.
                await self._release(
                    state, _PendingRelease(orphan.assignment, report_generation=orphan.report_generation, stopped=True)
                )
            log_safely(
                logger,
                logging.INFO,
                "Artifact processing attempt finalized",
                extra={
                    **_worker_log_fields(orphan.assignment),
                    "event": "artifact_processing.attempt.completed",
                    "stage": "completion",
                    "outcome": "cancelled",
                    "duration_ms": max(asyncio.get_running_loop().time() - orphan.started_at, 0) * 1000,
                    "queue_wait_ms": orphan.queue_wait_ms,
                    "trace_id": orphan.trace_id,
                    "error_code": None,
                },
            )
            # Its Family may run another Worker now.
            self.wake()

    def _used_workers(self, state: _FamilyState) -> int:
        family = state.binding.artifact_family
        return len(state.running) + sum(orphan.assignment.artifact_family == family for orphan in self._orphans)

    def _runs_locally(self, state: _FamilyState, scope: str) -> bool:
        binding = state.binding.binding_name
        return (
            scope in state.running
            or scope in state.unreleased
            or any(
                orphan.assignment.binding_name == binding and orphan.assignment.scope_id == scope
                for orphan in self._orphans
            )
        )

    def _unconfirmed(self) -> list[ArtifactProcessingWorkerHandle]:
        """Every Worker process of this node whose exit could not be confirmed."""

        running = [worker.unreaped for state in self._families.values() for worker in state.running.values()]
        return [handle for handle in (*running, *(orphan.unreaped for orphan in self._orphans)) if handle is not None]

    def _require_current_fence(self) -> ArtifactProcessingFence:
        if self._fence is None or self._lease_lost:
            raise ArtifactProcessingLeadershipLostError(self._supervisor_group, self.holder_id, 0)
        return self._fence

    def _next_wake_seconds(self) -> float:
        # Backoff, claim expiry and block rechecks are found by the next scan; other nodes' puts by the next pop.
        if self._backoff.blocked:
            wait = self._backoff.remaining
            return min(wait, self._tick) if self._unconfirmed() else wait
        wait = min(self._tick, self._scan_interval, self._pop_interval)
        now = asyncio.get_running_loop().time()
        if self._next_lease_probe_at is not None:
            wait = min(wait, self._next_lease_probe_at - now)
        for state in self._families.values():
            # A Family with a free Worker slot pops when its interval ends, not at the first wake after it. One
            # without a free slot pops when a Worker ends. A pop time already passed keeps the plain wait, so a
            # cycle that failed before popping is not retried at once.
            if self._used_workers(state) < state.binding.max_workers and state.next_pop_at > now:
                wait = min(wait, state.next_pop_at - now)
        if not self._queue.shared and self._fence is not None and not self._lease_lost:
            wait = min(wait, self._next_discovery_seconds(now))
        return wait

    def _next_discovery_seconds(self, now: float) -> float:
        # A full queue still needs periodic checks: another node may pop without waking this one.
        wait = min(self._tick, self._scan_interval, self._pop_interval)
        for state in self._families.values():
            # Coalesced vacancies should not keep a busy queue on the fast page timer.
            if state.queue_size < self._queue_limit and not self._stocked(state):
                wait = min(wait, state.next_discovery_at - now)
        return wait

    def _record_failure(
        self, state: _FamilyState | None, error: BaseException, stage: str, *, count_error: bool = True
    ) -> None:
        if is_database_interruption(error):
            self._backoff.fail()
        error_code, stage = _processing_failure(error, stage)
        occurred_at = datetime.now(UTC).isoformat()
        _, category = _attempt_failure_observation(error)
        for affected in self._families.values() if state is None else (state,):
            if count_error and category:
                affected.error_counts[category] = affected.error_counts.get(category, 0) + 1
            affected.last_error = error_code
            affected.last_error_stage = stage
            affected.last_error_at = occurred_at

    def _log_failure(
        self,
        state: _FamilyState | None,
        assignment: ArtifactProcessingWorkAssignment | None,
        error: BaseException,
        stage: str,
        failures: int = 0,
        delay: float = 0,
    ) -> None:
        cancelled = isinstance(error, asyncio.CancelledError) or (
            isinstance(error, _WorkerExecutionError) and error.failure.cancelled
        )
        diagnostics = (
            error.failure.diagnostics
            if isinstance(error, _WorkerExecutionError) and error.failure.diagnostics is not None
            else safe_classify_processing_error(error)
        )
        with suppress(Exception):
            # Discovery is already paced by the scheduler; report every failed pass.
            if (
                not cancelled
                and stage != "scope_discovery"
                and not allow_processing_failure_log(
                    "",
                    "artifact_processing.failed",
                    _worker_error_code(error),
                    None if diagnostics is None else diagnostics.reason,
                )
            ):
                return
        log_safely(
            logger,
            logging.INFO if cancelled else logging.ERROR,
            "Artifact processing cancelled" if cancelled else "Artifact processing failed",
            extra={
                "event": "artifact_processing.failed",
                **safe_log_fields(diagnostics),
                "stage": error.failure.stage
                if isinstance(error, _WorkerExecutionError)
                else safe_error_attribute(error, "stage", stage),
                "binding": None if state is None else state.binding.binding_name,
                "family": None if state is None else state.binding.artifact_family,
                "scope": None if assignment is None else assignment.scope_id,
                "worker_id": None if assignment is None else assignment.worker_id,
                "request_generation": None if assignment is None else assignment.claimed_request_generation,
                "supervisor_group": self._supervisor_group,
                "trigger": "accepted_request" if assignment is not None else "control",
                "exception_type": error.failure.exception_type
                if isinstance(error, _WorkerExecutionError)
                else type(error).__name__,
                "traceback": error.failure.traceback if isinstance(error, _WorkerExecutionError) else "",
                "retry_count": failures,
                "retry_delay_seconds": delay,
                "error_code": "worker_cancelled"
                if cancelled
                else error.failure.error_code
                if isinstance(error, _WorkerExecutionError)
                else _local_log_error_code(error),
                "operation": "process_artifact_scope",
                "unit": "background",
                "outcome": "cancelled" if cancelled else "failure",
            },
        )


def _schedule_deadline(
    binding: ArtifactProcessingBinding, checkpoint: datetime | None, now: datetime
) -> tuple[datetime | None, datetime]:
    if checkpoint is None:
        return now, now
    if binding.automatic_processing_interval is not None:
        next_time = checkpoint + binding.automatic_processing_interval
        return (now if now >= next_time else None), next_time
    if binding.cron is None:
        return None, now
    trigger = CronTrigger.from_crontab(binding.cron, timezone=ZoneInfo(binding.timezone))
    first = trigger.get_next_fire_time(None, (checkpoint + timedelta(microseconds=1)).replace(tzinfo=UTC))
    if first is None:
        return None, datetime.max.replace(tzinfo=None)
    first = first.astimezone(UTC).replace(tzinfo=None)
    if first > now:
        return None, first
    # Binary search avoids replaying an unbounded number of missed cron fires.
    lo, hi, latest = first, now + timedelta(microseconds=1), first
    for _ in range(48):
        if (hi - lo).total_seconds() < 0.000001:
            break
        mid = lo + (hi - lo) / 2
        candidate = trigger.get_next_fire_time(None, mid.replace(tzinfo=UTC))
        if candidate is not None and candidate.astimezone(UTC).replace(tzinfo=None) <= now:
            latest = candidate.astimezone(UTC).replace(tzinfo=None)
            lo = mid
        else:
            hi = mid
    following = trigger.get_next_fire_time(None, (latest + timedelta(microseconds=1)).replace(tzinfo=UTC))
    return latest, datetime.max.replace(tzinfo=None) if following is None else following.astimezone(UTC).replace(
        tzinfo=None
    )


class ArtifactProcessingSupervisors:
    """Runtime-owned collection; global and dedicated share the same controller."""

    def __init__(self, supervisors: Sequence[ArtifactProcessingSupervisor]) -> None:
        self.supervisors = tuple(supervisors)

    @property
    def status(self) -> ArtifactProcessingSupervisorStatus:
        states = [item.status for item in self.supervisors]
        if all(state is ArtifactProcessingSupervisorStatus.DISABLED for state in states):
            return ArtifactProcessingSupervisorStatus.DISABLED
        if ArtifactProcessingSupervisorStatus.DEGRADED in states:
            return ArtifactProcessingSupervisorStatus.DEGRADED
        if ArtifactProcessingSupervisorStatus.LEADER in states:
            return ArtifactProcessingSupervisorStatus.LEADER
        return ArtifactProcessingSupervisorStatus.STANDBY if states else ArtifactProcessingSupervisorStatus.DISABLED

    @property
    def family_status(self) -> dict[str, dict[str, int | float | str]]:
        return {family: status for item in self.supervisors for family, status in item.family_status.items()}

    @property
    def processing_observations(self) -> dict[str, ProcessingObservationSnapshot]:
        return {
            family: snapshot for item in self.supervisors for family, snapshot in item.processing_observations.items()
        }

    @property
    def binding_families(self) -> dict[str, str]:
        return {name: family for item in self.supervisors for name, family in item.binding_families.items()}

    def observe_scope(self, scope_id: str) -> tuple[ProcessingObservation, ...]:
        return tuple(row for supervisor in self.supervisors for row in supervisor.observe_scope(scope_id))

    def wake(self, binding_name: str | None = None) -> None:
        for supervisor in self.supervisors:
            supervisor.wake(binding_name)

    async def replace_binding(self, name: str, binding: ArtifactProcessingBinding | None) -> None:
        if len(self.supervisors) != 1:
            raise ValueError("hot registration requires one global Supervisor")  # noqa: TRY003
        await self.supervisors[0].replace_binding(name, binding)

    async def close(self) -> None:
        await asyncio.gather(*(item.close() for item in self.supervisors))


def _deferred(error: BaseException) -> ArtifactProcessingWorkerCompletion | None:
    if isinstance(error, DependencyInterrupted):
        return ArtifactProcessingWorkerCompletion(
            ArtifactProcessingWorkerOutcome.DEFERRED,
            reason=error.reason,
            capability=error.capability,
            stage=error.stage,
            attempt_id=error.attempt_id,
        )
    if is_database_interruption(error):
        return ArtifactProcessingWorkerCompletion(
            ArtifactProcessingWorkerOutcome.DEFERRED, reason=DependencyFailureKind.DATABASE
        )
    return None


def _deferred_error_code(completion: ArtifactProcessingWorkerCompletion) -> str | None:
    """Use the same diagnostic at both ends of a deferred worker invocation."""
    if completion.outcome is ArtifactProcessingWorkerOutcome.DEFERRED:
        if completion.reason == DependencyFailureKind.DATABASE:
            return "storage_connection_unavailable"
        if completion.reason in MODEL_INTERRUPTION_KINDS:
            return "model_unavailable"
    # A closed gate alone does not establish another dependency failure.
    return None


def _invoke_worker(
    entrypoint: WorkerEntrypoint, assignment: ArtifactProcessingWorkAssignment, channel: socket.socket | None
) -> ArtifactProcessingWorkerCompletion | None:
    with bind_child(channel) if channel is not None else nullcontext() as control:
        try:
            completion = entrypoint(assignment)
        except Exception as error:
            completion = _deferred(error)
            if completion is None:
                raise
        if control is not None and control.closed:
            # A cancelled exchange can leave an unread response on the socket.
            # Never let a reusable child decode that response as its next assignment.
            return replace(completion or ArtifactProcessingWorkerCompletion(), control_lost=True)
        return completion


def _run_spawned_worker(
    entrypoint: WorkerEntrypoint,
    sender: _WorkerResultSender,
    assignment: ArtifactProcessingWorkAssignment,
    initializer: Callable[[], None] | None = None,
    collect_model_usage: bool = False,
    collect_provider_observations: bool = False,
    recovery_enabled: bool = False,
) -> None:
    # The built-in entrypoints load their backend after this point. Do not change
    # the launching application's environment or assume it owns BLAS settings.
    set_default_openblas_threads()
    with log_context(_worker_log_fields(assignment)):
        if initializer is not None:
            try:
                initializer()
            except Exception:
                log_safely(
                    logger,
                    logging.WARNING,
                    "Worker logging initialization failed; continuing processing",
                    extra={
                        "event": "observability.worker_logging_failed",
                        "error_code": "logging_configuration_failed",
                    },
                )
        started_at = time.perf_counter()
        log_safely(
            logger,
            logging.INFO,
            "Artifact processing worker started",
            extra={"event": "artifact_processing.worker.started"},
        )
        collector = WorkerModelUsageCollector() if collect_model_usage else None
        provider_collector = ProviderObservationCollector() if collect_provider_observations else None
        token = None if collector is None else worker_model_usage_collector.set(collector)
        try:
            with (
                bind_provider_observer(provider_collector.observe) if provider_collector is not None else nullcontext()
            ):
                completion = _invoke_worker(entrypoint, assignment, sender._channel if recovery_enabled else None)
            completed = ArtifactProcessingWorkerCompletion() if completion is None else completion
            if collector is not None and isinstance(completed, ArtifactProcessingWorkerCompletion):
                completed = replace(completed, model_usage=collector.snapshot())
            if provider_collector is not None and isinstance(completed, ArtifactProcessingWorkerCompletion):
                completed = replace(completed, provider_observations=provider_collector.snapshot())
            sender.send(completed)
            log_safely(
                logger,
                logging.INFO,
                "Artifact processing worker returned; acknowledgement is checked by the supervisor",
                extra={
                    "event": "artifact_processing.worker.returned",
                    "error_code": _deferred_error_code(completed),
                    "outcome": "success"
                    if completion is None
                    else (
                        ("hold" if completion.held_count else "noop" if completion.noop else "success")
                        if completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
                        else completion.outcome.value
                    ),
                    "duration_ms": max(time.perf_counter() - started_at, 0) * 1000,
                },
            )
        except ArtifactProcessingClaimLostError:
            # Another invocation holds the row and owns the outcome. Nothing of this one was committed.
            sender.send(ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.LEADERSHIP_LOST))
            log_safely(
                logger,
                logging.INFO,
                "Artifact processing worker lost its claim",
                extra={
                    "event": "artifact_processing.worker.returned",
                    "outcome": ArtifactProcessingWorkerOutcome.LEADERSHIP_LOST.value,
                    "duration_ms": max(time.perf_counter() - started_at, 0) * 1000,
                },
            )
        except BaseException as error:
            error_code = _worker_error_code(error)
            diagnostics = safe_classify_processing_error(error)
            block = error.block if isinstance(error, ArtifactProcessingBlockedError) else None
            level = logging.ERROR
            outcome = "failure"
            event = "artifact_processing.worker.failed"
            message = "Artifact processing worker interrupted"
            if block is not None:
                level = logging.WARNING
                outcome = "blocked"
                event = "artifact_processing.worker.blocked"
                message = "Artifact processing worker blocked; operator remediation required"
            elif isinstance(error, asyncio.CancelledError):
                level = logging.INFO
                outcome = "cancelled"
            log_safely(
                logger,
                level,
                message,
                extra={
                    "event": event,
                    "outcome": outcome,
                    "error_code": error_code if block is None else block.error_code,
                    "error_category": None if block is None else "blocked",
                    "stage": None if block is None else block.stage,
                    "exception_type": type(error).__name__,
                    "duration_ms": max(time.perf_counter() - started_at, 0) * 1000,
                    **safe_log_fields(diagnostics),
                },
            )
            sender.send(
                ArtifactProcessingWorkerFailure(
                    stage=safe_error_attribute(error, "stage", "worker"),
                    error_code=(
                        safe_error_attribute(error, "error_code", "worker_failed")
                        if error_code == "processing_failed"
                        else error_code
                    ),
                    exception_type=type(error).__name__,
                    traceback="" if error_code in MIGRATION_FAILURE_CODES else _safe_traceback(error),
                    block=error.block if isinstance(error, ArtifactProcessingBlockedError) else None,
                    cancelled=isinstance(error, asyncio.CancelledError),
                    model_usage=None if collector is None else collector.snapshot(),
                    diagnostics=diagnostics,
                    provider_observations=None if provider_collector is None else provider_collector.snapshot(),
                )
            )
        finally:
            if token is not None:
                worker_model_usage_collector.reset(token)
            sender.close()


def _blocked_report(running: _RunningWorker, block: ArtifactProcessingBlock, now: datetime) -> BlockedReport:
    """Report a domain block found by the claim holder. It carries the unresolved failure it found."""

    assignment = running.assignment
    return BlockedReport(
        blocked_at=now,
        request_generation=assignment.claimed_request_generation,
        block_code=block.error_code,
        stage=block.stage,
        failure=_unresolved_failure(running.previous),
    )


def _unresolved_failure(report: ProcessingReport | None) -> FailureReport | None:
    return report.failure if isinstance(report, BlockedReport) else report


def _worker_log_fields(assignment: ArtifactProcessingWorkAssignment) -> dict[str, str | int | None]:
    return {
        "request_id": None,
        "operation": "process_artifact_scope",
        "unit": "background",
        "family": assignment.artifact_family,
        "binding": assignment.binding_name,
        "scope": assignment.scope_id,
        "worker_id": assignment.worker_id,
        "request_generation": assignment.claimed_request_generation,
        "supervisor_group": assignment.supervisor_group,
    }


@contextmanager
def _observe_worker_error(span: RuntimeSpan | None) -> Iterator[None]:
    """Record the same failure classification on attempt spans and metrics."""

    try:
        yield
    except BaseException as error:
        if span is not None:
            with suppress(Exception):
                outcome, category = _attempt_failure_observation(error)
                if category:
                    span.set_outcome(outcome)
                    span.set_attributes({"powercontext.error.category": category})
        raise


def _attempt_failure_observation(error: BaseException) -> tuple[str, str]:
    """Classify at the owner; never expose custom child codes as metric labels."""
    if isinstance(error, (ArtifactProcessingLeadershipLostError, ArtifactProcessingClaimLostError)):
        return "leadership_lost", ""
    if isinstance(error, asyncio.CancelledError):
        return "cancelled", "cancelled"
    if isinstance(error, ArtifactProcessingBlockedError) or (
        isinstance(error, _WorkerExecutionError) and error.failure.block is not None
    ):
        return "blocked", "blocked"
    if isinstance(error, _WorkerExecutionError) and error.failure.cancelled:
        return "cancelled", "cancelled"
    code = _worker_error_code(error)
    return "failure", "timeout" if isinstance(error, TimeoutError) else error_category(code) or "internal"


def _worker_error_code(error: BaseException) -> str:
    """Keep live and retained Worker diagnostics in the same controlled category."""
    if isinstance(error, _WorkerExecutionError):
        if error.failure.exception_type == "TimeoutError":
            return "worker_timeout"
        return processing_error_code(error.failure.exception_type, error.failure.error_code)
    code = processing_exception_code(error)
    if code == "processing_failed" and isinstance(error, TimeoutError):
        return "worker_timeout"
    return code


def _local_log_error_code(error: BaseException) -> str:
    code = _worker_error_code(error)
    if code in MIGRATION_FAILURE_CODES:
        return code
    return safe_error_attribute(error, "error_code", type(error).__name__)


def _processing_failure(error: BaseException, stage: str) -> tuple[str, str]:
    """Classify local/serialized failures without exposing child messages or stages."""
    code = _worker_error_code(error)
    if stage in {"supervisor", "lease_renewal", "scope_discovery"}:
        return (code if code in MIGRATION_FAILURE_CODES else f"{stage}_failed"), stage
    if code in {"access_denied", "access_identity_required", "access_unavailable"}:
        return code, "authorization"
    if is_inference_failure_code(code):
        return code, "inference"
    if code == "missing_durable_acknowledgement":
        return code, "completion"
    if isinstance(error, _WorkerExecutionError) and error.failure.cancelled:
        return "worker_cancelled", "worker"
    return code, "work_admission" if stage == "work_admission" else "worker"


def _worker_failure_category(error: BaseException) -> str:
    """Bound span attributes without copying exception messages or arbitrary child codes."""
    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, (ArtifactProcessingLeadershipLostError, ArtifactProcessingClaimLostError)):
        return "leadership_lost"
    if isinstance(error, _WorkerExecutionError) and error.failure.error_code == "missing_durable_acknowledgement":
        return "missing_durable_acknowledgement"
    return "worker_failed"


def _safe_traceback(error: BaseException) -> str:
    """Format stack locations without exception values that may contain Source/model data."""

    return "".join(traceback_module.format_list(traceback_module.extract_tb(error.__traceback__)))


__all__ = [
    "ArtifactProcessingBinding",
    "ArtifactProcessingPendingProvider",
    "ArtifactProcessingSupervisor",
    "ArtifactProcessingSupervisorStatus",
    "ArtifactProcessingSupervisors",
    "ArtifactProcessingWorkAssignment",
    "ArtifactProcessingWorkerCompletion",
    "ArtifactProcessingWorkerFailure",
    "ArtifactProcessingWorkerHandle",
    "ArtifactProcessingWorkerLauncher",
    "ArtifactProcessingWorkerOutcome",
    "SpawnArtifactProcessingWorkerLauncher",
]
