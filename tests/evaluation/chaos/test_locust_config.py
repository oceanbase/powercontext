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

"""Focused tests for native Locust .conf presets, seeding auth hygiene, and scale oracle summaries."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from evaluation.performance.chaos.locust_config import (
    CONFIGS_DIR,
    apply_cli_overrides,
    available_locust_configs,
    parse_locust_conf,
    resolve_locust_config,
)
from evaluation.performance.chaos.oracle import (
    Redactor,
    evaluate_invariants,
    render_report,
    summarize_backlog_timeline,
    summarize_flush_windows,
    summarize_locust_stats,
)
from evaluation.performance.chaos.provider import ProviderAddon
from evaluation.performance.chaos.runner import DrillError, _ensure_remote_db_migrated, _proxy_delta
from evaluation.performance.chaos.seeding import generate_auth_identities
from powercontext.server.authentication import MultiBearerAuthenticationProvider


def test_shipped_locust_conf_presets_parse_cleanly() -> None:
    presets = available_locust_configs()
    assert {"chaos-control", "scale-full-pipeline", "scale-heavy-scope", "scale-sustained-ingest"} <= set(presets)
    for name in presets:
        path = resolve_locust_config(name)
        assert path.parent == CONFIGS_DIR.resolve()
        parsed = parse_locust_conf(path)
        assert parsed["locust"]["locustfile"] == "evaluation/performance/chaos/users.py"
        assert parsed["pc_hot_scopes"] <= parsed["pc_seed_scopes"]
        assert parsed["pc_workers"] >= 1
        assert parsed["pc_window_size"] >= 1
        assert len(parsed["families"]) >= 1


def test_parse_locust_conf_rejects_invalid_values(tmp_path: Path) -> None:
    bad = tmp_path / "bad.conf"
    bad.write_text("pc-seed-scopes = 2\npc-hot-scopes = 5\n", encoding="utf-8")
    with pytest.raises(ValueError, match="pc-hot-scopes"):
        parse_locust_conf(bad)

    bad_mode = tmp_path / "bad-mode.conf"
    bad_mode.write_text("pc-flush-mode = bogus\n", encoding="utf-8")
    with pytest.raises(ValueError, match="pc-flush-mode"):
        parse_locust_conf(bad_mode)

    bad_replay = tmp_path / "bad-replay.conf"
    bad_replay.write_text("pc-provider-mode = replay\n", encoding="utf-8")
    with pytest.raises(ValueError, match="pc-cassette-path"):
        parse_locust_conf(bad_replay)

    bad_toxi = tmp_path / "bad-toxi.conf"
    bad_toxi.write_text("pc-db-latency-ms = 50\n", encoding="utf-8")
    with pytest.raises(ValueError, match="pc-toxiproxy-url"):
        parse_locust_conf(bad_toxi)


def test_generate_auth_identities_loads_in_real_multi_bearer_provider(tmp_path: Path) -> None:
    bundle = generate_auth_identities(tmp_path, count=4, seed=42)
    identities_path = bundle["identities_path"]
    tokens_path = bundle["tokens_path"]
    if os.name == "posix":
        assert identities_path.stat().st_mode & 0o077 == 0
        assert tokens_path.stat().st_mode & 0o077 == 0

    raw_identities = identities_path.read_text(encoding="utf-8")
    for secret in bundle["secrets"]:
        assert secret not in raw_identities

    provider = MultiBearerAuthenticationProvider(identities_path)
    principals = {p.id for p in provider.principals()}
    assert bundle["admin_principal_id"] in principals
    assert "pc-chaos-unauth" in principals
    assert len(principals) == 6  # 1 admin + 4 users + 1 unauthorized

    redactor = Redactor(bundle["secrets"])
    sample_token = bundle["admin_token"]
    assert redactor.has_leak(f"leaked {sample_token}")
    assert sample_token not in redactor.text(f"leaked {sample_token}")


def test_oracle_summarizes_locust_csv_backlog_flushes_expected_4xx_and_baseline(tmp_path: Path) -> None:
    csv_path = tmp_path / "locust_stats.csv"
    csv_path.write_text(
        "Type,Name,Request Count,Failure Count,Median Response Time,Average Response Time,"
        "Min Response Time,Max Response Time,Average Content Size,Requests/s,Failures/s,50%,66%,75%,80%,90%,95%,98%,99%,99.9%,99.99%,100%\n"
        "POST,POST /v1/context/prepare [multi],100,0,18,22.4,5,95,400,25.0,0,18,20,22,25,35,45,60,80,95,95,95\n"
        "POST,POST /v1/memory/search [hybrid],80,0,12,14.1,4,50,300,20.0,0,12,13,15,16,22,28,35,45,50,50,50\n"
        ",Aggregated,180,0,15,18.7,4,95,355,45.0,0,15,17,19,21,30,40,55,75,95,95,95\n",
        encoding="utf-8",
    )
    stats = summarize_locust_stats(csv_path)
    assert stats["aggregated"]["requests"] == 180
    assert stats["aggregated"]["p95_ms"] == 40.0
    assert [ep["name"] for ep in stats["endpoints"]] == [
        "POST /v1/context/prepare [multi]",
        "POST /v1/memory/search [hybrid]",
    ]

    backlog = summarize_backlog_timeline([
        {"elapsed_s": 0.0, "total_backlog": 2, "hot_backlog": 2, "clean_backlog": 0, "pending_families": 1},
        {"elapsed_s": 1.0, "total_backlog": 10, "hot_backlog": 10, "clean_backlog": 0, "pending_families": 3},
        {"elapsed_s": 2.0, "total_backlog": 6, "hot_backlog": 6, "clean_backlog": 0, "pending_families": 2},
    ])
    assert backlog["initial_backlog"] == 2
    assert backlog["peak_backlog"] == 10
    assert backlog["final_backlog"] == 6
    assert backlog["slope_per_sec"] == 2.0

    flushes = summarize_flush_windows([
        {"family": "memory", "processed_source_count": 8},
        {"family": "profile", "processed_source_count": 6},
    ])
    assert flushes["flushes"] == 2 and flushes["avg_sources_per_flush"] == 7.0

    base_summary = {
        "scenario": {
            "name": "scale-full-pipeline",
            "role_mode": "split",
            "seed": 42,
            "families": ["topic-memory", "memory"],
            "provider": {"mode": "synthetic", "depth": "deep"},
            "fault": {"profile": "none"},
        },
        "locust_exit_code": 0,
        "total_requests": 180,
        "proxy": {
            "requests_total": 30,
            "unsupported_schemas": {},
            "requests": {"/v1/embeddings": 10},
            "embed_inputs_total": 40,
            "avg_embed_batch_size": 4.0,
            "peak_llm_concurrency": 3,
            "peak_embed_concurrency": 2,
        },
        "readiness": {"api": {"ready": 1}, "background": {"ready": 1}},
        "metrics": {
            "targets": {"api": {"samples": 5}, "background": {"samples": 5}},
            "peak_active_workers": 4,
            "peak_queue_depth": 6,
        },
        "server_logs": {
            "http_statuses": {"200": 170, "403": 10},
            "http_statuses_by_phase": {},
            "db_lock_errors": 0,
            "log_leaks": 0,
            "worker_crashes": 0,
        },
        "client_http": {"http_statuses": {}, "http_statuses_by_phase": {}},
        "expected_http": {"http_statuses": {"403": 10}, "http_statuses_by_phase": {"steady": {"403": 10}}},
        "response_leaks": 0,
        "convergence": {"drained": True, "searchable": True, "isolated": True, "search_hits": {"memory": 5}},
        "locust_stats": stats,
        "backlog_timeline": backlog,
        "flush_windows": flushes,
    }
    checks = {c["name"]: c["status"] for c in evaluate_invariants(base_summary)}
    assert checks["no_unexpected_http_4xx"] == "pass"

    # An extra unexpected 403 or 404 still fails Layer 1.
    bad_summary = json.loads(json.dumps(base_summary))
    bad_summary["server_logs"]["http_statuses"]["403"] = 11
    bad_checks = {c["name"]: c["status"] for c in evaluate_invariants(bad_summary)}
    assert bad_checks["no_unexpected_http_4xx"] == "fail"

    report = render_report(base_summary, baseline=base_summary)
    assert "### Endpoint latency and throughput" in report
    assert "### Baseline comparison" in report
    assert "Backlog trend B(t)" in report


def test_parse_locust_conf_matches_configargparse_syntax_and_cli_overrides(tmp_path: Path) -> None:
    conf = tmp_path / "native.conf"
    conf.write_text(
        "users: 12 ; colon syntax with inline semicolon comment\n"
        'pc-dream-enabled = "false" # quoted boolean with hash comment\n'
        "pc-flush-mode: never ; semicolon comment\n"
        "pc-window-size = 6\n",
        encoding="utf-8",
    )
    parsed = parse_locust_conf(conf)
    assert parsed["locust"]["users"] == "12"
    assert parsed["pc_dream_enabled"] is False
    assert parsed["pc_flush_mode"] == "never"
    assert parsed["pc_window_size"] == 6

    effective, forwarded = apply_cli_overrides(
        parsed,
        ["--users", "20", "--tags", "prepare-multi", "search-hybrid", "--pc-dream-enabled", "true"],
        explicit_overrides={"pc_window_size": 10},
    )
    assert effective["locust"]["users"] == "20"
    assert effective["locust"]["tags"] == ["prepare-multi", "search-hybrid"]
    assert effective["pc_dream_enabled"] is True
    assert effective["pc_window_size"] == 10
    assert "--pc-window-size" in forwarded and "10" in forwarded


def test_oracle_rejects_authz_deny_allow_and_locust_failures(tmp_path: Path) -> None:
    csv_path = tmp_path / "locust_stats.csv"
    csv_path.write_text(
        "Type,Name,Request Count,Failure Count,Median Response Time,Average Response Time,"
        "Min Response Time,Max Response Time,Average Content Size,Requests/s,Failures/s,50%,66%,75%,80%,90%,95%,98%,99%,99.9%,99.99%,100%\n"
        "POST,POST /v1/context/prepare [multi],10,0,40,50,20,90,400,1.0,0,40,45,50,55,70,90,90,90,90,90,90\n"
        "POST,POST /v1/context/prepare [authz-deny],28,1,10,10,5,20,100,2.8,0.1,10,10,10,10,15,20,20,20,20,20,20\n"
        ",Aggregated,38,1,15,20.5,5,90,180,3.8,0.1,15,20,25,30,50,70,80,90,90,90,90\n",
        encoding="utf-8",
    )
    stats = summarize_locust_stats(csv_path)
    assert stats["aggregated"]["requests"] == 38
    assert stats["aggregated"]["failures"] == 1
    assert stats["endpoints"][1]["p50_ms"] == 40.0
    assert stats["endpoints"][1]["p95_ms"] == 90.0

    backlog = summarize_backlog_timeline([
        {"elapsed_s": 0.0, "total_backlog": 10, "hot_backlog": 10, "clean_backlog": 0, "by_family": {"memory": 10}},
        {"elapsed_s": 5.0, "total_backlog": 0, "hot_backlog": 0, "clean_backlog": 0, "by_family": {"memory": 0}},
    ])
    assert backlog["slope_per_sec"] == -2.0
    assert backlog["by_family"]["memory"]["slope_per_sec"] == -2.0

    # Reproduce unauthorized 200 on an intentional deny probe: Oracle must fail Layer 1.
    summary = {
        "scenario": {
            "name": "scale-full-pipeline",
            "locust_config": "scale-full-pipeline.conf",
            "role_mode": "split",
            "auth_mode": "enforced",
            "backend": "oceanbase",
            "users": 24,
            "run_time": "30s",
            "seed": 42,
            "families": ["memory"],
            "provider": {"mode": "synthetic", "depth": "deep"},
            "fault": {"profile": "none"},
        },
        "locust_exit_code": 0,
        "total_requests": 38,
        "proxy": {"requests_total": 10, "unsupported_schemas": {}},
        "readiness": {"api": {"ready": 1}, "background": {"ready": 1}},
        "metrics": {"targets": {"api": {"samples": 1}, "background": {"samples": 1}}},
        "server_logs": {
            "http_statuses": {"200": 11, "403": 27},
            "http_statuses_by_phase": {},
            "db_lock_errors": 0,
            "log_leaks": 0,
            "worker_crashes": 0,
        },
        "client_http": {"http_statuses": {}, "http_statuses_by_phase": {}},
        "expected_http": {"http_statuses": {"403": 27}, "http_statuses_by_phase": {}},
        "response_leaks": 0,
        "convergence": {"drained": True, "searchable": True, "isolated": True},
        "locust_stats": stats,
        "locust_telemetry": {
            "authz_deny_attempted": 28,
            "authz_deny_rejected": 27,
            "authz_deny_unexpected_allow": 1,
            "user_exceptions": 1,
        },
    }
    checks = {c["name"]: c["status"] for c in evaluate_invariants(summary)}
    assert checks["no_locust_request_failures"] == "fail"
    assert checks["no_locust_user_exceptions"] == "fail"
    assert checks["authz_deny_enforced"] == "fail"

    different_baseline = json.loads(json.dumps(summary))
    different_baseline["scenario"]["run_time"] = "60s"
    report = render_report(summary, baseline=different_baseline)
    assert "baseline scenario differs" in report


def test_remote_db_migrate_requires_explicit_confirmation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    class _Proc:
        def __init__(self, stdout: str, returncode: int = 0) -> None:
            self.stdout = stdout
            self.stderr = ""
            self.returncode = returncode

    def fake_run(cmd: list[str], **_kwargs: object) -> _Proc:
        calls.append(cmd)
        if "plan" in cmd:
            return _Proc('{"plan_id": "plan-123"}\n')
        return _Proc("applied\n")

    monkeypatch.setattr("evaluation.performance.chaos.runner.subprocess.run", fake_run)
    with pytest.raises(DrillError, match="--allow-remote-migrate"):
        _ensure_remote_db_migrated({}, tmp_path, allow_apply=False)
    assert len(calls) == 1 and "plan" in calls[0]

    _ensure_remote_db_migrated({}, tmp_path, allow_apply=True)
    assert len(calls) == 3 and "apply" in calls[2]


def test_provider_embed_histogram_and_steady_delta() -> None:
    async def run() -> None:
        addon = ProviderAddon()
        before = addon.stats()
        await addon.model_request("/v1/embeddings", {"input": "single query"})
        await addon.model_request("/v1/embeddings", {"input": ["a", "b", "c", "d"]})
        after = addon.stats()
        assert after["embed_batch_size_histogram"] == {"1": 1, "4": 1}
        assert after["embed_singleton_share"] == 0.5
        delta = _proxy_delta(before, after)
        assert delta["embed_inputs_total"] == 5
        assert delta["avg_embed_batch_size"] == 2.5
        assert delta["embed_singleton_share"] == 0.5
        assert delta["embed_batch_size_histogram"] == {"1": 1, "4": 1}

    asyncio.run(run())
