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

"""Reduce body-free drill evidence into scored, redacted reports."""

from __future__ import annotations

import csv
import json
import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import DEFAULT_SEED, LOCAL_API_KEY, OUTPUT_CANARY

_SECRET = re.compile(
    r"(?i)\bbearer\s+[\w.~+/=-]{8,}|\bsk-[\w-]{8,}|\bgh[pousr]_[\w]{8,}"
    r"|\b[a-z][a-z0-9+.-]*://[^\s/:]+:[^\s/@]+@"
)
_HOME = re.compile(r"(?:/home/|/Users/)[^/\s\"']+")
_ENV_SECRET = re.compile(r"(?:^|_)(?:TOKEN|PASSWORD|PASSWD|SECRET|API_KEY|ACCESS_KEY|PRIVATE_KEY)(?:_|$)")
_KV = re.compile(r'\b(\w+)=("(?:[^"\\]|\\.)*"|[^\s]+)')
_DB_LOCK = re.compile(r"database (?:table )?is locked|lock wait timeout|deadlock found", re.IGNORECASE)


class Redactor:
    """Scrub reports and detect credential or raw-output canaries without storing them."""

    def __init__(self, extra_secrets: Iterable[str] = ()) -> None:
        ambient = {value for key, value in os.environ.items() if _ENV_SECRET.search(key) and len(value) >= 8}
        self.secrets = tuple(sorted({LOCAL_API_KEY, *ambient, *(s for s in extra_secrets if s)}, key=len, reverse=True))

    def has_leak(self, text: str) -> bool:
        return OUTPUT_CANARY in text or bool(_SECRET.search(text)) or any(secret in text for secret in self.secrets)

    def text(self, value: str) -> str:
        value = value.replace(OUTPUT_CANARY, "[REDACTED]")
        for secret in self.secrets:
            value = value.replace(secret, "[REDACTED]")
        return _HOME.sub("<HOME>", _SECRET.sub("[REDACTED]", value).replace(str(Path.home()), "<HOME>"))

    def data(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {self.text(str(key)): self.data(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.data(item) for item in value]
        return value


def _record(line: str) -> dict[str, Any]:
    if line.lstrip().startswith("{"):
        try:
            decoded = json.loads(line)
        except ValueError:
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {key: value.strip('"') for key, value in _KV.findall(line)}


def _lines(path: Path, limit: int | None) -> Iterable[tuple[int, int, str]]:
    """Yield complete lines and their byte spans without reading ahead of the cap."""
    if not path.is_file():
        return
    pending = bytearray()
    offset = 0
    with path.open("rb", buffering=0) as stream:
        while limit is None or limit > 0:
            chunk = stream.read(65_536 if limit is None else min(65_536, limit))
            if not chunk:
                break
            if limit is not None:
                limit -= len(chunk)
            *lines, remainder = chunk.split(b"\n")
            for raw in lines:
                pending.extend(raw)
                end = offset + len(pending) + 1
                yield offset, end, pending.decode("utf-8", errors="replace")
                offset = end
                pending.clear()
            pending.extend(remainder)


def _log_phase(start: int, end: int, checkpoints: Mapping[str, Mapping[Path, int]], path: Path) -> str:
    for pre_key, active_key in (("pre_fault", "fault"), ("pre_steady", "steady")):
        pre_end = checkpoints.get(pre_key, {}).get(path)
        active_end = checkpoints.get(active_key, {}).get(path)
        if pre_end is None and active_end is None:
            continue
        if pre_end is not None and end <= pre_end:
            return "seed"
        if active_end is not None and start >= active_end:
            return "drain"
        if pre_end is not None and active_end is not None and start >= pre_end and end <= active_end:
            return active_key
    return "unclassified"


def analyze_server_logs(
    paths: Sequence[Path],
    *,
    max_bytes_by_path: Mapping[Path, int] | None = None,
    phase_log_bytes: Mapping[str, Mapping[Path, int]] | None = None,
    redactor: Redactor | None = None,
) -> dict[str, Any]:
    """Reduce complete log records before freeze into body-free evidence."""
    redactor = redactor or Redactor()
    statuses: Counter[str] = Counter()
    by_phase: dict[str, Counter[str]] = defaultdict(Counter)
    processing: Counter[str] = Counter()
    dispatched: Counter[str] = Counter()
    operations: Counter[str] = Counter()
    checkpoints = phase_log_bytes or {}
    locks = leaks = crashes = 0
    for path in paths:
        limit = None if max_bytes_by_path is None else max_bytes_by_path.get(path, 0)
        for start, end, line in _lines(path, limit):
            locks += bool(_DB_LOCK.search(line))
            leaks += redactor.has_leak(line)
            record = _record(line)
            event, code = record.get("event"), str(record.get("error_code") or "unknown")
            if event == "transport.request.completed" and "status_code" in record:
                status = str(record["status_code"])
                statuses[status] += 1
                by_phase[_log_phase(start, end, checkpoints, path)][status] += 1
            elif event == "artifact_processing.failed":
                processing[f"{record.get('stage', 'unknown')}:{code}"] += 1
                crashes += code == "worker_crash"
            elif event == "artifact_processing.dispatched":
                dispatched[str(record.get("family", "unknown"))] += 1
            elif event == "application.operation.completed" and record.get("outcome") == "failure":
                operations[code] += 1
    return {
        "http_statuses": dict(statuses),
        "http_statuses_by_phase": {phase: dict(counts) for phase, counts in by_phase.items()},
        "processing_failures": dict(processing),
        "families_dispatched": dict(dispatched),
        "operation_errors": dict(operations),
        "db_lock_errors": locks,
        "log_leaks": leaks,
        "worker_crashes": crashes,
    }


def summarize_client_statuses(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    statuses: Counter[str] = Counter()
    by_phase: dict[str, Counter[str]] = defaultdict(Counter)
    for row in rows:
        status = str(row["status"])
        statuses[status] += 1
        by_phase[row.get("phase", "unclassified")][status] += 1
    return {
        "http_statuses": dict(statuses),
        "http_statuses_by_phase": {phase: dict(counts) for phase, counts in by_phase.items()},
    }


def summarize_metrics_timeline(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    targets: dict[str, dict[str, Any]] = {}
    latest: dict[str, tuple[float, float]] = {}
    peak_workers = peak_queue = 0.0
    readiness_timeline = []
    previous: dict[str, tuple[str, dict[str, str]]] = {}
    for row in rows:
        target = row["target"]
        totals = targets.setdefault(target, {"samples": 0, "scrape_errors": 0, "observed_totals": {}})
        if row.get("status") != 200:
            totals["scrape_errors"] += 1
            continue
        totals["samples"] += 1
        latest[target] = sum(row.get("workers", {}).values()), sum(row.get("queue", {}).values())
        peak_workers = max(peak_workers, sum(pair[0] for pair in latest.values()))
        peak_queue = max(peak_queue, sum(pair[1] for pair in latest.values()))
        for name, value in row.get("totals", {}).items():
            totals["observed_totals"][name] = max(value, totals["observed_totals"].get(name, 0))
        state = row.get("readiness", "unobserved"), row.get("dependencies", {})
        if state != previous.get(target):
            readiness_timeline.append({
                "at": row.get("at"),
                "target": target,
                "phase": row.get("phase"),
                "state": state[0],
                "dependencies": state[1],
            })
            previous[target] = state
    return {
        "peak_active_workers": peak_workers,
        "peak_queue_depth": peak_queue,
        "readiness_timeline": readiness_timeline,
        "targets": targets,
    }


def summarize_readiness(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    targets: dict[str, Counter[str]] = defaultdict(Counter)
    for row in rows:
        targets[row["target"]][row["event"]] += 1
    return {target: dict(events) for target, events in targets.items()}


def _float_field(row: Mapping[str, Any], *keys: str) -> float:
    for key in keys:
        raw = row.get(key)
        if raw not in (None, "", "N/A"):
            try:
                return float(raw)
            except ValueError:
                continue
    return 0.0


def summarize_locust_stats(path: Path) -> dict[str, Any]:
    """Parse Locust's native ``*_stats.csv`` into per-endpoint and aggregated latency/RPS records."""
    if not path.is_file():
        return {"aggregated": {}, "endpoints": []}
    aggregated: dict[str, Any] = {}
    endpoints: list[dict[str, Any]] = []
    with path.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            name = (row.get("Name") or "").strip()
            if not name:
                continue
            entry = {
                "method": (row.get("Type") or "").strip(),
                "name": name,
                "requests": int(_float_field(row, "Request Count")),
                "failures": int(_float_field(row, "Failure Count")),
                "rps": round(_float_field(row, "Requests/s"), 2),
                "p50_ms": round(_float_field(row, "Median Response Time", "50%"), 1),
                "avg_ms": round(_float_field(row, "Average Response Time"), 1),
                "p95_ms": round(_float_field(row, "95%"), 1),
                "p99_ms": round(_float_field(row, "99%"), 1),
                "max_ms": round(_float_field(row, "Max Response Time"), 1),
            }
            if name == "Aggregated":
                aggregated = entry
            else:
                endpoints.append(entry)
    endpoints.sort(key=lambda item: (-item["requests"], item["name"]))
    return {"aggregated": aggregated, "endpoints": endpoints}


def summarize_backlog_timeline(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize fixed-sample ``B(t)`` backlog trajectory from ``backlog_timeline.jsonl``."""
    samples = list(rows)
    if not samples:
        return {"samples": 0}
    totals = [int(row.get("total_backlog") or 0) for row in samples]
    first_e, last_e = samples[0].get("elapsed_s"), samples[-1].get("elapsed_s")
    elapsed_s = (
        float(last_e - first_e)
        if isinstance(first_e, (int, float)) and isinstance(last_e, (int, float)) and last_e > first_e
        else 0.0
    )
    family_names = sorted({fam for row in samples for fam in (row.get("by_family") or {})})
    by_family = {}
    for family in family_names:
        series = [int((row.get("by_family") or {}).get(family, 0)) for row in samples]
        by_family[family] = {
            "initial": series[0],
            "peak": max(series),
            "final": series[-1],
            "slope_per_sec": round((series[-1] - series[0]) / elapsed_s, 3) if elapsed_s > 0 else 0.0,
        }
    return {
        "samples": len(samples),
        "elapsed_s": round(elapsed_s, 2),
        "initial_backlog": totals[0],
        "peak_backlog": max(totals),
        "final_backlog": totals[-1],
        "slope_per_sec": round((totals[-1] - totals[0]) / elapsed_s, 3) if elapsed_s > 0 else 0.0,
        "peak_hot_backlog": max(int(row.get("hot_backlog") or 0) for row in samples),
        "peak_clean_backlog": max(int(row.get("clean_backlog") or 0) for row in samples),
        "peak_pending_families": max(int(row.get("pending_families") or 0) for row in samples),
        "by_family": by_family,
    }


def summarize_flush_windows(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize batched window flushes emitted by ``BackgroundPipelineUser``."""
    flushes = total_sources = 0
    by_family: Counter[str] = Counter()
    for row in rows:
        flushes += 1
        by_family[str(row.get("family") or "unknown")] += 1
        if isinstance(count := row.get("processed_source_count"), int):
            total_sources += count
    return {
        "flushes": flushes,
        "total_processed_sources": total_sources,
        "avg_sources_per_flush": round(total_sources / flushes, 2) if flushes else 0.0,
        "by_family": dict(by_family),
    }


def is_family_drained(sample: Mapping[str, Any]) -> bool:
    return (
        sample.get("http_status") == 200
        and sample.get("state", "unknown") not in {"blocked", "failed", "unknown"}
        and not sample.get("pending", True)
        and (sample.get("backlog") == 0 or sample.get("source_consumption_applicable") is False)
    )


def _fault_503_only(http: Mapping[str, Any], allowed: bool) -> bool:
    total = http.get("http_statuses", {}).get("503", 0)
    if not allowed:
        return total == 0
    phases = http.get("http_statuses_by_phase", {})
    return total == phases.get("fault", {}).get("503", 0) and not any(
        counts.get("503", 0) for phase, counts in phases.items() if phase != "fault"
    )


def evaluate_invariants(summary: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Score drill evidence across Layer 0 (validity), Layer 1 (safety), and Layer 2 (convergence)."""
    scenario = summary["scenario"]
    provider = scenario.get("provider", {})
    fault = scenario.get("fault", {})
    families = scenario.get("families", ())
    proxy = summary.get("proxy", {})
    server = summary.get("server_logs", {})
    readiness = summary.get("readiness", {})
    convergence = summary.get("convergence", {})
    client = summary.get("client_http", {})
    checks: list[dict[str, Any]] = []

    def add(layer: int, name: str, passed: bool, *, required: bool = True) -> None:
        checks.append({"layer": layer, "name": name, "status": ("pass" if passed else "fail") if required else "skip"})

    expected_targets = {"api", "background"} if scenario.get("role_mode") == "split" else {"api"}
    http_fault = fault.get("profile", "none") != "none"
    configured_fault = http_fault or bool(fault.get("kill_worker") or fault.get("db_latency_ms"))

    add(0, "runner_and_workload_completed", not summary.get("runner_error") and summary.get("locust_exit_code") == 0)
    add(
        0,
        "workload_and_provider_requests",
        summary.get("total_requests", 0) > 0 and proxy.get("requests_total", 0) > 0,
    )
    add(0, "all_structured_schemas_supported", proxy.get("unsupported_schemas") == {})
    add(
        0,
        "readiness_and_metrics_observed",
        all(
            any(readiness.get(target, {}).values())
            and summary.get("metrics", {}).get("targets", {}).get(target, {}).get("samples", 0) > 0
            for target in expected_targets
        ),
    )
    add(0, "configured_fault_observed", summary.get("fault_observed") is True, required=configured_fault)

    expected_http = summary.get("expected_http", {}).get("http_statuses", {})
    server_statuses = server.get("http_statuses", {})
    client_statuses = client.get("http_statuses", {})
    unexpected_server_4xx = any(
        server_statuses.get(str(code), 0) > expected_http.get(str(code), 0) for code in range(400, 500)
    )
    unexpected_client_4xx = any(client_statuses.get(str(code), 0) for code in range(400, 500))
    statuses = (server_statuses, client_statuses)
    add(1, "no_unexpected_http_4xx", not unexpected_server_4xx and not unexpected_client_4xx)
    add(1, "no_unexpected_http_500", not any(counts.get("500", 0) for counts in statuses))
    add(1, "no_unexpected_http_503", all(_fault_503_only(http, http_fault) for http in (server, client)))
    add(1, "no_client_transport_errors", not client_statuses.get("0", 0))
    add(
        1,
        "no_other_unexpected_http_5xx",
        not any(counts.get(str(code), 0) for counts in statuses for code in range(501, 600) if code != 503),
    )
    add(1, "readiness_did_not_go_down", all(events.get("down", 0) == 0 for events in readiness.values()))
    add(1, "no_database_lock_errors", server.get("db_lock_errors") == 0)
    add(1, "no_raw_output_or_secret_leaks", server.get("log_leaks") == 0 and summary.get("response_leaks", 0) == 0)
    add(1, "no_unexpected_worker_crashes", 0 <= server.get("worker_crashes", -1) <= summary.get("workers_killed", 0))

    locust_agg = (summary.get("locust_stats") or {}).get("aggregated") or {}
    if locust_agg:
        add(1, "no_locust_request_failures", int(locust_agg.get("failures", 0)) == 0, required=not configured_fault)

    telemetry = summary.get("locust_telemetry") or {}
    if telemetry:
        add(1, "no_locust_user_exceptions", int(telemetry.get("user_exceptions", 0)) == 0)
        deny_attempted = int(telemetry.get("authz_deny_attempted", 0))
        deny_rejected = int(telemetry.get("authz_deny_rejected", 0))
        deny_unexpected_allow = int(telemetry.get("authz_deny_unexpected_allow", 0))
        tags = set(scenario.get("tags") or ())
        exclude_tags = set(scenario.get("exclude_tags") or ())
        deny_task_active = (
            scenario.get("auth_mode") == "enforced"
            and "authz-deny" not in exclude_tags
            and (not tags or "authz-deny" in tags)
        )
        if deny_attempted > 0 or deny_task_active:
            add(
                1,
                "authz_deny_enforced",
                deny_attempted > 0 and deny_unexpected_allow == 0 and deny_rejected == deny_attempted,
            )

    add(2, "healthy_scopes_drained", convergence.get("drained") is True)
    if "autonomous_drained" in convergence:
        add(2, "autonomous_families_drained", convergence.get("autonomous_drained") is True)
    add(
        2,
        "healthy_scopes_have_searchable_artifacts",
        convergence.get("searchable") is True,
        required=(provider.get("mode") in {"record", "replay"} or provider.get("depth", "deep") == "deep")
        and bool({"topic-memory", "memory"}.intersection(families)),
    )
    if "live_cursors_advanced" in convergence:
        add(2, "live_sources_processed", convergence.get("live_cursors_advanced") is True)
    add(2, "empty_scope_isolated", convergence.get("isolated") is True)
    return checks


def _render_baseline_comparison(summary: Mapping[str, Any], baseline: Mapping[str, Any]) -> list[str]:
    cur_stats, base_stats = summary.get("locust_stats", {}), baseline.get("locust_stats", {})
    cur_agg, base_agg = cur_stats.get("aggregated", {}), base_stats.get("aggregated", {})
    if not cur_agg or not base_agg:
        return []
    cur_sc, base_sc = summary.get("scenario", {}), baseline.get("scenario", {})
    mismatches = [
        f"{k}: baseline={base_sc.get(k)!r} vs current={cur_sc.get(k)!r}"
        for k in ("locust_config", "role_mode", "auth_mode", "backend", "users", "run_time", "tags", "exclude_tags")
        if cur_sc.get(k) != base_sc.get(k)
    ]
    lines = ["### Baseline comparison", ""]
    if mismatches:
        lines.extend([f"> **Warning:** baseline scenario differs ({'; '.join(mismatches)}).", ""])
    lines.extend(["| Metric / Endpoint | Baseline | Current | Delta |", "|---|---:|---:|---:|"])
    for label, key, unit in (
        ("Aggregated RPS", "rps", "req/s"),
        ("Aggregated p50", "p50_ms", "ms"),
        ("Aggregated p95", "p95_ms", "ms"),
        ("Aggregated max", "max_ms", "ms"),
    ):
        b_val, c_val = float(base_agg.get(key, 0.0)), float(cur_agg.get(key, 0.0))
        diff = c_val - b_val
        pct = f" ({diff / b_val * 100:+.1f}%)" if b_val else ""
        lines.append(f"| {label} | {b_val:g} {unit} | {c_val:g} {unit} | {diff:+g} {unit}{pct} |")
    base_by_name = {ep["name"]: ep for ep in base_stats.get("endpoints", [])}
    for ep in cur_stats.get("endpoints", [])[:12]:
        if prev := base_by_name.get(ep["name"]):
            b_p95, c_p95 = float(prev.get("p95_ms", 0.0)), float(ep.get("p95_ms", 0.0))
            diff = c_p95 - b_p95
            pct = f" ({diff / b_p95 * 100:+.1f}%)" if b_p95 else ""
            lines.append(f"| `{ep['name']}` p95 | {b_p95:g} ms | {c_p95:g} ms | {diff:+g} ms{pct} |")
    lines.append("")
    return lines


def _render_endpoint_table(locust_stats: Mapping[str, Any]) -> list[str]:
    endpoints = locust_stats.get("endpoints") or []
    agg = locust_stats.get("aggregated") or {}
    if not endpoints and not agg:
        return []
    lines = [
        "### Endpoint latency and throughput",
        "",
        "| Endpoint | Req | Fail | RPS | p50 (ms) | avg (ms) | p95 (ms) | p99 (ms) | max (ms) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        *(
            f"| `{ep['name']}` | {ep['requests']} | {ep['failures']} | {ep['rps']:g} | "
            f"{ep['p50_ms']:g} | {ep['avg_ms']:g} | {ep['p95_ms']:g} | {ep['p99_ms']:g} | {ep['max_ms']:g} |"
            for ep in endpoints
        ),
    ]
    if agg:
        lines.append(
            f"| **Aggregated** | **{agg['requests']}** | **{agg['failures']}** | **{agg['rps']:g}** | "
            f"**{agg['p50_ms']:g}** | **{agg['avg_ms']:g}** | **{agg['p95_ms']:g}** | "
            f"**{agg['p99_ms']:g}** | **{agg['max_ms']:g}** |"
        )
    lines.append("")
    return lines


def _render_provider_line(label: str, stats: Mapping[str, Any]) -> str:
    extra = (
        f"; peak concurrency: llm={stats.get('peak_llm_concurrency', 0)}, embed={stats.get('peak_embed_concurrency', 0)}"
        if "peak_llm_concurrency" in stats
        else ""
    )
    return (
        f"Provider breakdown ({label}): `{json.dumps(stats.get('requests', {}), sort_keys=True)}`; "
        f"embed inputs: {stats.get('embed_inputs_total', 0)} (avg batch: {stats.get('avg_embed_batch_size', 0):g}, "
        f"singleton share: {stats.get('embed_singleton_share', 0):.1%}, "
        f"hist: `{json.dumps(stats.get('embed_batch_size_histogram', {}), sort_keys=True)}`){extra}."
    )


def _render_telemetry_lines(summary: Mapping[str, Any]) -> list[str]:
    scenario, proxy = summary["scenario"], summary.get("proxy", {})
    lines: list[str] = []
    if error := summary.get("runner_error"):
        lines.extend([f"Runner failure: {error}", ""])
    if scenario.get("locust_config"):
        lines.extend([
            f"Effective Locust config: `{scenario['locust_config']}` "
            f"(backend=`{scenario.get('backend', 'sqlite')}`, rev=`{scenario.get('git_rev', 'unknown')}`, "
            f"users={scenario.get('users')}, spawn_rate={scenario.get('spawn_rate')}, "
            f"run_time=`{scenario.get('run_time')}`, drain_timeout={scenario.get('drain_timeout_seconds')}s).",
            "",
        ])
    if seed_info := summary.get("seeding"):
        lines.extend([
            f"Seeded inventory: {seed_info.get('total_scopes', 0)} scopes "
            f"({len(seed_info.get('hot_scopes', []))} hot, {len(seed_info.get('clean_scope_ids', []))} clean), "
            f"{seed_info.get('total_seeded_memories', 0)} memories, "
            f"{seed_info.get('authz_bindings_created', 0)} Authz bindings (auth={seed_info.get('auth_mode', 'disabled')}).",
            "",
        ])
    if proxy.get("requests"):
        lines.extend([_render_provider_line("total", proxy), ""])
    if (steady := summary.get("proxy_steady")) and steady.get("requests"):
        lines.extend([_render_provider_line("steady phase", steady), ""])
    if telemetry := summary.get("locust_telemetry"):
        lines.extend([
            f"Workload telemetry: live_sources={telemetry.get('live_sources_captured', 0)}, "
            f"live_outcomes={telemetry.get('live_outcomes_recorded', 0)}, "
            f"dream_submitted={telemetry.get('dream_runs_submitted', 0)}, "
            f"authz_deny={telemetry.get('authz_deny_rejected', 0)}/{telemetry.get('authz_deny_attempted', 0)} "
            f"(unexpected_allow={telemetry.get('authz_deny_unexpected_allow', 0)}), "
            f"disconnect_probes={telemetry.get('disconnect_probes_sent', 0)}/"
            f"{telemetry.get('disconnect_probes_attempted', 0)}, "
            f"user_exceptions={telemetry.get('user_exceptions', 0)}.",
            "",
        ])
    if (flush_info := summary.get("flush_windows")) and flush_info.get("flushes"):
        lines.extend([
            f"Window flushes: {flush_info['flushes']} flushes, {flush_info['total_processed_sources']} sources "
            f"(avg {flush_info['avg_sources_per_flush']:g}/flush, "
            f"by family: `{json.dumps(flush_info['by_family'], sort_keys=True)}`).",
            "",
        ])
    if (backlog := summary.get("backlog_timeline")) and backlog.get("samples"):
        lines.extend([
            f"Backlog trend B(t): {backlog['samples']} samples ({backlog.get('elapsed_s', 0):g}s), "
            f"initial={backlog['initial_backlog']}, peak={backlog['peak_backlog']} "
            f"(hot={backlog['peak_hot_backlog']}, clean={backlog['peak_clean_backlog']}), "
            f"final={backlog['final_backlog']}, slope={backlog.get('slope_per_sec', 0):+g}/s; "
            f"by family: `{json.dumps(backlog.get('by_family', {}), sort_keys=True)}`.",
            "",
        ])
    return lines


def render_report(
    summary: Mapping[str, Any],
    *,
    baseline: Mapping[str, Any] | None = None,
    redactor: Redactor | None = None,
) -> str:
    scenario = summary["scenario"]
    provider, fault = scenario.get("provider", {}), scenario.get("fault", {})
    evidence, proxy = summary.get("convergence", {}), summary.get("proxy", {})
    metrics, server = summary.get("metrics", {}), summary.get("server_logs", {})
    seed = summary.get("seed", scenario.get("seed", DEFAULT_SEED))
    fault_name = fault.get("profile", "none")
    if fault.get("kill_worker"):
        fault_name += " + kill worker"
    if latency := fault.get("db_latency_ms"):
        fault_name += f" + {latency} ms DB latency"

    lines = [
        "# PowerContext chaos and load drill",
        "",
        "Synthetic and replayed responses do not establish real-provider acceptance.",
        "",
        f"## {scenario['name']}",
        "",
        f"Seed: `{seed}` · Provider: `{provider.get('mode', 'synthetic')}` "
        f"(`{provider.get('depth', 'deep')}`) · Fault: `{fault_name}`",
        f"Reproduce with `--config {scenario.get('locust_config', scenario['name'])} --pc-seed {seed}`.",
        "",
        f"Roles: `{scenario.get('role_mode', 'all')}`; Locust exit: `{summary.get('locust_exit_code')}`; "
        f"HTTP requests: {summary.get('total_requests', 0)}; provider requests: {proxy.get('requests_total', 0)}.",
        f"Peak active workers: {metrics.get('peak_active_workers', 0):g}; "
        f"peak ready queue: {metrics.get('peak_queue_depth', 0):g}.",
        f"Pre-teardown worker crashes: {server.get('worker_crashes', 0)}; "
        f"unsupported schemas: {sum((proxy.get('unsupported_schemas') or {}).values())}.",
        f"Server HTTP statuses: `{json.dumps(server.get('http_statuses', {}), sort_keys=True)}`.",
        f"Server HTTP statuses by phase: `{json.dumps(server.get('http_statuses_by_phase', {}), sort_keys=True)}`.",
        "Client HTTP errors by phase: "
        f"`{json.dumps(summary.get('client_http', {}).get('http_statuses_by_phase', {}), sort_keys=True)}`.",
        f"Search hits by published family: `{json.dumps(evidence.get('search_hits', {}), sort_keys=True)}`.",
        "",
        *_render_telemetry_lines(summary),
        *_render_endpoint_table(summary.get("locust_stats") or {}),
    ]
    if baseline is not None:
        lines.extend(_render_baseline_comparison(summary, baseline))

    checks = summary.get("invariants") or evaluate_invariants(summary)
    for layer, label in enumerate((
        "Harness validity",
        "Availability and blast radius",
        "Convergence and correctness",
    )):
        lines.extend([f"### Layer {layer}: {label}", ""])
        lines.extend(
            f"- **{check['status'].upper()}** {check['name'].replace('_', ' ')}"
            for check in checks
            if check["layer"] == layer
        )
        lines.append("")
    return (redactor or Redactor()).text("\n".join(lines)) + "\n"
