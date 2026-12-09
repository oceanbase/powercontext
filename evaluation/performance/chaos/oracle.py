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

import json
import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

LOCAL_API_KEY = "chaos-local-key"
OUTPUT_CANARY = "CHAOS_MODEL_OUTPUT_CANARY"
DEFAULT_SEED = 42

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


def _log_phase(start: int, end: int, warmup_end: int | None, fault_end: int | None) -> str:
    if warmup_end is not None and end <= warmup_end:
        return "warmup"
    if fault_end is not None and start >= fault_end:
        return "drain"
    if warmup_end is not None and fault_end is not None and start >= warmup_end and end <= fault_end:
        return "fault"
    return "unclassified"


def analyze_server_logs(
    paths: Sequence[Path],
    *,
    max_bytes_by_path: Mapping[Path, int] | None = None,
    phase_log_bytes: Mapping[str, Mapping[Path, int]] | None = None,
    warmup: Mapping[Path, int] | None = None,
    redactor: Redactor | None = None,
) -> dict[str, Any]:
    """Reduce complete log records before freeze into body-free evidence.

    Phase checkpoints are file sizes at the *end* of `warmup` and `fault`.
    A warmup-only checkpoint cannot prove later responses were inside the fault window.
    """
    redactor = redactor or Redactor()
    statuses: Counter[str] = Counter()
    by_phase: dict[str, Counter[str]] = defaultdict(Counter)
    processing: Counter[str] = Counter()
    dispatched: Counter[str] = Counter()
    operations: Counter[str] = Counter()
    checkpoints = phase_log_bytes or {}
    warmup_caps = checkpoints.get("warmup", warmup or {})
    fault_caps = checkpoints.get("fault", {})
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
                by_phase[_log_phase(start, end, warmup_caps.get(path), fault_caps.get(path))][status] += 1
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


def _axes(scenario: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]:
    return (
        {
            "mode": scenario.get("workload_mode", "locust"),
            "families": scenario.get("families", ()),
            **scenario.get("workload", {}),
        },
        {"depth": scenario.get("response_mode", "deep"), **scenario.get("provider", {})},
        {"profile": scenario.get("fault_profile", "none"), **scenario.get("fault", {})},
    )


def evaluate_invariants(summary: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Score a summary with nested experiment axes and separately collected HTTP evidence."""
    scenario = summary["scenario"]
    workload, provider, fault = _axes(scenario)
    options = scenario.get("oracle", {})
    proxy, warmup, server = (summary.get(key, {}) for key in ("proxy", "warmup", "server_logs"))
    readiness = summary.get("readiness", {})
    convergence = summary.get("convergence", {})
    client = summary.get(
        "client_http",
        {
            "http_statuses": summary.get("client_http_statuses", {}),
            "http_statuses_by_phase": summary.get("client_http_statuses_by_phase", {}),
        },
    )
    checks = []

    def add(layer: int, name: str, passed: bool, *, required: bool = True) -> None:
        checks.append({"layer": layer, "name": name, "status": ("pass" if passed else "fail") if required else "skip"})

    expected_targets = {"api", "background"} if scenario.get("role_mode") == "split" else {"api"}
    http_fault = fault["profile"] not in {"none", "healthy"}
    configured_fault = (
        http_fault
        or bool(fault.get("kill_worker") or fault.get("db_latency_ms"))
        or scenario.get("injected_external_fault", False)
    )
    scripted = workload["mode"] == "scripted"
    completed = summary.get("scripted_completed") is True if scripted else summary.get("locust_exit_code") == 0
    add(0, "runner_and_workload_completed", not summary.get("runner_error") and completed)
    if "planned_scopes" in summary:
        coverage = summary.get("workload_coverage", {})
        add(
            0,
            "planned_workload_covered",
            coverage.get("observed_scopes") == summary["planned_scopes"]
            and 0 < coverage.get("planned_captures", 0) == coverage.get("observed_captures"),
        )
    add(
        0,
        "workload_and_provider_requests",
        summary.get("total_requests", summary.get("locust_requests", 0)) > 0
        and summary.get("provider_requests", proxy.get("requests_total", 0)) > 0,
    )
    add(
        0,
        "all_structured_schemas_supported",
        summary.get("unsupported_schemas", proxy.get("unsupported_schemas")) == {},
    )
    add(0, "warmup_baseline_clean", warmup.get("clean") is True)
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
    statuses = [http.get("http_statuses", {}) for http in (server, client)]
    add(
        1,
        "no_unexpected_http_4xx",
        not summary.get("client_4xxs", 0)
        and not any(counts.get(str(code), 0) for counts in statuses for code in range(400, 500)),
    )
    add(
        1,
        "no_unexpected_http_500",
        not summary.get("client_500s", 0) and not any(counts.get("500", 0) for counts in statuses),
    )
    allow_503 = http_fault and options.get("allow_fault_http_503", scenario.get("allow_fault_http_503", False)) is True
    # Legacy unphased client counts cannot prove that a response was expected.
    add(
        1,
        "no_unexpected_http_503",
        not summary.get("client_503s", 0) and all(_fault_503_only(http, allow_503) for http in (server, client)),
    )
    add(1, "no_client_transport_errors", not client.get("http_statuses", {}).get("0", 0))
    add(
        1,
        "no_other_unexpected_http_5xx",
        not any(counts.get(str(code), 0) for counts in statuses for code in range(501, 600) if code != 503),
    )
    add(
        1,
        "readiness_did_not_go_down",
        all(events.get("down", 0) == 0 for events in readiness.values()),
        required=options.get("expect_ready_200", scenario.get("expect_ready_200", True)),
    )
    add(1, "no_database_lock_errors", server.get("db_lock_errors") == 0)
    add(1, "no_raw_output_or_secret_leaks", server.get("log_leaks") == 0 and summary.get("response_leaks", 0) == 0)
    add(1, "no_unexpected_worker_crashes", 0 <= server.get("worker_crashes", -1) <= summary.get("workers_killed", 0))
    add(
        2,
        "healthy_scopes_drained",
        convergence.get("drained") is True,
        required=options.get("expect_drain", scenario.get("expect_drain", True)),
    )
    add(
        2,
        "healthy_scopes_have_searchable_artifacts",
        convergence.get("searchable") is True,
        required=(provider.get("mode") in {"record", "replay"} or provider["depth"] == "deep")
        and options.get("expect_searchable", scenario.get("expect_searchable", True))
        and bool({"topic-memory", "memory"}.intersection(workload["families"])),
    )
    add(2, "empty_scope_isolated", convergence.get("isolated") is True)
    add(2, "idempotent_recapture", convergence.get("idempotent") is True)
    return checks


def render_suite_report(summaries: Sequence[dict[str, Any]], *, redactor: Redactor | None = None) -> str:
    lines = [
        "# PowerContext chaos and load drill",
        "",
        "Synthetic and replayed responses do not establish real-provider acceptance.",
        "",
    ]
    for summary in summaries:
        scenario = summary["scenario"]
        workload, provider, fault = _axes(scenario)
        evidence = summary.get("convergence", {})
        proxy = summary.get("proxy", {})
        metrics = summary.get("metrics", {})
        server = summary.get("server_logs", {})
        seed = summary.get("seed", workload.get("seed", scenario.get("seed", DEFAULT_SEED)))
        fault_name = fault["profile"]
        if fault.get("kill_worker"):
            fault_name += " + kill worker"
        if latency := fault.get("db_latency_ms"):
            fault_name += f" + {latency} ms DB latency"
        completion = (
            f"Scripted completed: `{summary.get('scripted_completed')}`"
            if workload["mode"] == "scripted"
            else f"Locust exit: `{summary.get('locust_exit_code')}`"
        )
        lines.extend([
            f"## {scenario['name']}",
            "",
            f"Seed: `{seed}` · Workload: `{workload['mode']}` · "
            f"Provider: `{provider.get('mode', 'synthetic')}` (`{provider['depth']}`) · Fault: `{fault_name}`",
            f"Reproduce with the same experiment options and `--seed {seed}`.",
            "",
            f"Roles: `{scenario.get('role_mode', 'all')}`; {completion}; "
            f"HTTP requests: {summary.get('total_requests', summary.get('locust_requests', 0))}; "
            f"provider requests: {summary.get('provider_requests', proxy.get('requests_total', 0))}.",
            f"Peak active workers: {metrics.get('peak_active_workers', 0):g}; "
            f"peak ready queue: {metrics.get('peak_queue_depth', 0):g}.",
            f"Pre-teardown worker crashes: {server.get('worker_crashes', 0)}; "
            f"unsupported schemas: {sum(summary.get('unsupported_schemas', proxy.get('unsupported_schemas', {})).values())}.",
            f"Server HTTP statuses: `{json.dumps(server.get('http_statuses', {}), sort_keys=True)}`.",
            f"Server HTTP statuses by phase: `{json.dumps(server.get('http_statuses_by_phase', {}), sort_keys=True)}`.",
            "Client HTTP errors by phase: "
            f"`{json.dumps(summary.get('client_http', {}).get('http_statuses_by_phase', {}), sort_keys=True)}`.",
            f"Search hits by published family: `{json.dumps(evidence.get('search_hits', {}), sort_keys=True)}`.",
            "",
        ])
        if error := summary.get("runner_error"):
            lines.extend([f"Runner failure: {error}", ""])
        if coverage := summary.get("workload_coverage"):
            lines.extend([
                f"Planned workload observed: {coverage['observed_scopes']}/{summary['planned_scopes']} scopes, "
                f"{coverage['observed_captures']}/{coverage['planned_captures']} capture receipts.",
                "",
            ])
        checks = summary.get("invariants")
        if checks is None:
            checks = evaluate_invariants(summary)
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
