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

"""Node-local processing health and the parent-owned cluster Lease cache."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import random
import socket
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from powercontext._logging import log_safely
from powercontext.builtin.dependency_outcomes import (
    MODEL_INTERRUPTION_KINDS,
    OBSERVATION_KINDS,
    AdmissionDenial,
    CallResult,
    DependencyFailureKind,
    ObservationKind,
)
from powercontext.builtin.inference.recovery import DependencyInterrupted
from powercontext.builtin.persistence.dependency_recovery import (
    RecoveryRow,
    claim_trial,
    clean_healthy,
    read_states,
    report,
)
from powercontext.builtin.persistence.errors import is_database_interruption
from powercontext.builtin.runtime._provider_headers import provider_headers

if TYPE_CHECKING:
    from powercontext.builtin.persistence.database import AsyncDatabase
    from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig

_LOG = logging.getLogger(__name__)
_INITIAL_COOLDOWN = 30
# An HTTP response, even an error, establishes that the network path worked.
_PATH_RESPONSES = frozenset({"success", DependencyFailureKind.HTTP, DependencyFailureKind.SHARED, *OBSERVATION_KINDS})


def _identity_headers(headers: dict[str, str], provider: str, loopback: bool) -> dict[str, str] | None:
    env = provider.upper().replace("-", "_")
    # A configured Bearer header and the equivalent SDK credential share one identity.
    # Preserve additional routing and account headers in the digest.
    if provider == "openai" and "authorization" not in headers and (key := os.getenv("OPENAI_API_KEY")):
        headers["authorization"] = f"Bearer {key}"
    if provider == "google" and (key := os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")):
        headers.setdefault("x-goog-api-key", key)
    if not any(headers.get(name) for name in ("authorization", "x-api-key", "api-key", "x-goog-api-key")):
        if key := os.getenv(env + "_API_KEY"):
            headers["x-api-key"] = key
        elif not loopback:
            return None
    return headers


def _key(config: InferenceConfig, capability: str, hostname: str) -> str | None:
    name = getattr(config, capability + "_model")
    provider, _, model = name.partition(":")
    if not model:
        model, provider = name, "openai"
    if provider in {"openai-chat", "openai-responses"}:
        provider = "openai"
    if provider == "google-gla":
        provider = "google"
    resolved = provider_headers(provider, getattr(config, capability + "_headers"))
    headers = {name.lower(): value for name, value in resolved.items()}
    endpoint = getattr(config, capability + "_base_url")
    env = provider.upper().replace("-", "_")
    default = "https://api.openai.com/v1" if provider == "openai" else ""
    url = str(endpoint or os.getenv(env + "_BASE_URL") or default).rstrip("/")
    try:
        addr = urlsplit(url)
    except ValueError:
        return None
    loopback = addr.hostname == "localhost"
    if addr.hostname:
        with suppress(ValueError):
            loopback = ipaddress.ip_address(addr.hostname).is_loopback
    if loopback and not hostname:
        return None
    headers = _identity_headers(headers, provider, loopback)
    if headers is None:
        return None
    canonical = json.dumps(
        (
            capability,
            provider,
            addr.scheme,
            addr.netloc.lower(),
            addr.path,
            addr.query,
            model,
            headers,
            hostname if loopback else None,
        ),
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode()).digest()
    return "dep:v1:" + base64.b32encode(digest).decode().rstrip("=").lower()


@dataclass(slots=True)
class _Gate:
    """Counters are per instance and target. Only the current owner can resolve an open gate."""

    kind: ObservationKind | None = None
    count: int = 0
    last: float = 0
    until: float = 0
    retry_until: float = 0
    background_until: float = 0
    delay: float = 0
    owner: str = ""
    cluster_trial: bool = False
    expires: float = 0
    epoch: int = 0

    def blocked(self, now: float, background: bool, owner: str = "", *, cluster: bool = False) -> bool:
        if self.owner and self.expires <= now:
            self.owner = ""
        # A due, fenced trial may skip the exponential part of an earlier local wait.
        # Keep the initial spacing per node, explicit rate limits and ownership checks.
        until = self.last + _INITIAL_COOLDOWN if cluster and self.delay > _INITIAL_COOLDOWN else self.until
        return (
            bool(self.owner and self.owner != owner)
            or until > now
            or self.retry_until > now
            or (background and self.background_until > now)
        )

    def acquire(self, token: str, expires: float, *, cluster: bool = False) -> None:
        if self.delay:
            self.owner, self.expires, self.cluster_trial = token, expires, cluster

    def clear(self) -> None:
        # Success can end a local cooldown early, but cannot revoke a concurrent Retry-After.
        self.epoch += int(bool(self.delay))
        self.delay = self.until = self.background_until = 0
        self.kind = None
        self.owner = ""
        self.count = 0

    def network_failure(self, now: float) -> None:
        self.delay = min(30, 2 * self.delay or 1)
        self.until = now + self.delay * random.uniform(0.8, 1)  # noqa: S311
        self.owner = ""
        self.epoch += 1

    def outcome(self, result: CallResult, now: float, interval: float, *, force: bool = False) -> bool:
        if result == "success":
            self.clear()
        elif result in OBSERVATION_KINDS:
            self.count = self.count + 1 if self.kind == result and now - self.last < 86400 else 1
            self.kind, self.last = result, now
            self.background_until = now + interval
            if self.delay or force or self.count >= 3:
                # The shared Lease already serializes retries. Keep this node from
                # taking the next handoff immediately, without doubling both timers.
                if self.owner and self.cluster_trial:
                    self.delay = _INITIAL_COOLDOWN
                else:
                    self.delay = min(1800, self.delay * 2 or _INITIAL_COOLDOWN)
                self.until = now + self.delay
                self.owner = ""
                self.epoch += 1
                return self.count >= 3
        elif self.owner and result != "unknown":
            self.owner = ""
            if result not in ("unused", DependencyFailureKind.SHARED):
                self.background_until = now + interval
        return False


@dataclass(slots=True)
class _Target:
    capability: str
    key: str | None
    node: str | None
    timeout: float
    path: _Gate = field(default_factory=_Gate)
    model: _Gate = field(default_factory=_Gate)
    stages: dict[str, _Gate] = field(default_factory=dict)
    row: RecoveryRow | None = None
    active_until: float = 0
    valid_until: float = 0
    revision: int = 0
    candidate: bool = False
    competing: str = ""
    refresh_failed: bool = False
    trial_until: float = 0

    def update(self, row: RecoveryRow, now: datetime, started: float, *, regular: bool = False) -> None:
        cold = self.row is None
        self.row = row
        self.refresh_failed = False
        self.valid_until = started + 2
        self.trial_until = started + (row.expires - now).total_seconds() if row.expires else 0
        if row.state.phase == "observing" and row.expires:
            self.valid_until = min(self.valid_until, started + (row.expires - now).total_seconds())
            # A restart must not buy another burst of calls from the reporting
            # node. Only the remaining observation interval is known. Do not
            # restart its clock, or silence a peer that can disprove the outage.
            if (
                cold
                and self.node
                and self.node in (row.state.first_node, row.state.second_node)
                and not self.model.delay
            ):
                self.model.until = max(self.model.until, self.trial_until)
                self.model.delay = _INITIAL_COOLDOWN
        self.candidate = regular and row.state.phase in ("cooldown", "trial") and row.due(now)

    def paused(self) -> bool:
        return self.row is not None and self.row.state.phase in ("cooldown", "trial")

    def fresh(self, now: float, revision: int) -> bool:
        return self.valid_until > now and self.revision == revision

    def blocked(self, now: float, *, local: bool, stage: str | None, background: bool, window: str = "") -> bool:
        cluster = self.paused()
        if cluster and (not self.candidate or self.competing or self.valid_until <= now):
            return True
        if not local:
            return False
        gate = self.stages.get(stage) if stage else None
        return (
            self.path.blocked(now, background)
            or self.model.blocked(now, background and not stage, cluster=cluster)
            or (gate is not None and gate.blocked(now, background, window, cluster=cluster))
        )


@dataclass(slots=True)
class _Call:
    target: _Target
    stage: str | None
    duration: float
    expires: float
    path_epoch: int
    model_epoch: int
    identity: str
    observation: str | None
    cluster: bool
    background: bool
    window: str = ""
    stage_epoch: int = 0

    def check_local(self, token: str) -> None:
        target = self.target
        gate = target.stages.get(self.stage) if self.stage else None
        now = time.monotonic()
        if (
            now >= self.expires
            or self.path_epoch != target.path.epoch
            or self.model_epoch != target.model.epoch
            or target.path.blocked(now, self.background, token)
            or target.model.blocked(now, self.background and not self.stage, token, cluster=self.cluster)
            or (
                gate
                and (
                    self.stage_epoch != gate.epoch
                    or gate.blocked(now, self.background, self.window, cluster=self.cluster)
                    or (gate.delay and gate.owner != self.window)
                )
            )
        ):
            raise DependencyInterrupted(AdmissionDenial.PAUSED, stage=self.stage, capability=target.capability)


class RecoveryController:
    """Only this parent task refreshes shared health. All local transitions run on its event loop."""

    def __init__(self, database: AsyncDatabase, config: BuiltinConfig) -> None:
        self.database = database
        self.interval = config.runtime.artifact_processing_scan_interval_seconds
        self.stage_timeout = config.runtime.topic_memory_worker_timeout_seconds
        self.targets: dict[str, _Target] = {}
        self.calls: dict[str, _Call] = {}
        self.lock = asyncio.Lock()
        self.task: asyncio.Task[None] | None = None
        self.cleanup_cursor = ""
        self.cleanup_at = time.monotonic() + 300
        hostname = ""
        with suppress(OSError):
            hostname = socket.gethostname().strip().casefold()
        for cap in ("generation", "embedding"):
            if not getattr(config.inference, cap + "_model"):
                continue
            key = _key(config.inference, cap, hostname)
            node = hashlib.sha256((key + hostname).encode()).hexdigest() if key and hostname else None
            self.targets[cap] = _Target(cap, key, node, getattr(config.inference, cap + "_timeout_seconds"))

    async def __aenter__(self) -> Self:
        if self.targets:
            self.task = asyncio.create_task(self._poll(), name="processing-recovery")
        return self

    async def __aexit__(self, *_args: object) -> None:
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task

    def blocked(self, family: str, *, local: bool, capability: str | None = None, stage: str | None = None) -> bool:
        # A family alone does not establish a required model (empty projections, Dream, prefix fallback).
        target = self.targets.get(capability or "")
        if not target:
            return False
        # Scheduling probes are passive. Only actual use and non-healthy
        # records keep periodic Lease refresh active.
        return target.blocked(time.monotonic(), local=local, stage=stage, background=True)

    async def prime(self) -> None:
        """Load both capabilities once before any supervisor starts, without granting a trial."""
        async with self.lock:
            targets = [target for target in self.targets.values() if target.key and target.row is None]
            if targets:
                try:
                    await self._read(targets, regular=False)
                except Exception as exc:
                    self._failure(exc)

    async def _poll(self) -> None:
        await asyncio.sleep(random.random())  # noqa: S311
        while True:
            started = time.monotonic()
            try:
                await self.refresh()
            except Exception as exc:
                self._failure(exc)
            await asyncio.sleep(max(0.1, 1 - (time.monotonic() - started)))

    def _failure(self, exc: Exception) -> None:
        if is_database_interruption(exc):
            self.database.processing_backoff.fail()
        log_safely(
            _LOG,
            logging.WARNING,
            "Processing recovery coordination unavailable",
            extra={
                "event": "processing.recovery.failed",
                "operation": "processing.recovery",
                "unit": "dependency",
                "outcome": "failure",
                "error_category": "dependency",
                "exception_type": type(exc).__name__,
            },
        )

    async def refresh(self) -> None:
        now = time.monotonic()
        for token, call in list(self.calls.items()):
            if now >= call.expires:
                if call.target.competing == token:
                    call.target.competing = ""
                del self.calls[token]
        targets = [
            t
            for t in self.targets.values()
            if t.key
            and (
                t.active_until > now
                or t.refresh_failed
                or (t.row and t.row.state.phase != "healthy")
                or any(c.target is t for c in self.calls.values())
            )
        ]
        if not targets and self.cleanup_at > now:
            return
        if not await self.database.processing_backoff.ready(self.database):
            return
        async with self.lock:
            if targets:
                await self._read(targets, regular=True)
            if self.cleanup_at <= now:
                self.cleanup_at = now + 300
                async with self.database.transaction() as connection:
                    self.cleanup_cursor = await clean_healthy(connection, self.cleanup_cursor)

    async def _read(self, targets: list[_Target], *, regular: bool) -> None:
        started = time.monotonic()
        keys = tuple(t.key for t in targets if t.key)
        try:
            async with asyncio.timeout(2), self.database.transaction() as connection:
                rows, now = await read_states(connection, keys)
            for target in targets:
                row = rows.get(target.key or "")
                if row is None:
                    target.refresh_failed = True
                    target.candidate = False
                    target.valid_until = 0
                    self._failure(ValueError("invalid recovery record"))
                    continue
                target.revision = self.database.processing_backoff.revision
                if row.state.phase == "observing" and row.due(now):
                    await self._write(target, result="expire", identity=row.identity)
                else:
                    target.update(row, now, started, regular=regular)
        except BaseException:
            for target in targets:
                target.refresh_failed = True
                target.valid_until = 0
                target.candidate = False
            raise

    async def _ensure(self, target: _Target) -> None:
        db = self.database
        if not await db.processing_backoff.ready(db):
            raise DependencyInterrupted(DependencyFailureKind.DATABASE)
        if not target.key:
            return

        def valid() -> bool:
            return target.fresh(time.monotonic(), db.processing_backoff.revision)

        if target.revision != db.processing_backoff.revision:
            target.candidate = False
        if valid() or target.paused():
            return
        async with self.lock:
            # A failed read or uncertain write keeps this key in the regular refresh set.
            # Avoid retrying the same broken record on every queued request.
            if not valid() and not target.paused() and not target.refresh_failed:
                await self._read([target], regular=False)
        if not valid():
            raise DependencyInterrupted(AdmissionDenial.CONTROL_UNAVAILABLE)

    async def _write(self, target: _Target, **data: Any) -> None:
        if not target.key:
            return
        target.valid_until = 0
        target.candidate = False
        target.refresh_failed = True
        # A concurrent first insertion can win the unique key. Re-evaluate its base identity.
        for attempt in range(2):
            started = time.monotonic()
            try:
                async with asyncio.timeout(2), self.database.transaction() as connection:
                    row, now = await report(connection, target.key, node=target.node, **data)
            except IntegrityError:
                if attempt:
                    raise
            else:
                target.update(row, now, started)
                return

    async def respond(self, request: bytes) -> bytes:
        try:
            reply = await self.request(**json.loads(request))
        except DependencyInterrupted as exc:
            reply = {"denied": exc.reason, "stage": exc.stage, "capability": exc.capability}
        return json.dumps(reply, allow_nan=False).encode()

    async def request(self, op: str, **data: Any) -> dict[str, Any]:
        if op not in ("prepare", "check", "stage", "verify", "finish"):
            raise DependencyInterrupted(AdmissionDenial.CONTROL_UNAVAILABLE)
        try:
            # The child sends JSON, while in-process callers pass enum members directly.
            if op in ("finish", "stage") and data["result"] not in ("success", "unused", "unknown"):
                data["result"] = DependencyFailureKind(data["result"])
            if op == "finish":
                await self._finish(**data)
                return {}
            if op == "verify":
                return await self._verify(**data)
            if op == "stage":
                self._stage(**data)
                return {}
            target = self.targets.get(data.pop("capability"))
            if not target:
                return {}
            return await self._prepare(target, check=op == "check", **data)
        except DependencyInterrupted:
            raise
        except Exception as exc:
            self._failure(exc)
            raise DependencyInterrupted(
                DependencyFailureKind.DATABASE if is_database_interruption(exc) else AdmissionDenial.CONTROL_UNAVAILABLE
            ) from exc

    async def _prepare(
        self,
        target: _Target,
        *,
        stage: str | None,
        background: bool,
        check: bool,
        batches: int = 1,
        window: str | None = None,
    ) -> dict[str, Any]:
        now = time.monotonic()
        target.active_until = now + 3
        backoff = self.database.processing_backoff
        if backoff.blocked or (target.key and not target.fresh(now, backoff.revision)):
            # Local cooldown can deny even when the Lease is stale. Keep the periodic poll active.
            if target.blocked(now, local=True, stage=stage, background=background, window=window or ""):
                raise DependencyInterrupted(AdmissionDenial.PAUSED, stage=stage, capability=target.capability)
            await self._ensure(target)
            now = time.monotonic()
        # Another call may have closed a gate while we waited for the shared state.
        if target.blocked(now, local=True, stage=stage, background=background, window=window or ""):
            raise DependencyInterrupted(AdmissionDenial.PAUSED, stage=stage, capability=target.capability)
        if check:
            return {}
        duration = target.timeout * batches
        expires = now + duration + 60
        token = uuid4().hex
        row = target.row
        observation = str(row.state.observation_id) if row and row.state.observation_id else None
        identity = row.identity if row else "absent"
        call = _Call(
            target,
            stage,
            duration,
            expires,
            target.path.epoch,
            target.model.epoch,
            identity,
            observation,
            target.paused(),
            background,
        )
        self.calls[token] = call
        target.path.acquire(token, expires)
        target.model.acquire(token, expires, cluster=call.cluster)
        data: dict[str, Any] = {"token": token, "until": target.valid_until if target.key else expires}
        if stage and window:
            if call.cluster or target.model.owner == token or target.path.owner == token:
                data["exclusive"] = True
            gate = target.stages.setdefault(stage, _Gate())
            gate.acquire(window, now + self.stage_timeout + 60, cluster=call.cluster)
            call.window = window
            call.stage_epoch = gate.epoch
            data["stage_epoch"] = gate.epoch
        if call.cluster:
            target.competing = token
            target.candidate = False
            data.update(key=target.key, identity=identity, duration=duration)
        return data

    async def _verify(self, token: str, trial: str | None, batches: int) -> dict[str, Any]:
        call = self.calls.get(token)
        if call is None or call.expires <= time.monotonic() or self.database.processing_backoff.blocked:
            raise DependencyInterrupted(AdmissionDenial.PAUSED)
        target = call.target
        if not call.cluster:
            await self._ensure(target)
            call.check_local(token)
            if target.paused():
                raise DependencyInterrupted(AdmissionDenial.PAUSED, stage=call.stage, capability=target.capability)
            return {}
        return await self._verify_trial(call, token, trial, batches)

    async def _verify_trial(self, call: _Call, token: str, trial: str | None, batches: int) -> dict[str, Any]:
        target = call.target
        key = target.key
        if not key or target.competing != token:
            raise DependencyInterrupted(AdmissionDenial.PAUSED)
        async with self.lock, asyncio.timeout(2):
            if not trial:
                if call.stage:
                    raise DependencyInterrupted(AdmissionDenial.PAUSED)
                async with self.database.transaction() as connection:
                    row, now, won = await claim_trial(connection, key, call.identity, call.duration)
                target.update(row, now, time.monotonic())
                if not won:
                    raise DependencyInterrupted(AdmissionDenial.PAUSED, capability=target.capability)
                trial = row.identity
            await self._read([target], regular=False)
            row = target.row
            if target.refresh_failed or not row or row.identity != trial or row.state.phase != "trial":
                raise DependencyInterrupted(AdmissionDenial.PAUSED)
            call.identity = trial
            try:
                call.check_local(token)
            except DependencyInterrupted:
                await self._write(target, result="unused", identity=trial)
                raise
            if target.trial_until < time.monotonic() + target.timeout * batches + 60:
                await self._write(target, result="unused", identity=trial)
                raise DependencyInterrupted(AdmissionDenial.PAUSED, stage=call.stage, capability=target.capability)
            return {"trial": trial}

    def _stage(self, capability: str, stage: str, window: str, result: CallResult, epoch: int) -> None:
        gate = self.targets[capability].stages[stage]
        now = time.monotonic()
        if epoch != gate.epoch or (gate.delay and (gate.owner != window or gate.expires <= now)):
            return
        gate.outcome(result, now, self.interval)

    async def _finish(self, token: str, trial: str | None, result: CallResult, retry_after: float) -> None:
        call = self.calls.pop(token, None)
        now = time.monotonic()
        if not call:
            return
        target = call.target
        if target.competing == token:
            target.competing = ""
        if call.expires <= now:
            return
        notify = self._record_local(call, token, result, retry_after, now, trial)
        counter = result == "success" and call.observation
        if not target.key or not (
            trial or (notify and target.node) or result == DependencyFailureKind.SHARED or counter
        ):
            return
        if call.cluster and not trial:
            return
        async with self.lock:
            if counter and not trial and target.row and str(target.row.state.observation_id) != call.observation:
                return
            await self._write(
                target,
                result=DependencyFailureKind.OTHER if result == DependencyFailureKind.HTTP else result,
                identity=trial or call.identity,
                observation=call.observation,
                retry_after=retry_after,
            )

    def _record_local(
        self, call: _Call, token: str, result: CallResult, retry_after: float, now: float, trial: str | None
    ) -> bool:
        target = call.target
        path, model = target.path, target.model
        if (
            result == DependencyFailureKind.RATE_LIMIT
            or (result == DependencyFailureKind.SERVER_ERROR and retry_after > 0)
        ) and (call.model_epoch == model.epoch or (model.delay and not model.owner)):
            # Concurrent Retry-After hints extend the current wait, never a later, resolved trial.
            model.retry_until = max(model.retry_until, now + min(1800, max(self.interval, retry_after)))
        if path.epoch == call.path_epoch:
            if result == DependencyFailureKind.TRANSPORT:
                path.network_failure(now)
            elif result in _PATH_RESPONSES:
                path.clear()
            elif path.owner == token and result != "unknown":
                path.owner = ""
        notify = False
        if model.epoch == call.model_epoch:
            if result == DependencyFailureKind.SHARED and target.key is None:
                # Without a stable deployment identity no cluster row can protect this node.
                model.outcome(DependencyFailureKind.RATE_LIMIT, now, self.interval, force=True)
                model.retry_until = max(model.retry_until, now + min(1800, retry_after))
            else:
                notify = model.outcome(result, now, self.interval, force=bool(trial))
        if result in MODEL_INTERRUPTION_KINDS:
            log_safely(
                _LOG,
                logging.WARNING,
                "Processing dependency interrupted",
                extra={
                    "event": "processing.dependency.interrupted",
                    "operation": "processing.recovery",
                    "unit": "dependency",
                    "outcome": "failure",
                    "error_category": "dependency",
                    "model_capability": target.capability,
                    "stage": call.stage or "inference",
                    "reason": result,
                    "retry_delay_seconds": max(
                        0, path.until - now, model.until - now, model.retry_until - now, model.background_until - now
                    ),
                },
            )
        return notify
