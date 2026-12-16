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

"""Drive a disposable Server through boot, warmup, fault, drain, and freeze over HTTP."""

from __future__ import annotations

import csv
import json
import math
import os
import random
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, fields
from pathlib import Path
from threading import Event, Thread
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import psutil

from . import DEFAULT_LOCUST_SPEC, DEFAULT_MITMPROXY_SPEC, LOCAL_API_KEY
from .corpus import Corpus, ScopePlan, load_corpus
from .oracle import (
    Redactor,
    analyze_server_logs,
    evaluate_invariants,
    is_family_drained,
    render_suite_report,
    summarize_client_statuses,
    summarize_metrics_timeline,
    summarize_readiness,
)
from .spec import ExperimentSpec, FaultSpec
from .workload import (
    CONTENT,
    SCOPES,
    Call,
    ReadinessTracker,
    Workload,
    append_jsonl,
    capture_routes,
    metrics_snapshot,
    now,
    observe_processing,
    read_artifacts,
    response_json,
    source_payload,
)

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
SYNC_FAMILIES = {"memory", "profile"}


class DrillError(RuntimeError):
    """The runner could not complete a phase or establish required evidence."""


def _signal_group(process: subprocess.Popen[bytes], sig: signal.Signals) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, sig)


def _stop(process: subprocess.Popen[bytes]) -> int:
    _signal_group(process, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)
    # A launcher may exit before its children, or a child may ignore SIGTERM.
    _signal_group(process, signal.SIGKILL)
    return process.wait(timeout=5)


def _spawn(stack: ExitStack, command: list[str], log: Path, env: dict[str, str]) -> subprocess.Popen[bytes]:
    with log.open("wb") as stream:
        process = subprocess.Popen(  # noqa: S603 - local commands, no shell
            command, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True
        )
    stack.callback(_stop, process)
    return process


def _kill_one_worker(worker_parent: subprocess.Popen[bytes], seed: int) -> bool:
    with suppress(psutil.NoSuchProcess):
        children = psutil.Process(worker_parent.pid).children(recursive=True)
        candidates = []
        for child in sorted(children, key=lambda process: process.pid):
            with suppress(psutil.NoSuchProcess):
                if "--multiprocessing-fork" in child.cmdline():
                    candidates.append(child)
        rng = random.Random(seed)  # noqa: S311 - deterministic fault selection
        rng.shuffle(candidates)
        for child in candidates:
            with suppress(psutil.NoSuchProcess):
                child.kill()
                return True
    return False


def _base_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_", "OPENAI_", "CHAOS_")) and key != "PYTHONPATH"
    } | {"PYTHONPATH": str(ROOT)}


def server_environment(
    spec: ExperimentSpec, directory: Path, *, role: str, proxy_url: str, background_port: int | None = None
) -> dict[str, str]:
    database = {"kind": "sqlite", "url": f"sqlite+aiosqlite:///{directory / 'server.db'}"}
    if spec.database_url:
        database = {"kind": "oceanbase", "url": spec.database_url}
    workload = spec.workload
    runtime: dict[str, Any] = {
        "artifact_processing_role": role,
        "artifact_processing_families": list(workload.families),
        "topic_memory_source_window_limit": workload.window_size,
        "source_window_limit": workload.window_size,
        **{f"{family}_max_workers": workload.workers for family in ("topic_memory", "memory", "experience", "profile")},
    }
    if "experience" in workload.families:
        runtime["experience_schedule_seconds"] = 2.0
    base_url = proxy_url.rstrip("/") + "/v1"
    dim = spec.provider.embedding_dimension
    env = _base_env() | {
        "POWERCONTEXT_SERVER_DATABASE": json.dumps(database),
        "POWERCONTEXT_SERVER_WORKSPACE": str(directory),
        "POWERCONTEXT_HOME": str(directory / "home"),
        "POWERCONTEXT_SERVER_LOGGING_FORMAT": "json",
        "POWERCONTEXT_SERVER_METRICS_ENABLED": "true",
        "POWERCONTEXT_SERVER_ACCESS_MODE": "disabled",
        "POWERCONTEXT_SERVER_MCP_ENABLED": "false",
        "POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "false",
        "POWERCONTEXT_SERVER_TRACING_ENABLED": "false",
        "POWERCONTEXT_SERVER_RUNTIME": json.dumps(runtime),
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:chaos-model",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": base_url,
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_STREAMING": "disabled",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_TIMEOUT_SECONDS": "15",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MAX_REQUESTS": "2",
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL": "openai:chaos-embed",
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BASE_URL": base_url,
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID": f"chaos-embed-{dim}",
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION": str(dim),
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_SEND_DIMENSIONS": "false",
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_NORMALIZATION": "unit",
        "OPENAI_API_KEY": LOCAL_API_KEY,
    }
    if role == "background" and background_port is not None:
        env["POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT"] = str(background_port)
    return env


def _has_fault(fault: FaultSpec) -> bool:
    return fault.profile != "none" or fault.kill_worker or fault.db_latency_ms > 0


def _workload_env(spec: ExperimentSpec, directory: Path, targets: Mapping[str, str]) -> dict[str, str]:
    workload = spec.workload
    env = _base_env() | {
        "CHAOS_SEED": str(workload.seed),
        "CHAOS_RUN_TAG": f"seed{workload.seed}",
        "CHAOS_PHASE_FILE": str(directory / "phase"),
        "CHAOS_OUTPUT_DIR": str(directory),
        "CHAOS_AGENTS": str(workload.agents),
        "CHAOS_SCOPES_PER_AGENT": str(workload.scopes_per_agent),
        "CHAOS_SOURCES_PER_SCOPE": str(workload.sources_per_scope),
        "CHAOS_POISON_RATIO": str(workload.poison_ratio),
        "CHAOS_POISON_MARKER": workload.poison_marker,
        "CHAOS_FAMILIES": ",".join(workload.families),
        "CHAOS_RESERVE_FOR_FAULT": str(int(_has_fault(spec.fault))),
        "CHAOS_SEED_TASKS": str(int(workload.seed_tasks)),
    }
    if background := targets.get("background"):
        env["CHAOS_BACKGROUND_URL"] = background
    if workload.corpus_dir is not None:
        env["CHAOS_CORPUS_DIR"] = str(workload.corpus_dir.resolve())
    return env


def _tool(program: str, package: str, *options: str) -> list[str]:
    return ["uvx", "--python", "3.12", "--from", package, *options, program]


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def _wait_for(client: httpx.Client, url: str, process: subprocess.Popen[bytes], service: str) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and process.poll() is None:
        with suppress(httpx.RequestError):
            if client.get(url, timeout=0.8).status_code == 200:
                return
        time.sleep(0.15)
    raise DrillError(f"{service} did not become ready; see its process log")  # noqa: TRY003


def _server_command(port: int) -> list[str]:
    script = Path(sys.executable).with_name("powercontext")
    command = [str(script)] if script.is_file() else ["uv", "run", "--locked", "powercontext"]
    return [*command, "server", "run", "--no-env-file", "--host", "127.0.0.1", "--port", str(port)]


def _boot(
    stack: ExitStack, client: httpx.Client, spec: ExperimentSpec, directory: Path
) -> tuple[str, dict[str, str], subprocess.Popen[bytes]]:
    proxy_port = _port()
    proxy = _url(proxy_port)
    provider = spec.provider
    proxy_env = _base_env() | {
        "CHAOS_PROVIDER_MODE": provider.mode,
        "CHAOS_PROVIDER_DEPTH": provider.depth,
        "CHAOS_EMBED_DIM": str(provider.embedding_dimension),
        "CHAOS_EMBEDDING_DIMENSION": str(provider.embedding_dimension),
        "CHAOS_SEED": str(spec.workload.seed),
        "CHAOS_FAULT_PROFILE": "none",
    }
    if provider.cassette_path is not None:
        proxy_env["CHAOS_CASSETTE_PATH"] = str(provider.cassette_path.resolve())
    if provider.upstream_url is not None:
        proxy_env["CHAOS_UPSTREAM_URL"] = provider.upstream_url
    if key := os.getenv("CHAOS_UPSTREAM_API_KEY"):
        proxy_env["CHAOS_UPSTREAM_API_KEY"] = key
    mitmproxy = _spawn(
        stack,
        [
            *_tool("mitmdump", DEFAULT_MITMPROXY_SPEC, "--with", "httpx"),
            "--set",
            f"confdir={directory / 'mitmproxy'}",
            "--set",
            "connection_strategy=lazy",
            "--mode",
            f"reverse:http://127.0.0.1:9@127.0.0.1:{proxy_port}",
            "-s",
            str(HERE / "fault.py"),
            "-s",
            str(HERE / "provider.py"),
        ],
        directory / "mitmdump.log",
        proxy_env,
    )
    _wait_for(client, proxy + "/healthz", mitmproxy, "mitmdump")
    api_port = _port()
    targets = {"api": _url(api_port)}
    api = _spawn(
        stack,
        _server_command(api_port),
        directory / "server-api.log",
        server_environment(spec, directory, role="api" if spec.role_mode == "split" else "all", proxy_url=proxy),
    )
    if spec.role_mode == "all":
        _wait_for(client, targets["api"] + "/health/ready", api, "Server API")
        return proxy, targets, api
    # Let the API initialize shared storage before starting the background role.
    _wait_for(client, targets["api"] + "/health/live", api, "Server API liveness")
    bg_port = _port()
    targets["background"] = _url(bg_port)
    background = _spawn(
        stack,
        _server_command(bg_port),
        directory / "server-background.log",
        server_environment(spec, directory, role="background", proxy_url=proxy, background_port=bg_port),
    )
    _wait_for(client, targets["background"] + "/metrics", background, "Server background metrics")
    _wait_for(client, targets["api"] + "/health/ready", api, "Server API readiness")
    return proxy, targets, background


def _start_locust(
    stack: ExitStack, spec: ExperimentSpec, directory: Path, targets: Mapping[str, str]
) -> subprocess.Popen[bytes]:
    phases = spec.phases
    duration = math.ceil(phases.warmup_seconds + phases.fault_seconds + phases.drain_timeout_seconds)
    process = _spawn(
        stack,
        [
            *_tool("locust", DEFAULT_LOCUST_SPEC),
            "-f",
            str(HERE / "workload.py"),
            "--headless",
            "--host",
            targets["api"],
            "-u",
            str(spec.workload.agents + 2),
            "-r",
            str(spec.workload.spawn_rate),
            "--run-time",
            f"{duration}s",
            "--stop-timeout",
            "4",
            "--exit-code-on-error",
            "0",
            "--csv",
            str(directory / "locust"),
            "--only-summary",
        ],
        directory / "locust.log",
        _workload_env(spec, directory, targets),
    )
    deadline = time.monotonic() + 90
    while not (directory / "locust.started").is_file():
        if process.poll() is not None or time.monotonic() >= deadline:
            raise DrillError("Locust did not start; see its process log")  # noqa: TRY003
        time.sleep(0.05)
    return process


def _phase(directory: Path, value: str) -> None:
    temp = directory / "phase.next"
    temp.write_text(value + "\n", encoding="utf-8")
    temp.replace(directory / "phase")
    append_jsonl(directory / "phases.jsonl", {"at": now(), "phase": value})


def _current_phase(directory: Path) -> str:
    return (directory / "phase").read_text(encoding="utf-8").strip()


def _rows(path: Path) -> Iterator[dict[str, Any]]:
    if path.is_file():
        with path.open(encoding="utf-8") as stream:
            yield from (json.loads(line) for line in stream if line.endswith("\n"))


def _caps(paths: Sequence[Path]) -> dict[Path, int]:
    return {path: path.stat().st_size for path in paths if path.is_file()}


def _stats(client: httpx.Client, proxy: str, addon: str) -> dict[str, Any]:
    response = client.get(f"{proxy}/_chaos/{addon}/stats")
    response.raise_for_status()
    return response_json(response)


def _fault_mode(client: httpx.Client, proxy: str, config: dict[str, Any]) -> None:
    client.post(proxy + "/_chaos/fault/mode", json=config).raise_for_status()


@contextmanager
def _toxiproxy(client: httpx.Client, spec: ExperimentSpec) -> Iterator[bool]:
    fault = spec.fault
    if not (fault.toxiproxy_url and fault.db_latency_ms and spec.database_url):
        yield False
        return
    proxy = fault.toxiproxy_url.rstrip("/") + "/proxies/" + quote(fault.toxiproxy_name, safe="")
    response = client.get(proxy)
    response.raise_for_status()
    listen_port = str(response_json(response).get("listen", "")).rsplit(":", 1)[-1]
    if listen_port != str(urlsplit(spec.database_url).port):
        raise DrillError("Toxiproxy listen port does not match the disposable database URL")  # noqa: TRY003
    name = "pc-chaos-" + uuid.uuid4().hex[:12]
    collection = proxy + "/toxics"
    try:
        client.post(
            collection,
            json={
                "name": name,
                "type": "latency",
                "stream": "downstream",
                "toxicity": 1,
                "attributes": {"latency": fault.db_latency_ms, "jitter": 0},
            },
        ).raise_for_status()
        yield True
    finally:
        response = client.delete(collection + "/" + name)
        if response.status_code != 404:
            response.raise_for_status()


def _fault_observed(baseline: dict[str, Any], final: dict[str, Any]) -> bool:
    return final.get("delays", {}).get("count", 0) > baseline.get("delays", {}).get("count", 0) or any(
        count > baseline.get("injected", {}).get(name, 0) for name, count in final.get("injected", {}).items()
    )


def _request(client: httpx.Client, method: str, url: str, **kwargs: Any) -> httpx.Response:
    try:
        return client.request(method, url, **kwargs)
    except httpx.RequestError:
        return httpx.Response(0)


def _record_response(directory: Path, response: httpx.Response, name: str, phase: str, redactor: Redactor) -> None:
    row = {"at": now(), "route": name, "phase": phase, "status": response.status_code}
    if response.status_code == 0 or response.status_code >= 400:
        append_jsonl(directory / "client_http_errors.jsonl", row)
    if redactor.has_leak(response.text):
        append_jsonl(directory / "response_leaks.jsonl", row)


def _call(client: httpx.Client, api: str, directory: Path, summary: dict[str, Any], redactor: Redactor) -> Call:
    def call(method: str, path: str, *, name: str, **kwargs: Any) -> httpx.Response:
        response = _request(client, method, api + path, **kwargs)
        summary["runner_requests"] += 1
        _record_response(directory, response, name, _current_phase(directory), redactor)
        return response

    return call


def _sample_metrics(
    client: httpx.Client, targets: Mapping[str, str], directory: Path, phase: str, redactor: Redactor
) -> None:
    for target, url in targets.items():
        response = _request(client, "GET", url + "/metrics", timeout=0.8)
        _record_response(directory, response, f"{target}:/metrics", phase, redactor)
        snapshot = metrics_snapshot(response.text) if response.status_code == 200 else {}
        append_jsonl(
            directory / "metrics_timeline.jsonl",
            {
                "at": now(),
                "phase": phase,
                "target": target,
                "status": response.status_code,
                **snapshot,
            },
        )


@contextmanager
def _observe_health(targets: Mapping[str, str], directory: Path, redactor: Redactor) -> Iterator[None]:
    stop = Event()
    errors: list[Exception] = []

    def sample() -> None:
        tracker = ReadinessTracker()
        next_metrics = 0.0
        with httpx.Client(trust_env=False) as client:
            while not stop.is_set():
                phase = _current_phase(directory)
                for target, url in targets.items():
                    path = "/health/ready" if target == "api" else "/metrics"
                    response = _request(client, "GET", url + path, timeout=1.0)
                    _record_response(directory, response, f"{target}:{path}:readiness", phase, redactor)
                    if target == "api":
                        payload = response_json(response)
                    else:
                        snapshot = metrics_snapshot(response.text)
                        payload = {"status": snapshot["readiness"], "checks": snapshot["dependencies"]}
                    if record := tracker.observe(target, response.status_code, payload, phase=phase):
                        append_jsonl(directory / "readiness.jsonl", record)
                if time.monotonic() >= next_metrics:
                    _sample_metrics(client, targets, directory, phase, redactor)
                    next_metrics = time.monotonic() + 1.0
                stop.wait(0.2)

    def run() -> None:
        try:
            sample()
        except (OSError, ValueError) as error:
            errors.append(error)

    worker = Thread(target=run, name="chaos-probes")
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()
    if errors:
        raise DrillError("readiness/metrics sampler failed") from errors[0]  # noqa: TRY003


def _probe_scope_status(
    call: Call, scopes: Sequence[dict[str, Any]], families: Sequence[str]
) -> dict[str, dict[str, Any]]:
    return {
        scope["scope_id"]: {family: observe_processing(call, scope["scope_id"], family) for family in families}
        for scope in scopes
        if not scope["poison"]
    }


def _all_drained(status: Mapping[str, Mapping[str, Any]]) -> bool:
    return bool(status) and all(is_family_drained(sample) for states in status.values() for sample in states.values())


def _flush_pending_sync_families(call: Call, status: Mapping[str, Mapping[str, Any]]) -> bool:
    flushed = False
    for scope_id, states in status.items():
        for family, sample in states.items():
            if family in SYNC_FAMILIES and not is_family_drained(sample):
                path = f"/v1/{family}/flush"
                call("POST", path, name=path, json={"scope_id": scope_id})
                flushed = True
    return flushed


def _recover_and_drain(
    call: Call, scopes: Sequence[dict[str, Any]], families: Sequence[str], *, timeout: float, interval: float
) -> tuple[dict[str, dict[str, Any]], bool]:
    deadline = time.monotonic() + timeout

    def within_deadline(method: str, path: str, **kwargs: Any) -> Any:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return httpx.Response(0)
        return call(method, path, timeout=min(4.0, remaining), **kwargs)

    start = status = _probe_scope_status(within_deadline, scopes, families)
    if _flush_pending_sync_families(within_deadline, start):
        status = _probe_scope_status(within_deadline, scopes, families)
    while True:
        ready = within_deadline("GET", "/health/ready", name="/health/ready").status_code == 200
        if ready and _all_drained(status) and time.monotonic() <= deadline:
            return start, True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return start, False
        time.sleep(min(interval, remaining))
        if time.monotonic() >= deadline:
            return start, False
        status = _probe_scope_status(within_deadline, scopes, families)


def _hits(response: httpx.Response) -> int | None:
    data = response_json(response)
    items = data.get("hits", data.get("results", data.get("items")))
    return len(items) if response.status_code == 200 and isinstance(items, list) else None


def _recapture(call: Call, corpus: Corpus, receipts: Sequence[dict[str, Any]]) -> bool:
    by_route = {row["path"]: row for row in receipts if row["source"] and row["position"] is not None}
    for route, row in by_route.items():
        scope_id, ordinal = row["scope_id"], row["ordinal"]
        payload = (
            source_payload(corpus, scope_id, ordinal) if route == CONTENT else corpus.task_outcome(scope_id, ordinal)
        )
        response = call("POST", route, name=route, json=payload)
        body = response_json(response)
        if response.status_code != 202 or any(body.get(key) != row[key] for key in ("source", "position")):
            return False
    return bool(by_route)


def _workload_coverage(
    plans: Sequence[ScopePlan],
    families: Sequence[str],
    scopes: Sequence[dict[str, Any]],
    receipts: Sequence[dict[str, Any]],
) -> dict[str, int]:
    ordinals_by_key = {plan.scope_key: set(plan.source_ordinals) for plan in plans}
    keys_by_id = {scope["scope_id"]: scope["scope_key"] for scope in scopes if scope["scope_key"] in ordinals_by_key}
    routes = capture_routes(families)
    captures = set()
    for receipt in receipts:
        scope_key = keys_by_id.get(receipt["scope_id"])
        if scope_key is None or not receipt["source"] or receipt["position"] is None:
            continue
        ordinal, route = receipt["ordinal"], receipt["path"]
        if ordinal in ordinals_by_key[scope_key] and route in routes:
            captures.add((scope_key, ordinal, route))
    return {
        "observed_scopes": len(set(keys_by_id.values())),
        "planned_captures": len(routes) * sum(map(len, ordinals_by_key.values())),
        "observed_captures": len(captures),
    }


def _verify_convergence(
    call: Call,
    spec: ExperimentSpec,
    corpus: Corpus,
    scopes: Sequence[dict[str, Any]],
    captures: Sequence[dict[str, Any]],
    drain_start: dict[str, Any],
    ready_and_drained: bool,
) -> dict[str, Any]:
    healthy = [scope for scope in scopes if not scope["poison"]]
    scope_ids = {scope["scope_id"] for scope in healthy}
    receipts = [row for row in captures if row["scope_id"] in scope_ids]
    families = spec.workload.families
    published = tuple(family for family in families if family in {"topic-memory", "memory"})
    final = _probe_scope_status(call, healthy, families)
    by_scope = {
        scope["scope_id"]: {family: _hits(read_artifacts(call, scope, family)) for family in families}
        for scope in healthy
    }
    isolation = call(
        "POST",
        SCOPES,
        name=SCOPES,
        json={
            "title": "Empty chaos isolation scope",
            "summary": "No sources are captured here.",
            "idempotency_key": f"chaos-seed{spec.workload.seed}-empty",
        },
    )
    empty_id = response_json(isolation).get("scope_id")
    empty = {"scope_id": empty_id, "query_hint": healthy[0]["query_hint"] if healthy else "conversation"}
    isolated_hits = (
        {family: _hits(read_artifacts(call, empty, family)) for family in families} if isinstance(empty_id, str) else {}
    )
    return {
        "scope_count": len(scopes),
        "healthy_scope_count": len(healthy),
        "poison_scope_count": len(scopes) - len(healthy),
        "healthy_captures": len(receipts),
        "processing_at_drain_start": drain_start,
        "processing_final": final,
        "drained": ready_and_drained and bool(receipts) and _all_drained(final),
        "searchable": bool(by_scope and published)
        and all((counts[family] or 0) > 0 for counts in by_scope.values() for family in published),
        "search_hits": {family: sum(counts[family] or 0 for counts in by_scope.values()) for family in families},
        "search_hits_by_scope": by_scope,
        "isolation_hits": isolated_hits,
        "isolated": bool(isolated_hits) and all(hits == 0 for hits in isolated_hits.values()),
        "idempotent": _recapture(call, corpus, receipts),
    }


def _warmup(
    client: httpx.Client,
    proxy: str,
    targets: Mapping[str, str],
    directory: Path,
    caps: Mapping[Path, int],
    redactor: Redactor,
) -> dict[str, Any]:
    provider = _stats(client, proxy, "provider")
    fault = _stats(client, proxy, "fault")
    server = analyze_server_logs(list(caps), max_bytes_by_path=caps, redactor=redactor)
    readiness = summarize_readiness(_rows(directory / "readiness.jsonl"))
    errors = sum(row["phase"] == "warmup" for row in _rows(directory / "client_http_errors.jsonl"))
    clean = (
        provider.get("requests_total", 0) > 0
        and not provider.get("unsupported_schemas")
        and not any(int(status) >= 400 and count for status, count in provider.get("statuses", {}).items())
        and not _fault_observed({}, fault)
        and fault.get("profile") == "none"
        and all(readiness.get(target, {}).get("ready") and not readiness[target].get("down") for target in targets)
        and not (errors or server["db_lock_errors"] or server["worker_crashes"] or server["log_leaks"])
        and not any(int(status) >= 400 and count for status, count in server["http_statuses"].items())
    )
    return {"clean": clean, "provider": provider, "fault": fault, "readiness": readiness, "server_logs": server}


def _drive(
    stack: ExitStack,
    client: httpx.Client,
    spec: ExperimentSpec,
    directory: Path,
    paths: Sequence[Path],
    checkpoints: dict[str, dict[Path, int]],
    summary: dict[str, Any],
    redactor: Redactor,
) -> None:
    _phase(directory, "boot")
    proxy, targets, worker_parent = _boot(stack, client, spec, directory)
    call = _call(client, targets["api"], directory, summary, redactor)
    workload, phases = spec.workload, spec.phases
    corpus = load_corpus(workload.corpus_dir, seed_tasks=workload.seed_tasks)
    plans = corpus.plan(
        workload.seed,
        agents=workload.agents,
        scopes_per_agent=workload.scopes_per_agent,
        sources_per_scope=workload.sources_per_scope,
        poison_ratio=workload.poison_ratio,
        run_tag=f"seed{workload.seed}",
    )
    summary["planned_scopes"] = len(plans)

    _phase(directory, "warmup")
    with ExitStack() as driver:
        load = None
        scripted = None
        if workload.mode == "locust":
            load = _start_locust(driver, spec, directory, targets)
        else:
            driver.enter_context(_observe_health(targets, directory, redactor))
            scripted = Workload(
                corpus,
                plans,
                families=workload.families,
                phase=lambda: _current_phase(directory),
                record_scope=lambda row: append_jsonl(directory / "scopes.jsonl", row),
                record_capture=lambda row: append_jsonl(directory / "captures.jsonl", row),
                poison_marker=workload.poison_marker,
                reserve_for_fault=_has_fault(spec.fault),
            )

        deadline = time.monotonic() + phases.warmup_seconds
        if scripted is not None:
            scripted.run_scripted(call)
        time.sleep(max(0, deadline - time.monotonic()))
        checkpoints["warmup"] = _caps(paths)
        summary["warmup"] = _warmup(client, proxy, targets, directory, checkpoints["warmup"], redactor)

        _phase(directory, "fault")
        config = {
            f.name: getattr(spec.fault, f.name)
            for f in fields(FaultSpec)
            if f.name not in {"kill_worker", "db_latency_ms", "toxiproxy_url", "toxiproxy_name"}
        }
        _fault_mode(client, proxy, config | {"seed": workload.seed})
        with _toxiproxy(client, spec) as latency:
            deadline = time.monotonic() + phases.fault_seconds
            if spec.fault.kill_worker:
                worker_deadline = time.monotonic() + min(2, phases.fault_seconds / 2)
                while not _kill_one_worker(worker_parent, workload.seed):
                    if time.monotonic() >= worker_deadline:
                        raise DrillError("no spawned Server worker was found during the fault window")  # noqa: TRY003
                    time.sleep(0.05)
                summary["workers_killed"] += 1
            if scripted is not None:
                scripted.run_scripted(call)
            time.sleep(max(0, deadline - time.monotonic()))
            checkpoints["fault"] = _caps(paths)
            fault = _stats(client, proxy, "fault")
            summary["fault_checkpoint"] = {"provider": _stats(client, proxy, "provider"), "fault": fault}
            summary["fault_observed"] = (
                latency or bool(summary["workers_killed"]) or _fault_observed(summary["warmup"]["fault"], fault)
            )
            _fault_mode(client, proxy, {"profile": "none"})
            _phase(directory, "drain")
        if load is not None:
            # Settle in-flight Locust requests before sampling the fixed scope set.
            driver.close()
            driver.enter_context(_observe_health(targets, directory, redactor))
        scopes = list(_rows(directory / "scopes.jsonl"))
        captures = list(_rows(directory / "captures.jsonl"))
        summary["workload_coverage"] = _workload_coverage(plans, workload.families, scopes, captures)
        drain_start, drained = _recover_and_drain(
            call,
            scopes,
            workload.families,
            timeout=phases.drain_timeout_seconds,
            interval=phases.drain_poll_interval_seconds,
        )
    if load is not None:
        summary["locust_exit_code"] = load.returncode
    else:
        summary["scripted_completed"] = True

    _phase(directory, "freeze")
    checkpoints["freeze"] = _caps(paths)
    _sample_metrics(client, targets, directory, "freeze", redactor)
    summary["convergence"] = _verify_convergence(call, spec, corpus, scopes, captures, drain_start, drained)
    # Search and isolation verification can make provider calls, so include those in the final stats.
    summary["proxy"] = _stats(client, proxy, "provider")
    summary["fault"] = _stats(client, proxy, "fault")


def _locust_requests(path: Path) -> int:
    if path.is_file():
        with path.open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream):
                if row["Name"] == "Aggregated":
                    return int(row["Request Count"])
    return 0


def run_experiment(spec: ExperimentSpec, directory: Path) -> dict[str, Any]:
    """Run one drill in a new directory and persist a redacted report and summary."""
    directory = directory.resolve()
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    paths = [directory / "server-api.log", directory / "server-background.log"]
    redactor = Redactor((urlsplit(spec.database_url or "").password or "",))
    scenario = asdict(spec)
    scenario.pop("database_url")
    for axis, keys in (
        ("workload", ("corpus_dir",)),
        ("provider", ("upstream_url", "cassette_path")),
        ("fault", ("toxiproxy_url",)),
    ):
        for key in keys:
            scenario[axis].pop(key)
    summary: dict[str, Any] = {
        "scenario": scenario,
        "seed": spec.workload.seed,
        "workers_killed": 0,
        "fault_observed": False,
        "runner_requests": 0,
        "scripted_completed": False,
        "locust_exit_code": None,
    }
    checkpoints: dict[str, dict[Path, int]] = {}
    try:
        with httpx.Client(timeout=4, trust_env=False) as client, ExitStack() as stack:
            try:
                _drive(stack, client, spec, directory, paths, checkpoints, summary, redactor)
            finally:
                if "freeze" not in checkpoints:
                    checkpoints["freeze"] = _caps(paths)
    except (DrillError, httpx.HTTPError, OSError, ValueError, psutil.Error, subprocess.SubprocessError) as error:
        summary["runner_error"] = str(error) if isinstance(error, DrillError) else type(error).__name__

    summary["phase_log_bytes"] = {
        phase: {path.name: size for path, size in sizes.items()} for phase, sizes in checkpoints.items()
    }
    summary["server_logs"] = analyze_server_logs(
        paths,
        max_bytes_by_path=checkpoints.get("freeze", {}),
        phase_log_bytes=checkpoints,
        redactor=redactor,
    )
    summary["readiness"] = summarize_readiness(_rows(directory / "readiness.jsonl"))
    summary["metrics"] = summarize_metrics_timeline(_rows(directory / "metrics_timeline.jsonl"))
    summary["client_http"] = summarize_client_statuses(_rows(directory / "client_http_errors.jsonl"))
    summary["response_leaks"] = sum(1 for _ in _rows(directory / "response_leaks.jsonl"))
    summary["locust_requests"] = _locust_requests(directory / "locust_stats.csv")
    summary["total_requests"] = (
        summary["locust_requests"] if spec.workload.mode == "locust" else summary["runner_requests"]
    )
    summary["invariants"] = evaluate_invariants(summary)
    if spec.provider.mode == "replay":
        statuses = summary.get("proxy", {}).get("statuses", {})
        misses = statuses.get("424", 0) if statuses else None
        summary["replay_misses"] = misses
        summary["invariants"].append({
            "layer": 0,
            "name": "zero_replay_misses",
            "status": "pass" if misses == 0 else "fail",
        })
    summary = redactor.data(summary)
    (directory / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (directory / "report.md").write_text(render_suite_report([summary], redactor=redactor), encoding="utf-8")
    return summary
