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

"""Cluster admission for dependencies shared by managed Artifact processing."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from hashlib import sha256
from ipaddress import ip_address
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext._logging import log_safely
from powercontext.builtin.inference.errors import ProcessingPaused
from powercontext.builtin.inference.processing_calls import CallKind, CallResult, bind_processing_calls
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.supervision import database_utc_now
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_RECOVERY_STATES_TABLE as STATES
from powercontext.builtin.processing_policy import ProcessingPolicy
from powercontext.builtin.runtime.config import MAX_MODEL_RECOVERY_SAMPLES, InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.processing_schedule import RETRY_BASE_SECONDS

logger = logging.getLogger(__name__)
Group = tuple[CallKind, str]
_POLICY_KEY = "policy:v1"
_POLICY_RENEW_SECONDS = 30
_POLICY_LEASE_SECONDS = 60
_RAMP_SECONDS = 10
_RAMP_LIMITS = (2, 4, 8)
_EPOCH = datetime(1970, 1, 1)  # noqa: DTZ001
_GATE_TIMEOUT = 5.0


def _digest(*values: object) -> str:
    return sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _route_host(endpoint: str) -> str:
    # Two hosts can point at different Gateway processes on the same loopback URL.
    hostname = urlsplit(endpoint).hostname or ""
    try:
        local = ip_address(hostname).is_loopback
    except ValueError:
        local = hostname.lower().rstrip(".") == "localhost"
    return socket.gethostname() if local else ""


def _targets(settings: InferenceConfig) -> dict[CallKind, str]:
    """Fingerprint the configured route and account. Never persist their wire values."""
    targets: dict[CallKind, str] = {}
    for kind, model, url, headers, options in (
        (
            "generation",
            settings.generation_model,
            settings.generation_base_url,
            settings.generation_headers,
            settings.generation_model_settings,
        ),
        (
            "embedding",
            settings.embedding_model,
            settings.embedding_base_url,
            settings.embedding_headers,
            settings.embedding_model_settings,
        ),
        ("gateway", None, settings.prefix_extraction_gateway_url, settings.prefix_extraction_gateway_headers, {}),
    ):
        provider = (model or "").partition(":")[0].upper().replace("-", "_")
        if provider.startswith("OPENAI"):
            provider = "OPENAI"
        elif provider in {"AZURE", "AZURE_RESPONSES"}:
            provider = "AZURE_OPENAI"
        endpoint_env = "AZURE_OPENAI_ENDPOINT" if provider == "AZURE_OPENAI" else f"{provider}_BASE_URL"
        endpoint = str(url or (os.getenv(endpoint_env) if provider else "") or "").rstrip("/")
        transport = {name.lower(): value.get_secret_value() for name, value in headers.items()}
        account = None
        if provider == "ANTHROPIC":
            # The gateway's Authorization and the upstream API key travel
            # together. Match _anthropic_client's explicit header precedence.
            if api_key := transport.get("x-api-key") or os.getenv("ANTHROPIC_API_KEY"):
                transport["x-api-key"] = api_key
        elif provider and "authorization" not in transport and (provider == "OPENAI" or "x-api-key" not in transport):
            account = os.getenv(f"{provider}_API_KEY")
        targets[kind] = f"{kind}:" + _digest(model, endpoint, _route_host(endpoint), transport, account, options)
    return targets


@dataclass(frozen=True, slots=True)
class Call:
    kind: CallKind
    contract: str
    result: CallResult | None
    retry_after: float | None
    at: float


@dataclass(slots=True)
class Invocation:
    """One task's admission channel and bounded, content-free outcomes."""

    paused: frozenset[Group]
    calls: deque[Call] = field(default_factory=lambda: deque(maxlen=MAX_MODEL_RECOVERY_SAMPLES))
    awaiting_worker_report: bool = False

    gate: Callable[[CallKind, str], Awaitable[float]] | None = None
    _anchor: tuple[float, float] | None = None
    _reserved: Group | None = None
    _admission_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _retry_until: dict[CallKind, tuple[float, str]] = field(default_factory=dict)

    def _now(self) -> float:
        if self._anchor is None:
            return time.monotonic()
        database_time, local = self._anchor
        return database_time + (time.monotonic() - local)

    def retry_group(self, kind: CallKind) -> Group | None:
        """Return the stage responsible for an unexpired deployment wait in this Scope."""
        wait = self._retry_until.get(kind)
        if wait is not None and wait[0] > time.monotonic():
            return kind, wait[1]
        return None

    def _check_retry(self, kind: CallKind, contract: str) -> None:
        if self.retry_group(kind) is not None:
            raise ProcessingPaused((kind, ""), requested=(kind, contract))

    async def admit(self, kind: CallKind, contract: str) -> float:
        for key in ((kind, ""), (kind, contract)):
            if key in self.paused:
                raise ProcessingPaused(key, requested=(kind, contract))

        if self.gate is not None:
            async with self._admission_lock:
                self._check_retry(kind, contract)
                now = await self.gate(kind, contract)
                self._anchor = now, time.monotonic()
        # Another call can report a wait while admission is in progress.
        self._check_retry(kind, contract)
        return self._now()

    async def reserve(self, kind: CallKind, contract: str) -> None:
        # For a budgeted dispatch the admission point is just before charging.
        # Carry only that one grant to its adapter, never to the following call.
        if self._reserved != (kind, contract):
            await self.admit(kind, contract)
            self._reserved = kind, contract

    async def before(self, kind: CallKind, contract: str) -> Callable[[], None]:
        reserved, self._reserved = self._reserved, None
        if reserved != (kind, contract):
            await self.admit(kind, contract)
        else:
            self._check_retry(kind, contract)
        # A cancelled or inconclusive call cannot restore a trial. Keep the marker
        # until we have an attributable outcome, also across the spawn boundary.
        self.calls.append(Call(kind, contract, None, None, self._now()))
        return lambda: self._discard_pending(kind, contract)

    def _discard_pending(self, kind: CallKind, contract: str) -> None:
        for call in reversed(self.calls):
            if call.kind == kind and call.contract == contract and call.result is None and call.retry_after is None:
                self.calls.remove(call)
                break

    def observe(self, kind: CallKind, contract: str, result: CallResult | None, retry_after: float | None) -> None:
        self._discard_pending(kind, contract)
        # Local output validation has no provider-directed retry deadline.
        if result == "invalid_output":
            retry_after = None
        if retry_after:
            # The shared row is settled at the end of the invocation. Until
            # then, enforce the longest live delay across stages locally.
            until = time.monotonic() + retry_after
            previous = self._retry_until.get(kind)
            if previous is None or previous[0] < until:
                self._retry_until[kind] = until, contract
        self.calls.append(Call(kind, contract, result, retry_after, self._now()))

    @contextmanager
    def bind(self) -> Iterator[None]:
        token = current_invocation.set(self)
        try:
            with bind_processing_calls(self.observe, before=self.before):
                yield
        finally:
            current_invocation.reset(token)


current_invocation: ContextVar[Invocation | None] = ContextVar("processing_invocation", default=None)


def reject_generated_output(call: Call | None = None) -> None:
    """Count a typed response rejected by its generating stage once, excluding publication failures."""
    invocation = current_invocation.get()
    if not invocation or not invocation.calls:
        return
    calls = invocation.calls
    if call is None:
        call = calls[-1]
    if call.kind == "generation" and call.result == "success":
        # Batch admission may run after later calls. Never substitute a newer
        # observation if the original was already rejected or aged out.
        for index in reversed(range(len(calls))):
            if calls[index] is call:
                calls[index] = replace(call, result="invalid_output")
                break


def _transition(group: Group, reason: CallResult, *, paused: bool) -> None:
    log_safely(
        logger,
        logging.WARNING if paused else logging.INFO,
        "Shared processing dependency paused" if paused else "Shared processing dependency resumed",
        extra={
            "event": "artifact_processing.model.paused" if paused else "artifact_processing.model.resumed",
            "stage": group[0],
            "reason": reason,
            "outcome": "paused" if paused else "resumed",
        },
    )


class _Sample(BaseModel):
    at: float
    result: CallResult
    scope: str
    retry_until: float = 0


def _samples(calls: list[Call], scope_hash: str) -> list[_Sample]:
    return [
        _Sample(at=c.at, result=c.result, scope=scope_hash, retry_until=c.at + (c.retry_after or 0))
        for c in calls
        if c.result is not None
    ]


class _State(BaseModel):
    """One bounded history, exclusive trial and recovery window per dependency or stage."""

    phase: Literal["closed", "open", "trial", "recovering", "retry"] = "closed"
    samples: list[_Sample] = Field(default_factory=list)
    reason: CallResult = "unavailable"
    until: float = 0
    delay: float = RETRY_BASE_SECONDS
    probe: str = ""
    recovered_at: float = 0
    step: int = 0
    used: int = 0
    successes: int = 0

    def blocked(self, now: float) -> bool:
        if self.phase == "closed":
            return False
        if self.phase == "recovering":
            return self.used >= _RAMP_LIMITS[self.step] and self.until > now
        return self.until > now

    def pause(self, now: float, retry_until: float, policy: ProcessingPolicy, *, failed_trial: bool) -> None:
        self.phase = "open"
        self.samples.clear()
        self.probe = ""
        self.delay = (
            min(policy.max_cooldown_seconds, 2 * self.delay) if failed_trial else policy.initial_cooldown_seconds
        )
        self.until = max(now + self.delay, retry_until)

    def collect(self, samples: list[_Sample], now: float, policy: ProcessingPolicy) -> None:
        # Merge the entire report before judging the streak. A late Worker
        # can report both an earlier failure and the success which broke it.
        recent = (s for s in (*self.samples, *samples) if now - s.at <= policy.window_seconds)
        self.samples = sorted(recent, key=lambda s: s.at)[-policy.failure_threshold :]

    def record(
        self, group: Group, samples: list[_Sample], now: float, policy: ProcessingPolicy, *, failed_trial: bool = False
    ) -> None:
        self.collect(samples, now, policy)
        if not group[1] and any(s.result == "configuration" for s in samples):
            self.reason = "configuration"
        elif (
            len(self.samples) == policy.failure_threshold
            and len({s.scope for s in self.samples}) >= policy.min_scopes
            and len({s.result for s in self.samples}) == 1
            and self.samples[-1].result in ({"invalid_output"} if group[1] else {"unavailable", "rate_limit"})
        ):
            self.reason = self.samples[-1].result
        else:
            return
        self.pause(now, max(s.retry_until for s in (*self.samples, *samples)), policy, failed_trial=failed_trial)


@dataclass(slots=True)
class _Entry:
    generation: int
    state: _State

    def grant(self, token: str, lease_seconds: float, now: float) -> None:
        state = self.state
        if state.phase == "recovering":
            if state.until <= now:
                if state.successes:
                    # Increasing capacity does not revoke tasks using earlier slots.
                    state.step += 1
                state.used = state.successes = 0
                state.until = now + _RAMP_SECONDS
            if state.step == len(_RAMP_LIMITS):
                # Requests sent before the pause can still receive a fresh Retry-After.
                self.state = _State(recovered_at=state.recovered_at)
            else:
                state.used += 1
            return
        state.phase = "trial"
        state.probe = token
        state.until = now + lease_seconds + 60
        self.generation += 1

    def settle(
        self, group: Group, calls: list[Call], scope_hash: str, now: float, lost: bool, policy: ProcessingPolicy
    ) -> bool | None:
        """Return a transition to log, if any. The caller owns the current generation."""
        state = self.state
        if state.phase == "closed":
            state.record(group, _samples(calls, scope_hash), now, policy)
            if state.phase == "open":
                self.generation += 1
                return True
        elif not calls and not lost:
            if state.phase == "trial":
                state.phase = "open"
                state.until = now
                state.probe = ""
                self.generation += 1
            else:
                state.used = max(0, state.used - 1)
        elif (
            state.phase == "recovering"
            and not lost
            and any(c.result != "success" for c in calls)
            and not any(
                c.result in ({"invalid_output"} if group[1] else {"configuration", "unavailable", "rate_limit"})
                for c in calls
            )
        ):
            # An unrelated rejection neither demonstrates recovery nor brings
            # down a healthy deployment because one contract returned bad data.
            return None
        elif lost or any(c.result != "success" for c in calls):
            retry_until = max((c.at + (c.retry_after or 0) for c in calls), default=0)
            state.pause(now, retry_until, policy, failed_trial=True)
            self.generation += 1
            return True
        elif state.phase == "trial":
            # A trial can wait on another dependency after its last success.
            # Recheck calls that completed in the meantime before lifting the pause.
            last_success = max(c.at for c in calls)
            newer = [s for s in state.samples if s.at > last_success and now - s.at <= policy.window_seconds]
            state.samples.clear()
            state.record(group, newer, now, policy, failed_trial=True)
            if state.phase == "open":
                self.generation += 1
                return True
            state.phase = "recovering"
            state.recovered_at = last_success
            state.probe = ""
            state.step = state.used = state.successes = 0
            state.until = now + _RAMP_SECONDS
            self.generation += 1
            return False
        else:
            state.successes += 1
        return None


async def _read(connection: AsyncConnection, keys: list[str], *, lock: bool = False) -> dict[str, _Entry]:
    query = select(STATES).where(STATES.c.target_key.in_(keys)).order_by(STATES.c.target_key)
    if lock:
        query = query.with_for_update()
    rows = (await connection.execute(query)).mappings()
    return {r["target_key"]: _Entry(r["generation"], _State.model_validate_json(r["state"])) for r in rows}


async def _ensure_rows(connection: AsyncConnection, keys: list[str], now: datetime, *, state: bytes = b"{}") -> None:
    """Create missing rows race-safely and take write locks in a stable order, including on SQLite."""
    values = [{"target_key": k, "generation": 0, "state": state, "updated_at": now} for k in sorted(keys)]
    if connection.dialect.name == "sqlite":
        await connection.execute(sqlite_insert(STATES).values(values).on_conflict_do_nothing())
    else:
        stmt = mysql_insert(STATES).values(values)
        await connection.execute(stmt.on_duplicate_key_update(generation=STATES.c.generation))


async def _lock(connection: AsyncConnection, keys: list[str], now: datetime) -> dict[str, _Entry]:
    await _ensure_rows(connection, keys, now)
    return await _read(connection, keys, lock=True)


async def _save(connection: AsyncConnection, key: str, entry: _Entry, now: datetime) -> None:
    await connection.execute(
        update(STATES)
        .where(STATES.c.target_key == key)
        .values(
            generation=entry.generation,
            state=entry.state.model_dump_json(exclude_defaults=True).encode(),
            updated_at=now,
        )
    )


@dataclass(slots=True)
class _Permit:
    token: str = field(default_factory=lambda: str(uuid4()))
    generations: dict[Group, int] = field(default_factory=dict)
    trials: set[Group] = field(default_factory=set)

    def needs_grant(self, group: Group, requested: Group, entry: _Entry, now: float) -> bool:
        state = entry.state
        if group in self.generations:
            # Never combine one task's earlier calls with a newer trial.
            if self.generations[group] != entry.generation or (
                state.phase == "trial" and (state.probe != self.token or state.until <= now)
            ):
                raise ProcessingPaused(group, requested=requested)
            return False
        if state.blocked(now):
            raise ProcessingPaused(group, requested=requested)
        return state.phase != "closed"

    def reports(self, groups: dict[Group, _Entry], calls: deque[Call]) -> dict[Group, list[Call]]:
        current = {g for g, e in groups.items() if self.generations[g] == e.generation}
        # An ordinary request may span multiple pauses. A superseded trial
        # must never influence its replacement, even with a late Retry-After.
        inflight = groups.keys() - current - self.trials
        reports: dict[Group, list[Call]] = {g: [] for g in groups if g in current}
        # Fence each generation independently. A stage pause cannot cancel
        # a valid deployment Retry-After, or vice versa.
        for call in calls:
            for group in {(call.kind, ""), (call.kind, call.contract)}:
                if group in current or group in inflight:
                    reports.setdefault(group, []).append(call)
        return reports


class ProcessingRecovery:
    """Database-coordinated admission. Only managed invocations bind this controller."""

    def __init__(
        self,
        database: AsyncDatabase | None,
        inference: InferenceConfig | None = None,
        runtime: RuntimeConfig | None = None,
    ) -> None:
        self._database = database
        self._targets = _targets(inference or InferenceConfig())
        self._policy = ProcessingPolicy.from_runtime(runtime or RuntimeConfig())
        self._policy_marker = json.dumps({"digest": _digest(asdict(self._policy))}).encode()
        self._policy_lock = asyncio.Lock()
        self._policy_matches = True
        self._next_policy_check = 0.0
        self._next_cleanup = 0.0

    async def _check_policy(self, database: AsyncDatabase) -> bool:
        # All deployments use one policy. Never split a deployment's failure
        # history by putting the local thresholds in its target fingerprint.
        if time.monotonic() < self._next_policy_check:
            return self._policy_matches
        async with self._policy_lock:
            started = time.monotonic()
            if started < self._next_policy_check:
                return self._policy_matches
            async with database.transaction() as connection:
                await _ensure_rows(
                    connection, [_POLICY_KEY], await database_utc_now(connection), state=self._policy_marker
                )
                row = (
                    await connection.execute(
                        select(STATES.c.state, STATES.c.updated_at)
                        .where(STATES.c.target_key == _POLICY_KEY)
                        .with_for_update()
                    )
                ).one()
                stamp = await database_utc_now(connection)
                age = max(0.0, (stamp - row.updated_at).total_seconds())
                matches = row.state == self._policy_marker or age >= _POLICY_LEASE_SECONDS
                if matches and age >= _POLICY_RENEW_SECONDS:
                    await connection.execute(
                        update(STATES)
                        .where(STATES.c.target_key == _POLICY_KEY)
                        .values(state=self._policy_marker, updated_at=stamp)
                    )
                    age = 0.0
            self._policy_matches = matches
            if matches:
                self._next_policy_check = started + _POLICY_RENEW_SECONDS - age
            else:
                # Avoid a write-lock storm on a misconfigured node. Its
                # rejected checks must never renew the active policy.
                self._next_policy_check = started + min(_POLICY_RENEW_SECONDS, _POLICY_LEASE_SECONDS - age)
                log_safely(
                    logger,
                    logging.WARNING,
                    "Artifact processing settings differ from the active cluster policy",
                    extra={"event": "artifact_processing.recovery.failed", "outcome": "failure"},
                )
            return matches

    def _key(self, group: Group) -> str:
        target = self._targets[group[0]]
        return "stage:" + _digest(target, group[1]) if group[1] else target

    def _retry_key(self, scope: str, kind: CallKind) -> str:
        return "retry:" + _digest(scope, self._targets[kind])

    async def waiting(self, scope: str, group: Group, connection: AsyncConnection | None = None) -> bool:
        if self._database is None:
            return False
        if connection is None:
            async with self._database.transaction() as conn:
                return await self.waiting(scope, group, conn)
        return scope in await self.waiting_scopes(connection, {scope: group})

    async def waiting_scopes(self, connection: AsyncConnection, groups: dict[str, Group]) -> set[str]:
        """Check one bounded scheduler page in the existing read transaction."""
        if not groups:
            return set()
        if not self._policy_matches and time.monotonic() < self._next_policy_check:
            return set(groups)
        targets = {
            scope: (self._targets[group[0]], self._key(group), self._retry_key(scope, group[0]))
            for scope, group in groups.items()
        }
        entries = await _read(connection, sorted({key for keys in targets.values() for key in keys}))
        now = (await database_utc_now(connection) - _EPOCH).total_seconds()
        blocked = {k for k, entry in entries.items() if entry.state.blocked(now)}
        return {scope for scope, keys in targets.items() if not blocked.isdisjoint(keys)}

    @asynccontextmanager
    async def invocation(self, scope: str, *, lease_seconds: float = 600) -> AsyncIterator[None]:
        database = self._database
        if database is None or current_invocation.get() is not None:
            yield
            return
        permit = _Permit()

        async def admit(kind: CallKind, contract: str) -> float:
            try:
                async with asyncio.timeout(_GATE_TIMEOUT):
                    return await self._admit(database, scope, (kind, contract), permit, lease_seconds)
            except ProcessingPaused:
                raise
            except Exception as error:
                # Missing coordination cannot be interpreted as permission to probe.
                log_safely(
                    logger,
                    logging.WARNING,
                    "Could not check processing recovery",
                    extra={"event": "artifact_processing.recovery.failed", "outcome": "failure"},
                )
                raise ProcessingPaused((kind, contract)) from error

        invocation = Invocation(frozenset(), gate=admit)
        try:
            with invocation.bind():
                yield
        finally:
            if permit.generations:
                try:
                    async with asyncio.timeout(_GATE_TIMEOUT):
                        if await self._check_policy(database):
                            await self._finish(database, scope, invocation, permit)
                except Exception:
                    # Business work may already be committed. An orphaned trial
                    # remains fenced until expiry; never replay a successful write.
                    log_safely(
                        logger,
                        logging.WARNING,
                        "Could not settle processing recovery",
                        extra={"event": "artifact_processing.recovery.failed", "outcome": "failure"},
                    )

    async def _admit(
        self, database: AsyncDatabase, scope: str, requested: Group, permit: _Permit, lease_seconds: float
    ) -> float:
        if not await self._check_policy(database):
            raise ProcessingPaused(requested)
        kind, contract = requested
        groups: list[Group] = [(kind, "")]
        if contract:
            groups.append(requested)
        keys = [self._key(g) for g in groups]
        retry_key = self._retry_key(scope, kind)
        async with database.transaction() as connection:
            entries = await _read(connection, [*keys, retry_key])
            stamp = await database_utc_now(connection)
            now = (stamp - _EPOCH).total_seconds()
            if retry_key in entries and entries[retry_key].state.blocked(now):
                raise ProcessingPaused(groups[0], requested=requested)
            current = {g: entries.get(k, _Entry(0, _State())) for g, k in zip(groups, keys, strict=True)}
            if not any(permit.needs_grant(g, requested, e, now) for g, e in current.items()):
                permit.generations.update({g: e.generation for g, e in current.items()})
                return now

        # Only a limited group needs a write transaction. Admitting two
        # dependent groups is atomic: a denied stage must not take the deployment trial.
        async with database.transaction() as connection:
            entries = await _lock(connection, keys, stamp)
            stamp = await database_utc_now(connection)
            now = (stamp - _EPOCH).total_seconds()
            granted: dict[Group, _Entry] = {}
            for group, key in zip(groups, keys, strict=True):
                entry = entries[key]
                if permit.needs_grant(group, requested, entry, now):
                    entry.grant(permit.token, lease_seconds, now)
                    await _save(connection, key, entry, stamp)
                granted[group] = entry
        for group, entry in granted.items():
            permit.generations[group] = entry.generation
            if entry.state.phase == "trial":
                permit.trials.add(group)
        return now

    async def _finish(self, database: AsyncDatabase, scope: str, invocation: Invocation, permit: _Permit) -> None:
        changes = []
        keys = [self._key(group) for group in permit.generations]
        keys.extend({self._retry_key(scope, c.kind) for c in invocation.calls if c.retry_after})
        async with database.transaction() as connection:
            entries = await _lock(connection, keys, await database_utc_now(connection))
            stamp = await database_utc_now(connection)
            now = (stamp - _EPOCH).total_seconds()
            scope_hash = _digest(scope)
            groups = {group: entries[self._key(group)] for group in permit.generations}
            for group, calls in permit.reports(groups, invocation.calls).items():
                entry = groups[group]
                state = entry.state
                current = entry.generation == permit.generations[group]
                if current and state.phase == "trial" and (state.probe != permit.token or state.until <= now):
                    continue
                # A fresh response can impose a Scope wait even after recovery.
                # A delayed report of a failure preceding the trial success cannot.
                if not group[1]:
                    until = max(
                        (c.at + c.retry_after for c in calls if c.retry_after and c.at >= state.recovered_at),
                        default=0,
                    )
                    if until > now:
                        retry_key = self._retry_key(scope, group[0])
                        retry = entries[retry_key]
                        retry.state = _State(phase="retry", until=max(until, retry.state.until))
                        await _save(connection, retry_key, retry, stamp)
                if not current:
                    if state.phase == "trial":
                        state.collect(_samples(calls, scope_hash), now, self._policy)
                        await _save(connection, self._key(group), entry, stamp)
                    continue
                paused = entry.settle(group, calls, scope_hash, now, invocation.awaiting_worker_report, self._policy)
                if paused is not None:
                    changes.append((group, state.reason, paused))
                await _save(connection, self._key(group), entry, stamp)
        for group, reason, paused in changes:
            _transition(group, reason, paused=paused)
        await self._cleanup(database, stamp)

    async def _cleanup(self, database: AsyncDatabase, stamp: datetime) -> None:
        if time.monotonic() >= self._next_cleanup:
            self._next_cleanup = time.monotonic() + 300
            async with database.transaction() as connection:
                # Retire old contract versions without scanning active work.
                horizon = max(86400.0, self._policy.window_seconds, self._policy.max_cooldown_seconds)
                if horizon >= (stamp - _EPOCH).total_seconds():
                    return
                expired = STATES.c.updated_at < stamp - timedelta(seconds=horizon)
                keys = list(
                    await connection.scalars(
                        select(STATES.c.target_key)
                        .where(expired)
                        .order_by(STATES.c.updated_at, STATES.c.target_key)
                        .limit(100)
                    )
                )
                if keys:
                    await connection.execute(delete(STATES).where(expired, STATES.c.target_key.in_(keys)))
