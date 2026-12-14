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

"""Observable contracts for HTTP readiness/metrics probes and the locked-window oracle."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from evaluation.performance.chaos import OUTPUT_CANARY
from evaluation.performance.chaos.oracle import (
    analyze_server_logs,
    evaluate_invariants,
    is_family_drained,
    render_report,
    summarize_client_statuses,
    summarize_metrics_timeline,
    summarize_readiness,
)
from evaluation.performance.chaos.probes import (
    ReadinessTracker,
    metrics_snapshot,
    processing_sample,
    readiness,
)


@dataclass
class _Response:
    status_code: int
    payload: dict[str, Any]
    text: str = ""

    def json(self) -> dict[str, Any]:
        return self.payload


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
        _Response(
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
        phase_log_bytes={"pre_fault": {log: len(before)}, "fault": {log: len(before + during)}},
    )
    assert evidence["http_statuses"] == {str(status): 1 for status in (200, 201, 202, 400, 404, 422, 500, 503)}
    assert evidence["http_statuses_by_phase"] == {
        "seed": {"200": 1, "201": 1, "202": 1, "400": 1},
        "fault": {"503": 1, "422": 1},
        "drain": {"404": 1, "500": 1},
    }
    assert evidence["log_leaks"] == evidence["db_lock_errors"] == 0


def _summary(*, fault: str = "none") -> dict[str, Any]:
    return {
        "scenario": {
            "name": "oracle-probe",
            "locust_config": "chaos-control.conf",
            "role_mode": "all",
            "seed": 51,
            "families": ["memory"],
            "provider": {"mode": "record", "depth": "deep"},
            "fault": {"profile": fault},
        },
        "seed": 51,
        "locust_exit_code": 0,
        "total_requests": 8,
        "proxy": {"requests_total": 2, "unsupported_schemas": {}},
        "fault_observed": True,
        "readiness": {"api": {"ready": 1}},
        "metrics": {"targets": {"api": {"samples": 1}}},
        "server_logs": {"db_lock_errors": 0, "log_leaks": 0, "worker_crashes": 0},
        "client_http": {"http_statuses": {}, "http_statuses_by_phase": {}},
        "response_leaks": 0,
        "convergence": {"drained": True, "searchable": True, "isolated": True},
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
    ("profile", "phase", "status"),
    [
        ("burst_429_503", "fault", "pass"),
        ("burst_429_503", "seed", "fail"),
        ("burst_429_503", "drain", "fail"),
        ("burst_429_503", "unclassified", "fail"),
        ("none", "fault", "fail"),
    ],
)
def test_only_configured_fault_window_can_allow_503(profile: str, phase: str, status: str) -> None:
    evidence = summarize_client_statuses([{"status": 503, "phase": phase}])
    summary = _summary(fault=profile)
    summary["server_logs"].update(evidence)
    summary["client_http"] = evidence
    assert _checks(summary)["no_unexpected_http_503"] == status


def test_traffic_fault_requirements_and_redacted_report() -> None:
    summary = _summary(fault="burst_429_503")
    assert set(_checks(summary).values()) == {"pass"}
    for update, check in (
        ({"locust_exit_code": 1}, "runner_and_workload_completed"),
        ({"total_requests": 0}, "workload_and_provider_requests"),
        ({"proxy": {"requests_total": 0, "unsupported_schemas": {}}}, "workload_and_provider_requests"),
        ({"proxy": {"requests_total": 2, "unsupported_schemas": {"unknown": 1}}}, "all_structured_schemas_supported"),
        ({"readiness": {}}, "readiness_and_metrics_observed"),
        ({"metrics": {}}, "readiness_and_metrics_observed"),
        ({"fault_observed": False}, "configured_fault_observed"),
    ):
        assert _checks(summary | update)[check] == "fail"

    report = render_report(summary | {"runner_error": OUTPUT_CANARY})
    assert "Seed: `51` · Provider: `record` (`deep`) · Fault: `burst_429_503`" in report
    assert "`--config chaos-control.conf --pc-seed 51`" in report
    assert "Runner failure: [REDACTED]" in report
    assert OUTPUT_CANARY not in report
