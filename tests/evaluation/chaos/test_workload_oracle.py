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

"""Observable contracts for the seeded HTTP workload and locked-window oracle."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from evaluation.performance.chaos.corpus import POISON_MARKER, Corpus, ScopePlan, load_corpus
from evaluation.performance.chaos.oracle import (
    OUTPUT_CANARY,
    analyze_server_logs,
    evaluate_invariants,
    is_family_drained,
    render_suite_report,
    summarize_client_statuses,
    summarize_metrics_timeline,
    summarize_readiness,
)
from evaluation.performance.chaos.workload import (
    CONTENT,
    OUTCOMES,
    PROFILE_POLICY,
    SCOPES,
    STATUS,
    AgentWorkloadUser,
    ReadinessTracker,
    Workload,
    metrics_snapshot,
    processing_sample,
    readiness,
    run_scripted_workload,
)
from powercontext.http._generated.models import PutProfilePolicyRequest, RecordTaskOutcomeRequest


@pytest.fixture
def corpus() -> Corpus:
    return Corpus(tuple((f"Speaker: reproducible turn {i}", f"reproducible turn {i}") for i in range(9)), 1, 9)


def test_seeded_public_corpus_plan_reproduces_300_scopes_without_collisions() -> None:
    corpus = load_corpus(seed_tasks=True)

    def plan(seed: int) -> list[ScopePlan]:
        return corpus.plan(seed, agents=60, scopes_per_agent=5, sources_per_scope=6, poison_ratio=0.27)

    plans = plan(42)
    repeated = plan(42)
    different = plan(43)
    assert json.dumps([asdict(plan) for plan in plans]) == json.dumps([asdict(plan) for plan in repeated])
    assert [plan.ordinal for plan in plans] != [plan.ordinal for plan in different]
    assert {p.ordinal for p in plans if p.poison} != {p.ordinal for p in different if p.poison}
    assert len({p.scope_key for p in plans}) == len({p.ordinal for p in plans}) == len(plans) == 300
    assert len({ordinal for p in plans for ordinal in p.source_ordinals}) == 1800
    assert {(p.agent, p.scope_index) for p in plans} == {(agent, index) for agent in range(60) for index in range(5)}
    assert sum(p.poison for p in plans) == 81
    assert all(p.query_hint in corpus.item(p.source_ordinals[0])[0] for p in plans)
    assert all(p.scope_key == f"chaos-seed-s42-a{p.agent}-i{p.scope_index}" for p in plans)
    assert corpus.objectives


@pytest.mark.parametrize("ratio, expected", [(0, 0), (0.5, 2), (1, 5)])
def test_plan_poison_ratio_and_run_tag(corpus: Corpus, ratio: float, expected: int) -> None:
    plans = corpus.plan(42, agents=1, scopes_per_agent=5, sources_per_scope=1, poison_ratio=ratio, run_tag="control")
    assert sum(p.poison for p in plans) == expected
    assert all(p.scope_key.startswith("chaos-control-s42-") for p in plans)


def test_local_sessions_require_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "conversation.jsonl").write_text(
        '{"message":{"role":"user","content":[{"text":"Local only turn"}]}}\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    assert not any("Local only turn" in text for text, _ in load_corpus().items)
    assert load_corpus(tmp_path).items == (("user: Local only turn", "Local only turn"),)


@dataclass
class Response:
    status_code: int
    payload: dict[str, Any]
    text: str = ""

    def json(self) -> dict[str, Any]:
        return self.payload


class Wire:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def __call__(self, method: str, path: str, *, name: str, **kwargs: Any) -> Response:
        self.requests.append({"method": method, "path": path, "name": name, **kwargs})
        if name == SCOPES:
            return Response(201, {"scope_id": kwargs["json"]["idempotency_key"]})
        if name in {CONTENT, OUTCOMES}:
            return Response(202, {"position": len(self.requests), "source": kwargs["json"]["source_id"]})
        return Response(200, {})


def _script(
    wire: Any, corpus: Corpus, plans: list[ScopePlan], families: tuple[str, ...], phase_fn: Any = lambda: "fault"
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    scopes: list[dict[str, Any]] = []
    captures: list[dict[str, Any]] = []
    run_scripted_workload(
        wire,
        corpus,
        plans,
        families=families,
        phase_fn=phase_fn,
        record_scope=scopes.append,
        record_capture=captures.append,
        poison_marker=POISON_MARKER,
    )
    return scopes, captures


def test_scripted_workload_replays_exact_trace_and_real_payload_schemas(corpus: Corpus) -> None:
    plans = corpus.plan(7, agents=3, scopes_per_agent=2, sources_per_scope=3, poison_ratio=0.5)
    first, repeat = Wire(), Wire()
    families = ("profile", "experience")
    scopes, captures = _script(first, corpus, plans, families)
    assert _script(repeat, corpus, plans, families) == (scopes, captures)
    assert first.requests == repeat.requests
    assert [scope["scope_key"] for scope in scopes] == [p.scope_key for p in plans]
    assert [r["ordinal"] for r in captures if r["path"] == OUTCOMES] == [i for p in plans for i in p.source_ordinals]
    assert all(r.get("params", {}).get("family") in families for r in first.requests if r["name"] == STATUS)
    assert {r["name"] for r in first.requests} == {
        SCOPES,
        PROFILE_POLICY,
        CONTENT,
        OUTCOMES,
        "/v1/profile/flush",
        STATUS,
        "/v1/scopes/{scope_id}/artifacts/{family}",
        "/v1/scopes/{scope_id}/artifacts/{family}/search",
    }
    poison_keys = {p.scope_key for p in plans if p.poison}
    for request in first.requests:
        if request["name"] == OUTCOMES:
            outcome = RecordTaskOutcomeRequest.model_validate(request["json"])
            assert (POISON_MARKER in outcome.outcome.objective) is (outcome.scope_id in poison_keys)
        if request["name"] == PROFILE_POLICY:
            policy = PutProfilePolicyRequest.model_validate(request["json"])
            assert policy.generation_enabled and policy.expected_version == 0 and policy.activation_mode == "automatic"
    experience_only = Wire()
    _script(experience_only, corpus, plans[:1], ("experience",))
    assert {r["name"] for r in experience_only.requests} == {
        SCOPES,
        OUTCOMES,
        STATUS,
        "/v1/scopes/{scope_id}/artifacts/{family}/search",
    }


def test_scripted_stops_all_mutations_if_capture_crosses_into_drain(corpus: Corpus) -> None:
    plans = corpus.plan(42, agents=1, scopes_per_agent=2, sources_per_scope=4, poison_ratio=0)
    phase = "fault"
    wire = Wire()

    def call(method: str, path: str, *, name: str, **kwargs: Any) -> Response:
        nonlocal phase
        response = wire(method, path, name=name, **kwargs)
        if name == CONTENT:
            phase = "drain"
        return response

    scopes, captures = _script(call, corpus, plans, ("memory", "experience"), lambda: phase)
    assert [r["name"] for r in wire.requests] == [
        SCOPES,
        CONTENT,
        STATUS,
        "/v1/memory/search",
        STATUS,
        "/v1/scopes/{scope_id}/artifacts/{family}/search",
    ]
    assert len(scopes) == len(captures) == 1
    assert wire.requests[3]["json"]["query"] == plans[0].query_hint


def test_incremental_workload_reserves_poison_for_fault_and_is_read_only_in_drain(corpus: Corpus) -> None:
    plans = corpus.plan(42, agents=1, scopes_per_agent=2, sources_per_scope=2, poison_ratio=0.5)
    phase = "warmup"
    wire = Wire()
    workload = Workload(corpus, plans, families=("topic-memory",), phase=lambda: phase, reserve_for_fault=True)
    for _ in range(5):
        workload.step(wire)
    assert len(workload.scopes) == 1 and not workload.scopes[0]["poison"]
    assert all(POISON_MARKER not in r["json"]["content"] for r in wire.requests if r["name"] == CONTENT)
    phase = "fault"
    workload.step(wire)
    assert workload.scopes[1]["poison"]
    assert any(POISON_MARKER in r["json"]["content"] for r in wire.requests if r["name"] == CONTENT)
    phase = "drain"
    offset = len(wire.requests)
    workload.step(wire)
    assert [r["name"] for r in wire.requests[offset:]] == [STATUS, "/v1/topic-memory/search"]


def test_locust_request_evidence_records_status_phase_and_only_safe_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CHAOS_OUTPUT_DIR", str(tmp_path))
    phase = tmp_path / "phase"
    phase.write_text("fault", encoding="utf-8")
    monkeypatch.setenv("CHAOS_PHASE_FILE", str(phase))
    responses = iter((Response(422, {}, OUTPUT_CANARY), Response(500, {}), Response(503, {})))
    user = AgentWorkloadUser()
    user.client = SimpleNamespace(request=lambda *args, **kwargs: next(responses))
    for _ in range(3):
        user._request("GET", "/v1/scopes/private-id", name=STATUS)
    errors = (tmp_path / "client_http_errors.jsonl").read_text(encoding="utf-8")
    statuses = summarize_client_statuses(json.loads(line) for line in errors.splitlines())
    assert statuses["http_statuses_by_phase"] == {"fault": {"422": 1, "500": 1, "503": 1}}
    leaks = (tmp_path / "response_leaks.jsonl").read_text(encoding="utf-8")
    assert json.loads(leaks)["status"] == 422
    assert all(secret not in errors + leaks for secret in (OUTPUT_CANARY, "private-id"))


def test_readiness_distinguishes_access_metadata_dependency_states_and_recovery() -> None:
    checks = {"server": "ready", "artifact_scheduler": "leader", "access_mode": "isolated", "access_policy": "strict"}
    ready = {"status": "ready", "checks": checks}
    standby = {"status": "ready", "checks": {**checks, "artifact_scheduler": "standby"}}
    degraded = {"status": "degraded", "checks": {**checks, "artifact_scheduler": "unavailable"}}
    assert readiness(200, ready) == readiness(200, standby) == ("ready", {})
    assert readiness(200, degraded) == ("degraded", {"artifact_scheduler": "unavailable"})
    assert readiness(503, degraded) == ("down", {"artifact_scheduler": "unavailable"})
    tracker = ReadinessTracker()
    rows = [
        tracker.observe("api", status, payload, phase="fault")
        for status, payload in (
            (200, ready),
            (200, standby),
            (200, degraded),
            (503, degraded),
            (200, ready),
        )
    ]
    assert [row["event"] if row is not None else None for row in rows] == [
        "ready",
        None,
        "degraded",
        "down",
        "recovery",
    ]
    assert summarize_readiness(row for row in rows if row is not None) == {
        "api": {"ready": 1, "degraded": 1, "down": 1, "recovery": 1}
    }


def test_metrics_observation_preserves_workers_queue_and_readiness() -> None:
    snapshot = metrics_snapshot(
        'powercontext_server_artifact_processing_used_workers{family="memory"} 2\n'
        'powercontext_server_artifact_processing_ready{family="memory"} 3\n'
        'powercontext_server_readiness_state{state="ready"} 1\n'
        'powercontext_server_dependency_state{dependency="artifact_scheduler",state="leader"} 1\n'
        'powercontext_server_artifact_processing_dispatched_total{family="memory"} 12\n'
    )
    summary = summarize_metrics_timeline([{"target": "api", "status": 200, "phase": "fault", **snapshot}])
    assert summary["peak_active_workers"] == 2
    assert summary["peak_queue_depth"] == 3
    assert summary["targets"]["api"]["samples"] == 1
    assert summary["readiness_timeline"][0]["dependencies"] == {"artifact_scheduler": "leader"}


@pytest.mark.parametrize(
    ("status", "state", "pending", "positions", "applicable", "drained"),
    [
        (200, "pending", False, (4, 4), True, True),
        (200, "pending", False, None, False, True),
        (200, "pending", False, (4, 3), True, False),
        (200, "ready", True, (4, 4), True, False),
        (503, "ready", False, (4, 4), True, False),
        (200, "blocked", False, None, False, False),
        (200, "failed", False, None, False, False),
        (200, "unknown", False, None, False, False),
    ],
)
def test_drain_predicate_tracks_real_processing_samples(
    status: int, state: str, pending: bool, positions: tuple[int, int] | None, applicable: bool, drained: bool
) -> None:
    progress = (
        None
        if positions is None
        else {"source_head": positions[0], "source_cursor": positions[1], "pending_inputs": pending}
    )
    sample = processing_sample(
        Response(
            status,
            {
                "state": state,
                "source_consumption_applicable": applicable,
                "progress": progress,
            },
        )
    )
    assert is_family_drained(sample) is drained


def _log_bytes(*statuses: int) -> bytes:
    return b"".join(
        json.dumps(
            {"event": "transport.request.completed", "status_code": code, "message": "观测"}, ensure_ascii=False
        ).encode()
        + b"\n"
        for code in statuses
    )


def test_server_log_oracle_counts_exact_statuses_and_never_post_freeze_bytes(tmp_path: Path) -> None:
    log = tmp_path / "server.log"
    before, during, after = _log_bytes(200, 201, 202, 400), _log_bytes(503, 422), _log_bytes(404, 500)
    final = before + during + after
    # Freeze took place inside the first teardown line. Even valid JSON without a newline is not a record.
    partial = _log_bytes(503)[:-1]
    log.write_bytes(final + partial + b"\n" + f"{OUTPUT_CANARY} database is locked\n".encode() + _log_bytes(500))
    unlisted = tmp_path / "unlisted.log"
    unlisted.write_bytes(_log_bytes(500))
    evidence = analyze_server_logs(
        [log, unlisted],
        max_bytes_by_path={log: len(final) + len(partial)},
        phase_log_bytes={"warmup": {log: len(before)}, "fault": {log: len(before + during)}},
    )
    assert evidence["http_statuses"] == {str(status): 1 for status in (200, 201, 202, 400, 404, 422, 500, 503)}
    assert evidence["http_statuses_by_phase"] == {
        "warmup": {"200": 1, "201": 1, "202": 1, "400": 1},
        "fault": {"503": 1, "422": 1},
        "drain": {"404": 1, "500": 1},
    }
    assert evidence["log_leaks"] == evidence["db_lock_errors"] == 0
    log.write_bytes(before + partial)
    assert analyze_server_logs([log], warmup={log: len(before)})["http_statuses_by_phase"] == {
        "warmup": {"200": 1, "201": 1, "202": 1, "400": 1}
    }


def _summary(*, workload: str = "locust", fault: str = "none", allow_503: bool = True) -> dict[str, Any]:
    return {
        "scenario": {
            "name": "oracle-probe",
            "workload": {"mode": workload, "seed": 51, "families": ("memory",)},
            "provider": {"mode": "record", "depth": "deep"},
            "fault": {"profile": fault},
            "oracle": {"allow_fault_http_503": allow_503},
        },
        "locust_exit_code": 0,
        "scripted_completed": True,
        "total_requests": 8,
        "provider_requests": 2,
        "unsupported_schemas": {},
        "warmup": {"clean": True},
        "fault_observed": True,
        "readiness": {"api": {"ready": 1}},
        "metrics": {"targets": {"api": {"samples": 1}}},
        "server_logs": {"db_lock_errors": 0, "log_leaks": 0, "worker_crashes": 0},
        "convergence": {"drained": True, "searchable": True, "isolated": True, "idempotent": True},
    }


def _checks(summary: dict[str, Any]) -> dict[str, str]:
    return {check["name"]: check["status"] for check in evaluate_invariants(summary)}


@pytest.mark.parametrize(
    ("origin", "status", "invariant"),
    [
        ("server_logs", 404, "no_unexpected_http_4xx"),
        ("client_http", 422, "no_unexpected_http_4xx"),
        ("server_logs", 500, "no_unexpected_http_500"),
        ("client_http", 500, "no_unexpected_http_500"),
    ],
)
def test_http_4xx_and_500_fail_even_during_fault(origin: str, status: int, invariant: str) -> None:
    summary = _summary(fault="burst_429_503")
    summary.setdefault(origin, {}).update(summarize_client_statuses([{"status": status, "phase": "fault"}]))
    assert _checks(summary)[invariant] == "fail"


@pytest.mark.parametrize(
    ("profile", "allow", "phase", "status"),
    [
        ("burst_429_503", True, "fault", "pass"),
        ("burst_429_503", True, "warmup", "fail"),
        ("burst_429_503", True, "drain", "fail"),
        ("burst_429_503", True, "unclassified", "fail"),
        ("burst_429_503", False, "fault", "fail"),
        ("none", True, "fault", "fail"),
    ],
)
def test_only_configured_fault_window_can_allow_503(profile: str, allow: bool, phase: str, status: str) -> None:
    evidence = summarize_client_statuses([{"status": 503, "phase": phase}])
    summary = _summary(fault=profile, allow_503=allow)
    summary["server_logs"].update(evidence)
    summary["client_http"] = evidence
    assert _checks(summary)["no_unexpected_http_503"] == status


def test_traffic_and_fault_requirements_and_reproduction_hint() -> None:
    locust = _summary(fault="burst_429_503")
    assert set(_checks(locust).values()) == {"pass"}
    for field, value, check in (
        ("locust_exit_code", 1, "runner_and_workload_completed"),
        ("total_requests", 0, "workload_and_provider_requests"),
        ("provider_requests", 0, "workload_and_provider_requests"),
        ("unsupported_schemas", {"unknown": 1}, "all_structured_schemas_supported"),
        ("warmup", {"clean": False}, "warmup_baseline_clean"),
        ("readiness", {}, "readiness_and_metrics_observed"),
        ("metrics", {}, "readiness_and_metrics_observed"),
        ("fault_observed", False, "configured_fault_observed"),
    ):
        assert _checks(locust | {field: value})[check] == "fail"
    scripted = _summary(workload="scripted", fault="burst_429_503") | {"locust_exit_code": None}
    assert _checks(scripted)["runner_and_workload_completed"] == "pass"
    assert _checks(scripted | {"scripted_completed": False})["runner_and_workload_completed"] == "fail"
    report = render_suite_report([scripted | {"runner_error": OUTPUT_CANARY}])
    assert "Seed: `51` · Workload: `scripted` · Provider: `record` (`deep`) · Fault: `burst_429_503`" in report
    assert "`--seed 51`" in report
    assert "Runner failure: [REDACTED]" in report
    assert OUTPUT_CANARY not in report
