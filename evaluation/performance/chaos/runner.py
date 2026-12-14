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

"""Orchestrate native Locust ``.conf`` drills against a disposable PowerContext Server."""

from __future__ import annotations

import json
import os
import random
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import psutil

from . import DEFAULT_LOCUST_SPEC, DEFAULT_MITMPROXY_SPEC, LOCAL_API_KEY
from .locust_config import apply_cli_overrides, parse_locust_conf
from .oracle import (
    Redactor,
    analyze_server_logs,
    evaluate_invariants,
    is_family_drained,
    render_report,
    summarize_backlog_timeline,
    summarize_client_statuses,
    summarize_flush_windows,
    summarize_locust_stats,
    summarize_metrics_timeline,
    summarize_readiness,
)
from .probes import (
    SCOPES,
    Call,
    ReadinessTracker,
    append_jsonl,
    metrics_snapshot,
    now,
    observe_processing,
    read_artifacts,
    response_json,
)
from .seeding import generate_auth_identities, seed_environment

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
_DEFAULT_FLUSH_FAMILIES = {"memory", "profile"}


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


def _runtime_config(
    parsed: Mapping[str, Any],
    *,
    role: str,
    schedule_seconds: float | None = 2.0,
) -> dict[str, Any]:
    families = list(parsed["families"])
    workers = int(parsed["pc_workers"])
    window_size = int(parsed["pc_window_size"])
    runtime: dict[str, Any] = {
        "artifact_processing_role": role,
        "artifact_processing_families": families,
        "topic_memory_source_window_limit": window_size,
        "source_window_limit": window_size,
        **{f"{family}_max_workers": workers for family in ("topic_memory", "memory", "experience", "profile")},
        "dream_enabled": bool(parsed["pc_dream_enabled"]),
        "atomic_memory_processing_mode": str(parsed["pc_atomic_mode"]),
    }
    if "experience" in families:
        runtime["experience_schedule_seconds"] = 2.0
    if schedule_seconds is not None:
        for family, key in (("topic-memory", "topic_memory_schedule_seconds"), ("memory", "memory_schedule_seconds")):
            if family in families:
                runtime[key] = schedule_seconds
    return runtime


def server_environment(
    parsed: Mapping[str, Any],
    directory: Path,
    *,
    role: str,
    proxy_url: str,
    database_url: str | None = None,
    background_port: int | None = None,
    schedule_seconds: float | None = 2.0,
    auth_identities_file: Path | None = None,
    auth_administrators: Sequence[str] = (),
) -> dict[str, str]:
    database = (
        {"kind": "oceanbase", "url": database_url}
        if database_url
        else {"kind": "sqlite", "url": f"sqlite+aiosqlite:///{directory / 'server.db'}"}
    )
    runtime = _runtime_config(parsed, role=role, schedule_seconds=schedule_seconds)
    base_url = proxy_url.rstrip("/") + "/v1"
    dim = int(parsed["pc_embedding_dimension"])
    access_mode = str(parsed["pc_auth_mode"])
    env = _base_env() | {
        "POWERCONTEXT_SERVER_DATABASE": json.dumps(database),
        "POWERCONTEXT_SERVER_WORKSPACE": str(directory),
        "POWERCONTEXT_HOME": str(directory / "home"),
        "POWERCONTEXT_SERVER_LOGGING_FORMAT": "json",
        "POWERCONTEXT_SERVER_METRICS_ENABLED": "true",
        "POWERCONTEXT_SERVER_ACCESS_MODE": access_mode,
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
    if access_mode == "enforced" and auth_identities_file is not None:
        env["POWERCONTEXT_SERVER_AUTH_ENABLED"] = "true"
        env["POWERCONTEXT_SERVER_AUTH_IDENTITIES_FILE"] = str(auth_identities_file.resolve())
        if auth_administrators:
            formatted = [a if ":" in a else f"service:{a}" for a in auth_administrators]
            env["POWERCONTEXT_SERVER_AUTH_ADMINISTRATORS"] = json.dumps(formatted)
            env["POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID"] = auth_administrators[0].split(":", 1)[-1]
    if role == "background" and background_port is not None:
        env["POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT"] = str(background_port)
    return env


def _tool(program: str, package: str, *options: str) -> list[str]:
    return ["uvx", "--python", "3.12", "--from", package, *options, program]


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def _wait_for(
    client: httpx.Client,
    url: str,
    process: subprocess.Popen[bytes],
    service: str,
    *,
    headers: Mapping[str, str] | None = None,
) -> None:
    deadline = time.monotonic() + 90
    req_headers = dict(headers or {})
    while time.monotonic() < deadline and process.poll() is None:
        with suppress(httpx.RequestError):
            if client.get(url, timeout=0.8, headers=req_headers).status_code == 200:
                return
        time.sleep(0.15)
    raise DrillError(f"{service} did not become ready; see its process log")  # noqa: TRY003


def _powercontext_cli() -> list[str]:
    script = Path(sys.executable).with_name("powercontext")
    return [str(script)] if script.is_file() else ["uv", "run", "--locked", "powercontext"]


def _server_command(port: int) -> list[str]:
    return [*_powercontext_cli(), "server", "run", "--no-env-file", "--host", "127.0.0.1", "--port", str(port)]


def _extract_plan_id(stdout: str) -> str | None:
    with suppress(ValueError):
        decoded = json.loads(stdout)
        if isinstance(decoded, dict) and decoded.get("plan_id"):
            return str(decoded["plan_id"])
    for line in stdout.splitlines():
        if "plan_id" not in line:
            continue
        with suppress(ValueError, KeyError, TypeError):
            decoded = json.loads(line)
            if isinstance(decoded, dict) and decoded.get("plan_id"):
                return str(decoded["plan_id"])
        if ":" in line:
            candidate = line.split(":", 1)[1].strip().strip('",')
            if candidate and candidate.lower() != "none":
                return candidate
    return None


def _ensure_remote_db_migrated(env: dict[str, str], directory: Path, *, allow_apply: bool = False) -> None:
    """Check remote DB schema plan and apply migrations only with explicit disposable-DB confirmation."""
    evidence_dir = directory / "db-migrate-evidence"
    evidence_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    common = ["--evidence-dir", str(evidence_dir), "--backup", "skip", "--lock-coordination", "single-host"]
    base_cmd = [*_powercontext_cli(), "server", "db-migrate"]
    plan_proc = subprocess.run(  # noqa: S603 - local powercontext CLI, no shell
        [*base_cmd, "plan", *common],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    (directory / "db-migrate-plan.log").write_text(plan_proc.stdout + "\n" + plan_proc.stderr, encoding="utf-8")
    if plan_proc.returncode != 0:
        raise DrillError(f"db-migrate plan failed (exit {plan_proc.returncode}); see db-migrate-plan.log")  # noqa: TRY003
    plan_id = _extract_plan_id(plan_proc.stdout)
    if not plan_id:
        return
    if not allow_apply:
        raise DrillError(  # noqa: TRY003
            "Remote database has pending schema migrations; pass --allow-remote-migrate to confirm "
            "applying migrations with --backup skip on a disposable database."
        )
    apply_proc = subprocess.run(  # noqa: S603 - local powercontext CLI, no shell
        [*base_cmd, "apply", "--yes", *common, "--plan-id", plan_id, "--maintenance-confirmed"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    (directory / "db-migrate-apply.log").write_text(apply_proc.stdout + "\n" + apply_proc.stderr, encoding="utf-8")
    if apply_proc.returncode != 0:
        raise DrillError(f"db-migrate apply failed (exit {apply_proc.returncode}); see db-migrate-apply.log")  # noqa: TRY003


def _boot(
    stack: ExitStack,
    client: httpx.Client,
    parsed: Mapping[str, Any],
    directory: Path,
    *,
    role_mode: str,
    database_url: str | None = None,
    auth_bundle: Mapping[str, Any] | None = None,
    allow_remote_migrate: bool = False,
) -> tuple[str, dict[str, str], subprocess.Popen[bytes]]:
    proxy_port = _port()
    proxy = _url(proxy_port)
    proxy_env = _base_env() | {
        "CHAOS_PROVIDER_MODE": str(parsed["pc_provider_mode"]),
        "CHAOS_PROVIDER_DEPTH": str(parsed["pc_provider_depth"]),
        "CHAOS_EMBEDDING_DIMENSION": str(int(parsed["pc_embedding_dimension"])),
        "CHAOS_GENERATION_LATENCY_MS": str(float(parsed["pc_provider_llm_ms"])),
        "CHAOS_EMBEDDING_LATENCY_MS": str(float(parsed["pc_provider_embed_ms"])),
        "CHAOS_CANDIDATES_PER_WINDOW": str(int(parsed["pc_candidates_per_window"])),
        "CHAOS_TOPICS_PER_WINDOW": str(int(parsed["pc_topics_per_window"])),
        "CHAOS_SEED": str(int(parsed["pc_seed"])),
        "CHAOS_FAULT_PROFILE": "none",
    }
    if cassette := str(parsed.get("pc_cassette_path") or "").strip():
        proxy_env["CHAOS_CASSETTE_PATH"] = str(Path(cassette).resolve())
    if upstream := str(parsed.get("pc_upstream_url") or "").strip():
        proxy_env["CHAOS_UPSTREAM_URL"] = upstream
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

    env_kwargs: dict[str, Any] = {"database_url": database_url}
    probe_headers: dict[str, str] | None = None
    if auth_bundle is not None:
        env_kwargs["auth_identities_file"] = auth_bundle["identities_path"]
        env_kwargs["auth_administrators"] = (auth_bundle["admin_principal_id"],)
        probe_headers = {"Authorization": f"Bearer {auth_bundle['admin_token']}"}

    api_role = "api" if role_mode == "split" else "all"
    api_env = server_environment(parsed, directory, role=api_role, proxy_url=proxy, **env_kwargs)
    if database_url:
        _ensure_remote_db_migrated(api_env, directory, allow_apply=allow_remote_migrate)

    api_port = _port()
    targets = {"api": _url(api_port)}
    api = _spawn(stack, _server_command(api_port), directory / "server-api.log", api_env)
    if role_mode == "all":
        _wait_for(client, targets["api"] + "/health/ready", api, "Server API", headers=probe_headers)
        return proxy, targets, api

    # Let the API initialize shared storage before starting the background role.
    _wait_for(client, targets["api"] + "/health/live", api, "Server API liveness", headers=probe_headers)
    bg_port = _port()
    targets["background"] = _url(bg_port)
    background = _spawn(
        stack,
        _server_command(bg_port),
        directory / "server-background.log",
        server_environment(
            parsed, directory, role="background", proxy_url=proxy, background_port=bg_port, **env_kwargs
        ),
    )
    _wait_for(
        client, targets["background"] + "/metrics", background, "Server background metrics", headers=probe_headers
    )
    _wait_for(client, targets["api"] + "/health/ready", api, "Server API readiness", headers=probe_headers)
    return proxy, targets, background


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
def _toxiproxy(
    client: httpx.Client,
    *,
    toxiproxy_url: str | None,
    toxiproxy_name: str,
    db_latency_ms: int,
    database_url: str | None,
) -> Iterator[bool]:
    if not (toxiproxy_url and db_latency_ms and database_url):
        yield False
        return
    proxy = toxiproxy_url.rstrip("/") + "/proxies/" + quote(toxiproxy_name, safe="")
    response = client.get(proxy)
    response.raise_for_status()
    listen_port = str(response_json(response).get("listen", "")).rsplit(":", 1)[-1]
    if listen_port != str(urlsplit(database_url).port):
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
                "attributes": {"latency": db_latency_ms, "jitter": 0},
            },
        ).raise_for_status()
        yield True
    finally:
        response = client.delete(collection + "/" + name)
        if response.status_code != 404:
            response.raise_for_status()


def _fault_observed(baseline: Mapping[str, Any], final: Mapping[str, Any]) -> bool:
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


def _call(
    client: httpx.Client,
    api: str,
    directory: Path,
    summary: dict[str, Any],
    redactor: Redactor,
    *,
    headers: Mapping[str, str] | None = None,
) -> Call:
    lock = Lock()
    default_headers = dict(headers or {})

    def call(method: str, path: str, *, name: str, **kwargs: Any) -> httpx.Response:
        if default_headers:
            merged = {**default_headers, **kwargs.pop("headers", {})}
            kwargs["headers"] = merged
        response = _request(client, method, api + path, **kwargs)
        with lock:
            summary["runner_requests"] += 1
        _record_response(directory, response, name, _current_phase(directory), redactor)
        return response

    return call


def _sample_metrics(
    client: httpx.Client,
    targets: Mapping[str, str],
    directory: Path,
    phase: str,
    redactor: Redactor,
    *,
    headers: Mapping[str, str] | None = None,
) -> None:
    req_headers = dict(headers or {})
    for target, url in targets.items():
        response = _request(client, "GET", url + "/metrics", timeout=0.8, headers=req_headers)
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
def _observe_health(
    targets: Mapping[str, str],
    directory: Path,
    redactor: Redactor,
    *,
    headers: Mapping[str, str] | None = None,
) -> Iterator[None]:
    stop = Event()
    errors: list[Exception] = []
    req_headers = dict(headers or {})

    def sample() -> None:
        tracker = ReadinessTracker()
        next_metrics = 0.0
        with httpx.Client(trust_env=False, headers=req_headers) as client:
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
                    _sample_metrics(client, targets, directory, phase, redactor, headers=req_headers)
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
    healthy = [scope for scope in scopes if not scope.get("poison")]
    if len(healthy) <= 1:
        return {
            scope["scope_id"]: {family: observe_processing(call, scope["scope_id"], family) for family in families}
            for scope in healthy
        }

    def probe_one(scope: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        scope_id = scope["scope_id"]
        return scope_id, {family: observe_processing(call, scope_id, family) for family in families}

    with ThreadPoolExecutor(max_workers=min(8, len(healthy))) as pool:
        return dict(pool.map(probe_one, healthy))


def _all_drained(status: Mapping[str, Mapping[str, Any]]) -> bool:
    return bool(status) and all(is_family_drained(sample) for states in status.values() for sample in states.values())


def _flush_pending_families(
    call: Call, status: Mapping[str, Mapping[str, Any]], *, families_to_flush: set[str] | None = None
) -> bool:
    targets = _DEFAULT_FLUSH_FAMILIES if families_to_flush is None else families_to_flush
    flushed = False
    for scope_id, states in status.items():
        for family, sample in states.items():
            if family in targets and not is_family_drained(sample):
                path = f"/v1/{family}/flush"
                call("POST", path, name=path, json={"scope_id": scope_id})
                flushed = True
    return flushed


def _recover_and_drain(
    call: Call,
    scopes: Sequence[dict[str, Any]],
    families: Sequence[str],
    *,
    timeout: float,
    interval: float,
    repeat_flush_families: set[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], bool]:
    deadline = time.monotonic() + timeout
    min_call_window = 0.25 if timeout >= 2.0 else 0.0

    def within_deadline(method: str, path: str, **kwargs: Any) -> Any:
        remaining = deadline - time.monotonic()
        if remaining <= min_call_window:
            return httpx.Response(504)
        return call(method, path, timeout=min(4.0, remaining), **kwargs)

    start = status = _probe_scope_status(within_deadline, scopes, families)
    if _flush_pending_families(within_deadline, start, families_to_flush=repeat_flush_families):
        status = _probe_scope_status(within_deadline, scopes, families)
    while True:
        ready = within_deadline("GET", "/health/ready", name="/health/ready").status_code == 200
        if ready and _all_drained(status) and time.monotonic() <= deadline:
            return start, True
        remaining = deadline - time.monotonic()
        if remaining <= min_call_window:
            return start, False
        if repeat_flush_families:
            _flush_pending_families(within_deadline, status, families_to_flush=repeat_flush_families)
        time.sleep(min(interval, remaining))
        if time.monotonic() >= deadline - min_call_window:
            return start, False
        status = _probe_scope_status(within_deadline, scopes, families)


def _hits(response: httpx.Response) -> int | None:
    data = response_json(response)
    items = data.get("hits", data.get("results", data.get("items")))
    return len(items) if response.status_code == 200 and isinstance(items, list) else None


def _git_revision() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else "unknown"


def _backend_label(database_url: str | None) -> str:
    if not database_url:
        return "sqlite"
    scheme = urlsplit(database_url).scheme.lower()
    if "oceanbase" in scheme or "mysql" in scheme:
        return "oceanbase"
    if "postgres" in scheme:
        return "postgresql"
    return scheme or "remote"


def _proxy_delta(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """Compute phase-isolated provider statistics between two cumulative snapshots."""

    def diff_counts(key: str) -> dict[str, int]:
        a_map = after.get(key) or {}
        b_map = before.get(key) or {}
        out: dict[str, int] = {}
        for k, v in a_map.items():
            delta = int(v) - int(b_map.get(k, 0))
            if delta > 0:
                out[str(k)] = delta
        return out

    requests = diff_counts("requests")
    hist = diff_counts("embed_batch_size_histogram")
    embed_reqs = requests.get("/v1/embeddings", 0)
    embed_inputs = max(0, int(after.get("embed_inputs_total", 0)) - int(before.get("embed_inputs_total", 0)))
    singletons = hist.get("1", 0)
    return {
        "requests": requests,
        "requests_total": sum(requests.values()),
        "schemas": diff_counts("schemas"),
        "embed_inputs_total": embed_inputs,
        "avg_embed_batch_size": round(embed_inputs / embed_reqs, 2) if embed_reqs else 0.0,
        "embed_singleton_share": round(singletons / embed_reqs, 3) if embed_reqs else 0.0,
        "embed_batch_size_histogram": hist,
    }


def _build_scenario(
    config_path: Path,
    parsed: Mapping[str, Any],
    *,
    effective_role: str,
    database_url: str | None,
) -> dict[str, Any]:
    locust_opts = parsed.get("locust") or {}

    def _as_list(val: Any) -> list[str]:
        return [str(item) for item in val] if isinstance(val, list) else ([str(val)] if val else [])

    return {
        "name": config_path.stem,
        "locust_config": config_path.name,
        "role_mode": effective_role,
        "backend": _backend_label(database_url),
        "git_rev": _git_revision(),
        "seed": int(parsed["pc_seed"]),
        "families": list(parsed["families"]),
        "workers": int(parsed["pc_workers"]),
        "window_size": int(parsed["pc_window_size"]),
        "users": int(locust_opts["users"]) if locust_opts.get("users") is not None else None,
        "spawn_rate": float(locust_opts["spawn-rate"]) if locust_opts.get("spawn-rate") is not None else None,
        "run_time": str(locust_opts["run-time"]) if locust_opts.get("run-time") is not None else None,
        "tags": _as_list(locust_opts.get("tags")),
        "exclude_tags": _as_list(locust_opts.get("exclude-tags")),
        "drain_timeout_seconds": float(parsed["pc_drain_timeout_seconds"]),
        "auth_mode": str(parsed["pc_auth_mode"]),
        "atomic_mode": str(parsed["pc_atomic_mode"]),
        "flush_mode": str(parsed["pc_flush_mode"]),
        "dream_enabled": bool(parsed["pc_dream_enabled"]),
        "provider": {
            "mode": str(parsed["pc_provider_mode"]),
            "depth": str(parsed["pc_provider_depth"]),
            "generation_latency_ms": float(parsed["pc_provider_llm_ms"]),
            "embedding_latency_ms": float(parsed["pc_provider_embed_ms"]),
            "candidates_per_window": int(parsed["pc_candidates_per_window"]),
            "topics_per_window": int(parsed["pc_topics_per_window"]),
        },
        "fault": {
            "profile": str(parsed["pc_fault_profile"]),
            "kill_worker": bool(parsed["pc_kill_worker"]),
            "db_latency_ms": int(parsed["pc_db_latency_ms"]),
        },
    }


def _verify_convergence(
    call: Call,
    manifest: Mapping[str, Any],
    hot_scope_records: list[dict[str, Any]],
    families: tuple[str, ...],
    *,
    before_steady: Mapping[str, Mapping[str, Any]],
    drain_start: Mapping[str, Mapping[str, Any]],
    autonomous_drain_snapshot: Mapping[str, Mapping[str, Any]] | None,
    autonomous_drained: bool | None,
    drained: bool,
    seed: int,
    auth_bundle: Mapping[str, Any] | None,
    telemetry: Mapping[str, Any],
) -> dict[str, Any]:
    """Verify final drain, live cursor progression, searchability, and scope isolation."""
    final = _probe_scope_status(call, hot_scope_records, families)
    published = tuple(f for f in families if f in {"topic-memory", "memory"})
    by_scope = {
        scope["scope_id"]: {family: _hits(read_artifacts(call, scope, family)) for family in families}
        for scope in hot_scope_records
    }
    iso_resp = call(
        "POST",
        SCOPES,
        name=SCOPES,
        json={
            "title": "Empty scale isolation scope",
            "summary": "No sources are captured here.",
            "idempotency_key": f"pc-scale-seed{seed}-empty",
        },
    )
    empty_id = response_json(iso_resp).get("scope_id")
    if isinstance(empty_id, str) and auth_bundle is not None:
        call(
            "POST",
            "/v1/access/bindings/create",
            name="/v1/access/bindings/create",
            json={
                "subject": {"type": "service", "id": auth_bundle["admin_principal_id"]},
                "resource": {"type": "scope", "scope_id": empty_id},
                "role": "scope.viewer",
                "idempotency_key": f"pc-scale-seed{seed}-empty-view",
            },
        )
    empty = {"scope_id": empty_id, "query_hint": "conversation"}
    isolated_hits = (
        {family: _hits(read_artifacts(call, empty, family)) for family in families} if isinstance(empty_id, str) else {}
    )

    cursor_advanced = 0
    for scope in hot_scope_records:
        sid = scope["scope_id"]
        advanced = False
        for family in published:
            pre_head = (before_steady.get(sid, {}).get(family) or {}).get("source_head")
            post_cursor = (final.get(sid, {}).get(family) or {}).get("source_cursor")
            if isinstance(pre_head, int) and isinstance(post_cursor, int) and post_cursor > pre_head:
                advanced = True
                break
        if advanced:
            cursor_advanced += 1

    live_captured = int(telemetry.get("live_sources_captured", 0))
    convergence: dict[str, Any] = {
        "scope_count": manifest["total_scopes"],
        "healthy_scope_count": len(hot_scope_records),
        "processing_before_steady": before_steady,
        "processing_at_drain_start": drain_start,
        "processing_final": final,
        "drained": drained and _all_drained(final),
        "cursor_advanced_scopes": cursor_advanced,
        "live_cursors_advanced": True if live_captured == 0 else cursor_advanced > 0,
        "searchable": bool(by_scope and published)
        and all((counts[family] or 0) > 0 for counts in by_scope.values() for family in published),
        "search_hits": {family: sum(counts[family] or 0 for counts in by_scope.values()) for family in families},
        "search_hits_by_scope": by_scope,
        "isolation_hits": isolated_hits,
        "isolated": bool(isolated_hits) and all(hits == 0 for hits in isolated_hits.values()),
    }
    if autonomous_drain_snapshot is not None and autonomous_drained is not None:
        convergence["processing_after_autonomous_drain"] = autonomous_drain_snapshot
        convergence["autonomous_drained"] = autonomous_drained
    return convergence


def _has_fault(parsed: Mapping[str, Any]) -> bool:
    return (
        str(parsed["pc_fault_profile"]) != "none"
        or bool(parsed["pc_kill_worker"])
        or int(parsed["pc_db_latency_ms"]) > 0
    )


def _drive(
    stack: ExitStack,
    client: httpx.Client,
    config_path: Path,
    parsed: Mapping[str, Any],
    directory: Path,
    paths: Sequence[Path],
    checkpoints: dict[str, dict[Path, int]],
    summary: dict[str, Any],
    redactor: Redactor,
    *,
    role_mode: str,
    database_url: str | None,
    auth_bundle: Mapping[str, Any] | None,
    extra_locust_args: Sequence[str],
    allow_remote_migrate: bool,
) -> None:
    families = tuple(parsed["families"])
    seed = int(parsed["pc_seed"])
    admin_headers = {"Authorization": f"Bearer {auth_bundle['admin_token']}"} if auth_bundle is not None else None

    _phase(directory, "boot")
    proxy, targets, worker_parent = _boot(
        stack,
        client,
        parsed,
        directory,
        role_mode=role_mode,
        database_url=database_url,
        auth_bundle=auth_bundle,
        allow_remote_migrate=allow_remote_migrate,
    )
    call = _call(client, targets["api"], directory, summary, redactor, headers=admin_headers)

    _phase(directory, "seed")
    manifest = seed_environment(
        targets["api"],
        config=parsed,
        directory=directory,
        admin_token=auth_bundle["admin_token"] if auth_bundle else None,
        admin_principal_id=auth_bundle["admin_principal_id"] if auth_bundle else None,
        user_principals=auth_bundle["user_principals"] if auth_bundle else (),
    )
    summary["seeding"] = {
        "total_scopes": manifest["total_scopes"],
        "hot_scopes": [s["scope_id"] for s in manifest["hot_scopes"]],
        "direct_hot_scope_ids": manifest.get("direct_hot_scope_ids", []),
        "referenced_hot_scope_ids": manifest.get("referenced_hot_scope_ids", []),
        "seeded_reference_clean_ids": manifest.get("seeded_reference_clean_ids", []),
        "clean_scope_ids": manifest["clean_scope_ids"],
        "total_seeded_memories": manifest["total_seeded_memories"],
        "authz_bindings_created": manifest["authz_bindings_created"],
        "auth_mode": manifest["auth_mode"],
    }
    hot_scope_records = [
        {"scope_id": s["scope_id"], "poison": False, "query_hint": "conversation"} for s in manifest["hot_scopes"]
    ]
    before_steady = _probe_scope_status(call, hot_scope_records, families)
    proxy_before_steady = _stats(client, proxy, "provider")
    fault_before_steady = _stats(client, proxy, "fault")

    fault_active = _has_fault(parsed)
    checkpoints["pre_fault" if fault_active else "pre_steady"] = _caps(paths)
    _phase(directory, "fault" if fault_active else "steady")

    fault_profile = str(parsed["pc_fault_profile"])
    if fault_profile != "none":
        _fault_mode(client, proxy, {"profile": fault_profile, "seed": seed})

    locust_cmd = [
        *_tool("locust", DEFAULT_LOCUST_SPEC),
        "--config",
        str(config_path),
        "--headless",
        "--host",
        targets["api"],
        "--exit-code-on-error",
        "0",
        "--csv",
        str(directory / "locust"),
        "--pc-manifest",
        str(directory / "seed_manifest.json"),
        "--pc-output-dir",
        str(directory),
        "--pc-phase-file",
        str(directory / "phase"),
        "--pc-seed",
        str(seed),
        *extra_locust_args,
    ]
    if auth_bundle is not None:
        locust_cmd.extend(["--pc-token-file", str(auth_bundle["tokens_path"])])
    if bg_url := targets.get("background"):
        locust_cmd.extend(["--pc-background-url", bg_url])

    with ExitStack() as driver:
        driver.enter_context(_observe_health(targets, directory, redactor, headers=admin_headers))
        with _toxiproxy(
            client,
            toxiproxy_url=str(parsed.get("pc_toxiproxy_url") or "") or None,
            toxiproxy_name=str(parsed.get("pc_toxiproxy_name") or "powercontext"),
            db_latency_ms=int(parsed["pc_db_latency_ms"]),
            database_url=database_url,
        ) as latency:
            locust_proc = _spawn(driver, locust_cmd, directory / "locust.log", _base_env())
            if parsed["pc_kill_worker"]:
                while locust_proc.poll() is None:
                    if _kill_one_worker(worker_parent, seed):
                        summary["workers_killed"] += 1
                        break
                    time.sleep(0.1)
            locust_proc.wait()
            summary["locust_exit_code"] = locust_proc.returncode
            fault_after_steady = _stats(client, proxy, "fault")
            summary["fault_observed"] = (
                latency or bool(summary["workers_killed"]) or _fault_observed(fault_before_steady, fault_after_steady)
            )
            checkpoints["fault" if fault_active else "steady"] = _caps(paths)
            if fault_profile != "none":
                _fault_mode(client, proxy, {"profile": "none"})

        proxy_after_steady = _stats(client, proxy, "provider")
        summary["proxy_steady"] = _proxy_delta(proxy_before_steady, proxy_after_steady)

        _phase(directory, "drain")
        drain_timeout = float(parsed["pc_drain_timeout_seconds"])
        autonomous_snapshot: dict[str, dict[str, Any]] | None = None
        autonomous_ok: bool | None = None
        if parsed["pc_flush_mode"] == "never":
            auto_families = tuple(f for f in families if f != "profile")
            drain_start, auto_drained = _recover_and_drain(
                call, hot_scope_records, auto_families, timeout=drain_timeout, interval=1.0, repeat_flush_families=set()
            )
            autonomous_snapshot = _probe_scope_status(call, hot_scope_records, families)
            autonomous_ok = auto_drained and _all_drained({
                sid: {f: autonomous_snapshot[sid][f] for f in auto_families} for sid in autonomous_snapshot
            })
            drained = autonomous_ok
            if "profile" in families:
                _, profile_drained = _recover_and_drain(
                    call,
                    hot_scope_records,
                    ("profile",),
                    timeout=min(drain_timeout, 30.0),
                    interval=1.0,
                    repeat_flush_families={"profile"},
                )
                drained = autonomous_ok and profile_drained
        else:
            drain_start, drained = _recover_and_drain(
                call,
                hot_scope_records,
                families,
                timeout=drain_timeout,
                interval=1.0,
                repeat_flush_families={"topic-memory", "memory", "profile"},
            )

    _phase(directory, "freeze")
    checkpoints["freeze"] = _caps(paths)
    _sample_metrics(client, targets, directory, "freeze", redactor, headers=admin_headers)
    telemetry_path = directory / "locust_telemetry.json"
    telemetry = json.loads(telemetry_path.read_text(encoding="utf-8")) if telemetry_path.is_file() else {}
    summary["locust_telemetry"] = telemetry
    summary["convergence"] = _verify_convergence(
        call,
        manifest,
        hot_scope_records,
        families,
        before_steady=before_steady,
        drain_start=drain_start,
        autonomous_drain_snapshot=autonomous_snapshot,
        autonomous_drained=autonomous_ok,
        drained=drained,
        seed=seed,
        auth_bundle=auth_bundle,
        telemetry=telemetry,
    )
    summary["proxy"] = _stats(client, proxy, "provider")
    summary["fault"] = _stats(client, proxy, "fault")


def run_locust_config(
    config_path: Path,
    directory: Path,
    *,
    database_url: str | None = None,
    role_mode: str | None = None,
    extra_locust_args: Sequence[str] = (),
    overrides: Mapping[str, Any] | None = None,
    baseline_path: Path | None = None,
    allow_remote_migrate: bool = False,
) -> dict[str, Any]:
    """Orchestrate a native Locust ``.conf`` drill with disposable Server, seeder, proxy, and Oracle."""
    config_path = config_path.resolve()
    directory = directory.resolve()
    parsed, normalized_locust_args = apply_cli_overrides(
        parse_locust_conf(config_path),
        list(extra_locust_args),
        explicit_overrides=dict(overrides or {}),
    )
    effective_role = role_mode or str(parsed["pc_role_mode"])
    if effective_role == "split" and not database_url:
        raise ValueError("split roles require a database URL (pass --database-url or override with --role-mode all)")  # noqa: TRY003
    if int(parsed["pc_db_latency_ms"]) > 0 and not database_url:
        raise ValueError("pc-db-latency-ms > 0 requires a database URL")  # noqa: TRY003

    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    paths = [directory / "server-api.log", directory / "server-background.log"]
    secrets = [pw] if (pw := urlsplit(database_url or "").password) else []
    auth_bundle = (
        generate_auth_identities(directory, int(parsed["pc_identities"]), int(parsed["pc_seed"]))
        if parsed["pc_auth_mode"] == "enforced"
        else None
    )
    if auth_bundle is not None:
        secrets.extend(auth_bundle["secrets"])
    redactor = Redactor(secrets)

    scenario = _build_scenario(config_path, parsed, effective_role=effective_role, database_url=database_url)
    summary: dict[str, Any] = {
        "scenario": scenario,
        "seed": int(parsed["pc_seed"]),
        "workers_killed": 0,
        "fault_observed": False,
        "runner_requests": 0,
        "locust_exit_code": None,
    }
    checkpoints: dict[str, dict[Path, int]] = {}
    try:
        with httpx.Client(timeout=15.0, trust_env=False) as client, ExitStack() as stack:
            try:
                _drive(
                    stack,
                    client,
                    config_path,
                    parsed,
                    directory,
                    paths,
                    checkpoints,
                    summary,
                    redactor,
                    role_mode=effective_role,
                    database_url=database_url,
                    auth_bundle=auth_bundle,
                    extra_locust_args=normalized_locust_args,
                    allow_remote_migrate=allow_remote_migrate,
                )
            finally:
                if "freeze" not in checkpoints:
                    checkpoints["freeze"] = _caps(paths)
    except (
        DrillError,
        httpx.HTTPError,
        OSError,
        ValueError,
        RuntimeError,
        psutil.Error,
        subprocess.SubprocessError,
    ) as error:
        summary["runner_error"] = str(error) if isinstance(error, (DrillError, RuntimeError)) else type(error).__name__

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
    summary["expected_http"] = summarize_client_statuses(_rows(directory / "expected_http_statuses.jsonl"))
    summary["response_leaks"] = sum(1 for _ in _rows(directory / "response_leaks.jsonl"))
    summary["locust_stats"] = summarize_locust_stats(directory / "locust_stats.csv")
    summary["total_requests"] = int((summary["locust_stats"].get("aggregated") or {}).get("requests") or 0)
    summary["backlog_timeline"] = summarize_backlog_timeline(_rows(directory / "backlog_timeline.jsonl"))
    summary["flush_windows"] = summarize_flush_windows(_rows(directory / "flush_windows.jsonl"))
    summary["invariants"] = evaluate_invariants(summary)
    if parsed["pc_provider_mode"] == "replay":
        statuses = summary.get("proxy", {}).get("statuses", {})
        misses = statuses.get("424", 0) if statuses else None
        summary["replay_misses"] = misses
        summary["invariants"].append({
            "layer": 0,
            "name": "zero_replay_misses",
            "status": "pass" if misses == 0 else "fail",
        })
    summary = redactor.data(summary)
    baseline = (
        json.loads(baseline_path.read_text(encoding="utf-8")) if baseline_path and baseline_path.is_file() else None
    )
    (directory / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (directory / "report.md").write_text(render_report(summary, baseline=baseline, redactor=redactor), encoding="utf-8")
    return summary
