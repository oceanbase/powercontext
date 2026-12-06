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

import asyncio
import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import psutil
import pytest

from tests.evaluation.gateway import benchmark
from tests.evaluation.gateway.benchmark import BenchmarkError, check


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


def test_process_limits_record_inherited_os_limits() -> None:
    recorded = benchmark.process_limits()
    assert recorded["status"] in ("recorded", "unavailable")
    if recorded["status"] == "recorded":
        assert "nofile" in recorded["limits"]
        assert set(recorded["limits"]["nofile"]) == {"soft", "hard"}


def test_local_gateway_benchmark_exercises_both_strict_arms(tmp_path: Path) -> None:
    binary = os.environ.get("PC_GATEWAY_BINARY")
    if not binary:
        pytest.skip("Set PC_GATEWAY_BINARY to a built Rust pc-gateway binary for the local smoke test")
    output = tmp_path / "smoke"
    script = Path(__file__).with_name("benchmark.py")
    subprocess.run(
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
        check=True,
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
    assert not result["environment"]["formal_eligible"]
    assert result["environment"]["fixture"] == "shared_2466_gateway_process_fixture"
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


def test_comparison_refuses_different_workloads_and_reports_separate_deltas(tmp_path: Path) -> None:
    template = {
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
            "runner_sha256": "runner-hash",
            "fixture_contract_sha256": "fixture-contract-hash",
            "process_fixture_sha256": "process-fixture-hash",
            "gateway": {"commit": "before", "dirty": False},
            "core": {"commit": "before", "dirty": False},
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
    archived = b"".join(
        (
            json.dumps({"size": "S", "concurrency": 1, "round": index, "arm": arm, "warmup": warmup, "status": "ok"})
            + "\n"
        ).encode()
        for index in range(3)
        for arm in ("direct", "gateway")
        for warmup, count in ((True, 200), (False, 2000))
        for _ in range(count)
    )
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
    for round_ in candidate["groups"][0]["rounds"]:
        round_["delta_p99_ms"] = 15.0
        round_["arms"]["gateway"]["release_ms"]["p99"] = 38.0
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
    template["g8a_acceptance"] = "complete"
    candidate["g8a_acceptance"] = "failed"
    before.write_text(json.dumps(template), encoding="utf-8")
    after.write_text(json.dumps(candidate), encoding="utf-8")
    subprocess.run(cmd, check=True)
    assert json.loads(output.read_text(encoding="utf-8"))["g8a_acceptance"] == "failed"
    # Even a self-consistent manifest must not make unrelated or misclassified raw samples valid.
    wrong_archive = archived.replace(b'"status": "ok"', b'"status": "timeout"', 1)
    (after_dir / "samples.jsonl").write_bytes(wrong_archive)
    candidate["sample_file"]["sha256"] = hashlib.sha256(wrong_archive).hexdigest()
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "sample archive mismatch: summary" in failure.stderr
    assert "Traceback" not in failure.stderr
    (after_dir / "samples.jsonl").write_bytes(archived)
    candidate["sample_file"]["sha256"] = hashlib.sha256(archived).hexdigest()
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
    assert "workload, limits or sample counts differ" in failure.stderr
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
    for directory in (before_dir, after_dir):
        (directory / "samples.jsonl").write_bytes(short_archive)
    for result_file in (truncated_before, candidate):
        result_file["sample_file"]["records"] = 8800
        result_file["sample_file"]["sha256"] = hashlib.sha256(short_archive).hexdigest()
    before.write_text(json.dumps(truncated_before), encoding="utf-8")
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "missing rounds" in failure.stderr
    for directory in (before_dir, after_dir):
        (directory / "samples.jsonl").write_bytes(archived)
    before.write_text(json.dumps(template), encoding="utf-8")
    candidate["sample_file"] = copy.deepcopy(template["sample_file"])
    candidate["groups"][0]["rounds"] = copy.deepcopy(template["groups"][0]["rounds"])
    candidate["groups"][0]["rounds"][1]["order"] = ["direct", "gateway"]
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "different arm order" in failure.stderr
    candidate["groups"][0]["rounds"][1]["order"] = ["gateway", "direct"]
    candidate["groups"][0]["rounds"][0]["arms"]["direct"]["completed"] = 1999
    candidate["groups"][0]["rounds"][0]["arms"]["direct"]["outcomes"] = {"ok": 1999, "timeout": 1}
    timeout_archive = archived.replace(b'"warmup": false, "status": "ok"', b'"warmup": false, "status": "timeout"', 1)
    (after_dir / "samples.jsonl").write_bytes(timeout_archive)
    candidate["sample_file"]["sha256"] = hashlib.sha256(timeout_archive).hexdigest()
    after.write_text(json.dumps(candidate), encoding="utf-8")
    failure = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert failure.returncode != 0
    assert "failed or missing requests" in failure.stderr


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
        },
        "sample_file": {"name": "samples.jsonl", "records": 0, "sha256": hashlib.sha256(archive).hexdigest()},
        "config": {"samples": 2000, "warmup": 200, "rounds": 3},
        "groups": [],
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
