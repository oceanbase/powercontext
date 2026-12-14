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

"""HTTP-only Server probes, Prometheus metrics parsing, and JSONL evidence helpers."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

Call = Callable[..., Any]
HEALTHY = {"ready", "disabled", "leader", "standby"}
SCOPES = "/v1/scopes"
CONTENT = "/v1/sources/content"
OUTCOMES = "/v1/work/outcomes/record"
STATUS = "/v1/scopes/{scope_id}/processing-status"

_METRIC = re.compile(r'([\w:]+)(?:\{((?:[^"}]|"(?:[^"\\]|\\.)*")*)\})?\s+(\S+)(?:\s+[0-9]+)?$')
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
_SERVER_PREFIX = "powercontext_server_"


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
        "source_head": head if isinstance(head, int) else None,
        "source_cursor": cursor if isinstance(cursor, int) else None,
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
