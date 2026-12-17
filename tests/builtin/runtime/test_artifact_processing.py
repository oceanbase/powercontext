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

from __future__ import annotations

import asyncio
import atexit
import multiprocessing
import os
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, suppress
from contextvars import ContextVar
from dataclasses import replace
from multiprocessing.connection import wait as wait_for_processes
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest

from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import ArtifactProcessingLeadershipLostError
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.supervision import ArtifactProcessingFence, ArtifactProcessingLeaseRepository
from powercontext.builtin.persistence.tables import SHARED_TABLES
from powercontext.builtin.runtime import artifact_processing as artifact_processing_module
from powercontext.builtin.runtime.artifact_processing import (
    ArtifactProcessingBinding,
    ArtifactProcessingSupervisor,
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerCompletion,
    ArtifactProcessingWorkerOutcome,
    SpawnArtifactProcessingWorkerLauncher,
)
from powercontext.builtin.runtime.processing_contracts import WorkerEntrypoint

BINDING = "topic-memory-source-window"
SPAWN_STARTUP_TIMEOUT_SECONDS = 60.0
# Completion includes cold imports and natural exit, before any ready-state fault boundary.
SPAWN_COMPLETION_TIMEOUT_SECONDS = 60.0
SPAWN_TEST_TIMEOUT_SECONDS = 10.0
_LARGE_REPORT = ArtifactProcessingWorkerCompletion(held_count=1, hold_codes=("x" * (1024 * 1024),))


async def _request(database: AsyncDatabase, scope_id: str) -> None:
    async with database.transaction() as connection:
        await ArtifactProcessingIntentRepository().request(connection, scope_id, BINDING)


class _CapturingSpawnLauncher:
    def __init__(self, entrypoint: WorkerEntrypoint | None = None, *, reuse: bool = False) -> None:
        self._launcher = SpawnArtifactProcessingWorkerLauncher(entrypoint or _ignore_sigterm, reuse=reuse)
        self.assignment: ArtifactProcessingWorkAssignment | None = None
        self.process_pid: int | None = None
        self.started = asyncio.Event()

    async def start(self, assignment: ArtifactProcessingWorkAssignment):
        handle = await self._launcher.start(assignment)
        self.assignment = assignment
        self.process_pid = cast(Any, handle)._process.pid
        self.started.set()
        return handle


def _spawn_success(_assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.SUCCEEDED)


def _record_worker_openblas_environment(assignment: ArtifactProcessingWorkAssignment) -> None:
    Path(assignment.scope_id).write_text(os.environ.get("OPENBLAS_NUM_THREADS", "unset"), encoding="utf-8")


def _spawn_large_report(_assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    return _LARGE_REPORT


def _spawn_crash(_assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    os._exit(1)


def _ignore_sigterm(assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path(assignment.scope_id).touch()
    while True:
        time.sleep(0.1)


class _InitializerCleanupError(RuntimeError):
    pass


def _noop_initializer() -> None:
    pass


class _RaisingInitializerContext:
    """Fail the parent-side initializer cleanup after the child is ready."""

    def __init__(self, ready: Path, start_task: asyncio.Task[Any] | None) -> None:
        self._ready = ready
        self._start_task = start_task

    def __enter__(self) -> Callable[[], None]:
        return _noop_initializer

    def __exit__(self, *_exc: object) -> None:
        deadline = time.monotonic() + SPAWN_STARTUP_TIMEOUT_SECONDS
        while not self._ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert self._ready.exists()
        if self._start_task is not None:
            self._start_task.cancel("stop artifact worker launch")
        raise _InitializerCleanupError


class _FailingInitializerCleanup:
    def __init__(self, ready: Path) -> None:
        self._ready = ready
        self.start_task: asyncio.Task[Any] | None = None

    def prepare(self) -> AbstractContextManager[Callable[[], None]]:
        return _RaisingInitializerContext(self._ready, self.start_task)


if sys.platform == "win32":
    import _winapi

    # `OpenProcess` reports a pid that no longer names a process as ERROR_INVALID_PARAMETER;
    # any other failure (ERROR_ACCESS_DENIED above all) means the child may still be running.
    _ERROR_INVALID_PARAMETER = 87

    def _assert_child_exited(pid: int) -> None:
        """Windows frees the pid on exit; a handle we can still open must already be signalled."""

        try:
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
        except OSError as error:
            if error.winerror == _ERROR_INVALID_PARAMETER:
                return
            raise
        try:
            assert _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0
        finally:
            _winapi.CloseHandle(handle)

    def _assert_child_reaped(pid: int) -> None:
        """Windows leaves no zombie for a later wait to collect, so exiting is the whole contract."""

        _assert_child_exited(pid)

else:

    def _assert_child_exited(pid: int) -> None:
        """POSIX reports a missing process only once the child's exit status has been collected."""

        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

    def _assert_child_reaped(pid: int) -> None:
        """A reaped child leaves no zombie, so a non-blocking wait can no longer find it."""

        _assert_child_exited(pid)
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)

    class _ReapingPublicationGate:
        """Pause a real join after reaping and before publishing its exit code."""

        def __init__(self, process):
            self.pid = process.pid
            self.entered = threading.Event()
            self.reaped = threading.Event()
            self.release = threading.Event()
            self.published = threading.Event()
            self.owner_thread = None
            self._waitpid = os.waitpid
            self._join = process.join

        def waitpid(self, pid, options):
            current_thread = threading.get_ident()
            if pid == self.pid and options == 0:
                if self.owner_thread is None:
                    self.owner_thread = current_thread
                    self.entered.set()
                elif current_thread != self.owner_thread:
                    assert self.reaped.wait(SPAWN_TEST_TIMEOUT_SECONDS)
            result = self._waitpid(pid, options)
            if pid == self.pid and result[0] == pid and current_thread == self.owner_thread:
                self.reaped.set()
                assert self.release.wait(SPAWN_TEST_TIMEOUT_SECONDS)
            return result

        def join(self, *args):
            try:
                return self._join(*args)
            finally:
                if threading.get_ident() == self.owner_thread:
                    self.published.set()

        async def finish(self):
            self.release.set()
            if self.owner_thread is not None:
                assert await asyncio.to_thread(self.published.wait, SPAWN_TEST_TIMEOUT_SECONDS)


# multiprocessing creates the spawn child in `Popen._launch` on POSIX and in `Popen.__init__` on
# Windows. Both take `(popen, process_obj)` and leave the same attributes (`pid`, `returncode`,
# `sentinel`, `finalizer`) set on return, so one failure-injection hook fits either seam.
_SPAWN_LAUNCH_SEAM = "__init__" if sys.platform == "win32" else "_launch"


def _real_spawn_launch():
    return getattr(cast(Any, artifact_processing_module._OwnedSpawnPopen), _SPAWN_LAUNCH_SEAM)


async def _wait_until(predicate, *, timeout_seconds: float = 3.0) -> None:
    async with asyncio.timeout(timeout_seconds):
        while not await predicate():  # noqa: ASYNC110 - bounded observation of committed database state
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    "entrypoint, expected",
    [
        (_spawn_success, ArtifactProcessingWorkerCompletion()),
        (_spawn_large_report, _LARGE_REPORT),
    ],
    ids=["success", "report-larger-than-pipe"],
)
def test_spawn_launcher_runs_a_real_child_process(entrypoint, expected) -> None:
    async def scenario() -> None:
        assignment = ArtifactProcessingWorkAssignment(
            binding_name=BINDING,
            scope_id="scope-a",
            artifact_family="topic-memory",
            claimed_request_generation=1,
            fence=ArtifactProcessingFence(
                supervisor_group="global",
                holder_id="holder-a",
                supervisor_generation=1,
                lease_mode="single-process",
            ),
            worker_id="00000000-0000-4000-8000-000000000001",
        )
        handle = await SpawnArtifactProcessingWorkerLauncher(entrypoint).start(assignment)
        child_pid = cast(Any, handle)._process.pid
        assert child_pid is not None
        try:
            async with asyncio.timeout(SPAWN_COMPLETION_TIMEOUT_SECONDS):
                assert await handle.wait() == expected
            _assert_child_reaped(child_pid)
        finally:
            await handle.terminate()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(None, "1"), (("OPENBLAS_NUM_THREADS", "4"), "4"), (("OMP_NUM_THREADS", "4"), "unset")],
)
def test_spawn_launcher_defaults_openblas_in_the_child_only(tmp_path, monkeypatch, configured, expected) -> None:
    options = ("OPENBLAS_NUM_THREADS", "OPENBLAS_DEFAULT_NUM_THREADS", "GOTO_NUM_THREADS", "OMP_NUM_THREADS")
    for name in options:
        monkeypatch.delenv(name, raising=False)
    if configured is not None:
        monkeypatch.setenv(*configured)
    report = tmp_path / "worker-openblas.txt"
    assignment = ArtifactProcessingWorkAssignment(
        binding_name=BINDING,
        scope_id=str(report),
        artifact_family="topic-memory",
        claimed_request_generation=1,
        fence=ArtifactProcessingFence(
            supervisor_group="global", holder_id="holder-a", supervisor_generation=1, lease_mode="single-process"
        ),
        worker_id="00000000-0000-4000-8000-000000000001",
    )

    async def scenario() -> None:
        handle = await SpawnArtifactProcessingWorkerLauncher(_record_worker_openblas_environment).start(assignment)
        try:
            async with asyncio.timeout(SPAWN_COMPLETION_TIMEOUT_SECONDS):
                assert await handle.wait() == ArtifactProcessingWorkerCompletion()
        finally:
            await handle.terminate()

    asyncio.run(scenario())
    assert report.read_text(encoding="utf-8") == expected
    assert {name: os.environ[name] for name in options if name in os.environ} == dict(
        [] if configured is None else [configured]
    )


@pytest.mark.parametrize("finished_frame", [False, True], ids=["incomplete", "buffered-completion"])
def test_wait_drains_only_briefly_after_child_exit(monkeypatch, finished_frame) -> None:
    async def scenario() -> None:
        joined = asyncio.Event()
        decode_threads = []
        loop = asyncio.get_running_loop()
        process = Mock(name="process")
        process.name = "worker-result-test"
        process.join.side_effect = lambda: loop.call_soon_threadsafe(joined.set)
        receiver = Mock(spec=socket.socket)
        frame = asyncio.Event()
        completion = ArtifactProcessingWorkerCompletion()

        async def read_result(channel) -> bytearray:
            assert channel is receiver
            await frame.wait()
            return bytearray(b"report")

        def decode_result(payload: bytearray) -> ArtifactProcessingWorkerCompletion:
            assert payload == b"report"
            decode_threads.append(threading.current_thread())
            return completion

        monkeypatch.setattr(artifact_processing_module, "_read_worker_result", read_result)
        monkeypatch.setattr(artifact_processing_module, "_decode_worker_result", decode_result)
        monkeypatch.setattr(artifact_processing_module, "_POST_EXIT_RESULT_DRAIN_SECONDS", 0.2)
        handle = artifact_processing_module._SpawnedWorkerHandle(process, receiver)
        waiter = asyncio.create_task(handle.wait())
        try:
            await asyncio.wait_for(joined.wait(), timeout=SPAWN_TEST_TIMEOUT_SECONDS)
            if finished_frame:
                await asyncio.shield(handle._start_join())
                frame.set()
                assert await asyncio.wait_for(waiter, timeout=SPAWN_TEST_TIMEOUT_SECONDS) == completion
                assert len(decode_threads) == 1
                assert decode_threads[0] is not threading.current_thread()
            else:
                with pytest.raises(artifact_processing_module._WorkerExecutionError) as raised:
                    await asyncio.wait_for(waiter, timeout=SPAWN_TEST_TIMEOUT_SECONDS)
                assert raised.value.failure.error_code == "worker_crash"
                assert not decode_threads
                assert handle._result_future is not None and handle._result_future.cancelled()
            receiver.close.assert_called_once()
            process.close.assert_called_once()
        finally:
            if not waiter.done():
                waiter.cancel()
                with suppress(asyncio.CancelledError):
                    await waiter
            process.is_alive.return_value = False
            await handle.terminate()

    asyncio.run(scenario())


def test_worker_socket_pair_verifies_both_endpoints() -> None:
    receiver, sender = Mock(spec=socket.socket), Mock(spec=socket.socket)
    receiver.getsockname.return_value = sender.getpeername.return_value = ("127.0.0.1", 12001)
    sender.getsockname.return_value = receiver.getpeername.return_value = ("127.0.0.1", 12002)
    artifact_processing_module._verify_worker_socket_pair(receiver, sender)

    sender.getpeername.return_value = ("127.0.0.1", 12003)
    with pytest.raises(ConnectionError, match="peers do not match"):
        artifact_processing_module._verify_worker_socket_pair(receiver, sender)


def test_worker_result_size_limit() -> None:
    limit = artifact_processing_module._MAX_RESULT_BYTES
    artifact_processing_module._check_worker_result_size(limit)
    for size in (0, limit + 1):
        with pytest.raises(artifact_processing_module._InvalidWorkerResultSize):
            artifact_processing_module._check_worker_result_size(size)


@pytest.mark.parametrize("partial", [False, True], ids=["no-report", "partial-report"])
def test_terminate_stops_result_read_even_with_live_writer(monkeypatch, partial) -> None:
    async def scenario() -> None:
        reader, held_writer = socket.socketpair()
        reader.setblocking(False)
        process = multiprocessing.get_context("spawn").Process(
            target=time.sleep, args=(60,), name="retained-writer-worker"
        )
        process.start()
        child_pid = process.pid
        assert child_pid is not None
        handle = artifact_processing_module._SpawnedWorkerHandle(process, reader)
        loop = asyncio.get_running_loop()
        recv = loop.sock_recv
        blocked = asyncio.Event()
        received_bytes = 0
        partial_frame = artifact_processing_module._RESULT_LENGTH.pack(100) + b"abc" if partial else b""

        async def observed_receive(channel, size):
            nonlocal received_bytes
            if channel is reader and received_bytes == len(partial_frame):
                blocked.set()
            chunk = await recv(channel, size)
            if channel is reader:
                received_bytes += len(chunk)
            return chunk

        monkeypatch.setattr(loop, "sock_recv", observed_receive)
        if partial:
            held_writer.sendall(partial_frame)

        waiter = asyncio.create_task(handle.wait())
        try:
            await asyncio.wait_for(blocked.wait(), timeout=SPAWN_TEST_TIMEOUT_SECONDS)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            await asyncio.wait_for(handle.terminate(), timeout=SPAWN_TEST_TIMEOUT_SECONDS)
            assert reader.fileno() == -1
            assert held_writer.fileno() != -1
            assert handle._result_future is not None and handle._result_future.cancelled()
            _assert_child_reaped(child_pid)
        finally:
            held_writer.close()
            waiter.cancel()
            with suppress(asyncio.CancelledError):
                await waiter
            await handle.terminate()

    asyncio.run(scenario())


def _pause_during_unpickle(ready_file: Path) -> WorkerEntrypoint:
    ready_file.touch()
    time.sleep(60)
    return _spawn_success


class _EarlySpawnPause:
    def __init__(self, ready_file: Path) -> None:
        self._ready_file = ready_file

    def __call__(self, assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
        return _spawn_success(assignment)

    def __reduce__(self):
        return _pause_during_unpickle, (self._ready_file,)


def test_stop_worker_before_result_endpoint_is_restored(tmp_path) -> None:
    async def scenario() -> None:
        assignment = ArtifactProcessingWorkAssignment(
            binding_name=BINDING,
            scope_id="scope-a",
            artifact_family="topic-memory",
            claimed_request_generation=1,
            fence=ArtifactProcessingFence(
                supervisor_group="global",
                holder_id="holder-a",
                supervisor_generation=1,
                lease_mode="single-process",
            ),
            worker_id="00000000-0000-4000-8000-000000000001",
        )
        ready = tmp_path / "unpickle-paused"
        handle = await SpawnArtifactProcessingWorkerLauncher(_EarlySpawnPause(ready)).start(assignment)
        child_pid = cast(Any, handle)._process.pid
        assert child_pid is not None
        waiter = asyncio.create_task(handle.wait())

        async def child_is_paused() -> bool:
            assert cast(Any, handle)._process.exitcode is None
            return ready.exists()

        try:
            await _wait_until(child_is_paused, timeout_seconds=SPAWN_STARTUP_TIMEOUT_SECONDS)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            await asyncio.wait_for(handle.terminate(), timeout=SPAWN_TEST_TIMEOUT_SECONDS)
            _assert_child_reaped(child_pid)
        finally:
            waiter.cancel()
            with suppress(asyncio.CancelledError):
                await waiter
            await handle.terminate()

    asyncio.run(scenario())


@pytest.mark.parametrize("reset_on_eof", [False, True], ids=["native", "reset"])
def test_supervisor_reaps_crashed_worker_and_releases_slot(tmp_path, monkeypatch, reset_on_eof) -> None:
    async def scenario() -> None:
        if reset_on_eof:
            loop = asyncio.get_running_loop()
            native_recv = loop.sock_recv

            async def recv_with_reset(channel: socket.socket, size: int) -> bytes:
                data = await native_recv(channel, size)
                if not data:
                    # Windows may report a reset instead of EOF after os._exit().
                    raise ConnectionResetError
                return data

            monkeypatch.setattr(loop, "sock_recv", recv_with_reset)

        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'spawn-crash.db'}")
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
            await _request(profile.database, "scope-a")
            launcher = _CapturingSpawnLauncher(_spawn_crash)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding(BINDING, "topic-memory", launcher, max_workers=1),),
                lease_mode="single-process",
                retry_base_seconds=60,
            ) as supervisor:

                async def worker_failed() -> bool:
                    return supervisor.family_status["topic-memory"]["failed"] == 1

                await _wait_until(worker_failed, timeout_seconds=SPAWN_COMPLETION_TIMEOUT_SECONDS)
                status = supervisor.family_status["topic-memory"]
                assert status["last_error"] == "worker_crash"
                assert status["used_workers"] == 0
                assert launcher.process_pid is not None
                _assert_child_reaped(launcher.process_pid)
                async with profile.database.transaction() as connection:
                    intent = await ArtifactProcessingIntentRepository().load(connection, "scope-a", BINDING)
                assert intent is not None and intent.requested_generation > intent.handled_generation

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX waitpid/result-publication boundary")
def test_active_children_can_collect_a_worker_exit_during_wait(monkeypatch) -> None:
    async def scenario() -> None:
        handle = await SpawnArtifactProcessingWorkerLauncher(_spawn_success).start(_reuse_assignment())
        process = cast(Any, handle)._process
        child_pid = process.pid
        waitpid = os.waitpid
        reaped = threading.Event()
        publish = threading.Event()

        def delay_status(pid, options):
            result = waitpid(pid, options)
            if pid == child_pid and result[0] == child_pid:
                reaped.set()
                assert publish.wait(SPAWN_TEST_TIMEOUT_SECONDS)
            return result

        try:
            assert await asyncio.to_thread(wait_for_processes, [process.sentinel], SPAWN_COMPLETION_TIMEOUT_SECONDS)
            monkeypatch.setattr(os, "waitpid", delay_status)
            # Starting another process runs this same cleanup in its launch thread.
            scan = asyncio.create_task(asyncio.to_thread(multiprocessing.active_children))
            try:
                assert await asyncio.to_thread(reaped.wait, SPAWN_TEST_TIMEOUT_SECONDS)
                waiter = asyncio.create_task(handle.wait())
                await asyncio.wait((waiter,), timeout=0.1)
            finally:
                publish.set()
                await scan
            assert await asyncio.wait_for(waiter, SPAWN_TEST_TIMEOUT_SECONDS) == ArtifactProcessingWorkerCompletion()
            _assert_child_reaped(child_pid)
        finally:
            await handle.terminate()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_termination", [False, True])
def test_cancelled_wait_keeps_reaping_owned_until_exit_status_is_published(
    tmp_path, monkeypatch, cancel_termination
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX waitpid/result-publication boundary")

    async def scenario() -> None:
        ready = tmp_path / "reaping-ready"
        assignment = ArtifactProcessingWorkAssignment(
            binding_name=BINDING,
            scope_id=str(ready),
            artifact_family="topic-memory",
            claimed_request_generation=1,
            fence=ArtifactProcessingFence(
                supervisor_group="global",
                holder_id="holder-a",
                supervisor_generation=1,
                lease_mode="single-process",
            ),
            worker_id="00000000-0000-4000-8000-000000000001",
        )
        handle = await SpawnArtifactProcessingWorkerLauncher(_ignore_sigterm).start(assignment)
        process = cast(Any, handle)._process
        child_pid = process.pid
        gate = _ReapingPublicationGate(process)
        waiter = None
        termination = None
        try:

            async def child_is_ready():
                assert process.exitcode is None, f"Worker exited before readiness: {process.exitcode}"
                return ready.exists()

            # Importing the spawned child is setup, before the cancellation boundary.
            await _wait_until(child_is_ready, timeout_seconds=SPAWN_STARTUP_TIMEOUT_SECONDS)
            monkeypatch.setattr(os, "waitpid", gate.waitpid)
            monkeypatch.setattr(process, "join", gate.join)
            waiter = asyncio.create_task(handle.wait())
            assert await asyncio.to_thread(gate.entered.wait, SPAWN_TEST_TIMEOUT_SECONDS)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            termination = asyncio.create_task(handle.terminate())
            assert await asyncio.to_thread(gate.reaped.wait, SPAWN_TEST_TIMEOUT_SECONDS)
            if cancel_termination:
                termination.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await termination
                termination = asyncio.create_task(handle.terminate())
            # Reaping the PID is insufficient: shutdown must await publication
            # of the owned join result before closing its Process resources.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(termination), timeout=0.1)
            gate.release.set()
            await asyncio.wait_for(termination, timeout=SPAWN_TEST_TIMEOUT_SECONDS)
            _assert_child_reaped(child_pid)
            await handle.terminate()
        finally:
            gate.release.set()
            for task in (waiter, termination):
                if task is not None:
                    task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await task
            await gate.finish()
            await handle.terminate()

    asyncio.run(scenario())


def test_supervisor_close_kills_spawned_worker_and_stales_its_fence(tmp_path) -> None:
    async def scenario() -> None:
        ready = tmp_path / "worker-ready"
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'spawn-close.db'}")
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
            await _request(profile.database, str(ready))
            launcher = _CapturingSpawnLauncher()
            supervisor = ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        BINDING, "topic-memory", launcher, max_workers=1, worker_timeout_seconds=60
                    ),
                ),
                lease_mode="single-process",
                holder_id="holder-a",
            )
            await supervisor.start()
            await asyncio.wait_for(launcher.started.wait(), timeout=SPAWN_STARTUP_TIMEOUT_SECONDS)

            async def child_is_ready() -> bool:
                return ready.exists()

            await _wait_until(child_is_ready, timeout_seconds=SPAWN_STARTUP_TIMEOUT_SECONDS)
            old_fence = launcher.assignment.fence if launcher.assignment is not None else None
            child_pid = launcher.process_pid
            assert old_fence is not None
            assert child_pid is not None

            await asyncio.wait_for(supervisor.close(), timeout=SPAWN_TEST_TIMEOUT_SECONDS)
            _assert_child_exited(child_pid)

            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(),
                lease_mode="single-process",
                holder_id="holder-b",
            ) as successor:
                assert successor.fence is not None
                assert successor.fence.supervisor_generation > old_fence.supervisor_generation
                async with profile.database.transaction() as connection:
                    stale_fence_rejected = False
                    try:
                        await ArtifactProcessingLeaseRepository().require_fence(connection, old_fence)
                    except ArtifactProcessingLeadershipLostError:
                        stale_fence_rejected = True
                    assert stale_fence_rejected

    asyncio.run(scenario())


def test_supervisor_close_waits_for_active_sql_before_releasing_database(tmp_path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(
            url=f"sqlite+aiosqlite:///{tmp_path / 'active-sql-close.db'}",
            busy_timeout_ms=100,
        )
        sql_started = threading.Event()
        release_sql = threading.Event()

        def wait_for_release() -> int:
            sql_started.set()
            release_sql.wait(timeout=SPAWN_TEST_TIMEOUT_SECONDS)
            return 1

        class _SqlBlockingSupervisor(ArtifactProcessingSupervisor):
            armed = False

            async def _cycle(self) -> None:
                if not self.armed:
                    return
                async with self._database.transaction() as connection:
                    await ArtifactProcessingLeaseRepository().load(connection, for_update=True)
                    raw_connection = await connection.get_raw_connection()
                    driver_connection = cast(Any, raw_connection.driver_connection)
                    await driver_connection.create_function("wait_for_release", 0, wait_for_release)
                    await connection.exec_driver_sql("SELECT wait_for_release()")

        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
            supervisor = _SqlBlockingSupervisor(
                database=profile.database,
                bindings=(),
                lease_mode="single-process",
                holder_id="holder-a",
            )
            await supervisor.start()
            supervisor.armed = True
            supervisor.wake()
            assert await asyncio.to_thread(sql_started.wait, SPAWN_TEST_TIMEOUT_SECONDS)

            close_task = asyncio.create_task(supervisor.close())
            try:
                await asyncio.sleep(0.05)
                assert not close_task.done()
            finally:
                release_sql.set()
            await asyncio.wait_for(close_task, timeout=SPAWN_TEST_TIMEOUT_SECONDS)

            async with asyncio.timeout(SPAWN_TEST_TIMEOUT_SECONDS):
                async with profile.database.transaction() as connection:
                    lease = await ArtifactProcessingLeaseRepository().load(connection, for_update=True)
                    assert lease is not None

    asyncio.run(scenario())


def test_supervisor_close_owns_cancelled_post_spawn_cleanup(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'spawn-cancel-close.db'}")
        spawned = threading.Event()
        release_start = threading.Event()
        child_pid: int | None = None
        real_launch = _real_spawn_launch()

        def stalled_launch(popen, process):
            nonlocal child_pid
            real_launch(popen, process)
            child_pid = popen.pid
            spawned.set()
            release_start.wait(timeout=5)

        monkeypatch.setattr(artifact_processing_module._OwnedSpawnPopen, _SPAWN_LAUNCH_SEAM, stalled_launch)
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
            await _request(profile.database, str(tmp_path / "worker-ready"))
            supervisor = ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        BINDING,
                        "topic-memory",
                        SpawnArtifactProcessingWorkerLauncher(_ignore_sigterm),
                        max_workers=1,
                        worker_timeout_seconds=60,
                    ),
                ),
                lease_mode="single-process",
                holder_id="holder-a",
            )
            await supervisor.start()
            assert await asyncio.to_thread(spawned.wait, SPAWN_STARTUP_TIMEOUT_SECONDS)
            old_fence = supervisor.fence
            assert old_fence is not None
            assert child_pid is not None

            close_task = asyncio.create_task(supervisor.close())
            try:
                await asyncio.sleep(0.05)
                assert not close_task.done()
            finally:
                release_start.set()
            await asyncio.wait_for(close_task, timeout=SPAWN_TEST_TIMEOUT_SECONDS)
            _assert_child_exited(child_pid)

            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(),
                lease_mode="single-process",
                holder_id="holder-b",
            ) as successor:
                assert successor.fence is not None
                assert successor.fence.supervisor_generation > old_fence.supervisor_generation
                async with profile.database.transaction() as connection:
                    with pytest.raises(ArtifactProcessingLeadershipLostError):
                        await ArtifactProcessingLeaseRepository().require_fence(connection, old_fence)

    asyncio.run(scenario())


def test_supervisor_close_waits_for_cleanup_after_worker_start_timeout(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'spawn-timeout-close.db'}")
        ready = tmp_path / "worker-ready"
        spawned = threading.Event()
        release_start = threading.Event()
        child_pid: int | None = None
        tracked_sockets = []
        real_socketpair = socket.socketpair
        real_launch = _real_spawn_launch()

        def tracking_socketpair():
            channels = real_socketpair()
            tracked_sockets.extend(channels)
            return channels

        def stalled_launch(popen, process):
            nonlocal child_pid
            real_launch(popen, process)
            child_pid = popen.pid
            deadline = time.monotonic() + SPAWN_STARTUP_TIMEOUT_SECONDS
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists()
            spawned.set()
            release_start.wait(timeout=5)

        monkeypatch.setattr(socket, "socketpair", tracking_socketpair)
        monkeypatch.setattr(artifact_processing_module._OwnedSpawnPopen, _SPAWN_LAUNCH_SEAM, stalled_launch)
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
            await _request(profile.database, str(ready))
            supervisor = ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        BINDING,
                        "topic-memory",
                        SpawnArtifactProcessingWorkerLauncher(_ignore_sigterm),
                        max_workers=1,
                        worker_timeout_seconds=0.05,
                    ),
                ),
                lease_mode="single-process",
                holder_id="holder-a",
            )
            await supervisor.start()
            assert await asyncio.to_thread(spawned.wait, SPAWN_STARTUP_TIMEOUT_SECONDS)
            old_fence = supervisor.fence
            assert old_fence is not None
            assert child_pid is not None

            async def cleanup_started() -> bool:
                return any(
                    task.get_name().startswith("powercontext-artifact-worker-cleanup-")
                    for task in asyncio.all_tasks()
                    if not task.done()
                )

            await _wait_until(cleanup_started, timeout_seconds=SPAWN_TEST_TIMEOUT_SECONDS)
            close_task = asyncio.create_task(supervisor.close())
            await asyncio.sleep(0.05)
            closed_before_handoff = close_task.done()
            release_start.set()
            await asyncio.wait_for(close_task, timeout=SPAWN_TEST_TIMEOUT_SECONDS)

            assert not closed_before_handoff
            assert len(tracked_sockets) == 2 and all(channel.fileno() == -1 for channel in tracked_sockets)
            assert not [
                task
                for task in asyncio.all_tasks()
                if task is not asyncio.current_task()
                and not task.done()
                and task.get_name().startswith("powercontext-artifact-worker-")
            ]
            _assert_child_reaped(child_pid)

            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(),
                lease_mode="single-process",
                holder_id="holder-b",
            ) as successor:
                assert successor.fence is not None
                assert successor.fence.supervisor_generation > old_fence.supervisor_generation
                async with profile.database.transaction() as connection:
                    with pytest.raises(ArtifactProcessingLeadershipLostError):
                        await ArtifactProcessingLeaseRepository().require_fence(connection, old_fence)

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_start", [False, True], ids=["ordinary-failure", "cancelled-failure"])
def test_spawn_launcher_reaps_child_when_popen_raises_before_publication(tmp_path, monkeypatch, cancel_start) -> None:
    async def scenario() -> None:
        ready = tmp_path / f"worker-ready-{cancel_start}"
        launched = threading.Event()
        release_failure = threading.Event()
        child_pid: int | None = None
        real_launch = _real_spawn_launch()

        def failing_launch(popen, process):
            nonlocal child_pid
            real_launch(popen, process)
            child_pid = popen.pid
            deadline = time.monotonic() + SPAWN_STARTUP_TIMEOUT_SECONDS
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists()
            launched.set()
            if cancel_start:
                release_failure.wait(timeout=5)
            raise RuntimeError

        monkeypatch.setattr(artifact_processing_module._OwnedSpawnPopen, _SPAWN_LAUNCH_SEAM, failing_launch)
        assignment = ArtifactProcessingWorkAssignment(
            binding_name=BINDING,
            scope_id=str(ready),
            artifact_family="topic-memory",
            claimed_request_generation=1,
            fence=ArtifactProcessingFence(
                supervisor_group="global",
                holder_id="holder-a",
                supervisor_generation=1,
                lease_mode="single-process",
            ),
            worker_id="00000000-0000-4000-8000-000000000001",
        )
        start_task = asyncio.create_task(SpawnArtifactProcessingWorkerLauncher(_ignore_sigterm).start(assignment))
        assert await asyncio.to_thread(launched.wait, SPAWN_STARTUP_TIMEOUT_SECONDS)
        if cancel_start:
            start_task.cancel()
            await asyncio.sleep(0.05)
            assert not start_task.done()
            release_failure.set()
            with pytest.raises(asyncio.CancelledError):
                await start_task
        else:
            with pytest.raises(RuntimeError):
                await start_task

        assert child_pid is not None
        _assert_child_reaped(child_pid)

    asyncio.run(scenario())


def test_cancelled_spawn_start_reaps_the_published_child_before_returning(tmp_path, monkeypatch) -> None:
    """Cancel once the child is fully published, hooking this module rather than a spawn internal."""

    async def scenario() -> None:
        ready = tmp_path / "cancelled-start-ready"
        started = threading.Event()
        release_start = threading.Event()
        child_pid: int | None = None
        real_start = artifact_processing_module._start_owned_spawn_process

        def stalled_start(process, owner):
            nonlocal child_pid
            real_start(process, owner)
            child_pid = process.pid
            started.set()
            release_start.wait(timeout=SPAWN_TEST_TIMEOUT_SECONDS)

        monkeypatch.setattr(artifact_processing_module, "_start_owned_spawn_process", stalled_start)
        assignment = ArtifactProcessingWorkAssignment(
            binding_name=BINDING,
            scope_id=str(ready),
            artifact_family="topic-memory",
            claimed_request_generation=1,
            fence=ArtifactProcessingFence(
                supervisor_group="global",
                holder_id="holder-a",
                supervisor_generation=1,
                lease_mode="single-process",
            ),
            worker_id="00000000-0000-4000-8000-000000000001",
        )
        start_task = asyncio.create_task(SpawnArtifactProcessingWorkerLauncher(_ignore_sigterm).start(assignment))
        try:
            assert await asyncio.to_thread(started.wait, SPAWN_STARTUP_TIMEOUT_SECONDS)
            start_task.cancel()
            await asyncio.sleep(0.05)
            assert not start_task.done()
        finally:
            release_start.set()
            if not start_task.done() and not start_task.cancelling():
                start_task.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(start_task, timeout=SPAWN_TEST_TIMEOUT_SECONDS)

        assert start_task.cancelled()

        assert child_pid is not None
        _assert_child_exited(child_pid)

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_during_cleanup", [False, True], ids=["initializer-failure", "cancelled-cleanup"])
def test_spawn_launcher_reaps_child_when_initializer_cleanup_fails_before_handoff(
    tmp_path, monkeypatch, cancel_during_cleanup
) -> None:
    async def scenario() -> None:
        ready = tmp_path / f"worker-ready-{cancel_during_cleanup}"
        tracked_sockets: list[socket.socket] = []
        child_pid: int | None = None
        process: Any = None
        real_socketpair = socket.socketpair
        real_start = artifact_processing_module._start_owned_spawn_process

        def tracking_socketpair():
            channels = real_socketpair()
            tracked_sockets.extend(channels)
            return channels

        def recording_start(spawn_process, owner):
            nonlocal child_pid, process
            real_start(spawn_process, owner)
            process = spawn_process
            child_pid = spawn_process.pid

        monkeypatch.setattr(socket, "socketpair", tracking_socketpair)
        monkeypatch.setattr(artifact_processing_module, "_start_owned_spawn_process", recording_start)

        assignment = ArtifactProcessingWorkAssignment(
            binding_name=BINDING,
            scope_id=str(ready),
            artifact_family="topic-memory",
            claimed_request_generation=1,
            fence=ArtifactProcessingFence(
                supervisor_group="global",
                holder_id="holder-a",
                supervisor_generation=1,
                lease_mode="single-process",
            ),
            worker_id="00000000-0000-4000-8000-000000000001",
        )
        initializer = _FailingInitializerCleanup(ready)
        start_task = asyncio.create_task(
            SpawnArtifactProcessingWorkerLauncher(_ignore_sigterm, initializer=initializer).start(assignment)
        )
        # The initializer requests cancellation just before termination cleanup starts.
        initializer.start_task = start_task if cancel_during_cleanup else None
        try:
            expected_error = asyncio.CancelledError if cancel_during_cleanup else _InitializerCleanupError
            with pytest.raises(expected_error) as error:
                await asyncio.wait_for(start_task, timeout=SPAWN_STARTUP_TIMEOUT_SECONDS + SPAWN_TEST_TIMEOUT_SECONDS)

            assert start_task.cancelled() is cancel_during_cleanup
            if cancel_during_cleanup:
                assert error.value.args == ("stop artifact worker launch",)
            assert child_pid is not None
            _assert_child_reaped(child_pid)
            assert len(tracked_sockets) == 2 and all(channel.fileno() == -1 for channel in tracked_sockets)
        finally:
            if process is not None:
                with suppress(Exception):
                    if process.is_alive():
                        process.kill()
                        process.join(timeout=SPAWN_TEST_TIMEOUT_SECONDS)
                with suppress(Exception):
                    process.close()

    asyncio.run(scenario())


def _report_assignment(assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    if assignment.scope_id == "fail":
        raise RuntimeError("synthetic")
    if assignment.scope_id == "wait":
        time.sleep(60)
    return ArtifactProcessingWorkerCompletion(held_count=os.getpid(), hold_codes=(assignment.scope_id,))


_child_context: ContextVar[str] = ContextVar("child_context")


def _initialize_child_context() -> None:
    _child_context.set("initialized")


class _OneShotWrapper:
    def __init__(self, entrypoint: WorkerEntrypoint) -> None:
        self.entrypoint = entrypoint

    @property
    def worker_context(self) -> str:
        return _child_context.get()

    def __call__(self, assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion | None:
        assert self.worker_context == "initialized"
        return self.entrypoint(assignment)


@pytest.mark.parametrize("reuse", [False, True])
def test_one_shot_wrapper_only_reads_context_after_child_initialization(reuse) -> None:
    async def scenario() -> None:
        launcher = SpawnArtifactProcessingWorkerLauncher(
            _report_assignment, initializer=_initialize_child_context, entrypoint_wrapper=_OneShotWrapper, reuse=reuse
        )
        handle = await launcher.start(_reuse_assignment())
        try:
            async with asyncio.timeout(SPAWN_COMPLETION_TIMEOUT_SECONDS):
                report = await handle.wait()
            _assert_child_reaped(report.held_count)
        finally:
            await handle.terminate()
            await launcher.drain_idle()

    asyncio.run(scenario())


def _reuse_assignment() -> ArtifactProcessingWorkAssignment:
    return ArtifactProcessingWorkAssignment(
        binding_name=BINDING,
        scope_id="scope-a",
        artifact_family="topic-memory",
        claimed_request_generation=1,
        fence=ArtifactProcessingFence(
            supervisor_group="global",
            holder_id="holder-a",
            supervisor_generation=1,
            lease_mode="single-process",
        ),
        worker_id="00000000-0000-4000-8000-000000000001",
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux reuse experiment")
def test_reuse_preserves_assignment_identity_and_reaps_idle_children() -> None:
    async def scenario() -> None:
        assignment = _reuse_assignment()
        launcher = SpawnArtifactProcessingWorkerLauncher(_report_assignment, reuse=True)
        reports = []
        try:
            for index in range(9):
                scope = f"scope-{index}"
                handle = await launcher.start(replace(assignment, scope_id=scope, worker_id=str(index)))
                async with asyncio.timeout(SPAWN_COMPLETION_TIMEOUT_SECONDS):
                    report = await handle.wait()
                assert report.hold_codes == (scope,)
                reports.append(report.held_count)
                await handle.terminate()
            assert reports[0] == reports[1]
            assert reports[0] != reports[-1]
            failed = await launcher.start(replace(assignment, scope_id="fail"))
            with pytest.raises(RuntimeError):
                await failed.wait()
            _assert_child_reaped(reports[-1])
            fresh = await launcher.start(assignment)
            fresh_pid = (await fresh.wait()).held_count
            blocked = await launcher.start(replace(assignment, scope_id="wait"))
            task = asyncio.create_task(blocked.wait())
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await blocked.terminate()
            _assert_child_reaped(fresh_pid)
        finally:
            await launcher.drain_idle()
        for pid in set(reports):
            _assert_child_reaped(pid)

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux reuse experiment")
@pytest.mark.parametrize(
    ("fault", "expected_error"),
    [("missing", "missing_durable_acknowledgement"), ("timeout", "worker_timeout"), ("read", "processing_failed")],
)
def test_failed_acknowledgement_reaps_reused_worker(tmp_path, fault, expected_error) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'ack.db'}")
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
            marker = tmp_path / "flushed"
            await _request(profile.database, str(marker))
            launcher = _CapturingSpawnLauncher(_flush_on_exit, reuse=True)

            class Supervisor(ArtifactProcessingSupervisor):
                async def _verify_acknowledgement(self, assignment):
                    if fault != "missing":
                        async with profile.database.transaction() as connection:
                            await ArtifactProcessingIntentRepository().acknowledge(
                                connection, assignment.scope_id, BINDING, 1
                            )
                        if fault == "read":
                            raise RuntimeError("synthetic")
                        async with asyncio.timeout(0):
                            await asyncio.Event().wait()
                    await super()._verify_acknowledgement(assignment)

            try:
                async with Supervisor(
                    database=profile.database,
                    bindings=(ArtifactProcessingBinding(BINDING, "topic-memory", launcher, max_workers=1),),
                    lease_mode="single-process",
                    retry_base_seconds=60,
                ) as supervisor:

                    async def failed() -> bool:
                        return supervisor.family_status["topic-memory"]["failed"] == 1

                    await _wait_until(failed, timeout_seconds=SPAWN_COMPLETION_TIMEOUT_SECONDS)
                    assert supervisor.family_status["topic-memory"]["last_error"] == expected_error
                    assert launcher.process_pid is not None
                    _assert_child_reaped(launcher.process_pid)
                    assert marker.exists()
            finally:
                await launcher._launcher.drain_idle()

    asyncio.run(scenario())


def _crash_after_warmup(assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    if assignment.scope_id == "scope-a":
        return _report_assignment(assignment)
    if sys.platform == "linux" and assignment.scope_id == "writer" and os.fork() == 0:
        time.sleep(6)
    os._exit(1)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux reuse experiment")
@pytest.mark.parametrize("crash", ["exit", "writer"])
def test_reused_worker_exit_without_result_is_a_crash(crash) -> None:
    async def scenario() -> None:
        launcher = SpawnArtifactProcessingWorkerLauncher(_crash_after_warmup, reuse=True)
        warm = await launcher.start(_reuse_assignment())
        pid = (await warm.wait()).held_count
        handle = await launcher.start(replace(_reuse_assignment(), scope_id=crash))
        try:
            with pytest.raises(artifact_processing_module._WorkerExecutionError) as raised:
                await asyncio.wait_for(handle.wait(), timeout=4)
            assert raised.value.failure.error_code == "worker_crash"
            _assert_child_reaped(pid)
        finally:
            await handle.terminate()

    asyncio.run(scenario())


def _flush_on_exit(assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    marker = Path(assignment.scope_id)
    atexit.register(marker.touch)
    if marker.name == "failure":
        raise RuntimeError("synthetic")
    if marker.name == "conflict":
        return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)
    return _report_assignment(assignment)


def _coordinated_flush(assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    marker = Path(assignment.scope_id)

    def flush() -> None:
        marker.with_suffix(".ready").touch()
        deadline = time.monotonic() + SPAWN_TEST_TIMEOUT_SECONDS
        while len(list(marker.parent.glob("*.ready"))) < 2:
            if time.monotonic() >= deadline:
                return
            time.sleep(0.01)
        marker.touch()

    atexit.register(flush)
    return _report_assignment(assignment)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux worker reuse")
def test_idle_workers_can_flush_together_before_any_worker_is_terminated(tmp_path) -> None:
    async def scenario() -> None:
        launcher = SpawnArtifactProcessingWorkerLauncher(_coordinated_flush, reuse=True)
        markers = (tmp_path / "first", tmp_path / "second")
        workers = []
        try:
            for path in markers:
                workers.append(await launcher.start(replace(_reuse_assignment(), scope_id=str(path))))
            results = await asyncio.gather(*(worker.wait() for worker in workers))
            await launcher.drain_idle()
            assert all(path.is_file() for path in markers)
            for result in results:
                _assert_child_reaped(result.held_count)
        finally:
            for worker in workers:
                await worker.terminate()
            await launcher.drain_idle()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux reuse experiment")
@pytest.mark.parametrize("outcome", ["failure", "conflict"])
def test_reused_worker_flushes_both_jobs_after_unsuccessful_report(tmp_path, outcome) -> None:
    async def scenario() -> None:
        launcher = SpawnArtifactProcessingWorkerLauncher(_flush_on_exit, reuse=True)
        assignment = _reuse_assignment()
        try:
            first = await launcher.start(replace(assignment, scope_id=str(tmp_path / "success")))
            pid = (await first.wait()).held_count
            second = await launcher.start(replace(assignment, scope_id=str(tmp_path / outcome)))
            if outcome == "failure":
                with pytest.raises(artifact_processing_module._WorkerExecutionError) as raised:
                    await second.wait()
                assert raised.value.failure.exception_type == "RuntimeError"
            else:
                assert (await second.wait()).outcome is ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT
            _assert_child_reaped(pid)
            assert (tmp_path / "success").exists()
            assert (tmp_path / outcome).exists()
        finally:
            await launcher.drain_idle()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux reuse experiment")
def test_reused_workers_flush_on_retirement_and_idle_shutdown(tmp_path) -> None:
    async def scenario() -> None:
        launcher = SpawnArtifactProcessingWorkerLauncher(_flush_on_exit, reuse=True)
        try:
            for i in range(9):
                handle = await launcher.start(replace(_reuse_assignment(), scope_id=str(tmp_path / str(i))))
                await handle.wait()
        finally:
            await launcher.drain_idle()
        assert all((tmp_path / str(i)).exists() for i in range(9))

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux reuse experiment")
def test_completed_handle_cannot_consume_next_report() -> None:
    async def scenario() -> None:
        launcher = SpawnArtifactProcessingWorkerLauncher(_report_assignment, reuse=True)
        first = await launcher.start(_reuse_assignment())
        report = await first.wait()
        second = await launcher.start(replace(_reuse_assignment(), scope_id="scope-b"))
        try:
            assert await first.wait() == report
            async with asyncio.timeout(SPAWN_TEST_TIMEOUT_SECONDS):
                assert (await second.wait()).hold_codes == ("scope-b",)
        finally:
            await second.terminate()
            await launcher.drain_idle()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux reuse experiment")
def test_cancel_during_idle_reaping_stops_checkout() -> None:
    async def scenario() -> None:
        launcher = SpawnArtifactProcessingWorkerLauncher(_report_assignment, reuse=True)
        assignment = _reuse_assignment()
        first = await launcher.start(assignment)
        pid = (await first.wait()).held_count
        changed = replace(assignment, binding_name="other-binding")
        task = asyncio.create_task(launcher.start(changed))
        asyncio.get_running_loop().call_soon(task.cancel)
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
            _assert_child_reaped(pid)
        finally:
            if not task.cancelled():
                await task.result().terminate()
            await launcher.drain_idle()

    asyncio.run(scenario())
