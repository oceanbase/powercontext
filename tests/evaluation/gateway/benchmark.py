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
# ruff: noqa: TRY003 - CLI failures include runtime diagnostics and local log paths.
"""Reproducible, local-only Gateway G8-A evaluation; no model calls or synthetic token claims."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psutil

# Allow `python tests/evaluation/gateway/benchmark.py ...` from a checkout root.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from tests.e2e.gateway_process_fixture import PROVIDER_KEY
from tests.evaluation.gateway.fixture_contract import fixture_arguments, load_fixture_class

ROOT = Path(__file__).resolve().parents[3]
PROFILE = "bench"
BUDGETS = {"S": (20.0, 0.90), "L": (50.0, 0.80)}
SIZES = {"S": 8 * 1024, "L": 256 * 1024}
CONCURRENCY = {"S": (1, 8), "L": (1, 4)}


class BenchmarkError(Exception):
    """The experiment cannot safely compare these two arms."""

    def __init__(self, message: str, *, outcome: str = "invalid_response") -> None:
        super().__init__(message)
        self.outcome = outcome


@dataclass
class Sample:
    size: str
    concurrency: int
    round: int
    arm: str
    warmup: bool
    elapsed_ms: float
    status: str
    first_byte_ms: float | None = None
    first_release_ms: float | None = None
    full_response_ms: float | None = None
    upstream_first_byte_ms: float | None = None


def fixture_body(size: int, prefix: bytes, suffix: bytes) -> bytes:
    if size < len(prefix) + len(suffix):
        raise BenchmarkError("fixture too small")
    body = prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix
    assert len(body) == size
    return body


def response_body(size: int) -> bytes:
    """Create the fixed provider response without observing provider-owned bytes."""
    # Keep this envelope identical to #2466's provider listener. Core validates the
    # response schema during before_release, so an arbitrary JSON blob is not enough.
    prefix = b'{"choices":[{"message":{"role":"assistant","content":"synthetic\\n'
    suffix = b'"},"finish_reason":"stop"}],"model":"bench-model"}'
    return fixture_body(size, prefix, suffix)


def rendered_request_body(size: int) -> bytes:
    """Match the Gateway's deterministic Chat renderer for a byte-identical direct arm."""
    value = {
        "model": "bench-model",
        "messages": [{"role": "user", "content": ""}],
        "stream": False,
        "max_tokens": 65536,
    }
    empty = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    content_marker = b'"content":""'
    marker = empty.index(content_marker)
    prefix = empty[: marker + len(b'"content":"')]
    # Keep the empty string's closing quote in the suffix; the filler occupies
    # only the content bytes and must leave the surrounding JSON valid.
    suffix = empty[marker + len(b'"content":"') :]
    rendered = prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix
    if len(rendered) != size:
        raise BenchmarkError(f"canonical request size {len(rendered)} != requested {size}")
    return rendered


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1_048_576), b""):
            digest.update(chunk)
    return digest.hexdigest()


def checkout_revision(source: Path) -> dict[str, Any]:
    def git(*args: str) -> str:
        return subprocess.check_output(
            [shutil.which("git") or "/usr/bin/git", "-C", str(source), *args], text=True
        ).strip()

    return {
        "source": str(source.resolve()),
        "commit": git("rev-parse", "HEAD"),
        "dirty": bool(git("status", "--porcelain")),
    }


def payload(body: bytes) -> dict[str, Any]:
    return {
        "schema": "powercontext.model-json-payload.v1",
        "headers": {"content-type": "application/json"},
        "body": body.decode(),
    }


async def check(
    client: httpx.AsyncClient,
    scope: str,
    phase: str,
    body: bytes,
    binding: str | None = None,
    expected_target: str | None = None,
) -> dict[str, Any]:
    data = {"scope_id": scope, "phase": phase, "target_profile": PROFILE, "payload": payload(body)}
    if phase == "before_send":
        data["prepared_contexts"] = []
    else:
        data.update(request_binding=binding, completion="complete")
    response = await client.post(
        "/v1/context/check",
        json=data,
        headers={
            "x-powercontext-scope-mode": "current",
            "x-powercontext-resolve-target": str(phase == "before_send").lower(),
        },
    )
    response.raise_for_status()
    try:
        decision = response.json()
    except ValueError as error:
        raise BenchmarkError(f"Core {phase} returned a non-JSON verdict") from error
    if not isinstance(decision, dict):
        raise BenchmarkError(f"Core {phase} returned a malformed verdict")
    if decision.get("decision") != "allow":
        raise BenchmarkError(
            f"Core {phase} did not allow: {decision.get('reason_codes')}",
            outcome=f"{phase}_{decision.get('decision', 'unknown')}",
        )
    # Mirror the production Gateway's fail-closed allow contract, not just the decision label.
    coverage = decision.get("coverage")
    if (
        decision.get("schema") != "powercontext.context-check.v1"
        or decision.get("phase") != phase
        or not isinstance(coverage, dict)
        or coverage.get("complete") is not True
        or not isinstance(decision.get("binding"), str)
        or not decision["binding"]
    ):
        raise BenchmarkError(f"Core {phase} returned an incomplete allow verdict")
    if (
        phase == "before_send"
        and expected_target is not None
        and (decision.get("target_endpoint") != expected_target or decision.get("target_protocol") != "openai-chat")
    ):
        raise BenchmarkError("Core-approved target does not match the local provider; refusing direct send")
    valid_until = decision.get("valid_until")
    try:
        expires = datetime.fromisoformat(valid_until.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as error:
        raise BenchmarkError(f"Core {phase} returned an invalid approval deadline") from error
    if expires.utcoffset() is None:
        raise BenchmarkError(f"Core {phase} returned an approval deadline without timezone")
    if datetime.now(UTC) >= expires:
        raise BenchmarkError(f"Core {phase} approval expired before use", outcome=f"{phase}_expired")
    return decision


async def _call(
    arm: str,
    core: httpx.AsyncClient,
    gateway: httpx.AsyncClient,
    upstream: httpx.AsyncClient,
    scope: str,
    client_body: bytes,
    rendered_body: bytes | None,
    response: bytes,
) -> tuple[int, float | None, float | None, float | None, float | None]:
    start = time.perf_counter()
    if arm == "gateway":
        client, url, wire_body = gateway, "/gateway/v1/chat/completions", client_body
        binding = None
    else:
        if rendered_body is None:
            raise BenchmarkError("Gateway preflight must establish the final rendered request bytes")
        admission = await check(
            core,
            scope,
            "before_send",
            rendered_body,
            expected_target=str(upstream.base_url).rstrip("/") + "/v1/chat/completions",
        )
        binding = admission.get("binding")
        expires = datetime.fromisoformat(admission["valid_until"].replace("Z", "+00:00"))
        if expires <= datetime.now(UTC):
            raise BenchmarkError("before_send approval expired before upstream send")
        client, url, wire_body = upstream, "/v1/chat/completions", rendered_body
    first_byte = None
    chunks: list[bytes] = []
    outbound_headers = {"content-type": "application/json"}
    if arm == "direct":
        outbound_headers["authorization"] = f"Bearer {PROVIDER_KEY}"
    async with client.stream("POST", url, content=wire_body, headers=outbound_headers) as result:
        async for chunk in result.aiter_bytes():
            if chunk and first_byte is None:
                first_byte = (time.perf_counter() - start) * 1000
            chunks.append(chunk)
        status = result.status_code
    body = b"".join(chunks)  # strict: complete upstream body retained until release check
    if arm == "direct":
        await check(core, scope, "before_release", body, binding)
    first_release = (time.perf_counter() - start) * 1000 if arm == "direct" else first_byte
    if status != 200 or body != response:
        reason = None
        if status != 200:
            with suppress(ValueError, AttributeError):
                reason = json.loads(body).get("reason_codes")
        raise BenchmarkError(
            f"{arm}: exact response check failed (HTTP {status}, decision {reason}, "
            f"response_bytes={len(body)}, response_sha256={hashlib.sha256(body).hexdigest()})",
            outcome=f"http_{status}" if status != 200 else "invalid_response",
        )
    return (
        status,
        first_release if arm == "direct" else first_byte,
        first_release,
        (time.perf_counter() - start) * 1000,
        first_byte if arm == "direct" else None,
    )


async def call(
    arm: str,
    core: httpx.AsyncClient,
    gateway: httpx.AsyncClient,
    upstream: httpx.AsyncClient,
    scope: str,
    client_body: bytes,
    rendered_body: bytes | None,
    response: bytes,
    timeout_seconds: float = 30,
) -> tuple[int, float | None, float | None, float | None, float | None]:
    """Apply one end-to-end deadline to admission, provider I/O and release."""
    try:
        async with asyncio.timeout(timeout_seconds):
            return await _call(arm, core, gateway, upstream, scope, client_body, rendered_body, response)
    except TimeoutError as error:
        raise BenchmarkError("sample exceeded its end-to-end deadline", outcome="timeout") from error


async def verify_strict_rejections(
    core: httpx.AsyncClient,
    gateway: httpx.AsyncClient,
    upstream: httpx.AsyncClient,
    provider_probe: Any,
    scope: str,
    request: bytes,
    rendered: bytes,
) -> dict[str, bool]:
    forbidden = b"synthetic-forbidden-value"
    if b"x" * len(forbidden) not in request or b"x" * len(forbidden) not in rendered:
        raise BenchmarkError("negative test cannot inject a synthetic forbidden value")
    blocked_request = request.replace(b"x" * len(forbidden), forbidden, 1)
    blocked_rendered = rendered.replace(b"x" * len(forbidden), forbidden, 1)
    before_input_probe = provider_probe.received_count
    await verify_direct_input_rejection(
        core, gateway, upstream, provider_probe, scope, blocked_request, blocked_rendered, response_body(len(request))
    )
    result = await gateway.post(
        "/gateway/v1/chat/completions", content=blocked_request, headers={"content-type": "application/json"}
    )
    require_body_free_block(result)
    if provider_probe.received_count != before_input_probe:
        raise BenchmarkError("Gateway input rejection did not guarantee zero upstream bytes")

    original = response_body(len(request))
    forbidden_response = original.replace(b"x" * len(forbidden), forbidden, 1)
    provider_probe.configure_response(forbidden_response)
    try:
        before = provider_probe.received_count
        # Both arms must buffer the full rejected response and release no forbidden content.
        try:
            await call("direct", core, gateway, upstream, scope, request, rendered, forbidden_response)
        except BenchmarkError as error:
            if error.outcome != "before_release_block":
                raise
        else:
            raise BenchmarkError("direct before_release approved forbidden output")
        if provider_probe.received_count != before + 1:
            raise BenchmarkError("direct negative output check did not traverse the provider")
        result = await gateway.post(
            "/gateway/v1/chat/completions", content=request, headers={"content-type": "application/json"}
        )
        require_body_free_block(result)
        if provider_probe.received_count != before + 2:
            raise BenchmarkError("Gateway output rejection released forbidden content")
    finally:
        provider_probe.configure_response(original)
    return {"before_send_zero_send": True, "before_release_zero_content": True}


async def verify_direct_input_rejection(
    core: httpx.AsyncClient,
    gateway: httpx.AsyncClient,
    upstream: httpx.AsyncClient,
    provider_probe: Any,
    scope: str,
    blocked_request: bytes,
    blocked_rendered: bytes,
    response: bytes,
) -> None:
    """Exercise direct admission through the same request path as timed samples."""
    before = provider_probe.received_count
    try:
        await call("direct", core, gateway, upstream, scope, blocked_request, blocked_rendered, response)
    except BenchmarkError as error:
        if error.outcome != "before_send_block":
            raise
    else:
        raise BenchmarkError("direct before_send approved forbidden input")
    if provider_probe.received_count != before:
        raise BenchmarkError("direct input rejection did not guarantee zero upstream bytes")


def require_body_free_block(response: httpx.Response) -> None:
    """Require the stable, content-free denial envelope used by strict probes."""
    try:
        body = response.json()
    except ValueError as error:
        raise BenchmarkError("Gateway rejection returned a non-JSON body") from error
    if response.status_code != 403 or body != {"decision": "block", "reason_codes": ["forbidden_content"]}:
        raise BenchmarkError("Gateway rejection did not return the body-free forbidden-content envelope")


def recorded_interpreter_path(interpreter: Path) -> str:
    """Record the selected executable path without dereferencing virtualenv symlinks."""
    return str(interpreter.absolute())


def process_usage(processes: tuple[psutil.Process, ...]) -> tuple[float, int]:
    try:
        return (
            sum(sum(proc.cpu_times()[:2]) for proc in processes),
            sum(proc.memory_info().rss for proc in processes),
        )
    except psutil.NoSuchProcess as error:
        raise BenchmarkError("benchmark process exited while measuring resources") from error


async def batch(
    arm: str,
    size: str,
    concurrency: int,
    round_: int,
    count: int,
    warmup: bool,
    core: httpx.AsyncClient,
    gateway: httpx.AsyncClient,
    upstream: httpx.AsyncClient,
    scope: str,
    request: bytes,
    rendered: bytes,
    response: bytes,
    processes: tuple[psutil.Process, ...],
    timeout_seconds: float = 30,
) -> tuple[list[Sample], float, dict[str, float | int | None]]:
    samples: list[Sample] = []
    next_attempt = 0
    completed = 0
    in_flight = 0
    # Failures remain in the measured window; stop after a bounded number of attempts.
    attempt_limit = count if warmup else 2 * count

    async def one() -> None:
        nonlocal next_attempt, completed, in_flight
        while next_attempt < attempt_limit and (warmup or completed + in_flight < count):
            next_attempt += 1
            in_flight += 1
            started = time.perf_counter()
            status = "ok"
            first_byte = first_release = full = upstream_first_byte = None
            try:
                _, first_byte, first_release, full, upstream_first_byte = await call(
                    arm, core, gateway, upstream, scope, request, rendered, response, timeout_seconds
                )
            except (httpx.TimeoutException, TimeoutError):
                status = "timeout"
            except httpx.HTTPStatusError as error:
                status = f"http_{error.response.status_code}"
            except httpx.HTTPError:
                status = "transport_error"
            except BenchmarkError as error:
                status = error.outcome
            if status == "ok":
                completed += 1
            in_flight -= 1
            samples.append(
                Sample(
                    size,
                    concurrency,
                    round_,
                    arm,
                    warmup,
                    (time.perf_counter() - started) * 1000,
                    status,
                    first_byte,
                    first_release,
                    full,
                    upstream_first_byte,
                )
            )

    cpu_start, rss_start = process_usage(processes)
    rss_peak = rss_start
    stopped = asyncio.Event()

    async def monitor() -> None:
        nonlocal rss_peak
        while not stopped.is_set():
            _, rss = process_usage(processes)
            rss_peak = max(rss_peak, rss)
            await asyncio.sleep(0.01)

    monitor_task = asyncio.create_task(monitor())
    started = time.perf_counter()
    try:
        await asyncio.gather(*(one() for _ in range(min(concurrency, count))))
        seconds = time.perf_counter() - started
    finally:
        stopped.set()
        await monitor_task
    cpu_end, rss_end = process_usage(processes)
    return (
        samples,
        seconds,
        {
            "cpu_seconds": cpu_end - cpu_start,
            "rss_start_bytes": rss_start,
            "rss_end_bytes": rss_end,
            "peak_rss_bytes": max(rss_peak, rss_end),
        },
    )


def percentile(values: list[float], percentile_: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * percentile_ / 100
    lower = int(index)
    return ordered[lower] + (ordered[min(lower + 1, len(ordered) - 1)] - ordered[lower]) * (index - lower)


def audit_timings(log: Path, offset: int, samples: list[Sample]) -> dict[str, Any]:
    """Attribute complete check batches only within a drained, failure-free arm."""
    batches = []
    with log.open("rb") as stream:
        stream.seek(offset)
        for line in stream:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("event") != "core_context_check":
                continue
            timings = record.get("audit_batches_ns")
            if record.get("status") != 200 or not isinstance(timings, list) or len(timings) != 1:
                return {"status": "incomplete"}
            stamps = timings[0]
            if not isinstance(stamps, list) or len(stamps) != 4 or not all(type(t) is int for t in stamps):
                return {"status": "incomplete"}
            start, end, commit, returned = stamps
            if not 0 <= start <= end <= commit <= returned:
                return {"status": "incomplete"}
            batches.append((start, end, commit, returned))
    if not samples or len(batches) != 2 * len(samples) or any(s.status != "ok" for s in samples):
        return {"status": "incomplete"}
    execute = [(end - start) / 1e6 for start, end, _, _ in batches]
    gap = [(commit - end) / 1e6 for _, end, commit, _ in batches]
    exit_ms = [(returned - commit) / 1e6 for _, _, commit, returned in batches]
    return {
        "status": "complete",
        "batches": len(batches),
        "execute_ms": {f"p{p}": percentile(execute, p) for p in (50, 95, 99)},
        "precommit_ms": {f"p{p}": percentile(gap, p) for p in (50, 95, 99)},
        "commit_to_checkin_ms": {f"p{p}": percentile(exit_ms, p) for p in (50, 95, 99)},
        "over_10ms": sum(ms > 10 for ms in execute),
    }


def summarize(samples: list[Sample], seconds: float) -> dict[str, Any]:
    released = [s.first_release_ms for s in samples if s.status == "ok" and s.first_release_ms is not None]
    return {
        "attempted": len(samples),
        "completed": len(released),
        "outcomes": dict(Counter(s.status for s in samples)),
        "elapsed_seconds": seconds,
        "completed_per_second": len(released) / seconds,
        "release_ms": {f"p{p}": percentile(released, p) for p in (50, 95, 99)},
        "first_byte_ms": {
            f"p{p}": percentile(
                [s.first_byte_ms for s in samples if s.status == "ok" and s.first_byte_ms is not None], p
            )
            for p in (50, 95, 99)
        },
        "client_complete_ms": {
            f"p{p}": percentile([s.elapsed_ms for s in samples if s.status == "ok"], p) for p in (50, 95, 99)
        },
        "direct_upstream_first_byte_ms": {
            f"p{p}": percentile(
                [
                    s.upstream_first_byte_ms
                    for s in samples
                    if s.status == "ok" and s.upstream_first_byte_ms is not None
                ],
                p,
            )
            for p in (50, 95, 99)
        },
        "provider_ttft_ms": None,  # local fixture is not a model
    }


def process_limits() -> dict[str, Any]:
    """Record the runner's inherited OS limits (also inherited by child processes)."""
    try:
        import resource
    except ImportError:
        return {"status": "unavailable"}

    limits: dict[str, dict[str, int | str]] = {}
    for name in ("RLIMIT_AS", "RLIMIT_NOFILE", "RLIMIT_CPU"):
        limit_id = getattr(resource, name, None)
        if limit_id is None:
            continue
        try:
            soft, hard = resource.getrlimit(limit_id)
        except (OSError, ValueError):
            continue
        limits[name.removeprefix("RLIMIT_").lower()] = {
            "soft": "unlimited" if soft == resource.RLIM_INFINITY else soft,
            "hard": "unlimited" if hard == resource.RLIM_INFINITY else hard,
        }
    return {"status": "recorded", "limits": limits} if limits else {"status": "unavailable"}


def archive_samples(output: Path, results: dict[str, Any]) -> dict[str, Any]:
    """Tie the result to the complete on-disk raw sample archive."""
    sample_path = output / "samples.jsonl"
    with sample_path.open("rb") as source:
        records = sum(chunk.count(b"\n") for chunk in iter(lambda: source.read(1_048_576), b""))
    expected = sum(
        arm["attempted"] + round_["arms"][name]["warmup_attempted"]
        for group in results["groups"]
        for round_ in group["rounds"]
        for name, arm in round_["arms"].items()
    )
    if records != expected:
        raise BenchmarkError(f"sample archive is incomplete: {records} != {expected}")
    return {"name": sample_path.name, "records": records, "sha256": file_digest(sample_path)}


def acceptance_status(coverage: str, budget_pass: bool | None) -> str:
    if coverage != "complete" or budget_pass is None:
        return "pending"
    return "complete" if budget_pass else "failed"


async def asyncio_debug_settings(core: httpx.AsyncClient) -> dict[str, bool]:
    """Record the runner and Core processes' effective asyncio debug modes."""
    benchmark_debug = asyncio.get_running_loop().get_debug()
    try:
        response = await core.get("/__benchmark/asyncio-debug")
        response.raise_for_status()
        payload = response.json()
        core_debug = payload["debug"]
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        raise BenchmarkError("could not determine Core asyncio debug mode") from error
    if type(core_debug) is not bool:
        raise BenchmarkError("Core returned an invalid asyncio debug mode")
    if benchmark_debug != core_debug:
        raise BenchmarkError("benchmark and Core asyncio debug modes differ")
    return {"benchmark": benchmark_debug, "core": core_debug}


async def run_evaluation(args: argparse.Namespace, output: Path) -> dict[str, Any]:
    """Cancel cleanly on SIGTERM so fixture context managers reap their servers."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError("benchmark task is missing")
    installed = False
    previous_handler: Any = None
    terminating = False

    def request_shutdown() -> None:
        nonlocal terminating
        if not terminating:
            terminating = True
            task.cancel()

    try:
        loop.add_signal_handler(signal.SIGTERM, request_shutdown)
        installed = True
    except (NotImplementedError, RuntimeError):
        try:
            previous_handler = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(request_shutdown))
            installed = True
        except (OSError, RuntimeError, ValueError):
            pass
    # Normalize asyncio diagnostics for both this event loop and the fixture's
    # inherited Core environment so measurements always compare like with like.
    os.environ.pop("PYTHONASYNCIODEBUG", None)
    loop.set_debug(False)
    try:
        return await evaluate(args, output)
    finally:
        if installed:
            try:
                loop.remove_signal_handler(signal.SIGTERM)
            except (NotImplementedError, RuntimeError):
                if previous_handler is not None:
                    signal.signal(signal.SIGTERM, previous_handler)


async def evaluate(args: argparse.Namespace, output: Path) -> dict[str, Any]:
    audit_timing = getattr(args, "audit_timing", False)
    source = args.core_source.resolve()
    fixture_class = load_fixture_class()
    fixture_path = Path(inspect.getfile(fixture_class))
    gateway_revision = checkout_revision(args.gateway_source)
    core_revision = checkout_revision(source)
    gateway_binary = args.gateway_binary.resolve()
    results: dict[str, Any] = {
        "schema": "powercontext.gateway-benchmark.v1",
        "environment": {
            "gateway": gateway_revision,
            "core": core_revision,
            "gateway_binary": str(gateway_binary),
            "gateway_build_profile": gateway_binary.parent.name,
            "core_python_version": (
                await asyncio.to_thread(subprocess.check_output, [str(args.core_python), "--version"], text=True)
            ).strip(),
            "gateway_binary_sha256": await asyncio.to_thread(file_digest, gateway_binary),
            "runner_sha256": await asyncio.to_thread(file_digest, Path(__file__)),
            "fixture_contract_sha256": await asyncio.to_thread(
                file_digest, Path(__file__).with_name("fixture_contract.py")
            ),
            "process_fixture_sha256": await asyncio.to_thread(file_digest, fixture_path),
            "core_process_sha256": await asyncio.to_thread(
                file_digest, fixture_path.with_name("gateway_core_process.py")
            ),
            "core_python": recorded_interpreter_path(args.core_python),
            "platform": platform.platform(),
            "python": sys.version,
            "cpu": platform.processor(),
            "logical_cpus": os.cpu_count(),
            "memory_bytes": psutil.virtual_memory().total,
            "process_limits": process_limits(),
            "provider_delay_ms": 20,
            "protocol": "openai-chat",
            "deployment": "loopback TCP",
            "fixture": "shared_2466_gateway_process_fixture",
            "target_binding": "required",
            "protection": "enforcing",
            "enhancement": "off",
            "usage": "unknown",
            "provider_cache": "not_run",
            "real_model_cost": "not_run",
            "task_quality": "not_run",
            "accurate_replay": "not_run",
            "logical_retained_bytes": "unknown",
            "phase_durations": "unknown",
            "capacity_recovery": "not_run",
        },
        "config": {
            **({"audit_timing": True} if audit_timing else {}),
            "warmup": args.warmup,
            "samples": args.samples,
            "rounds": args.rounds,
            "size_bytes": SIZES,
            "concurrency": CONCURRENCY,
            "timeout_seconds": args.timeout,
        },
        "groups": [],
        "g8a_acceptance": "pending",
        "basic_coverage": "incomplete" if set(args.sizes) != {"S", "L"} else "requested_all",
    }
    results["environment"]["formal_eligible"] = (
        not audit_timing
        and not gateway_revision["dirty"]
        and not core_revision["dirty"]
        and results["environment"]["gateway_build_profile"] == "release"
    )

    for size in args.sizes:
        request = rendered_request_body(SIZES[size])
        response = response_body(SIZES[size])
        fixture = fixture_class(
            audit_timing=audit_timing,
            **fixture_arguments(
                gateway_binary=gateway_binary,
                core_source=source,
                core_python=args.core_python,
                output_dir=output / f"fixture-{size}",
                response_bytes=len(response),
                provider_delay_ms=20,
                timeout_seconds=args.timeout,
                target_binding_required=True,
            ),
        )
        async with fixture:
            core = fixture.core_client
            gateway = fixture.gateway_client
            provider_probe = fixture.provider_probe
            results["environment"]["asyncio_debug"] = await asyncio_debug_settings(core)
            provider_probe.configure_response(response)
            upstream = httpx.AsyncClient(base_url=fixture.provider_base, timeout=args.timeout, trust_env=False)
            try:
                # The workload is already in the Gateway renderer's canonical byte form.
                rendered = request
                registered_request = json.loads(rendered)
                provider_probe.expect_request_json(registered_request, len(rendered))
                provider_probe.expect_request_sha256(None)
                await call("gateway", core, gateway, upstream, fixture.scope_id, request, None, response)
                gateway_request_sha256 = provider_probe.last_request_sha256
                if (
                    gateway_request_sha256 is None
                    or provider_probe.last_request_bytes != len(rendered)
                    or provider_probe.request_mismatches
                ):
                    raise BenchmarkError("Gateway preflight did not deliver the registered request")
                # The Gateway's renderer canonicalizes JSON before forwarding it. Keep the
                # provider observer body-free and record the digest, but do not require the
                # direct arm's wire serialization to match Gateway's canonical byte order.
                provider_probe.expect_request_sha256(None)
                await call("direct", core, gateway, upstream, fixture.scope_id, request, rendered, response)
                direct_request_sha256 = provider_probe.last_request_sha256
                if (
                    direct_request_sha256 is None
                    or provider_probe.last_request_bytes != len(rendered)
                    or provider_probe.request_mismatches
                ):
                    raise BenchmarkError("direct preflight did not deliver the registered request")
                provider_probe.expect_request_json(None, None)
                negatives = await verify_strict_rejections(
                    core, gateway, upstream, provider_probe, fixture.scope_id, request, rendered
                )
                monitored = (
                    psutil.Process(fixture.core_process.pid),
                    psutil.Process(fixture.gateway_process.pid),
                )
                for concurrency in CONCURRENCY[size]:
                    rounds: list[dict[str, Any]] = []
                    for round_ in range(args.rounds):
                        order = ("direct", "gateway") if round_ % 2 == 0 else ("gateway", "direct")
                        entries: dict[str, Any] = {}
                        for arm in order:
                            provider_probe.expect_request_json(None, len(rendered))
                            provider_probe.expect_request_sha256(
                                direct_request_sha256 if arm == "direct" else gateway_request_sha256
                            )
                            warm, _, _ = await batch(
                                arm,
                                size,
                                concurrency,
                                round_,
                                args.warmup,
                                True,
                                core,
                                gateway,
                                upstream,
                                fixture.scope_id,
                                request,
                                rendered,
                                response,
                                monitored,
                                args.timeout,
                            )
                            core_log = output / f"fixture-{size}" / "core.log"
                            offset = core_log.stat().st_size if audit_timing else 0
                            samples, seconds, resources = await batch(
                                arm,
                                size,
                                concurrency,
                                round_,
                                args.samples,
                                False,
                                core,
                                gateway,
                                upstream,
                                fixture.scope_id,
                                request,
                                rendered,
                                response,
                                monitored,
                                args.timeout,
                            )
                            with (output / "samples.jsonl").open("a", encoding="utf-8") as sample_file:
                                for sample in (*warm, *samples):
                                    sample_file.write(json.dumps(asdict(sample), ensure_ascii=False) + "\n")
                            entries[arm] = summarize(samples, seconds)
                            if audit_timing:
                                entries[arm]["audit_timing"] = audit_timings(core_log, offset, samples)
                            entries[arm]["resources"] = resources
                            entries[arm]["warmup_attempted"] = len(warm)
                            entries[arm]["warmup_outcomes"] = dict(Counter(s.status for s in warm))
                        provider_probe.expect_request_json(None, None)
                        direct, gw = entries["direct"], entries["gateway"]
                        dp, gp = direct["release_ms"]["p99"], gw["release_ms"]["p99"]
                        delta = gp - dp if dp is not None and gp is not None else None
                        ratio = (
                            gw["completed_per_second"] / direct["completed_per_second"]
                            if direct["completed_per_second"]
                            else None
                        )
                        full_workload = args.samples >= 2000 and args.warmup >= 200 and args.rounds >= 3
                        coverage_met = all(
                            entries[arm]["completed"] >= args.samples
                            and entries[arm]["warmup_outcomes"] == {"ok": args.warmup}
                            for arm in order
                        )
                        qualified = full_workload and coverage_met and results["environment"]["formal_eligible"]
                        no_failures = all(
                            entries[arm]["outcomes"] == {"ok": entries[arm]["attempted"]} for arm in order
                        )
                        rounds.append({
                            "order": order,
                            "arms": entries,
                            "delta_p99_ms": delta,
                            "throughput_ratio": ratio,
                            "full_workload": full_workload,
                            "qualified": qualified,
                            "pass_budget": qualified
                            and no_failures
                            and delta is not None
                            and ratio is not None
                            and delta <= BUDGETS[size][0]
                            and ratio >= BUDGETS[size][1],
                        })
                    results["groups"].append({
                        "size": size,
                        "concurrency": concurrency,
                        "input_bytes": len(rendered),
                        "output_bytes": len(response),
                        "budget_delta_p99_ms": BUDGETS[size][0],
                        "budget_throughput_ratio": BUDGETS[size][1],
                        "rounds": rounds,
                        "negative_checks": negatives,
                        "gateway_preflight_request_sha256": gateway_request_sha256,
                        "direct_preflight_request_sha256": direct_request_sha256,
                        "provider_request_mismatches": provider_probe.request_mismatches,
                        "pass_budget": all(round_["pass_budget"] for round_ in rounds),
                    })
                if provider_probe.request_mismatches:
                    raise BenchmarkError(
                        "provider observed bytes different from the selected arm digest "
                        f"(last={provider_probe.last_request_sha256})"
                    )
            finally:
                await upstream.aclose()
    results["basic_coverage"] = (
        "complete"
        if len(results["groups"]) == 4
        and all(round_["qualified"] for group in results["groups"] for round_ in group["rounds"])
        else "incomplete"
    )
    results["basic_budget_pass"] = (
        all(group["pass_budget"] for group in results["groups"]) if results["basic_coverage"] == "complete" else None
    )
    results["g8a_acceptance"] = acceptance_status(results["basic_coverage"], results["basic_budget_pass"])
    results["sample_file"] = archive_samples(output, results)
    return results


def audit_report(audit: dict[str, Any]) -> str:
    if audit["status"] != "complete":
        return "    - SQLite audit timing incomplete."
    return (
        f"    - SQLite audit batches {audit['batches']}, execute P99 {audit['execute_ms']['p99']:.3f} ms, "
        f"over 10 ms {audit['over_10ms']}, precommit gap P99 {audit['precommit_ms']['p99']:.3f} ms, "
        f"commit to checkin P99 {audit['commit_to_checkin_ms']['p99']:.3f} ms."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway-binary", type=Path, required=True)
    parser.add_argument("--gateway-source", type=Path, default=ROOT)
    parser.add_argument("--core-source", type=Path, default=ROOT)
    parser.add_argument("--core-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--warmup", type=int, default=200)
    parser.add_argument("--samples", type=int, default=2000)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument(
        "--audit-timing", action="store_true", help="Diagnose SQLite audit batches outside formal acceptance"
    )
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--sizes", nargs="+", choices=("S", "L"), default=["S", "L"])
    args = parser.parse_args()
    if any(value < 1 for value in (args.warmup, args.samples, args.rounds)) or args.timeout <= 0:
        parser.error("warmup, samples, rounds and timeout must be positive")
    if not args.gateway_binary.is_file():
        parser.error("gateway binary does not exist; build the pinned checkout first")
    if len(set(args.sizes)) != len(args.sizes):
        parser.error("each workload size may be selected only once")
    args.output.mkdir(parents=True, exist_ok=False)
    try:
        results = asyncio.run(run_evaluation(args, args.output))
    except asyncio.CancelledError:
        raise SystemExit(128 + signal.SIGTERM) from None
    except Exception as error:
        (args.output / "failure.json").write_text(
            json.dumps(
                {
                    "status": "failed",
                    "error_type": type(error).__name__,
                    "logs": [str(p.relative_to(args.output)) for p in args.output.rglob("*.log")],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        raise
    (args.output / "result.json").write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    lines = [
        "# Local Gateway baseline",
        "",
        "Local synthetic provider only; no real token or cost savings measured.",
        "G8-A acceptance is reported only for a complete run using #2466's shared fixture.",
        "",
        f"Gateway commit: `{results['environment']['gateway']['commit']}` "
        f"(dirty: {results['environment']['gateway']['dirty']}); "
        f"Core commit: `{results['environment']['core']['commit']}` "
        f"(dirty: {results['environment']['core']['dirty']}).",
        f"Basic S/L coverage: **{results['basic_coverage']}**; budget: "
        f"**{results['basic_budget_pass'] if results['basic_budget_pass'] is not None else 'not evaluated'}**; "
        f"warmup {args.warmup}, target {args.samples} completed per arm/round "
        f"(up to {2 * args.samples} attempts), rounds {args.rounds}. "
        f"Formal checkout/build eligible: {results['environment']['formal_eligible']}.",
        f"Raw samples: {results['sample_file']['records']} records; SHA-256 `{results['sample_file']['sha256']}`.",
        "Not run: accurate replay, capacity/recovery, real model usage/cost, provider cache, task quality.",
        "",
    ]
    for group in results["groups"]:
        lines.append(f"## {group['size']} / concurrency {group['concurrency']}")
        lines.append(
            f"Final input/output: {group['input_bytes']} / {group['output_bytes']} bytes. "
            f"Budget ΔP99 ≤{group['budget_delta_p99_ms']} ms, throughput ≥{group['budget_throughput_ratio']:.0%}."
        )
        for index, round_ in enumerate(group["rounds"], 1):
            direct, gateway = (round_["arms"][arm] for arm in ("direct", "gateway"))
            verdict = (
                "not evaluated (audit diagnostic)"
                if args.audit_timing
                else "not evaluated (smoke)"
                if not round_["full_workload"]
                else "not evaluated (dirty checkout or non-release build)"
                if not results["environment"]["formal_eligible"]
                else "incomplete (insufficient completed requests)"
                if not round_["qualified"]
                else "pass"
                if round_["pass_budget"]
                else "fail"
            )
            lines.append(
                f"- Round {index} ({'/'.join(round_['order'])}): ΔP99 {round_['delta_p99_ms']!r} ms; "
                f"throughput {round_['throughput_ratio']!r}; budget **{verdict}**; "
                f"completed direct {direct['completed']}/{direct['attempted']}, "
                f"Gateway {gateway['completed']}/{gateway['attempted']}; "
                f"outcomes {direct['outcomes']} / {gateway['outcomes']}."
            )
            for arm, stats in (("direct", direct), ("gateway", gateway)):
                lines.append(
                    f"  - {arm}: release P50/P95/P99 {stats['release_ms']['p50']!r}/"
                    f"{stats['release_ms']['p95']!r}/{stats['release_ms']['p99']!r} ms; "
                    f"completed throughput {stats['completed_per_second']:.3f} requests/s; "
                    f"first byte P50 {stats['first_byte_ms']['p50']!r} ms; "
                    f"complete P50 {stats['client_complete_ms']['p50']!r} ms; "
                    f"CPU {stats['resources']['cpu_seconds']!r} s; "
                    f"sampled peak RSS {stats['resources']['peak_rss_bytes']} bytes."
                )
                if args.audit_timing:
                    lines.append(audit_report(stats["audit_timing"]))
        lines.append("")
    (args.output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(args.output / "report.md")


if __name__ == "__main__":
    main()
