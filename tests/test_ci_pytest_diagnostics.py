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

"""Failed xdist cases retain their identity and existing structured diagnostics."""

import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest_plugins = ["pytester"]


@pytest.mark.parametrize(
    ("run_name", "stdout", "stderr", "writable"),
    [
        ("initial", b"partial stdout\xff", b"partial stderr", True),
        ("resume", "部分输出", "部分错误", True),
        ("initial", None, None, True),
        ("resume", b"partial stdout", b"partial stderr", False),
    ],
    ids=["bytes", "text", "empty", "write-failure"],
)
def test_supervisor_cli_timeout_retains_process_output(tmp_path, monkeypatch, run_name, stdout, stderr, writable):
    """Save subprocess-provided evidence without waiting for a real startup or timeout."""
    from tests.e2e import test_artifact_supervisor_real

    timeout = subprocess.TimeoutExpired(["supervisor"], 90, output=stdout, stderr=stderr)

    def run_until_timeout(command, **kwargs):
        raise timeout

    directory = tmp_path / "acceptance"
    if not writable:
        directory.touch()
    monkeypatch.setattr(test_artifact_supervisor_real.subprocess, "run", run_until_timeout)
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        test_artifact_supervisor_real._run_supervisor_cli(
            ["supervisor"], cwd=tmp_path, directory=directory, run_name=run_name
        )
    assert raised.value is timeout
    if writable:
        for stream, content in (("stdout", stdout), ("stderr", stderr)):
            expected = content.encode("utf-8") if isinstance(content, str) else content or b""
            assert (directory / "logs" / f"{run_name}-{stream}.log").read_bytes() == expected


@pytest.mark.parametrize("returncode", [0, 1], ids=["success", "rejected-resume"])
def test_supervisor_cli_retains_completed_output(tmp_path, monkeypatch, returncode):
    from tests.e2e import test_artifact_supervisor_real

    completed = subprocess.CompletedProcess(["supervisor"], returncode, "stdout\n", "stderr\n")
    monkeypatch.setattr(test_artifact_supervisor_real.subprocess, "run", lambda *_args, **_kwargs: completed)
    run_name = "initial" if returncode == 0 else "resume"
    result = test_artifact_supervisor_real._run_supervisor_cli(
        ["supervisor"], cwd=tmp_path, directory=tmp_path, run_name=run_name
    )
    assert result is completed
    assert (tmp_path / "logs" / f"{run_name}-stdout.log").read_text() == completed.stdout
    assert (tmp_path / "logs" / f"{run_name}-stderr.log").read_text() == completed.stderr


@pytest.mark.parametrize("writable", [True, False], ids=["persisted-before-report", "write-failure"])
def test_supervisor_worker_failure_is_retained_without_content(tmp_path, writable):
    from tests.e2e.artifact_supervisor_real import FailureCapture

    directory = tmp_path / "acceptance"
    if not writable:
        directory.touch()
    capture = FailureCapture(directory, time.monotonic())
    record = logging.LogRecord(
        "powercontext.builtin.runtime.artifact_processing", logging.ERROR, "", 0, "private-message", (), None
    )
    record.__dict__.update({
        "event": "artifact_processing.failed",
        "error_code": "worker_failed",
        "exception_type": "TimeoutError",
        "stage": "worker",
        "family": "memory",
        "traceback": "private-traceback",
        "prompt": "private-prompt",
    })
    capture.handle(record)
    assert capture.failures[0]["traceback"] == "private-traceback"
    if writable:
        saved = (directory / "logs" / "supervisor-phases.jsonl").read_text()
        evidence = json.loads(saved)
        assert evidence == {
            "phase": "worker_failed",
            "elapsed_seconds": evidence["elapsed_seconds"],
            "event": "artifact_processing.failed",
            "error_code": "worker_failed",
            "exception_type": "TimeoutError",
            "stage": "worker",
            "family": "memory",
        }
        assert evidence["elapsed_seconds"] >= 0
        assert "private-" not in saved
        assert not (directory / "report.json").exists()


def test_xdist_failure_is_retained_with_its_existing_error_classification(pytester, monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / ".github" / "scripts"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, (str(scripts), os.environ.get("PYTHONPATH")))))
    monkeypatch.setenv("RUNNER_TEMP", str(pytester.path / "runner-temp"))
    pytester.makepyfile(
        """
        import logging

        def test_failure():
            logging.getLogger("fixture").warning(
                "controlled write failure",
                extra={"error_code": "fixture_timeout", "exception_type": "TimeoutError",
                       "reason": "deadline_expired", "status_code": 503,
                       "operation": "inspect_artifact_processing", "unit": "dashboard",
                       "read_started_monotonic": 100.25, "read_finished_monotonic": 103.5,
                       "unlisted_detail": "do-not-copy-this-field"},
            )
            assert False, "controlled test failure"
        """
    )
    result = pytester.runpytest_subprocess("-n", "2", "-p", "pytest_ci_diagnostics", "-q")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    evidence = pytester.path / "runner-temp" / "pytest-diagnostics" / "failures.jsonl"
    assert evidence.is_file(), "The controller must retain a failed worker's report before the job exits"
    reports = [json.loads(line) for line in evidence.read_text().splitlines()]
    assert len(reports) == 1
    report = reports[0]
    assert report["nodeid"].endswith("::test_failure")
    assert report["when"] == "call"
    assert "controlled test failure" in report["longrepr"]
    section = next(text for title, text in report["sections"] if title == "CI structured captured logs")
    records = json.loads(section)
    assert records[0]["error_code"] == "fixture_timeout"
    assert records[0]["exception_type"] == "TimeoutError"
    assert records[0]["reason"] == "deadline_expired"
    assert records[0]["status_code"] == 503
    assert records[0]["operation"] == "inspect_artifact_processing"
    assert records[0]["unit"] == "dashboard"
    assert records[0]["read_started_monotonic"] == 100.25
    assert records[0]["read_finished_monotonic"] == 103.5
    assert "unlisted_detail" not in records[0]
    assert "do-not-copy-this-field" not in section


@pytest.mark.parametrize("phase", ["setup", "call", "teardown"])
def test_failure_retains_gc_timing_for_its_phase(pytester, monkeypatch, phase):
    """Explicit collection verifies evidence transport, not a natural timeout reproduction."""
    scripts = Path(__file__).resolve().parents[1] / ".github" / "scripts"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, (str(scripts), os.environ.get("PYTHONPATH")))))
    monkeypatch.setenv("RUNNER_TEMP", str(pytester.path / "runner-temp"))
    pytester.makepyfile(
        f"""
        import gc
        import pytest

        def fail_in_phase(phase):
            if phase == {phase!r}:
                cycle = []
                cycle.append(cycle)
                del cycle
                gc.collect(2)
                assert False, "controlled phase failure"

        @pytest.fixture(autouse=True)
        def phases():
            fail_in_phase("setup")
            yield
            fail_in_phase("teardown")

        def test_failure():
            fail_in_phase("call")
        """
    )
    result = pytester.runpytest_subprocess("-n", "2", "-p", "pytest_ci_diagnostics", "-q")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    evidence = pytester.path / "runner-temp" / "pytest-diagnostics" / "failures.jsonl"
    reports = [json.loads(line) for line in evidence.read_text().splitlines()]
    assert len(reports) == 1
    report = reports[0]
    assert report["when"] == phase
    assert "controlled phase failure" in report["longrepr"]
    timing = json.loads(next(text for title, text in report["sections"] if title == "CI phase and GC timing"))
    assert timing["phase"] == phase
    assert timing["monotonic_start"] < timing["monotonic_end"]
    assert timing["wall_seconds"] > 0 and timing["process_cpu_seconds"] >= 0
    assert any(collection["collected"] > 0 for collection in timing["collections"])
    for collection in timing["collections"]:
        assert collection["generation"] == 2
        assert timing["monotonic_start"] <= collection["monotonic_start"]
        assert collection["monotonic_start"] <= collection["monotonic_end"] <= timing["monotonic_end"]
        assert collection["wall_seconds"] >= 0 and collection["thread_cpu_seconds"] >= 0
        assert collection["uncollectable"] >= 0


def test_gc_timing_does_not_consume_the_test_clock(pytester, monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / ".github" / "scripts"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, (str(scripts), os.environ.get("PYTHONPATH")))))
    monkeypatch.setenv("RUNNER_TEMP", str(pytester.path / "runner-temp"))
    pytester.makepyfile(
        """
        import gc
        import time

        def test_failure(monkeypatch):
            clock = iter([1.0])
            monkeypatch.setattr(time, "monotonic", lambda: next(clock))
            assert time.monotonic() == 1.0
            gc.collect(2)
            assert False, "original failure after clock exhausted"
        """
    )
    result = pytester.runpytest_subprocess("-p", "pytest_ci_diagnostics", "-q")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    evidence = pytester.path / "runner-temp" / "pytest-diagnostics" / "failures.jsonl"
    report = json.loads(evidence.read_text())
    assert "original failure after clock exhausted" in report["longrepr"]
    timing = json.loads(next(text for title, text in report["sections"] if title == "CI phase and GC timing"))
    assert timing["phase"] == "call" and timing["collections"]
    assert "capture_error" not in timing
    assert "INTERNALERROR" not in result.stdout.str()
    assert "StopIteration" not in result.stderr.str()


def test_worker_timeout_retains_live_wait_before_cleanup(pytester, monkeypatch):
    """A controlled timeout validates capture plumbing, not the intermittent worker failure."""
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((str(root), str(root / ".github" / "scripts"))))
    monkeypatch.setenv("RUNNER_TEMP", str(pytester.path / "runner-temp"))
    monkeypatch.setenv("DIAGNOSTIC_TEST_SECRET", "credential-must-not-appear-in-snapshot")
    pytester.makepyfile(
        """
        import asyncio
        import multiprocessing
        import os
        import socket

        from powercontext.builtin.runtime.artifact_processing import (
            ArtifactProcessingWorkerCompletion,
            _SpawnedWorkerHandle,
            _WorkerResultSender,
        )
        from tests.e2e.worker_timeout_diagnostics import record_worker_timeout

        def complete_when_released(release, result):
            with release:
                try:
                    release.recv()
                    result.send(ArtifactProcessingWorkerCompletion())
                finally:
                    result.close()

        def test_timeout(request, tmp_path):
            original = []

            async def scenario():
                context = multiprocessing.get_context("spawn")
                release_reader, release_writer = context.Pipe(duplex=False)
                result_reader, result_socket = socket.socketpair()
                result_reader.setblocking(False)
                result_writer = _WorkerResultSender(result_socket)
                process = context.Process(
                    target=complete_when_released,
                    args=(release_reader, result_writer),
                    name="diagnostic-worker",
                )
                process.start()
                release_reader.close()
                result_writer.close()
                handle = _SpawnedWorkerHandle(process, result_reader)
                waiting = asyncio.Event()

                async def middle_wait():
                    secret = os.environ["DIAGNOSTIC_TEST_SECRET"]
                    waiting.set()
                    assert await handle.wait() == ArtifactProcessingWorkerCompletion()
                    assert secret

                async def outer_wait():
                    await middle_wait()

                waiter = asyncio.create_task(outer_wait())
                await waiting.wait()
                try:
                    async with asyncio.timeout(0):
                        await asyncio.sleep(0)
                except TimeoutError as error:
                    original.append(error)
                    record_worker_timeout(request, tmp_path)
                    raise
                finally:
                    with release_writer:
                        release_writer.send(None)
                    try:
                        await waiter
                    finally:
                        await handle.terminate()
                    (tmp_path / "cleanup-finished").touch()

            try:
                asyncio.run(scenario())
            except TimeoutError as error:
                assert error is original[0]
                raise
        """
    )
    result = pytester.runpytest_subprocess("-n", "1", "-p", "pytest_ci_diagnostics", "-q")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    report_dir = pytester.path / "runner-temp" / "pytest-diagnostics"
    reports = [json.loads(line) for line in (report_dir / "failures.jsonl").read_text().splitlines()]
    assert len(reports) == 1
    report = reports[0]
    assert "TimeoutError" in report["longrepr"]
    snapshot = next(text for title, text in report["sections"] if "worker timeout" in title)
    assert "outer_wait" in snapshot
    assert "middle_wait" in snapshot
    assert re.search(r"artifact_processing\.py:\d+ in wait\b", snapshot)
    assert "threads" in snapshot
    assert re.search(r"parent_pid=\d+", snapshot)
    assert "name=diagnostic-worker" in snapshot
    assert re.search(r"executor threads=(?:\d+|unknown) queued=(?:\d+|unknown)", snapshot)
    assert "worker_executor_threads=1" in snapshot
    assert "closed=False" in snapshot
    assert "close_lock_locked=False" in snapshot
    assert "cached_returncode=unknown" in snapshot
    assert re.search(r"join_future=\d+ done=False cancelled=False", snapshot)
    assert re.search(r"result_future=\d+ done=False cancelled=False", snapshot)
    if sys.platform == "linux":
        assert re.search(r"proc state=\w ppid=\d+ utime_ticks=\d+ stime_ticks=\d+", snapshot)
    else:
        assert "proc state=unknown" in snapshot
    assert "credential-must-not-appear-in-snapshot" not in snapshot
    saved = list(pytester.path.rglob("worker-timeout.log"))
    assert len(saved) == 1
    assert saved[0].read_text() == snapshot
    assert saved[0].parent.name == "logs"
    assert (saved[0].parent.parent / "cleanup-finished").exists()


def test_worker_diagnostic_failure_does_not_replace_original_timeout(tmp_path, monkeypatch):
    from tests.e2e import worker_timeout_diagnostics

    def diagnostic_failure(*args):
        raise OSError("sensitive exception detail")  # noqa: TRY003

    monkeypatch.setattr(worker_timeout_diagnostics.sys, "_current_frames", diagnostic_failure)
    request = SimpleNamespace(node=SimpleNamespace(add_report_section=diagnostic_failure))
    unwritable = tmp_path / "file"
    unwritable.touch()
    timeout = TimeoutError()
    with pytest.raises(TimeoutError) as raised:
        try:
            raise timeout
        except TimeoutError:
            worker_timeout_diagnostics.record_worker_timeout(request, unwritable)
            raise
    assert raised.value is timeout


@pytest.mark.parametrize(
    ("outcome", "enabled", "writable"),
    [("failed", True, True), ("passed", True, True), ("failed", False, True), ("failed", True, False)],
    ids=["failure-retained", "success-not-copied", "disabled-not-copied", "copy-error-keeps-failure"],
)
def test_seekdb_failure_logs_survive_fixture_cleanup(pytester, monkeypatch, outcome, enabled, writable):
    scripts = Path(__file__).resolve().parents[1] / ".github" / "scripts"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, (str(scripts), os.environ.get("PYTHONPATH")))))
    monkeypatch.setenv("RUNNER_TEMP", str(pytester.path / "runner-temp"))
    monkeypatch.setenv("POWERCONTEXT_TEST_MIGRATION_SEEKDB", "1" if enabled else "0")
    destination = pytester.path / "retained-native"
    monkeypatch.setenv("POWERCONTEXT_TEST_SEEKDB_DIAGNOSTICS", str(destination))
    if not writable:
        destination.touch()
    pytester.makeconftest(
        """
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import pytest

        @pytest.fixture
        def short_tmp_path():
            with TemporaryDirectory(prefix="pc-") as directory:
                path = Path(directory)
                Path("original-directory").write_text(directory)
                yield path
        """
    )
    pytester.makepyfile(
        f"""
        def test_native_failure(short_tmp_path):
            logs = short_tmp_path / "seekdb" / "log"
            logs.mkdir(parents=True)
            (logs / "seekdb.log").write_bytes(b"current native diagnostic\\n")
            (logs / "seekdb.log.202611210001").write_bytes(b"original allocator diagnostic\\n")
            (short_tmp_path / "database-data").write_bytes(b"do not collect database data")
            assert {outcome == "passed"}, "controlled native failure"
        """
    )
    result = pytester.runpytest_subprocess("-p", "pytest_ci_diagnostics", "-q")
    assert result.ret == (pytest.ExitCode.OK if outcome == "passed" else pytest.ExitCode.TESTS_FAILED)
    if outcome == "failed":
        result.stdout.fnmatch_lines(["*controlled native failure*"])
    original = Path((pytester.path / "original-directory").read_text())
    assert not original.exists(), "Diagnostic preservation must not prevent the fixture's normal cleanup"
    retained = sorted(destination.rglob("*")) if destination.is_dir() else []
    files = {path.name: path.read_bytes() for path in retained if path.is_file()}
    if outcome == "failed" and enabled and writable:
        assert files == {
            "seekdb.log": b"current native diagnostic\n",
            "seekdb.log.202611210001": b"original allocator diagnostic\n",
        }
    else:
        assert files == {}
