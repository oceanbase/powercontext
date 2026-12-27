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

"""Seeded scripted and Locust drivers and HTTP-only probes."""

from __future__ import annotations

import importlib
import importlib.util
import json
import math
import os
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from itertools import count
from pathlib import Path
from typing import Any

from evaluation.performance.chaos.corpus import DEFAULT_SEED, FAMILIES, POISON_MARKER, Corpus, ScopePlan, load_corpus
from evaluation.performance.chaos.oracle import Redactor

Call = Callable[..., Any]
HEALTHY = {"ready", "disabled", "leader", "standby"}
FLUSHABLE = {"topic-memory", "memory", "profile"}
SCOPES = "/v1/scopes"
CONTENT = "/v1/sources/content"
OUTCOMES = "/v1/work/outcomes/record"
STATUS = "/v1/scopes/{scope_id}/processing-status"
PROFILE_POLICY = f"{SCOPES}/{{scope_id}}/profile-policy"
WRITE_PHASES = {"warmup", "fault"}


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def append_jsonl(path: Path, row: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def response_json(response: Any) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def readiness(status: int, payload: dict[str, Any]) -> tuple[str, dict[str, str]]:
    checks = payload.get("checks")
    unhealthy = (
        {
            name: str(value)
            for name, value in checks.items()
            if not name.startswith("access_") and str(value) not in HEALTHY
        }
        if isinstance(checks, dict)
        else {}
    )
    if status != 200:
        return "down", unhealthy
    if unhealthy or payload.get("status") != "ready":
        return "degraded", unhealthy
    return "ready", unhealthy


@dataclass
class ReadinessTracker:
    previous: dict[str, tuple[str, dict[str, str]]] = field(default_factory=dict)

    def observe(self, target: str, status: int, payload: dict[str, Any], *, phase: str) -> dict[str, Any] | None:
        state, failing = readiness(status, payload)
        previous, previous_failing = self.previous.get(target, ("unobserved", {}))
        self.previous[target] = state, failing
        if (state, failing) == (previous, previous_failing):
            return None
        event = state if state != previous else "checks_changed"
        if state == "ready" and previous in {"down", "degraded"}:
            event = "recovery"
        return {
            "at": now(),
            "phase": phase,
            "target": target,
            "event": event,
            "state": state,
            "status": status,
            "unhealthy_checks": failing,
        }


_METRIC = re.compile(r'([\w:]+)(?:\{((?:[^"}]|"(?:[^"\\]|\\.)*")*)\})?\s+(\S+)(?:\s+[0-9]+)?$')
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
_SERVER_PREFIX = "powercontext_server_"


def _samples(text: str) -> Iterator[tuple[str, dict[str, str], float]]:
    for line in text.splitlines():
        match = _METRIC.fullmatch(line.strip())
        if not match:
            continue
        name, raw_labels, raw_value = match.groups()
        if not name.startswith(_SERVER_PREFIX):
            continue
        try:
            value = float(raw_value)
        except ValueError:
            continue
        if math.isfinite(value):
            yield name, dict(_LABEL.findall(raw_labels or "")), value


def metrics_snapshot(text: str) -> dict[str, Any]:
    snapshot: dict[str, Any] = {"workers": {}, "queue": {}, "readiness": "unobserved", "dependencies": {}, "totals": {}}
    for name, labels, value in _samples(text):
        family = labels.get("family", "all")
        if name == _SERVER_PREFIX + "artifact_processing_used_workers":
            snapshot["workers"][family] = value
        elif name == _SERVER_PREFIX + "artifact_processing_ready":
            snapshot["queue"][family] = value
        elif name in {_SERVER_PREFIX + "readiness_state", _SERVER_PREFIX + "runtime_readiness_state"} and value == 1:
            snapshot["readiness"] = labels.get("state", "unobserved")
        elif name == _SERVER_PREFIX + "dependency_state" and value == 1 and "dependency" in labels:
            snapshot["dependencies"][labels["dependency"]] = labels.get("state", "unobserved")
        elif name.endswith(("_total", "_count")) and any(
            word in name for word in ("artifact_processing", "provider", "discovery", "http_response", "worker_report")
        ):
            totals = snapshot["totals"]
            totals[name] = totals.get(name, 0.0) + value
    return snapshot


def processing_sample(response: Any) -> dict[str, Any]:
    body = response_json(response)
    progress = body.get("progress")
    if not isinstance(progress, dict):
        progress = {}
    head, cursor = progress.get("source_head"), progress.get("source_cursor")
    return {
        "http_status": response.status_code,
        "state": body.get("state", "unknown"),
        "backlog": head - cursor if isinstance(head, int) and isinstance(cursor, int) else None,
        "source_consumption_applicable": body.get("source_consumption_applicable"),
        "pending": progress.get("pending_inputs") is True or body.get("dream_pending") is True,
    }


def read_artifacts(call: Call, scope: dict[str, Any], family: str) -> Any:
    scope_id = scope["scope_id"]
    if family == "profile":
        # Profiles have readable heads but no search capability.
        label = f"{SCOPES}/{{scope_id}}/artifacts/{{family}}"
        return call("GET", label.format(scope_id=scope_id, family=family), name=label, params={"limit": 1})
    query = scope["query_hint"]
    if family in {"topic-memory", "memory"}:
        path = f"/v1/{family}/search"
        return call("POST", path, name=path, json={"scope_id": scope_id, "query": query})
    label = f"{SCOPES}/{{scope_id}}/artifacts/{{family}}/search"
    return call("POST", label.format(scope_id=scope_id, family=family), name=label, json={"query": query})


def observe_processing(call: Call, scope_id: str, family: str) -> dict[str, Any]:
    return processing_sample(call("GET", STATUS.format(scope_id=scope_id), name=STATUS, params={"family": family}))


def source_payload(corpus: Corpus, scope_id: str, ordinal: int, *, prefix: str = "") -> dict[str, Any]:
    text, _ = corpus.item(ordinal)
    return {
        "scope_id": scope_id,
        "source_id": f"chaos-source-{ordinal}",
        "content": f"{prefix}{text}",
        "metadata": {"origin": "chaos"},
    }


def capture_routes(families: Sequence[str]) -> tuple[str, ...]:
    routes = []
    if FLUSHABLE.intersection(families):
        routes.append(CONTENT)
    if "experience" in families:
        routes.append(OUTCOMES)
    return tuple(routes)


@dataclass(slots=True)
class _ScopeWork:
    plan: ScopePlan
    scope: dict[str, Any]
    next_source: int = 0


@dataclass
class Workload:
    corpus: Corpus
    plans: Sequence[ScopePlan]
    families: Sequence[str] = FAMILIES
    poison_marker: str = POISON_MARKER
    phase: Callable[[], str] = lambda: "warmup"
    record_scope: Callable[[dict[str, Any]], None] = lambda _: None
    record_capture: Callable[[dict[str, Any]], None] = lambda _: None
    reserve_for_fault: bool = False
    scopes: list[dict[str, Any]] = field(default_factory=list, init=False)
    _next_plan: int = field(default=0, init=False)
    _active: _ScopeWork | None = field(default=None, init=False)
    _read_cursor: int = field(default=0, init=False)

    def step(self, call: Call) -> None:
        """Attempt one source batch, then cycle through created scopes for concurrent reads."""
        self._write_step(call)
        if self.scopes:
            self._read(call, self.scopes[self._read_cursor % len(self.scopes)])
            self._read_cursor += 1

    def run_scripted(self, call: Call) -> None:
        """Run the scripted partition and retain the cursor if a scope crosses phases."""
        scope_limit = len(self.plans)
        source_limit = None
        if self.reserve_for_fault and self.phase() == "warmup":
            scope_limit = min(sum(not plan.poison for plan in self.plans), max(1, scope_limit // 2))
            if len(self.plans) == 1:
                source_limit = len(self.plans[0].source_ordinals) // 2

        while self.phase() in WRITE_PHASES:
            if self._active is None:
                if self._next_plan >= scope_limit:
                    return
                plan = self.plans[self._next_plan]
                self._next_plan += 1
                self._active = self._create_scope(call, plan, self.phase())
                if self._active is None:
                    continue
            active = self._active
            ordinals = active.plan.source_ordinals
            limit = len(ordinals) if source_limit is None else source_limit
            while active.next_source < limit and self.phase() in WRITE_PHASES:
                self._capture(call, active, ordinals[active.next_source])
                active.next_source += 1
            self._read(call, active.scope)
            if active.next_source < len(ordinals):
                return
            self._active = None

    def _read(self, call: Call, scope: dict[str, Any]) -> None:
        for family in self.families:
            observe_processing(call, scope["scope_id"], family)
            read_artifacts(call, scope, family)

    def _write_step(self, call: Call) -> None:
        phase = self.phase()
        if phase not in WRITE_PHASES:
            return
        active = self._active
        if active is None:
            if self._next_plan == len(self.plans):
                return
            plan = self.plans[self._next_plan]
            if (
                phase == "warmup"
                and self.reserve_for_fault
                and (plan.poison or self._next_plan >= max(1, len(self.plans) // 2))
            ):
                return
            self._next_plan += 1
            active = self._create_scope(call, plan, phase)
            self._active = active
            if active is None:
                return
        ordinals = active.plan.source_ordinals
        if (
            phase == "warmup"
            and self.reserve_for_fault
            and len(self.plans) == 1
            and (active.next_source >= max(1, len(ordinals) // 2))
        ):
            return
        if active.next_source < len(ordinals) and self.phase() in WRITE_PHASES:
            self._capture(call, active, ordinals[active.next_source])
            active.next_source += 1
        if active.next_source == len(ordinals):
            self._active = None

    def _create_scope(self, call: Call, plan: ScopePlan, phase: str) -> _ScopeWork | None:
        response = call(
            "POST",
            SCOPES,
            name=SCOPES,
            json={
                "title": f"Chaos drill scope {plan.ordinal}",
                "summary": "Disposable scope for a black-box chaos drill.",
                "idempotency_key": plan.scope_key,
            },
        )
        scope_id = response_json(response).get("scope_id")
        if response.status_code not in {200, 201} or not isinstance(scope_id, str):
            return None
        scope = {
            "scope_id": scope_id,
            "scope_key": plan.scope_key,
            "ordinal": plan.ordinal,
            "poison": plan.poison,
            "query_hint": plan.query_hint,
            "phase": phase,
        }
        self.scopes.append(scope)
        self.record_scope(scope.copy())
        if "profile" in self.families and self.phase() in WRITE_PHASES:
            call(
                "PUT",
                PROFILE_POLICY.format(scope_id=scope_id),
                name=PROFILE_POLICY,
                json={"generation_enabled": True, "activation_mode": "automatic", "expected_version": 0},
            )
        return _ScopeWork(plan, scope)

    def _capture(self, call: Call, active: _ScopeWork, ordinal: int) -> None:
        scope_id = active.scope["scope_id"]
        prefix = f"{self.poison_marker} " if active.plan.poison else ""
        flush_families = [family for family in self.families if family in FLUSHABLE]
        for path in capture_routes(self.families):
            phase = self.phase()
            if phase not in WRITE_PHASES:
                return
            payload = (
                source_payload(self.corpus, scope_id, ordinal, prefix=prefix)
                if path == CONTENT
                else self.corpus.task_outcome(scope_id, ordinal, prefix=prefix)
            )
            response = call("POST", path, name=path, json=payload)
            if response.status_code == 202:
                body = response_json(response)
                self.record_capture({
                    "scope_id": scope_id,
                    "ordinal": ordinal,
                    "path": path,
                    "phase": phase,
                    "source": body.get("source"),
                    "position": body.get("position"),
                })
        for family in flush_families:
            if self.phase() not in WRITE_PHASES:
                return
            path = f"/v1/{family}/flush"
            call("POST", path, name=path, json={"scope_id": scope_id})


def _phase() -> str:
    file = os.getenv("CHAOS_PHASE_FILE")
    return Path(file).read_text(encoding="utf-8").strip() if file else "warmup"


def _output(name: str) -> Path:
    return Path(os.environ["CHAOS_OUTPUT_DIR"]) / name


def _targets(host: str) -> dict[str, str]:
    targets = {"api": host}
    if background := os.getenv("CHAOS_BACKGROUND_URL"):
        targets["background"] = background
    return targets


@lru_cache(maxsize=1)
def _locust_inputs() -> tuple[Corpus, list[ScopePlan]]:
    path = os.getenv("CHAOS_CORPUS_DIR")
    corpus = load_corpus(Path(path) if path else None, seed_tasks=os.getenv("CHAOS_SEED_TASKS") == "1")
    plans = corpus.plan(
        int(os.getenv("CHAOS_SEED", str(DEFAULT_SEED))),
        agents=int(os.getenv("CHAOS_AGENTS", "1")),
        scopes_per_agent=int(os.getenv("CHAOS_SCOPES_PER_AGENT", "2")),
        sources_per_scope=int(os.getenv("CHAOS_SOURCES_PER_SCOPE", "4")),
        poison_ratio=float(os.getenv("CHAOS_POISON_RATIO", "0")),
        run_tag=os.getenv("CHAOS_RUN_TAG", "seed"),
    )
    return corpus, plans


# Locust loads this file by stem. Importing it by package name leaves gevent out of tests and the scripted runner.
_locust = importlib.import_module("locust") if __name__ == "workload" and importlib.util.find_spec("locust") else None
_HttpUser: Any = _locust.HttpUser if _locust else object
_task = _locust.task if _locust else lambda fn: fn
_agents = count()


@lru_cache(maxsize=1)
def _redactor() -> Redactor:
    return Redactor()


def _record_response(response: Any, *, name: str, phase: str) -> None:
    row = {"at": now(), "route": name, "phase": phase, "status": response.status_code}
    if response.status_code == 0 or response.status_code >= 400:
        append_jsonl(_output("client_http_errors.jsonl"), row)
    if _redactor().has_leak(response.text):
        append_jsonl(_output("response_leaks.jsonl"), row)


class ReadinessProber(_HttpUser):
    fixed_count = 1
    wait_time = _locust.constant_pacing(0.2) if _locust else None

    def on_start(self) -> None:
        self.tracker = ReadinessTracker()

    @_task
    def poll(self) -> None:
        for target, url in _targets(self.host).items():
            path = "/health/ready" if target == "api" else "/metrics"
            name = f"{target}:{path}:readiness"
            response = self.client.get(url + path, name=name, timeout=1.0)
            phase = _phase()
            _record_response(response, name=name, phase=phase)
            if target == "api":
                payload = response_json(response)
            else:
                snapshot = metrics_snapshot(response.text)
                payload = {"status": snapshot["readiness"], "checks": snapshot["dependencies"]}
            if record := self.tracker.observe(target, response.status_code, payload, phase=phase):
                append_jsonl(_output("readiness.jsonl"), record)


class MetricsSampler(_HttpUser):
    fixed_count = 1
    wait_time = _locust.constant_pacing(1.0) if _locust else None

    @_task
    def scrape(self) -> None:
        for target, url in _targets(self.host).items():
            name = f"{target}:/metrics"
            response = self.client.get(url + "/metrics", name=name, timeout=0.8)
            phase = _phase()
            _record_response(response, name=name, phase=phase)
            snapshot = metrics_snapshot(response.text) if response.status_code == 200 else {}
            append_jsonl(
                _output("metrics_timeline.jsonl"),
                {"at": now(), "phase": phase, "target": target, "status": response.status_code, **snapshot},
            )


class AgentWorkloadUser(_HttpUser):
    wait_time = _locust.constant_pacing(0.65) if _locust else None

    def on_start(self) -> None:
        corpus, all_plans = _locust_inputs()
        agent_id = next(_agents)
        self.workload = Workload(
            corpus,
            [plan for plan in all_plans if plan.agent == agent_id],
            families=tuple(os.getenv("CHAOS_FAMILIES", ",".join(FAMILIES)).split(",")),
            poison_marker=os.getenv("CHAOS_POISON_MARKER", POISON_MARKER),
            phase=_phase,
            record_scope=lambda row: append_jsonl(_output("scopes.jsonl"), row),
            record_capture=lambda row: append_jsonl(_output("captures.jsonl"), row),
            reserve_for_fault=os.getenv("CHAOS_RESERVE_FOR_FAULT") == "1",
        )

    @_task
    def work(self) -> None:
        self.workload.step(self._request)

    def _request(self, method: str, path: str, *, name: str, **kwargs: Any) -> Any:
        response = self.client.request(method, path, name=name, timeout=4.0, **kwargs)
        _record_response(response, name=name, phase=_phase())
        return response


if _locust:

    @_locust.events.test_start.add_listener
    def _started(environment: Any, **kwargs: Any) -> None:
        _output("locust.started").touch()
