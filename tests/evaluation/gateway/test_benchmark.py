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
"""Opt-in production-listener smoke test; no real model service required."""

from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import httpx
import psutil
import pytest

from tests.e2e.gateway_process_fixture import PROVIDER_KEY
from tests.evaluation.gateway import benchmark
from tests.evaluation.gateway.benchmark import BenchmarkError, check
from tests.evaluation.gateway.compare import load_result


def run_smoke_process(command: list[str], *, timeout: float) -> None:
    process = subprocess.Popen(command, start_new_session=True)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        # The fixture starts Core and Gateway in separate sessions. Killing only
        # the benchmark interpreter leaves both servers orphaned.
        stop_smoke_process_tree(process)
        raise
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command)


def stop_smoke_process_tree(process: subprocess.Popen[bytes]) -> None:
    try:
        descendants = psutil.Process(process.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        descendants = []
    if os.name == "posix":
        groups = {process.pid}
        for child in descendants:
            with suppress(ProcessLookupError):
                if child.pid == os.getpgid(child.pid):
                    groups.add(child.pid)
        for group in groups:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(group, signal.SIGTERM)
    for child in descendants:
        with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            child.terminate()
    with suppress(ProcessLookupError):
        process.terminate()
    _, alive = psutil.wait_procs(descendants, timeout=5)
    for child in alive:
        with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            child.kill()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    psutil.wait_procs(alive, timeout=5)


@pytest.mark.skipif(os.name != "posix", reason="separate-session child process regression requires POSIX")
def test_smoke_timeout_reaps_detached_fixture_servers(tmp_path: Path) -> None:
    pid_file = tmp_path / "server.pid"
    server = "import time; time.sleep(60)"
    parent = (
        "import pathlib, subprocess, sys, time; "
        f"child = subprocess.Popen([sys.executable, '-c', {server!r}], start_new_session=True); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid)); "
        "time.sleep(60)"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_smoke_process([sys.executable, "-c", parent], timeout=1)
    assert pid_file.exists(), "the detached fixture server was not started"
    pid = int(pid_file.read_text())
    try:
        assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    finally:
        if psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
            psutil.Process(pid).kill()


def test_smoke_process_reports_nonzero_exit() -> None:
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_smoke_process([sys.executable, "-c", "raise SystemExit(7)"], timeout=5)
    assert error.value.returncode == 7


@pytest.mark.parametrize(
    ("coverage", "budget", "expected"),
    [
        ("incomplete", None, "pending"),
        ("complete", False, "failed"),
        ("complete", True, "complete"),
    ],
)
def test_formal_budget_failure_is_reported_as_failure(coverage: str, budget: bool | None, expected: str) -> None:
    assert benchmark.acceptance_status(coverage, budget) == expected


def test_asyncio_debug_mode_uses_effective_core_value() -> None:
    async def exercise(core_debug: bool, runner_debug: bool) -> None:
        async def respond(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"debug": core_debug})

        async with httpx.AsyncClient(base_url="http://core.test", transport=httpx.MockTransport(respond)) as client:
            asyncio.get_running_loop().set_debug(runner_debug)
            if core_debug == runner_debug:
                assert await benchmark.asyncio_debug_settings(client) == {
                    "benchmark": runner_debug,
                    "core": core_debug,
                }
            else:
                with pytest.raises(BenchmarkError, match="debug modes differ"):
                    await benchmark.asyncio_debug_settings(client)

    asyncio.run(exercise(False, False))
    asyncio.run(exercise(True, True))
    asyncio.run(exercise(True, False))


@pytest.mark.parametrize("phase", ["before_send", "before_release"])
@pytest.mark.parametrize(
    "invalid",
    [
        {"schema": "other"},
        {"phase": "other"},
        {"coverage": {"complete": False}},
        {"binding": ""},
        {"valid_until": "not-a-date"},
        {"valid_until": "2000-01-01T00:00:00Z"},
    ],
)
def test_direct_arm_refuses_incomplete_or_expired_core_approval(phase: str, invalid: dict[str, object]) -> None:
    # A mislabeled or stale allow must not make the direct arm a less strict baseline.
    verdict = {
        "schema": "powercontext.context-check.v1",
        "phase": phase,
        "decision": "allow",
        "coverage": {"complete": True},
        "binding": "signed-binding",
        "valid_until": "2999-01-01T00:00:00Z",
    } | invalid

    async def exercise() -> None:
        async with httpx.AsyncClient(
            base_url="http://core.test",
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=verdict)),
        ) as client:
            with pytest.raises(BenchmarkError):
                await check(client, "scope", phase, b"{}", "signed-binding")

    asyncio.run(exercise())


def test_direct_arm_never_sends_to_a_target_core_did_not_approve() -> None:
    sent: list[str] = []
    checked: list[str | None] = []
    verdict = {
        "schema": "powercontext.context-check.v1",
        "phase": "before_send",
        "decision": "allow",
        "coverage": {"complete": True},
        "binding": "signed-binding",
        "valid_until": "2999-01-01T00:00:00Z",
        "target_endpoint": "http://other.test/v1/chat/completions",
        "target_protocol": "openai-chat",
    }

    def core_response(request: httpx.Request) -> httpx.Response:
        checked.append(request.headers.get("x-powercontext-resolve-target"))
        return httpx.Response(200, json=verdict)

    def upstream_response(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, content=b"{}")

    async def exercise() -> None:
        async with (
            httpx.AsyncClient(base_url="http://core.test", transport=httpx.MockTransport(core_response)) as core,
            httpx.AsyncClient() as gateway,
            httpx.AsyncClient(
                base_url="http://provider.test", transport=httpx.MockTransport(upstream_response)
            ) as upstream,
        ):
            with pytest.raises(BenchmarkError, match="Core-approved target does not match"):
                await benchmark.call("direct", core, gateway, upstream, "scope", b"{}", b"{}", b"{}")

    asyncio.run(exercise())
    assert checked == ["true"]
    assert sent == []


def test_forbidden_input_probe_runs_the_direct_admission_path() -> None:
    provider_requests: list[httpx.Request] = []
    core_requests: list[dict[str, Any]] = []

    def core_response(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        core_requests.append(body)
        return httpx.Response(200, json={"decision": "block", "reason_codes": ["forbidden_content"]})

    def provider_response(request: httpx.Request) -> httpx.Response:
        provider_requests.append(request)
        return httpx.Response(200, content=b"{}")

    async def exercise() -> None:
        async with (
            httpx.AsyncClient(base_url="http://core.test", transport=httpx.MockTransport(core_response)) as core,
            httpx.AsyncClient() as gateway,
            httpx.AsyncClient(
                base_url="http://provider.test", transport=httpx.MockTransport(provider_response)
            ) as upstream,
        ):
            probe = type("Probe", (), {"received_count": 0})()
            await benchmark.verify_direct_input_rejection(
                core,
                gateway,
                upstream,
                probe,
                "scope",
                b'{"content":"synthetic-forbidden-value"}',
                b'{"content":"synthetic-forbidden-value"}',
                b"{}",
            )

    asyncio.run(exercise())
    assert len(core_requests) == 1
    assert "synthetic-forbidden-value" in core_requests[0]["payload"]["body"]
    assert provider_requests == []


@pytest.mark.parametrize("arm", ["direct", "gateway"])
def test_sample_deadline_covers_the_complete_arm(arm: str) -> None:
    async def delayed(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(200, content=b"{}")

    async def exercise() -> None:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(delayed)) as client,
            httpx.AsyncClient(base_url="http://provider.test", transport=httpx.MockTransport(delayed)) as upstream,
        ):
            with pytest.raises(BenchmarkError) as error:
                await benchmark.call(arm, client, client, upstream, "scope", b"{}", b"{}", b"{}", 0.005)
            assert error.value.outcome == "timeout"

    asyncio.run(exercise())


def test_sample_deadline_is_shared_across_all_stages(monkeypatch: pytest.MonkeyPatch) -> None:
    async def staged(*args: Any, **kwargs: Any) -> tuple[int, None, None, None, None]:
        for _ in range(3):
            await asyncio.sleep(0.02)
        return 200, None, None, None, None

    async def exercise() -> None:
        monkeypatch.setattr(benchmark, "_call", staged)
        async with (
            httpx.AsyncClient() as client,
            httpx.AsyncClient() as upstream,
        ):
            with pytest.raises(BenchmarkError, match="end-to-end deadline"):
                await benchmark.call("direct", client, client, upstream, "scope", b"{}", b"{}", b"{}", 0.04)

    asyncio.run(exercise())


@pytest.mark.skipif(os.name != "posix", reason="SIGTERM process lifecycle regression requires POSIX")
def test_sigterm_reaps_real_benchmark_fixture(tmp_path: Path) -> None:
    binary = os.environ.get("PC_GATEWAY_BINARY")
    if not binary:
        pytest.skip("Set PC_GATEWAY_BINARY to exercise real Core/Gateway SIGTERM cleanup")
    output = tmp_path / "sigterm"
    gateway_binary = Path(binary).resolve()
    process = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).with_name("benchmark.py")),
            "--gateway-binary",
            str(gateway_binary),
            "--output",
            str(output),
            "--sizes",
            "S",
            "--warmup",
            "1",
            "--samples",
            "100",
            "--rounds",
            "2",
        ],
        start_new_session=True,
    )
    servers: dict[str, psutil.Process] = {}
    try:
        # Samples are archived only after the real Gateway preflight has served a request.
        deadline = time.monotonic() + 45
        while not (output / "samples.jsonl").is_file():
            assert process.poll() is None, "benchmark exited before writing samples"
            assert time.monotonic() < deadline, "benchmark did not write samples"
            time.sleep(0.05)
        for child in psutil.Process(process.pid).children():
            with suppress(psutil.NoSuchProcess):
                command = child.cmdline()
                if len(command) > 1 and Path(command[1]).name == "gateway_core_process.py":
                    servers["Core"] = child
                if command and Path(command[0]) == gateway_binary:
                    servers["Gateway"] = child
        assert servers.keys() == {"Core", "Gateway"}
        assert all(child.is_running() and child.status() != psutil.STATUS_ZOMBIE for child in servers.values())
        workspace = output / "fixture-S" / "core-workspace"
        assert workspace.is_dir()
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=15) == 128 + signal.SIGTERM
        assert not workspace.exists()
        for name, child in servers.items():
            assert not child.is_running(), f"{name} process {child.pid} was not reaped"
    finally:
        if process.poll() is None:
            stop_smoke_process_tree(process)
        for child in servers.values():
            with suppress(psutil.NoSuchProcess):
                child.kill()


@pytest.mark.skipif(os.name != "posix", reason="SIGTERM process lifecycle regression requires POSIX")
def test_sigterm_cancels_cli_evaluation_for_fixture_teardown(tmp_path: Path) -> None:
    marker = tmp_path / "teardown-ran"
    started = tmp_path / "started"
    code = f"""
import asyncio, sys
from pathlib import Path
from tests.evaluation.gateway import benchmark
marker = Path({str(marker)!r})
started = Path({str(started)!r})
async def evaluate(*args):
    started.write_text('started')
    try:
        await asyncio.sleep(60)
    finally:
        marker.write_text('done')
benchmark.evaluate = evaluate
sys.argv = ['benchmark', '--gateway-binary', sys.executable, '--output', str(marker.parent / 'out')]
benchmark.main()
"""
    process = subprocess.Popen([sys.executable, "-c", code, str(marker)])
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not started.exists():
            if process.poll() is not None:
                break
            time.sleep(0.01)
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=5) == 143
        assert marker.read_text() == "done"
    finally:
        if process.poll() is None:
            process.kill()


def test_denial_probe_requires_the_body_free_forbidden_content_envelope() -> None:
    valid = httpx.Response(403, json={"decision": "block", "reason_codes": ["forbidden_content"]})
    benchmark.require_body_free_block(valid)

    escaped_content = httpx.Response(
        403, content=b'{"decision":"block","reason_codes":["forbidden_content","synthetic\\u002dforbidden-value"]}'
    )
    with pytest.raises(BenchmarkError, match="body-free forbidden-content envelope"):
        benchmark.require_body_free_block(escaped_content)

    extra_provider_body = httpx.Response(
        403,
        json={
            "decision": "block",
            "reason_codes": ["forbidden_content"],
            "choices": [{"message": {"content": "synthetic-forbidden-value"}}],
        },
    )
    with pytest.raises(BenchmarkError, match="body-free forbidden-content envelope"):
        benchmark.require_body_free_block(extra_provider_body)


def test_manifest_preserves_virtual_environment_interpreter_symlink(tmp_path: Path) -> None:
    interpreter = tmp_path / "python"
    try:
        interpreter.symlink_to(Path(sys.executable))
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symbolic links unavailable: {error}")

    assert benchmark.recorded_interpreter_path(interpreter) == str(interpreter.absolute())
    assert benchmark.recorded_interpreter_path(interpreter) != str(interpreter.resolve())


def test_process_limits_record_inherited_os_limits() -> None:
    recorded = benchmark.process_limits()
    assert recorded["status"] in ("recorded", "unavailable")
    if recorded["status"] == "recorded":
        assert "nofile" in recorded["limits"]
        assert set(recorded["limits"]["nofile"]) == {"soft", "hard"}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("release_ms", {"p50": 1.0, "p95": 1.0, "p99": 1.0}),
        ("completed_per_second", 10000.0),
        ("delta_p99_ms", -100.0),
        ("qualified", True),
        ("pass_budget", True),
    ],
)
def test_comparison_rejects_rewritten_summary_with_unchanged_samples(tmp_path: Path, field: str, value: object) -> None:
    archive = b"".join(
        (json.dumps(vars(benchmark.Sample("S", 1, 0, arm, False, 3.0, "ok", 2.0, release, 3.0))) + "\n").encode()
        for arm, release in (("direct", 2.0), ("gateway", 3.0))
    )
    (tmp_path / "samples.jsonl").write_bytes(archive)
    direct = benchmark.summarize([benchmark.Sample("S", 1, 0, "direct", False, 3.0, "ok", 2.0, 2.0, 3.0)], 1.0)
    gateway = benchmark.summarize([benchmark.Sample("S", 1, 0, "gateway", False, 3.0, "ok", 2.0, 3.0, 3.0)], 1.0)
    for stats in (direct, gateway):
        stats.update(warmup_attempted=0, warmup_outcomes={})
    result: dict[str, Any] = {
        "sample_file": {"name": "samples.jsonl", "records": 2, "sha256": hashlib.sha256(archive).hexdigest()},
        "config": {"samples": 1, "warmup": 0, "rounds": 1},
        "environment": {
            "gateway": {"dirty": False},
            "core": {"dirty": False},
            "gateway_build_profile": "release",
            "formal_eligible": True,
        },
        "groups": [
            {
                "size": "S",
                "concurrency": 1,
                "budget_delta_p99_ms": 20.0,
                "budget_throughput_ratio": 0.9,
                "rounds": [
                    {
                        "order": ["direct", "gateway"],
                        "arms": {"direct": direct, "gateway": gateway},
                        "delta_p99_ms": 1.0,
                        "throughput_ratio": 1.0,
                        "full_workload": False,
                        "qualified": False,
                        "pass_budget": False,
                    }
                ],
                "pass_budget": False,
            }
        ],
        "basic_coverage": "incomplete",
        "basic_budget_pass": None,
        "g8a_acceptance": "pending",
    }
    if field in ("release_ms", "completed_per_second"):
        result["groups"][0]["rounds"][0]["arms"]["gateway"][field] = value
    else:
        cast("dict[str, Any]", result["groups"][0]["rounds"][0])[field] = value
    path = tmp_path / "result.json"
    path.write_text(json.dumps(result), encoding="utf-8")
    with pytest.raises(ValueError, match="sample archive mismatch"):
        load_result(path)


def test_local_gateway_benchmark_exercises_both_strict_arms(tmp_path: Path) -> None:
    binary = os.environ.get("PC_GATEWAY_BINARY")
    if not binary:
        pytest.skip("Set PC_GATEWAY_BINARY to a built Rust pc-gateway binary for the local smoke test")
    output = tmp_path / "smoke"
    script = Path(__file__).with_name("benchmark.py")
    run_smoke_process(
        [
            sys.executable,
            str(script),
            "--gateway-binary",
            binary,
            "--output",
            str(output),
            "--samples",
            "2",
            "--warmup",
            "1",
            "--rounds",
            "1",
        ],
        timeout=90,
    )
    result = json.loads((output / "result.json").read_text(encoding="utf-8"))
    assert {(group["size"], group["concurrency"]) for group in result["groups"]} == {
        ("S", 1),
        ("S", 8),
        ("L", 1),
        ("L", 4),
    }
    assert result["basic_budget_pass"] is None
    assert result["g8a_acceptance"] == "pending"
    assert result["environment"]["formal_eligible"] == (
        not result["environment"]["gateway"]["dirty"]
        and not result["environment"]["core"]["dirty"]
        and result["environment"]["gateway_build_profile"] == "release"
    )
    assert result["environment"]["fixture"] == "shared_2466_gateway_process_fixture"
    core_script = Path(__file__).resolve().parents[2] / "e2e" / "gateway_core_process.py"
    assert result["environment"]["core_process_sha256"] == hashlib.sha256(core_script.read_bytes()).hexdigest()
    assert result["environment"]["target_binding"] == "required"
    for group in result["groups"]:
        assert group["negative_checks"] == {"before_send_zero_send": True, "before_release_zero_content": True}
        round_ = group["rounds"][0]
        assert not round_["qualified"]
        assert not round_["pass_budget"]
        assert all(round_["arms"][arm]["completed"] == 2 for arm in ("direct", "gateway"))
    samples = output / "samples.jsonl"
    assert len(samples.read_text(encoding="utf-8").splitlines()) == 24
    assert result["environment"]["process_limits"]["status"] in ("recorded", "unavailable")
    assert result["sample_file"] == {
        "name": "samples.jsonl",
        "records": 24,
        "sha256": hashlib.sha256(samples.read_bytes()).hexdigest(),
    }
    report = (output / "report.md").read_text(encoding="utf-8")
    assert "not evaluated (smoke)" in report
    assert "release P50/P95/P99" in report
    assert "completed throughput" in report and "requests/s" in report
    assert "sampled peak RSS" in report
    assert result["sample_file"]["sha256"] in report


def test_preflight_rejects_shortened_gateway_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = os.environ.get("PC_GATEWAY_BINARY")
    if not binary:
        pytest.skip("Set PC_GATEWAY_BINARY to exercise the real provider preflight")

    actual_call = benchmark.call

    async def shorten_gateway(
        arm: str,
        core: httpx.AsyncClient,
        gateway: httpx.AsyncClient,
        upstream: httpx.AsyncClient,
        scope: str,
        request: bytes,
        rendered: bytes | None,
        response: bytes,
    ) -> tuple[int, float | None, float | None, float | None, float | None]:
        if arm == "gateway":
            shortened = json.loads(request)
            shortened["messages"][0]["content"] = shortened["messages"][0]["content"][:4000]
            result = await upstream.post(
                "/v1/chat/completions", json=shortened, headers={"authorization": f"Bearer {PROVIDER_KEY}"}
            )
            assert result.status_code == 200
            return 200, 1.0, 1.0, 1.0, None
        return await actual_call(arm, core, gateway, upstream, scope, request, rendered, response)

    monkeypatch.setattr(benchmark, "call", shorten_gateway)
    args = argparse.Namespace(
        gateway_binary=Path(binary),
        gateway_source=benchmark.ROOT,
        core_source=benchmark.ROOT,
        core_python=Path(sys.executable),
        warmup=1,
        samples=2,
        rounds=1,
        timeout=30.0,
        sizes=["S"],
    )
    with pytest.raises(BenchmarkError, match="Gateway preflight did not deliver the registered request"):
        asyncio.run(benchmark.evaluate(args, tmp_path))


def test_measured_arm_keeps_failures_and_seeks_completed_samples(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    async def fake_call(*_args: object) -> tuple[int, float, float, float, None]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise benchmark.BenchmarkError("denied", outcome="before_send_block")
        return 200, 1.0, 2.0, 3.0, None

    monkeypatch.setattr(benchmark, "call", fake_call)

    async def exercise() -> list[benchmark.Sample]:
        async with httpx.AsyncClient() as client:
            samples, _, _ = await benchmark.batch(
                "direct",
                "S",
                1,
                0,
                2,
                False,
                client,
                client,
                client,
                "scope",
                b"{}",
                b"{}",
                b"{}",
                (psutil.Process(os.getpid()),),
            )
            return samples

    samples = asyncio.run(exercise())
    assert [sample.status for sample in samples] == ["before_send_block", "ok", "ok"]


def test_measured_arm_stops_after_bounded_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    async def deny(*_args: object) -> tuple[int, float, float, float, None]:
        raise benchmark.BenchmarkError("denied", outcome="before_send_block")

    monkeypatch.setattr(benchmark, "call", deny)

    async def exercise() -> list[benchmark.Sample]:
        async with httpx.AsyncClient() as client:
            samples, _, _ = await benchmark.batch(
                "direct",
                "S",
                1,
                0,
                2,
                False,
                client,
                client,
                client,
                "scope",
                b"{}",
                b"{}",
                b"{}",
                (psutil.Process(os.getpid()),),
            )
            return samples

    samples = asyncio.run(exercise())
    assert len(samples) == 4
    assert all(sample.status == "before_send_block" for sample in samples)


def test_batch_throughput_window_excludes_monitor_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep

    async def delay_monitor(seconds: float) -> None:
        await real_sleep(0.05 if seconds == 0.01 else seconds)

    async def fast_call(*_args: object) -> tuple[int, float, float, float, None]:
        await asyncio.sleep(0.001)
        return 200, 1.0, 1.0, 1.0, None

    monkeypatch.setattr(benchmark.asyncio, "sleep", delay_monitor)
    monkeypatch.setattr(benchmark, "call", fast_call)

    async def exercise() -> tuple[float, float]:
        async with httpx.AsyncClient() as client:
            started = asyncio.get_running_loop().time()
            _, seconds, _ = await benchmark.batch(
                "direct",
                "S",
                1,
                0,
                1,
                False,
                client,
                client,
                client,
                "scope",
                b"{}",
                b"{}",
                b"{}",
                (psutil.Process(os.getpid()),),
            )
            return seconds, asyncio.get_running_loop().time() - started

    seconds, total = asyncio.run(exercise())
    assert total - seconds >= 0.025


def assert_missing_digest(invocation: list[str]) -> None:
    failure = subprocess.run(invocation, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "missing shared fixture provenance" in failure.stderr
    assert "environment.core_process_sha256" in failure.stderr
    assert "rerun both targets with the same runner" in failure.stderr


def test_comparison_refuses_different_workloads_and_reports_separate_deltas(tmp_path: Path) -> None:
    template: dict[str, Any] = {
        "schema": "powercontext.gateway-benchmark.v1",
        "environment": {
            "platform": "local",
            "logical_cpus": 8,
            "memory_bytes": 1024,
            "process_limits": {"status": "recorded", "limits": {"nofile": {"soft": 1024, "hard": 1024}}},
            "protocol": "openai-chat",
            "deployment": "loopback TCP",
            "provider_delay_ms": 20,
            "fixture": "shared_2466_gateway_process_fixture",
            "target_binding": "required",
            "asyncio_debug": {"benchmark": False, "core": False},
            "runner_sha256": "runner-hash",
            "fixture_contract_sha256": "fixture-contract-hash",
            "process_fixture_sha256": "process-fixture-hash",
            "core_process_sha256": "core-process-hash",
            "gateway": {"commit": "before", "dirty": False},
            "core": {"commit": "before", "dirty": False},
            "gateway_build_profile": "release",
            "formal_eligible": True,
        },
        "config": {"samples": 2000, "warmup": 200, "rounds": 3},
        "groups": [
            {
                "size": "S",
                "concurrency": 1,
                "input_bytes": 8192,
                "output_bytes": 8192,
                "budget_delta_p99_ms": 20.0,
                "budget_throughput_ratio": 0.9,
                "negative_checks": {"before_send_zero_send": True, "before_release_zero_content": True},
                "rounds": [
                    {
                        "qualified": True,
                        "order": ["direct", "gateway"],
                        "delta_p99_ms": 12.0,
                        "arms": {
                            "direct": {
                                "attempted": 2000,
                                "completed": 2000,
                                "warmup_attempted": 200,
                                "warmup_outcomes": {"ok": 200},
                                "outcomes": {"ok": 2000},
                            },
                            "gateway": {
                                "attempted": 2000,
                                "completed": 2000,
                                "warmup_attempted": 200,
                                "warmup_outcomes": {"ok": 200},
                                "outcomes": {"ok": 2000},
                                "release_ms": {"p99": 35.0},
                            },
                        },
                    }
                ]
                * 3,
            }
        ],
    }
    template["groups"][0]["rounds"] = [copy.deepcopy(template["groups"][0]["rounds"][0]) for _ in range(3)]
    for index, round_ in enumerate(template["groups"][0]["rounds"]):
        round_["order"] = ["direct", "gateway"] if index % 2 == 0 else ["gateway", "direct"]
    before_dir, after_dir = tmp_path / "before", tmp_path / "after"
    before_dir.mkdir()
    after_dir.mkdir()

    def archive_for(result: dict[str, Any], gateway_release: float) -> bytes:
        lines = []
        for index, round_ in enumerate(result["groups"][0]["rounds"]):
            for arm, release in (("direct", 23.0), ("gateway", gateway_release)):
                for warmup, count in ((True, 200), (False, 2000)):
                    samples = [
                        benchmark.Sample("S", 1, index, arm, warmup, release + 1, "ok", 1.0, release, release + 1)
                    ] * count
                    lines.extend(json.dumps(vars(sample)) + "\n" for sample in samples)
                    if not warmup:
                        stats = benchmark.summarize(samples, 60.0)
                        stats.update(warmup_attempted=200, warmup_outcomes={"ok": 200})
                        round_["arms"][arm] = stats
            round_["delta_p99_ms"] = gateway_release - 23.0
            round_["throughput_ratio"] = 1.0
            round_["full_workload"] = True
            round_["pass_budget"] = True
        result["groups"][0]["pass_budget"] = True
        result["basic_coverage"] = "incomplete"
        result["basic_budget_pass"] = None
        result["g8a_acceptance"] = "pending"
        return "".join(lines).encode()

    archived = archive_for(template, 35.0)
    template["sample_file"] = {
        "name": "samples.jsonl",
        "records": 13200,
        "sha256": hashlib.sha256(archived).hexdigest(),
    }
    for directory in (before_dir, after_dir):
        (directory / "samples.jsonl").write_bytes(archived)
    before = before_dir / "result.json"
    after = after_dir / "result.json"
    output = tmp_path / "comparison.json"
    before.write_text(json.dumps(template), encoding="utf-8")
    candidate = json.loads(json.dumps(template))
    candidate["environment"]["gateway"]["commit"] = "after"
    candidate["environment"]["core"]["commit"] = "after"
    after_archive = archive_for(candidate, 38.0)
    (after_dir / "samples.jsonl").write_bytes(after_archive)
    candidate["sample_file"]["sha256"] = hashlib.sha256(after_archive).hexdigest()
    after.write_text(json.dumps(candidate), encoding="utf-8")
    cmd = [
        sys.executable,
        str(Path(__file__).with_name("compare.py")),
        str(before),
        str(after),
        "--output",
        str(output),
    ]
    subprocess.run(cmd, check=True)
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["security_semantics_equivalent"] == "unknown"
    assert result["g8a_acceptance"] == "pending"
    assert result["basic_coverage"] == "incomplete"
    assert result["groups"][0]["change_in_delta_p99_ms"] == 3.0
    changed_script = copy.deepcopy(candidate)
    changed_script["environment"]["core_process_sha256"] = "different-core-process-hash"
    after.write_text(json.dumps(changed_script), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "different measurement environment: core_process_sha256" in failure.stderr
    del changed_script["environment"]["core_process_sha256"]
    after.write_text(json.dumps(changed_script), encoding="utf-8")

    assert_missing_digest(cmd)
    assert_missing_digest([*cmd[:2], str(after), str(before), *cmd[4:]])
    mismatched_target_binding = copy.deepcopy(candidate)
    mismatched_target_binding["environment"]["target_binding"] = "compatible"
    after.write_text(json.dumps(mismatched_target_binding), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "must use required Core target binding" in failure.stderr
    after.write_text(json.dumps(candidate), encoding="utf-8")
    mismatched_debug_mode = copy.deepcopy(candidate)
    mismatched_debug_mode["environment"]["asyncio_debug"] = {"benchmark": True, "core": True}
    after.write_text(json.dumps(mismatched_debug_mode), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "different measurement environment: asyncio_debug" in failure.stderr
    mismatched_debug_mode["environment"]["asyncio_debug"] = {"benchmark": True, "core": False}
    after.write_text(json.dumps(mismatched_debug_mode), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "inconsistent benchmark/Core asyncio debug modes" in failure.stderr
    after.write_text(json.dumps(candidate), encoding="utf-8")
    template["g8a_acceptance"] = "complete"
    candidate["g8a_acceptance"] = "failed"
    before.write_text(json.dumps(template), encoding="utf-8")
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "sample archive mismatch: overall verdict" in failure.stderr
    template["g8a_acceptance"] = "pending"
    candidate["g8a_acceptance"] = "pending"
    before.write_text(json.dumps(template), encoding="utf-8")
    # Even a self-consistent manifest must not make unrelated or misclassified raw samples valid.
    wrong_archive = after_archive.replace(b'"status": "ok"', b'"status": "timeout"', 1)
    (after_dir / "samples.jsonl").write_bytes(wrong_archive)
    candidate["sample_file"]["sha256"] = hashlib.sha256(wrong_archive).hexdigest()
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "sample archive mismatch: summary" in failure.stderr
    assert "Traceback" not in failure.stderr
    (after_dir / "samples.jsonl").write_bytes(after_archive)
    candidate["sample_file"]["sha256"] = hashlib.sha256(after_archive).hexdigest()
    missing_limits = candidate["environment"].pop("process_limits")
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "missing measured process limits" in failure.stderr
    candidate["environment"]["process_limits"] = missing_limits
    candidate["environment"]["process_limits"]["limits"]["nofile"]["soft"] = 512
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "different measurement environment: process_limits" in failure.stderr
    candidate["environment"]["process_limits"]["limits"]["nofile"]["soft"] = 1024
    candidate["config"]["samples"] = 100
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "sample archive mismatch: round verdict" in failure.stderr
    candidate["config"]["samples"] = 2000
    candidate["groups"][0]["negative_checks"]["before_release_zero_content"] = False
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "required input/output gate probes missing" in failure.stderr
    candidate["groups"][0]["negative_checks"]["before_release_zero_content"] = True
    # A pair of truncated result files must not masquerade as the registered three-round run.
    candidate["groups"][0]["rounds"] = candidate["groups"][0]["rounds"][:2]
    truncated_before = json.loads(before.read_text(encoding="utf-8"))
    truncated_before["groups"][0]["rounds"] = truncated_before["groups"][0]["rounds"][:2]
    short_archive = b"".join(line for line in archived.splitlines(keepends=True) if b'"round": 2' not in line)
    for directory, contents in (
        (before_dir, short_archive),
        (after_dir, b"".join(line for line in after_archive.splitlines(keepends=True) if b'"round": 2' not in line)),
    ):
        (directory / "samples.jsonl").write_bytes(contents)
    for result_file in (truncated_before, candidate):
        result_file["sample_file"]["records"] = 8800
    truncated_before["sample_file"]["sha256"] = hashlib.sha256((before_dir / "samples.jsonl").read_bytes()).hexdigest()
    candidate["sample_file"]["sha256"] = hashlib.sha256((after_dir / "samples.jsonl").read_bytes()).hexdigest()
    before.write_text(json.dumps(truncated_before), encoding="utf-8")
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "missing rounds" in failure.stderr
    (before_dir / "samples.jsonl").write_bytes(archived)
    (after_dir / "samples.jsonl").write_bytes(after_archive)
    before.write_text(json.dumps(template), encoding="utf-8")
    candidate["sample_file"]["records"] = 13200
    candidate["sample_file"]["sha256"] = hashlib.sha256(after_archive).hexdigest()
    candidate["groups"][0]["rounds"] = copy.deepcopy(template["groups"][0]["rounds"])
    archive_for(candidate, 38.0)
    candidate["groups"][0]["rounds"][1]["order"] = ["direct", "gateway"]
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "different arm order" in failure.stderr
    candidate["groups"][0]["rounds"][1]["order"] = ["gateway", "direct"]
    candidate["groups"][0]["rounds"][0]["arms"]["direct"]["completed"] = 1999
    candidate["groups"][0]["rounds"][0]["arms"]["direct"]["outcomes"] = {"ok": 1999, "timeout": 1}
    timeout_archive = after_archive.replace(
        b'"warmup": false, "status": "ok"', b'"warmup": false, "status": "timeout"', 1
    )
    (after_dir / "samples.jsonl").write_bytes(timeout_archive)
    candidate["sample_file"]["sha256"] = hashlib.sha256(timeout_archive).hexdigest()
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "sample archive mismatch" in failure.stderr


def test_comparison_rejects_tampered_raw_samples(tmp_path: Path) -> None:
    source = tmp_path / "before"
    target = tmp_path / "after"
    source.mkdir()
    target.mkdir()
    archive = b""
    for directory in (source, target):
        (directory / "samples.jsonl").write_bytes(archive)
    base = {
        "schema": "powercontext.gateway-benchmark.v1",
        "environment": {
            "gateway": {"commit": "before", "dirty": False},
            "core": {"commit": "before", "dirty": False},
            "gateway_build_profile": "release",
            "formal_eligible": True,
        },
        "sample_file": {"name": "samples.jsonl", "records": 0, "sha256": hashlib.sha256(archive).hexdigest()},
        "config": {"samples": 2000, "warmup": 200, "rounds": 3},
        "groups": [],
        "basic_coverage": "incomplete",
        "basic_budget_pass": None,
        "g8a_acceptance": "pending",
    }
    (source / "result.json").write_text(json.dumps(base), encoding="utf-8")
    base["environment"]["gateway"]["commit"] = "after"
    base["environment"]["core"]["commit"] = "after"
    (target / "result.json").write_text(json.dumps(base), encoding="utf-8")
    (target / "samples.jsonl").write_bytes(b"[]\n")
    command = [
        sys.executable,
        str(Path(__file__).with_name("compare.py")),
        str(source / "result.json"),
        str(target / "result.json"),
        "--output",
        str(tmp_path / "comparison.json"),
    ]
    failed = subprocess.run(command, capture_output=True, text=True, check=False)
    assert failed.returncode != 0
    assert "sample archive mismatch" in failed.stderr


def test_comparison_refuses_invalid_sample_timing_without_traceback(tmp_path: Path) -> None:
    archive = (
        json.dumps({
            "size": "S",
            "concurrency": 1,
            "round": 0,
            "arm": "direct",
            "warmup": False,
            "status": "ok",
            "elapsed_ms": "invalid",
        })
        + "\n"
    ).encode()
    (tmp_path / "samples.jsonl").write_bytes(archive)
    path = tmp_path / "result.json"
    path.write_text(
        json.dumps({
            "sample_file": {"name": "samples.jsonl", "records": 1, "sha256": hashlib.sha256(archive).hexdigest()},
            "config": {"samples": 1, "warmup": 0, "rounds": 1},
            "environment": {
                "gateway": {"dirty": False},
                "core": {"dirty": False},
                "gateway_build_profile": "release",
                "formal_eligible": True,
            },
            "groups": [
                {
                    "size": "S",
                    "concurrency": 1,
                    "rounds": [
                        {
                            "arms": {
                                "direct": {
                                    "attempted": 1,
                                    "completed": 1,
                                    "outcomes": {"ok": 1},
                                    "warmup_attempted": 0,
                                    "warmup_outcomes": {},
                                }
                            }
                        }
                    ],
                }
            ],
        }),
        encoding="utf-8",
    )
    failed = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("compare.py")),
            str(path),
            str(path),
            "--output",
            str(tmp_path / "comparison.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert failed.returncode == 2
    assert "sample archive mismatch: invalid" in failed.stderr
    assert "Traceback" not in failed.stderr


def test_audit_timing_requires_two_complete_checks_per_success(tmp_path: Path) -> None:
    log = tmp_path / "core.log"
    warmup = b'{"event":"core_context_check","status":403}\n'
    sample = benchmark.Sample("S", 1, 0, "direct", False, 1, "ok")

    def record(stamps: list[int]) -> bytes:
        return json.dumps({"event": "core_context_check", "status": 200, "audit_batches_ns": [stamps]}).encode() + b"\n"

    first = record([0, 10_000_000, 11_000_000, 13_000_000])
    second = record([1, 12_000_001, 13_000_001, 15_000_001])
    log.write_bytes(warmup + first + second)
    stats = benchmark.audit_timings(log, len(warmup), [sample])
    assert stats["execute_ms"]["p50"] == 11
    assert stats["precommit_ms"]["p99"] == 1
    assert stats["commit_to_checkin_ms"]["p95"] == 2
    assert stats["over_10ms"] == 1
    assert benchmark.audit_timings(log, 0, [sample]) == {"status": "incomplete"}
    for extra in (b"", record([1, 3, 2, 4]), record([1, 2, 3]), second + second):
        log.write_bytes(first + extra)
        assert benchmark.audit_timings(log, 0, [sample]) == {"status": "incomplete"}


def test_gateway_audit_diagnostic_excludes_warmup_and_formal_acceptance(tmp_path: Path) -> None:
    binary = os.environ.get("PC_GATEWAY_BINARY")
    if not binary:
        pytest.skip("Set PC_GATEWAY_BINARY for the local smoke test")
    output = tmp_path / "diagnostic"
    run_smoke_process(
        [
            sys.executable,
            str(Path(__file__).with_name("benchmark.py")),
            "--gateway-binary",
            binary,
            "--output",
            str(output),
            "--audit-timing",
            "--samples",
            "3",
            "--warmup",
            "1",
            "--rounds",
            "1",
            "--sizes",
            "S",
        ],
        timeout=90,
    )
    path = output / "result.json"
    result = json.loads(path.read_text(encoding="utf-8"))
    assert result["environment"]["formal_eligible"] is False
    assert result["basic_budget_pass"] is None
    for group in result["groups"]:
        for arm in ("direct", "gateway"):
            stats = group["rounds"][0]["arms"][arm]["audit_timing"]
            assert stats["status"] == "complete"
            assert stats["batches"] == 6
    assert "not evaluated (audit diagnostic)" in (output / "report.md").read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="audit timing diagnostics"):
        load_result(path)
