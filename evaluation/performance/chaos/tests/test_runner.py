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

"""Exercise the public runner configuration and its process and HTTP boundaries."""

from __future__ import annotations

import asyncio
import json
import signal
import subprocess
import sys
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import httpx
import psutil
import pytest

from evaluation.performance.chaos.__main__ import parse_args
from evaluation.performance.chaos.provider import CHAT, ProviderAddon, ProviderSettings
from evaluation.performance.chaos.runner import (
    _kill_one_worker,
    _recover_and_drain,
    _stop,
    _toxiproxy,
    server_environment,
)
from evaluation.performance.chaos.spec import DEFAULT_ABLATION_SUITE, PRESETS, FaultSpec


@pytest.mark.parametrize(
    "preset,mode,workers", [("scale-topic-60w", "locust", 60), ("replay-regression", "scripted", 2)]
)
def test_cli_preset_and_seed_override(tmp_path: Path, preset: str, mode: str, workers: int) -> None:
    output = tmp_path / "custom"
    (spec,), directory, suite = parse_args(["--preset", preset, "--seed", "721", "--output-dir", str(output)])
    assert not suite
    assert directory == output
    assert spec.name == preset
    assert spec.workload.seed == 721
    assert spec.workload.mode == mode
    assert spec.workload.workers == workers
    assert spec.provider.mode == ("replay" if mode == "scripted" else "synthetic")
    if mode == "locust":
        assert spec.workload.agents * spec.workload.scopes_per_agent == 200


def test_ablation_suite_applies_overrides_to_every_preset(tmp_path: Path) -> None:
    specs, _, suite = parse_args(["--ablation-suite", "--seed", "9", "--output-dir", str(tmp_path / "suite")])
    assert suite
    assert [spec.name for spec in specs] == [spec.name for spec in DEFAULT_ABLATION_SUITE]
    assert {spec.workload.seed for spec in specs} == {9}


def test_kill_worker_only_signals_spawned_worker_descendant() -> None:
    child = "import time; time.sleep(30)"
    launcher = (
        "import subprocess, sys; "
        f"worker = subprocess.Popen([sys.executable, '-c', {child!r}, '--multiprocessing-fork']); "
        f"helper = subprocess.Popen([sys.executable, '-c', {child!r}]); "
        "print(worker.pid, helper.pid, flush=True); print(worker.wait(), flush=True); helper.wait()"
    )
    with (
        subprocess.Popen([sys.executable, "-c", launcher], stdout=subprocess.PIPE, start_new_session=True) as parent,  # noqa: S603
        subprocess.Popen([sys.executable, "-c", child, "--multiprocessing-fork"], start_new_session=True) as unrelated,  # noqa: S603
    ):
        try:
            assert parent.stdout is not None
            worker_pid, helper_pid = map(int, parent.stdout.readline().split())
            assert _kill_one_worker(parent, seed=42)
            assert int(parent.stdout.readline()) == -signal.SIGKILL
            assert not psutil.pid_exists(worker_pid)
            assert psutil.Process(helper_pid).is_running()
            assert parent.poll() is None
            assert unrelated.poll() is None
        finally:
            _stop(parent)
            _stop(unrelated)


class _DrainServer:
    def __init__(self, *, ready_after: int = 1, auto_drain: bool = True) -> None:
        self.ready_after = ready_after
        self.auto_drain = auto_drain
        self.ready_calls = 0
        self.flushes: list[tuple[str, str]] = []

    def call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if path == "/health/ready":
            self.ready_calls += 1
            return httpx.Response(200 if self.ready_calls >= self.ready_after else 503)
        if method == "POST":
            self.flushes.append((path.split("/")[2], kwargs["json"]["scope_id"]))
            return httpx.Response(200)
        family = kwargs["params"]["family"]
        scope = path.split("/")[3]
        assert scope == "healthy", "poison scopes must not hold the drain open"
        drained = self.auto_drain and (
            self.ready_calls > 0 if family == "topic-memory" else (family, scope) in self.flushes
        )
        return httpx.Response(
            200, json={"state": "idle", "progress": {"source_head": 1, "source_cursor": int(drained)}}
        )


def test_recovery_flushes_sync_families_and_exits_when_ready_and_drained() -> None:
    server = _DrainServer(ready_after=3)
    before = time.monotonic()
    start, drained = _recover_and_drain(
        server.call,
        [{"scope_id": "healthy", "poison": False}, {"scope_id": "toxic", "poison": True}],
        ("topic-memory", "memory", "profile"),
        timeout=2,
        interval=0.015,
    )
    assert drained
    assert time.monotonic() - before < 1
    assert server.ready_calls == 3
    assert start["healthy"]["memory"]["backlog"] == 1
    assert server.flushes == [("memory", "healthy"), ("profile", "healthy")]


def test_poll_stops_at_drain_timeout_without_reissuing_flushes() -> None:
    server = _DrainServer(auto_drain=False)
    before = time.monotonic()
    _, drained = _recover_and_drain(
        server.call,
        [{"scope_id": "healthy", "poison": False}],
        ("memory",),
        timeout=0.12,
        interval=0.02,
    )
    assert not drained
    assert 0.12 <= time.monotonic() - before < 0.65
    assert server.ready_calls >= 2
    assert server.flushes == [("memory", "healthy")]


@pytest.mark.parametrize("interrupt", [False, True])
def test_toxiproxy_adds_and_removes_only_its_own_latency(interrupt: bool) -> None:
    toxics: dict[str, Any] = {"existing": {}}
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def reply(self, code: int, body: dict[str, Any]) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self) -> None:
            calls.append(("GET", self.path))
            self.reply(200, {"listen": "127.0.0.1:2881"})

        def do_POST(self) -> None:
            calls.append(("POST", self.path))
            toxic = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            toxics[toxic["name"]] = toxic
            self.reply(201, toxic)

        def do_DELETE(self) -> None:
            calls.append(("DELETE", self.path))
            del toxics[self.path.rsplit("/", 1)[-1]]
            self.send_response(204)
            self.end_headers()

    class Interrupted(Exception):
        pass

    name = ""
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, httpx.Client(trust_env=False) as client:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            spec = replace(
                PRESETS["control"],
                database_url="mysql+aiomysql://127.0.0.1:2881/drill",
                fault=FaultSpec(
                    db_latency_ms=120,
                    toxiproxy_url=f"http://127.0.0.1:{server.server_port}",
                ),
            )
            try:
                with _toxiproxy(client, spec) as active:
                    assert active
                    (name,) = toxics.keys() - {"existing"}
                    assert toxics[name] == {
                        "name": name,
                        "type": "latency",
                        "stream": "downstream",
                        "toxicity": 1,
                        "attributes": {"latency": 120, "jitter": 0},
                    }
                    if interrupt:
                        raise Interrupted  # noqa: TRY301 - exercise exceptional context exit
            except Interrupted:
                assert interrupt
        finally:
            server.shutdown()
            thread.join()
    assert toxics == {"existing": {}}
    assert calls == [
        ("GET", "/proxies/powercontext"),
        ("POST", "/proxies/powercontext/toxics"),
        ("DELETE", f"/proxies/powercontext/toxics/{name}"),
    ]


def test_split_server_environment(tmp_path: Path) -> None:
    spec = replace(PRESETS["control"], role_mode="split", database_url="mysql+aiomysql://127.0.0.1:2881/drill")
    proxy = "http://127.0.0.1:12345"
    background = server_environment(spec, tmp_path, role="background", background_port=9187, proxy_url=proxy)
    api = server_environment(spec, tmp_path, role="api", proxy_url=proxy)
    assert background["POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT"] == "9187"
    assert "POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT" not in api
    for role, env in (("api", api), ("background", background)):
        assert env["POWERCONTEXT_SERVER_LOGGING_FORMAT"] == "json"
        assert env["POWERCONTEXT_SERVER_METRICS_ENABLED"] == "true"
        config = json.loads(env["POWERCONTEXT_SERVER_RUNTIME"])
        assert config["experience_schedule_seconds"] == 2.0
        assert config["artifact_processing_role"] == role


def test_recorded_reconciliation_replays_against_fresh_server_artifact_ids(tmp_path: Path) -> None:
    old_id = "art_" + "a" * 32
    new_id = "art_" + "b" * 32
    cassette = tmp_path / "cassette.jsonl"

    def payload(artifact_id: str, content: str = "The retained fact.") -> dict[str, Any]:
        return {
            "response_format": {
                "type": "json_schema",
                "json_schema": {"schema": {"title": "AtomicMemoryReconciliationOutput"}},
            },
            "messages": [
                {
                    "role": "user",
                    "content": json.dumps({
                        "evidence": [{"artifact_ref": {"artifact_id": artifact_id}, "content": content}],
                    }),
                }
            ],
        }

    def upstream(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == payload(old_id)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"compared_ids": [old_id]})}}]})

    recorder = ProviderAddon(
        ProviderSettings(mode="record", cassette_path=cassette, upstream_url="http://127.0.0.1:9"),
        transport=httpx.MockTransport(upstream),
    )
    assert asyncio.run(recorder.model_request(CHAT, payload(old_id))).status == 200
    replay = ProviderAddon(ProviderSettings(mode="replay", cassette_path=cassette))
    hit = asyncio.run(replay.model_request(CHAT, payload(new_id)))
    assert hit.status == 200
    assert json.loads(hit.body["choices"][0]["message"]["content"]) == {"compared_ids": [new_id]}
    assert asyncio.run(replay.model_request(CHAT, payload(new_id, "Different evidence."))).status == 424
