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

"""Modular Locust ``FastHttpUser`` workload driven by native ``locust.conf`` presets.

Run directly against any live Server::

    locust --config evaluation/performance/chaos/configs/scale-full-pipeline.conf --host http://127.0.0.1:8000

Or orchestrated end-to-end with disposable Server, seeder, proxy, and Oracle::

    python -m evaluation.performance.chaos --config scale-full-pipeline
"""

from __future__ import annotations

import itertools
import json
import os
import random
import socket
import sys
import time
import urllib.error
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from locust import FastHttpUser, between, constant_pacing, events, tag, task  # ty: ignore[unresolved-import]
from locust.runners import MasterRunner, WorkerRunner  # ty: ignore[unresolved-import]

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from evaluation.performance.chaos import OUTPUT_CANARY
from evaluation.performance.chaos.locust_config import register_locust_options
from evaluation.performance.chaos.probes import (
    CONTENT,
    OUTCOMES,
    SCOPES,
    append_jsonl,
    now,
)

# Bilingual, stopword-heavy, and repeated queries exercising FTS/vector/hybrid recall,
# multi-scope prepare_context, and cache/index hot spots (#3162, #3212, #3249, #3264).
_QUERIES: tuple[str, ...] = (
    "the release checklist for oceanbase index and worker pool drain",
    "部署校验与并发连接池压测超时锁等待",
    "scope authorization check and receipt lineage across referenced scopes",
    "混合检索结果标签过滤命中率与后台窗口队列堆积",
    "p95 latency embedding batching across sources",
    "the and of to in for deployment runbook verification",
)

_INGEST_TEMPLATES: tuple[str, ...] = (
    "Deployment log ({tag}): service {service} completed window {seq} with batched embedding calls and zero lock waits.",
    "运行记录 ({tag}): {service} 在第 {seq} 批上下文同步中触发了原子记忆抽取与主题记忆合并, 延迟保持稳定.",
    "Architecture decision ({tag}): {service} pins multi-scope context references and validates receipts on batch {seq}.",
    "性能排查 ({tag}): {service} 批次 {seq} 对比了单条刷新与窗口聚合刷新, 批量嵌入显著减少了往返耗时.",
)

_DUPLICATE_TEXT = (
    "Repeated steady-state operational invariant: verify OceanBase schema readiness and "
    "preserve deterministic lineage before publishing scope artifacts."
)

_TAG_ROTATION: tuple[str, ...] = ("release", "oceanbase", "perf", "authz", "recall", "hot-path", "zh-ops", "pipeline")


@events.init_command_line_parser.add_listener
def _init_parser(parser: Any) -> None:
    register_locust_options(parser)


class _DrillState:
    """Process-local shared state loaded once on Locust ``test_start``."""

    def __init__(self) -> None:
        self.options: Any = None
        self.output_dir: Path | None = None
        self.phase_file: Path | None = None
        self.families: tuple[str, ...] = ("topic-memory", "memory", "experience", "profile")
        self.hot_scopes: list[dict[str, Any]] = []
        self.direct_hot_scopes: list[dict[str, Any]] = []
        self.referenced_hot_scopes: list[dict[str, Any]] = []
        self.tracked_hot_scopes: list[dict[str, Any]] = []
        self.clean_scope_ids: list[str] = []
        self.tracked_clean_scopes: list[str] = []
        self.admin_token: str | None = None
        self.user_tokens: list[str] = []
        self.unauth_token: str | None = None
        self.secrets: tuple[str, ...] = ()
        self.buffered_sources: dict[str, int] = {}
        self.dream_submitted: dict[str, int] = {}
        self.dream_run_ids: list[dict[str, str]] = []
        self.active_user_classes: list[str] = []
        self.pid_prefix = f"p{os.getpid()}"
        self.started_monotonic = time.monotonic()
        self.authz_deny_attempted = 0
        self.authz_deny_rejected = 0
        self.authz_deny_unexpected_allow = 0
        self.disconnect_probes_attempted = 0
        self.disconnect_probes_sent = 0
        self.disconnect_probes_errors = 0
        self.user_exceptions = 0
        self.live_sources_captured = 0
        self.live_outcomes_recorded = 0
        self.dream_runs_submitted = 0
        self._seq = itertools.count(1)
        self._user_idx = itertools.count(0)

    def next_seq(self) -> int:
        return next(self._seq)

    def next_user_token(self) -> str | None:
        if not self.user_tokens:
            return None
        return self.user_tokens[next(self._user_idx) % len(self.user_tokens)]

    def phase(self) -> str:
        if self.phase_file is not None and self.phase_file.is_file():
            return self.phase_file.read_text(encoding="utf-8").strip() or "steady"
        return "steady"

    def record_error(self, route: str, status: int, *, expected: bool = False) -> None:
        if self.output_dir is None:
            return
        row = {"at": now(), "route": route, "phase": self.phase(), "status": status}
        filename = "expected_http_statuses.jsonl" if expected else "client_http_errors.jsonl"
        append_jsonl(self.output_dir / filename, row)

    def check_leak(self, route: str, status: int, text: str) -> None:
        if self.output_dir is None or not text:
            return
        if OUTPUT_CANARY in text or any(secret in text for secret in self.secrets):
            append_jsonl(
                self.output_dir / "response_leaks.jsonl",
                {"at": now(), "route": route, "phase": self.phase(), "status": status},
            )

    def write_telemetry(self) -> None:
        if self.output_dir is None:
            return
        payload = {
            "active_user_classes": list(self.active_user_classes),
            "authz_deny_attempted": self.authz_deny_attempted,
            "authz_deny_rejected": self.authz_deny_rejected,
            "authz_deny_unexpected_allow": self.authz_deny_unexpected_allow,
            "disconnect_probes_attempted": self.disconnect_probes_attempted,
            "disconnect_probes_sent": self.disconnect_probes_sent,
            "disconnect_probes_errors": self.disconnect_probes_errors,
            "user_exceptions": self.user_exceptions,
            "live_sources_captured": self.live_sources_captured,
            "live_outcomes_recorded": self.live_outcomes_recorded,
            "dream_runs_submitted": self.dream_runs_submitted,
            "dream_run_ids": list(self.dream_run_ids),
        }
        (self.output_dir / "locust_telemetry.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def load(self, environment: Any) -> None:
        opts = environment.parsed_options
        self.options = opts
        self.started_monotonic = time.monotonic()
        self.families = tuple(f.strip() for f in str(opts.pc_families).split(",") if f.strip())
        self.output_dir = Path(opts.pc_output_dir) if opts.pc_output_dir else None
        self.phase_file = Path(opts.pc_phase_file) if opts.pc_phase_file else None
        self.hot_scopes = []
        self.clean_scope_ids = []
        self.buffered_sources = {}
        self.dream_submitted = {}
        self.dream_run_ids = []

        if opts.pc_token_file:
            token_data = json.loads(Path(opts.pc_token_file).read_text(encoding="utf-8"))
            admin = token_data.get("admin") or {}
            unauth = token_data.get("unauthorized") or {}
            self.admin_token = admin.get("token")
            self.unauth_token = unauth.get("token")
            self.user_tokens = [entry["token"] for entry in token_data.get("users", []) if entry.get("token")]
            all_secrets = [t for t in [self.admin_token, self.unauth_token, *self.user_tokens] if t]
            self.secrets = tuple(sorted(set(all_secrets), key=len, reverse=True))

        if opts.pc_manifest and Path(opts.pc_manifest).is_file():
            manifest = json.loads(Path(opts.pc_manifest).read_text(encoding="utf-8"))
            self.hot_scopes = list(manifest.get("hot_scopes") or [])
            self.clean_scope_ids = list(manifest.get("clean_scope_ids") or [])
        else:
            # Standalone fallback when invoked directly via `locust --config ... --host ...`.
            self._bootstrap_standalone(environment.host)

        self.direct_hot_scopes = [s for s in self.hot_scopes if not s.get("references")]
        self.referenced_hot_scopes = [s for s in self.hot_scopes if s.get("references")]
        self.tracked_hot_scopes = list(self.hot_scopes[:4])
        self.tracked_clean_scopes = list(self.clean_scope_ids[:2])

        for scope in self.hot_scopes:
            self.buffered_sources.setdefault(scope["scope_id"], 0)
            self.dream_submitted.setdefault(scope["scope_id"], 0)

        if self.output_dir is not None:
            (self.output_dir / "locust.started").write_text(now() + "\n", encoding="utf-8")

    def _bootstrap_standalone(self, host: str | None) -> None:
        if not host:
            return
        parsed = urlsplit(host)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return
        headers = {"Content-Type": "application/json"}
        if self.admin_token:
            headers["Authorization"] = f"Bearer {self.admin_token}"
        url = host.rstrip("/") + SCOPES
        for idx in range(2):
            body = json.dumps({
                "title": f"Standalone Scope {idx}",
                "summary": "Auto-created by standalone Locust run.",
                "idempotency_key": f"pc-standalone-{self.options.pc_seed}-{self.pid_prefix}-{idx}",
            }).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
                    status, raw = resp.status, resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as err:
                status, raw = err.code, ""
            if status not in {200, 201}:
                hint = " (pass --pc-token-file for an enforced Server)" if status in {401, 403} else ""
                raise RuntimeError(f"Standalone scope bootstrap failed: HTTP {status}{hint}")  # noqa: TRY003
            data = json.loads(raw)
            self.hot_scopes.append({
                "scope_id": data["scope_id"],
                "service": f"standalone-{idx}",
                "references": [],
                "memories": [],
                "sources": [],
                "bootstrap_receipt_id": None,
            })


_STATE = _DrillState()


def _prune_empty_user_classes(environment: Any) -> list[type[Any]]:
    """Filter tasks by configured tags and drop user classes left with zero tasks."""
    filter_fn = getattr(environment, "_filter_tasks_by_tags", None)
    if callable(filter_fn):
        filter_fn()
    active = [cls for cls in environment.user_classes if getattr(cls, "tasks", None)]
    if not active:
        msg = "No Locust user classes remain after applying --tags / --exclude-tags filters."
        raise SystemExit(msg)
    environment.user_classes[:] = active
    return active


@events.init.add_listener
def _on_init(environment: Any, runner: Any = None, **_kwargs: Any) -> None:
    opts = getattr(environment, "parsed_options", None)
    if isinstance(runner, (MasterRunner, WorkerRunner)) or (opts is not None and getattr(opts, "processes", None)):
        msg = (
            "Distributed/multi-process Locust execution (--processes / --master / --worker) is not yet "
            "supported because window flush coordination is process-local."
        )
        raise SystemExit(msg)
    active = _prune_empty_user_classes(environment)
    _STATE.active_user_classes = [cls.__name__ for cls in active]


@events.test_start.add_listener
def _on_test_start(environment: Any, **_kwargs: Any) -> None:
    _STATE.load(environment)


@events.user_error.add_listener
def _on_user_error(**_kwargs: Any) -> None:
    _STATE.user_exceptions += 1


@events.test_stop.add_listener
def _on_test_stop(**_kwargs: Any) -> None:
    _STATE.write_telemetry()


@events.quitting.add_listener
def _on_quitting(**_kwargs: Any) -> None:
    _STATE.write_telemetry()


class _PowerContextUser(FastHttpUser):
    """Shared auth, RNG, and leak-checking base for modular workload users."""

    abstract = True
    use_admin_token = False
    connection_timeout = 10.0
    network_timeout = 30.0

    def on_start(self) -> None:
        self._rng = random.Random(_STATE.options.pc_seed + _STATE.next_seq())  # noqa: S311
        self._token = _STATE.admin_token if self.use_admin_token and _STATE.admin_token else _STATE.next_user_token()
        self._headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        self._last_etag: str | None = None

    def _pick_hot_scope(self) -> dict[str, Any] | None:
        return self._rng.choice(_STATE.hot_scopes) if _STATE.hot_scopes else None

    def _pick_direct_scope(self) -> dict[str, Any] | None:
        pool = _STATE.direct_hot_scopes or _STATE.hot_scopes
        return self._rng.choice(pool) if pool else None

    def _pick_referenced_scope(self) -> dict[str, Any] | None:
        pool = _STATE.referenced_hot_scopes or _STATE.hot_scopes
        return self._rng.choice(pool) if pool else None

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        name: str,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        expected_statuses: set[int] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        ok_codes = expected_statuses or ({200} if method == "GET" else {200, 201, 202, 204})
        req_headers = self._headers if headers is None else headers
        kwargs: dict[str, Any] = {"headers": req_headers, "name": name, "catch_response": True}
        if payload is not None:
            kwargs["json"] = payload
        with self.client.request(method, path, **kwargs) as resp:
            status = resp.status_code or 0
            text = resp.text or ""
            self._last_etag = resp.headers.get("etag") or resp.headers.get("ETag")
            _STATE.check_leak(name, status, text)
            if status in ok_codes:
                resp.success()
                if status >= 400:
                    _STATE.record_error(name, status, expected=True)
            else:
                resp.failure(f"HTTP {status}")
                _STATE.record_error(name, status, expected=False)
            try:
                data = resp.json() if text else {}
            except ValueError:
                data = {}
            return status, data if isinstance(data, dict) else {}

    def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        name: str,
        headers: dict[str, str] | None = None,
        expected_statuses: set[int] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return self._request_json(
            "POST", path, name=name, payload=payload, headers=headers, expected_statuses=expected_statuses
        )


class IngestUser(_PowerContextUser):
    """Single + batch content capture and task outcomes with duplicate & bilingual mix."""

    weight = 3
    wait_time = between(0.25, 0.6)

    def _note_captured(self, scope_id: str, count: int) -> None:
        _STATE.live_sources_captured += count
        if _STATE.options.pc_flush_mode == "per-source" and "memory" in _STATE.families:
            _STATE.buffered_sources[scope_id] = 0
            self._post_json("/v1/memory/flush", {"scope_id": scope_id}, name="POST /v1/memory/flush")
        else:
            _STATE.buffered_sources[scope_id] = _STATE.buffered_sources.get(scope_id, 0) + count

    @tag("ingest")
    @task(4)
    def capture_single(self) -> None:
        scope = self._pick_hot_scope()
        if scope is None:
            return
        seq = _STATE.next_seq()
        # 20% duplicate content exercises content_fingerprint & embedding reuse (#3165, #3265).
        if seq % 5 == 0:
            content = _DUPLICATE_TEXT
        else:
            template = _INGEST_TEMPLATES[seq % len(_INGEST_TEMPLATES)]
            content = template.format(tag=_STATE.phase(), service=scope["service"], seq=seq)
        status, _ = self._post_json(
            CONTENT,
            {"scope_id": scope["scope_id"], "source_id": f"live-{_STATE.pid_prefix}-{seq:07d}", "content": content},
            name="POST /v1/sources/content",
        )
        if status == 202:
            self._note_captured(scope["scope_id"], 1)

    @tag("ingest-batch")
    @task(3)
    def capture_batch(self) -> None:
        scope = self._pick_hot_scope()
        if scope is None:
            return
        batch_size = self._rng.randint(3, 6)
        items = []
        for idx in range(batch_size):
            seq = _STATE.next_seq()
            template = _INGEST_TEMPLATES[seq % len(_INGEST_TEMPLATES)]
            text = (
                _DUPLICATE_TEXT
                if idx == 0 and seq % 3 == 0
                else template.format(tag=_STATE.phase(), service=scope["service"], seq=seq)
            )
            items.append({"source_id": f"batch-{_STATE.pid_prefix}-{seq:07d}", "content": text})
        status, _ = self._post_json(
            "/v1/sources/content/batch",
            {"scope_id": scope["scope_id"], "sources": items},
            name="POST /v1/sources/content/batch",
        )
        if status == 202:
            self._note_captured(scope["scope_id"], batch_size)

    @tag("outcomes")
    @task(1)
    def record_outcome(self) -> None:
        if "experience" not in _STATE.families:
            return
        scope = self._pick_hot_scope()
        if scope is None:
            return
        seq = _STATE.next_seq()
        status, _ = self._post_json(
            OUTCOMES,
            {
                "scope_id": scope["scope_id"],
                "source_id": f"outcome-{_STATE.pid_prefix}-{seq:07d}",
                "outcome": {
                    "schema": "powercontext.task-outcome.v1",
                    "trust": "untrusted_observation",
                    "objective": f"Run pipeline batch {seq} verification for {scope['service']}.",
                    "status": "succeeded",
                    "summary": f"Verified pipeline batch {seq} on {scope['service']} with clean convergence.",
                    "observations": [{"text": f"Batch {seq} converged cleanly.", "basis": "declared", "evidence": []}],
                    "checks": [],
                    "produced_artifacts": [],
                    "remaining_work": [],
                },
            },
            name="POST /v1/work/outcomes/record",
        )
        if status in {200, 201, 202}:
            _STATE.live_outcomes_recorded += 1


class PrepareContextUser(_PowerContextUser):
    """Online context preparation (multi-scope fan-out, bootstrap dedup, Authz allow/deny)."""

    weight = 4
    wait_time = between(0.05, 0.15)

    @tag("prepare-multi")
    @task(5)
    def prepare_multi_scope(self) -> None:
        scope = self._pick_referenced_scope()
        if scope is None:
            return
        payload: dict[str, Any] = {
            "scope_id": scope["scope_id"],
            "query": self._rng.choice(_QUERIES),
            "max_bytes": 8000,
            "include_receipt": True,
        }
        if receipt_id := scope.get("bootstrap_receipt_id"):
            payload["bootstrap_receipt_id"] = receipt_id
        self._post_json("/v1/context/prepare", payload, name="POST /v1/context/prepare [multi]")

    @tag("prepare")
    @task(2)
    def prepare_direct(self) -> None:
        scope = self._pick_direct_scope()
        if scope is None:
            return
        payload: dict[str, Any] = {
            "scope_id": scope["scope_id"],
            "query": self._rng.choice(_QUERIES),
            "max_bytes": self._rng.choice((4000, 8000, 12000)),
        }
        self._post_json("/v1/context/prepare", payload, name="POST /v1/context/prepare [direct]")

    @tag("bootstrap")
    @task(1)
    def bootstrap_cycle(self) -> None:
        scope = self._pick_hot_scope()
        if scope is None:
            return
        status, data = self._post_json(
            "/v1/context/bootstrap",
            {
                "scope_id": scope["scope_id"],
                "enabled": True,
                "lifecycle": "resume",
                "integration": "pc-chaos",
            },
            name="POST /v1/context/bootstrap",
        )
        raw_receipt = data.get("receipt")
        receipt = raw_receipt if isinstance(raw_receipt, dict) else {}
        if status == 200 and receipt.get("state") == "pending" and (receipt_id := receipt.get("receipt_id")):
            self._post_json(
                "/v1/context/bootstrap/receipts",
                {"scope_id": scope["scope_id"], "receipt_id": str(receipt_id), "outcome": "injected"},
                name="POST /v1/context/bootstrap/receipts",
            )
            scope["bootstrap_receipt_id"] = str(receipt_id)

    @tag("authz-deny")
    @task(1)
    def prepare_unauthorized(self) -> None:
        if not _STATE.unauth_token:
            return
        scope = self._pick_hot_scope()
        if scope is None:
            return
        _STATE.authz_deny_attempted += 1
        status, _ = self._post_json(
            "/v1/context/prepare",
            {"scope_id": scope["scope_id"], "query": _QUERIES[0]},
            name="POST /v1/context/prepare [authz-deny]",
            headers={"Authorization": f"Bearer {_STATE.unauth_token}"},
            expected_statuses={403},
        )
        if status == 403:
            _STATE.authz_deny_rejected += 1
        else:
            _STATE.authz_deny_unexpected_allow += 1


class SearchAndTagUser(_PowerContextUser):
    """FTS/vector/hybrid/topic search + concurrent tag-filter and tag-churn writes."""

    weight = 3
    wait_time = between(0.25, 0.6)

    def _search_memory(self, mode: str, *, with_tags: bool) -> None:
        scope = self._pick_hot_scope()
        if scope is None:
            return
        payload: dict[str, Any] = {
            "scope_id": scope["scope_id"],
            "query": self._rng.choice(_QUERIES),
            "limit": 10,
            "mode": mode,
        }
        if with_tags:
            payload["tag_filter"] = {"tags": [scope["service"], self._rng.choice(_TAG_ROTATION)], "match": "any"}
        label = f"POST /v1/memory/search [{mode}{'+tag' if with_tags else ''}]"
        self._post_json("/v1/memory/search", payload, name=label)

    @tag("search-text")
    @task(2)
    def search_fts(self) -> None:
        self._search_memory("fts", with_tags=self._rng.random() < 0.5)

    @tag("search-vector")
    @task(2)
    def search_vector(self) -> None:
        self._search_memory("vector", with_tags=self._rng.random() < 0.5)

    @tag("search-hybrid")
    @task(3)
    def search_hybrid(self) -> None:
        self._search_memory("hybrid", with_tags=self._rng.random() < 0.6)

    @tag("search-topic")
    @task(2)
    def search_topic(self) -> None:
        if "topic-memory" not in _STATE.families:
            return
        scope = self._pick_hot_scope()
        if scope is None:
            return
        self._post_json(
            "/v1/topic-memory/search",
            {"scope_id": scope["scope_id"], "query": self._rng.choice(_QUERIES), "limit": 10},
            name="POST /v1/topic-memory/search",
        )

    @tag("tags-churn")
    @task(1)
    def churn_tags(self) -> None:
        # Ensure each user creates & owns its own mutable atomic-memory target for PUT tags
        # so multi-bearer RBAC ownership checks succeed without 403 collisions.
        if not hasattr(self, "_owned_memory"):
            scope = self._pick_hot_scope()
            if scope is None:
                return
            seq = _STATE.next_seq()
            status, created = self._post_json(
                "/v1/memory/remember",
                {
                    "scope_id": scope["scope_id"],
                    "kind": "fact",
                    "text": f"Owned tag target {seq} for {scope['service']} search filter churn.",
                    "description": f"{scope['service']} owned tag note {seq}",
                    "reason": "tag churn target",
                },
                name="POST /v1/memory/remember [tag-owner]",
            )
            records = created.get("records") if status == 200 else None
            if not isinstance(records, list) or not records:
                return
            artifact = records[0].get("artifact") or records[0]
            self._owned_memory = {
                "scope_id": scope["scope_id"],
                "service": scope["service"],
                "artifact_id": str(artifact["artifact_id"]),
            }

        owned = self._owned_memory
        tag_path = f"/v1/scopes/{owned['scope_id']}/artifacts/atomic-memory/{owned['artifact_id']}/tags"
        status, _ = self._request_json("GET", tag_path, name="GET /v1/scopes/{scope}/artifacts/atomic-memory/{id}/tags")
        etag = self._last_etag if status == 200 else None
        if not etag:
            return
        new_tags = [owned["service"], *self._rng.sample(_TAG_ROTATION, 3)]
        self._request_json(
            "PUT",
            tag_path,
            name="PUT /v1/scopes/{scope}/artifacts/atomic-memory/{id}/tags",
            payload={"tags": list(dict.fromkeys(new_tags))},
            headers={**self._headers, "If-Match": etag},
            expected_statuses={200, 201, 204, 412},
        )


class BackgroundPipelineUser(_PowerContextUser):
    """Multi-source window flushes, active Dream runs, and hot-scope publication races."""

    weight = 2
    use_admin_token = True
    wait_time = between(0.2, 0.5)

    @tag("window-flush")
    @task(4)
    def flush_ready_window(self) -> None:
        if _STATE.options.pc_flush_mode != "window" or not _STATE.hot_scopes:
            return
        target_window = int(_STATE.options.pc_window_size)
        # Prefer scopes that have accumulated at least one full multi-source window (#3165, #3265).
        ranked = sorted(
            _STATE.hot_scopes,
            key=lambda s: _STATE.buffered_sources.get(s["scope_id"], 0),
            reverse=True,
        )
        scope = ranked[0]
        buffered = _STATE.buffered_sources.get(scope["scope_id"], 0)
        if buffered < max(2, target_window // 2):
            return
        _STATE.buffered_sources[scope["scope_id"]] = 0
        for family in ("topic-memory", "memory", "profile"):
            if family not in _STATE.families:
                continue
            status, body = self._post_json(
                f"/v1/{family}/flush",
                {"scope_id": scope["scope_id"]},
                name=f"POST /v1/{family}/flush [window]",
            )
            if status in {200, 202} and _STATE.output_dir is not None:
                append_jsonl(
                    _STATE.output_dir / "flush_windows.jsonl",
                    {
                        "at": now(),
                        "phase": _STATE.phase(),
                        "family": family,
                        "scope_id": scope["scope_id"],
                        "buffered_hint": buffered,
                        "processed_source_count": body.get("processed_source_count"),
                        "status": body.get("status"),
                    },
                )

    @tag("dream")
    @task(2)
    def trigger_dream(self) -> None:
        if not _STATE.options.pc_dream_enabled:
            return
        candidates = [
            s
            for s in _STATE.hot_scopes
            if s.get("memories") and s.get("sources") and _STATE.dream_submitted.get(s["scope_id"], 0) < 20
        ]
        if not candidates:
            return
        scope = self._rng.choice(candidates)
        memory = self._rng.choice(scope["memories"])
        source = self._rng.choice(scope["sources"])
        seq = _STATE.next_seq()
        target_ref = {"family": "atomic-memory", "artifact_id": memory["artifact_id"], "revision": memory["revision"]}
        status, data = self._post_json(
            f"/v1/scopes/{scope['scope_id']}/dream",
            {
                "operation": "revise_memory",
                "target": target_ref,
                "artifacts": [target_ref],
                "sources": [source],
                "idempotency_key": f"pc-dream-{_STATE.options.pc_seed}-{_STATE.pid_prefix}-{seq}",
            },
            name="POST /v1/scopes/{scope}/dream",
            headers={**self._headers, "X-PowerContext-Dream-Contract": "2"},
            expected_statuses={200, 201, 202, 409},
        )
        if status in {200, 201, 202}:
            _STATE.dream_submitted[scope["scope_id"]] = _STATE.dream_submitted.get(scope["scope_id"], 0) + 1
            _STATE.dream_runs_submitted += 1
            run_id = data.get("run_id") or (data.get("run") or {}).get("run_id")
            if isinstance(run_id, str) and len(_STATE.dream_run_ids) < 64:
                _STATE.dream_run_ids.append({"scope_id": scope["scope_id"], "run_id": run_id})

    @tag("hot-scope-race")
    @task(1)
    def hot_scope_publication_race(self) -> None:
        if _STATE.options.pc_flush_mode == "never" or not _STATE.hot_scopes:
            return
        # Always target hot_scopes[0] so concurrent writes and flushes collide (#3260).
        scope = _STATE.hot_scopes[0]
        seq = _STATE.next_seq()
        status, _ = self._post_json(
            CONTENT,
            {
                "scope_id": scope["scope_id"],
                "source_id": f"race-{_STATE.pid_prefix}-{seq:07d}",
                "content": f"Hot-scope contention write {seq} for {scope['service']} under concurrent publication.",
            },
            name="POST /v1/sources/content [hot-race]",
        )
        if status == 202:
            _STATE.live_sources_captured += 1
        if "memory" in _STATE.families:
            self._post_json(
                "/v1/memory/flush",
                {"scope_id": scope["scope_id"]},
                name="POST /v1/memory/flush [hot-race]",
            )


class GovernanceAndProbeUser(_PowerContextUser):
    """Single observer sampling backlog B(t), readiness, and client-disconnect resilience."""

    fixed_count = 1
    use_admin_token = True
    wait_time = constant_pacing(1.0)

    @staticmethod
    def _backlog_gap(body: dict[str, Any]) -> tuple[int, bool]:
        progress = body.get("progress")
        if not isinstance(progress, dict):
            progress = {}
        head, cursor = progress.get("source_head"), progress.get("source_cursor")
        gap = max(0, head - cursor) if isinstance(head, int) and isinstance(cursor, int) else 0
        pending = progress.get("pending_inputs") is True or body.get("dream_pending") is True
        return gap, pending

    @tag("governance")
    @task(5)
    def sample_backlog(self) -> None:
        if _STATE.output_dir is None or not _STATE.tracked_hot_scopes:
            return
        hot_sample = _STATE.tracked_hot_scopes
        clean_sample = _STATE.tracked_clean_scopes
        by_family: dict[str, int] = dict.fromkeys(_STATE.families, 0)
        hot_backlog = clean_backlog = pending_count = 0
        for scope in hot_sample:
            for family in _STATE.families:
                status, data = self._request_json(
                    "GET",
                    f"/v1/scopes/{scope['scope_id']}/processing-status?family={family}",
                    name="GET /v1/scopes/{scope}/processing-status",
                )
                if status == 200:
                    gap, pending = self._backlog_gap(data)
                    by_family[family] += gap
                    hot_backlog += gap
                    pending_count += int(pending)
        for scope_id in clean_sample:
            status, data = self._request_json(
                "GET",
                f"/v1/scopes/{scope_id}/processing-status?family={_STATE.families[0]}",
                name="GET /v1/scopes/{scope}/processing-status [clean]",
            )
            if status == 200:
                clean_backlog += self._backlog_gap(data)[0]
        append_jsonl(
            _STATE.output_dir / "backlog_timeline.jsonl",
            {
                "at": now(),
                "elapsed_s": round(time.monotonic() - _STATE.started_monotonic, 3),
                "phase": _STATE.phase(),
                "sampled_hot": len(hot_sample),
                "sampled_clean": len(clean_sample),
                "hot_backlog": hot_backlog,
                "clean_backlog": clean_backlog,
                "total_backlog": hot_backlog + clean_backlog,
                "by_family": by_family,
                "pending_families": pending_count,
            },
        )

    @tag("probe")
    @task(1)
    def client_disconnect_probe(self) -> None:
        """Abruptly close a prepare_context socket after sending headers/body to verify clean cancellation."""
        scope = self._pick_hot_scope()
        if scope is None or not self.host:
            return
        parsed = urlsplit(self.host)
        if not parsed.hostname or parsed.scheme != "http":
            return
        body = json.dumps({"scope_id": scope["scope_id"], "query": _QUERIES[0]}).encode("utf-8")
        auth_line = f"Authorization: Bearer {_STATE.admin_token}\r\n" if _STATE.admin_token else ""
        raw = (
            f"POST /v1/context/prepare HTTP/1.1\r\n"
            f"Host: {parsed.netloc}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"{auth_line}"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + body
        _STATE.disconnect_probes_attempted += 1
        try:
            with socket.create_connection((parsed.hostname, parsed.port or 80), timeout=0.5) as sock:
                sock.sendall(raw)
                _STATE.disconnect_probes_sent += 1
                sock.settimeout(0.005)
                with suppress(TimeoutError):
                    sock.recv(64)
        except OSError:
            _STATE.disconnect_probes_errors += 1
