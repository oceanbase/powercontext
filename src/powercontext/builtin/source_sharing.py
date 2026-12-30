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

"""Scope-owned Source sharing and durable, bounded subscription delivery."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from itertools import groupby
from operator import itemgetter
from typing import Any

from sqlalchemy import BindParameter, bindparam, func, insert, or_, select, true, tuple_, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING
from powercontext.builtin.authz.errors import AccessDeniedError, AccessInvalidRequestError, AccessUnavailableError
from powercontext.builtin.authz.models import ResourceRef
from powercontext.builtin.persistence.atomic_memory_evidence_schema import SOURCE_EVIDENCE_BINDINGS_TABLE
from powercontext.builtin.persistence.bootstrap import mysql_error_code
from powercontext.builtin.persistence.codec import stored_bytes
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.processing import ArtifactProcessingPendingRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.source_references import (
    ReferenceEnvelope,
    Row,
    invalid_reference,
    origin_key,
    reference_id,
    shareable,
    subscription_needs_scan,
    validate_binding,
)
from powercontext.builtin.persistence.sources import (
    _JOURNAL_HEAD_ADVANCE,
    SOURCE_PROCESSING_BINDINGS,
    SourceRepository,
    _joined_binding,
    _lock_journal_head,
    _mark_plugin_bindings_dirty,
    _source_writer_slots,
    _sources_with_bindings,
)
from powercontext.builtin.persistence.tables import (
    SCOPES_TABLE,
    SOURCE_JOURNAL_HEADS_TABLE,
    SOURCE_SUBSCRIPTIONS_TABLE,
    SOURCES_TABLE,
)
from powercontext.builtin.sharing_errors import SourceSharingError
from powercontext.builtin.source_sharing_authority import DeliveryPolicy, same_principal
from powercontext.builtin.sources.content import ContentSource

Authorize = Callable[[AsyncConnection, str, str], Awaitable[bytes | None]]
_SUB = SOURCE_SUBSCRIPTIONS_TABLE
_SRC = SOURCES_TABLE
_HEAD = SOURCE_JOURNAL_HEADS_TABLE
_BATCH_SIZE = 128
_MAX_CACHED_PAYLOAD_BYTES = 2 * 1024 * 1024
_PAGE_SIZE = 128
_MAX_ACTIVE_ORIGINS = 4
_DELIVERY_FAILURES = (
    DBAPIError,
    PoolTimeout,
    TimeoutError,
    PersistenceError,
    SourceSharingError,
    AccessUnavailableError,
)


# Reuse the statement shapes across recipients. Only the bind values
# change between independently committed subscription intervals.
_SCOPE_IDS = select(SCOPES_TABLE.c.scope_id).where(SCOPES_TABLE.c.scope_id.in_(bindparam("scopes", expanding=True)))
_ORIGINAL_WINDOW = (
    _sources_with_bindings(
        _SRC.c.origin_scope_id.is_(None), _SRC.c.source_type == "content", _SRC.c.source_state == "active"
    )
    .where(
        _SRC.c.scope_id == bindparam("origin"),
        _SRC.c.journal_position > bindparam("start"),
        _SRC.c.journal_position <= bindparam("end"),
    )
    .order_by(_SRC.c.journal_position)
    .with_for_update()
)


class _ReferenceConflict(Exception):
    """Retry a rolled-back subscription delivery with exact identity checks."""


def _public(row: Row) -> dict[str, Any]:
    return {k: row[k] for k in row if k not in ("authority", "needs_scan")}


def _pair(source: str | BindParameter[str], target: str | BindParameter[str]):
    return (_SUB.c.source_scope_id == source) & (_SUB.c.target_scope_id == target)


# This map lives for one page of one origin. Only routing decisions depend on
# the immutable inputs below. Authority, tombstones and bindings are read again
# in each recipient's transaction.
def _audience(source: ContentSource) -> frozenset[str] | None:
    """None suppresses the message. An empty audience still permits the all rule."""
    if not shareable(source) or source.metadata.get("publish_to_subscribers") is not True:
        return None
    related = source.metadata.get("related_subject_ids")
    if isinstance(related, list) and all(isinstance(s, str) and s.strip() for s in related):
        return frozenset(related)
    return frozenset()


@dataclass(slots=True)
class _AudienceCache:
    """Reuse verification only for identical bytes and bindings within one origin page."""

    entries: dict[tuple[str, bytes, str, str, str], frozenset[str] | None] = field(default_factory=dict)
    remaining: int = _MAX_CACHED_PAYLOAD_BYTES

    def resolve(self, sources: SourceRepository, row: Row, binding: Row) -> frozenset[str] | None:
        payload = stored_bytes(row["payload"], column="payload")
        key = (
            row["source_id"],
            payload,
            binding["definition_name"],
            binding["definition_version"],
            binding["material_digest"],
        )
        if key in self.entries:
            return self.entries[key]
        value = sources.verified_original(row, binding).value
        audience = _audience(value) if isinstance(value, ContentSource) else None
        # A message tagging a large group may use more than an average slot.
        # Cap aggregate retained payload bytes and the number of entries.
        if len(self.entries) < _BATCH_SIZE and len(payload) <= self.remaining:
            self.entries[key] = audience
            self.remaining -= len(payload)
        return audience


async def _heads(connection: AsyncConnection, *scopes: str) -> dict[str, int]:
    """All writers take allocator locks in the same order, including reverse deliveries."""
    heads = {scope: await _lock_journal_head(connection, scope) for scope in sorted(set(scopes))}
    found = await connection.scalars(_SCOPE_IDS, {"scopes": tuple(heads)})
    if set(found) != set(heads):
        # Roll back newly allocated heads as well. Delivery never provisions a Scope.
        raise SourceSharingError(404, "scope_not_found")
    return heads


def _check_context(subject_id: str | None, purpose: str | None) -> None:
    for value, limit in ((subject_id, 256), (purpose, 512)):
        if value is not None and (not value.strip() or len(value) > limit):
            raise SourceSharingError(422, "invalid_context")


def _check_targets(source_scope_id: str, targets: Sequence[Mapping[str, Any]], source_id: str | None) -> None:
    if not 1 <= len(targets) <= 100:
        raise SourceSharingError(422, "invalid_targets")
    # Validate every identity before any target commits, even when access checks are disabled.
    try:
        ResourceRef.scope(source_scope_id)
        recipients = {ResourceRef.scope(entry["scope_id"]) for entry in targets}
    except AccessInvalidRequestError as error:
        raise SourceSharingError(422, "invalid_scope_id") from error
    if len(recipients) != len(targets):
        raise SourceSharingError(422, "invalid_targets")
    for entry in targets:
        _check_context(entry.get("subject_id"), entry.get("purpose"))
        if source_id is not None:
            if "rule" in entry or "expected_revision" in entry:
                raise SourceSharingError(422, "unexpected_subscription_fields")
            continue
        expected = entry.get("expected_revision", 0)
        if type(expected) is not int or expected < 0:
            raise SourceSharingError(422, "invalid_revision")
        rule = entry.get("rule", "all" if expected == 0 else None)
        if rule not in ("all", "related") or (rule == "related" and not entry.get("subject_id")):
            raise SourceSharingError(422, "invalid_rule")


def _envelope(
    subject_id: str | None,
    purpose: str | None,
    revision: int | None,
) -> ReferenceEnvelope:
    return ReferenceEnvelope(
        encoding="scope-reference-v1",
        subject_id=subject_id,
        purpose=purpose,
        revision=revision,
    )


def _failed(target: str, reason: str) -> dict[str, Any]:
    return {"scope_id": target, "status": "failed", "reason": reason}


class SourceSharingService:
    """Only explicit existing Scope identities are accepted on either side."""

    def __init__(self, database: AsyncDatabase, sources: SourceRepository) -> None:
        self._database = database
        self._sources = sources
        self.delivery_policy = DeliveryPolicy()
        # Revisions and deliveries compete for the same journal heads. Queue
        # them together so new deliveries do not bypass waiting revisions.
        self._subscription_slots = _source_writer_slots(database.engine)
        self._after: tuple[str, str] | None = None

    async def _original(
        self, connection: AsyncConnection, scope: str, kind: str, identity: str, *, lock: bool = False
    ) -> tuple[Row, Row | None]:
        key = (kind, identity)
        rows, bindings = await self._sources._historical_rows(connection, scope, (key,), for_update=lock)
        row = rows.get(key)
        if row is None:
            raise SourceSharingError(404, "source_not_found")
        if row["source_state"] == "purged":
            return row, None
        if kind != "content" or row["origin_scope_id"] is not None:
            raise SourceSharingError(422, "source_not_shareable")
        if not shareable(self._sources.decode_source(row).value):
            raise SourceSharingError(422, "source_not_shareable")
        binding = bindings.get(key)
        self._sources.verified_original(row, binding)
        return row, binding

    async def subscribe(
        self,
        source_scope_id: str,
        targets: Sequence[Mapping[str, Any]],
        *,
        source_id: str | None = None,
        check_target: Callable[[str], Awaitable[None]] | None = None,
        authorize: Authorize | None = None,
    ) -> dict[str, Any]:
        """Validate the complete batch, then commit each target independently."""
        _check_targets(source_scope_id, targets, source_id)
        if source_id is not None:
            async with self._database.transaction() as connection:
                original, _ = await self._original(connection, source_scope_id, "content", source_id)
                if original["source_state"] == "purged":
                    return {"results": [_failed(entry["scope_id"], "source_purged") for entry in targets]}
        results = []
        for entry in targets:
            target = entry["scope_id"]
            try:
                if check_target is not None:
                    await check_target(target)
                if source_id is not None:
                    result = await self._share_one(source_scope_id, source_id, entry, authorize)
                else:
                    subscription = await self._revise(
                        source_scope_id,
                        target,
                        entry.get("expected_revision", 0),
                        entry.get("rule", "all"),
                        entry.get("subject_id"),
                        entry.get("purpose"),
                        authorize,
                    )
                    result = {"scope_id": target, "status": "subscribed", "subscription": subscription}
            except SourceSharingError as error:
                result = _failed(target, error.code)
            except AccessDeniedError:
                result = _failed(target, "access_denied")
            except (AccessUnavailableError, DBAPIError, PoolTimeout, TimeoutError, PersistenceError):
                result = _failed(target, "delivery_unavailable")
            results.append(result)
        return {"results": results}

    async def _share_one(
        self,
        scope_id: str,
        source_id: str,
        entry: Mapping[str, Any],
        authorize: Authorize | None,
    ) -> dict[str, Any]:
        target = entry["scope_id"]
        async with self._database.transaction() as connection:
            if target == scope_id:
                raise SourceSharingError(422, "self_delivery")
            heads = await _heads(connection, scope_id, target)
            authority = None if authorize is None else await authorize(connection, scope_id, target)
            if not await self.delivery_policy.grant_active(connection, authority, scope_id, target):
                raise SourceSharingError(403, "authority_revoked")
            row, binding = await self._original(connection, scope_id, "content", source_id, lock=True)
            if binding is None:
                raise SourceSharingError(410, "source_purged")
            perspective = _envelope(entry.get("subject_id"), entry.get("purpose"), None)
            (result,) = await self._deliver(connection, scope_id, target, heads[target], [(row, binding)], perspective)
        return result

    async def _deliver(
        self,
        connection: AsyncConnection,
        source: str,
        target: str,
        position: int,
        items: Sequence[tuple[Row, Row]],
        perspective: ReferenceEnvelope,
        *,
        probe: bool = True,
    ) -> list[dict[str, Any]]:
        if not items:
            return []
        keys = [origin_key(source, "content", row["source_id"]) for row, _ in items]
        ids = [reference_id(key) for key in keys]
        by_id: dict[str, Row] = {}
        occupied: set[bytes] = set()
        if probe:
            by_id, occupied = await _existing_references(connection, target, ids, keys)
        accepted = await self._sources.bindings(connection, target, tuple(("content", k) for k in by_id))
        references = []
        evidence = []
        freezing = []
        results = []
        payload = perspective.model_dump_json().encode()
        for (row, binding), key, local_id in zip(items, keys, ids, strict=True):
            original = row["source_id"]
            prior = by_id.get(local_id)
            if key in occupied:
                results.append(_failed(target, "identity_conflict"))
                continue
            if prior is not None:
                reason = _reference_conflict(source, prior, original, key, perspective)
                if reason:
                    results.append(_failed(target, reason))
                    continue
                validate_binding(accepted.get(("content", local_id)), binding)
                local_position = prior["journal_position"]
                status = "existing"
            else:
                if not row["share_frozen"]:
                    freezing.append(original)
                position += 1
                local_position = position
                status = "delivered"
                references.append({
                    "scope_id": target,
                    "source_type": "content",
                    "source_id": local_id,
                    "journal_position": position,
                    "payload": payload,
                    "origin_scope_id": source,
                    "origin_source_type": "content",
                    "origin_source_id": original,
                    "origin_key": key,
                })
                evidence.append({**binding, "scope_id": target, "source_id": local_id})
            results.append({
                "scope_id": target,
                "status": status,
                "source_ref": {"source_type": "content", "source_id": local_id},
                "journal_position": local_position,
            })
        if freezing:
            await connection.execute(
                update(_SRC)
                .where(_SRC.c.scope_id == source, _SRC.c.source_type == "content", _SRC.c.source_id.in_(freezing))
                .values(share_frozen=True)
            )
        if references:
            await _append_references(connection, target, position, references, evidence, prechecked=probe)
        return results

    async def purge(
        self, scope_id: str, source_type: str, source_id: str, *, authorize: Authorize | None = None
    ) -> dict[str, str]:
        async with self._database.transaction() as connection:
            await _heads(connection, scope_id)
            if authorize is not None:
                await authorize(connection, scope_id, scope_id)
            row, _ = await self._original(connection, scope_id, source_type, source_id, lock=True)
            if row["source_state"] != "purged":
                await connection.execute(
                    update(_SRC)
                    .where(
                        _SRC.c.scope_id == scope_id, _SRC.c.source_type == source_type, _SRC.c.source_id == source_id
                    )
                    .values(source_state="purged", payload=b"")
                )
                consumers = (
                    await connection.execute(
                        select(_SRC.c.scope_id)
                        .where(
                            _SRC.c.origin_key == origin_key(scope_id, source_type, source_id),
                            _SRC.c.origin_scope_id == scope_id,
                            _SRC.c.origin_source_id == source_id,
                            _SRC.c.origin_source_type == source_type,
                        )
                        .order_by(_SRC.c.scope_id)
                    )
                ).scalars()
                intents = ArtifactProcessingIntentRepository()
                affected = sorted([scope_id, *consumers])
                await intents.mark_dirty_scopes(connection, affected, SOURCE_PROCESSING_BINDINGS)
                for scope in affected:
                    await _mark_plugin_bindings_dirty(connection, scope, intents, increment=1)
        return {"source_state": "purged"}

    async def stop_subscription(
        self,
        scope_id: str,
        source_scope_id: str,
        *,
        expected_revision: int,
        authorize: Authorize | None = None,
    ) -> dict[str, Any]:
        try:
            return await self._revise(source_scope_id, scope_id, expected_revision, "stopped", None, None, authorize)
        except SourceSharingError as error:
            # Either administrator may stop a revision without being able to see the other Scope.
            # A missing Scope cannot have the required positive revision either.
            if error.code == "scope_not_found":
                raise SourceSharingError(409, "revision_conflict") from error
            raise

    async def _revise(
        self,
        source: str,
        target: str,
        expected: int,
        rule: str,
        subject: str | None,
        purpose: str | None,
        authorize: Authorize | None,
    ) -> dict[str, Any]:
        if source == target:
            raise SourceSharingError(422, "self_delivery")
        async with self._subscription_slots, self._database.transaction() as connection:
            high = (await _heads(connection, source, target))[source]
            current = (
                (
                    await connection.execute(
                        select(_SUB)
                        .where(_pair(source, target))
                        .order_by(_SUB.c.revision.desc())
                        .limit(1)
                        .with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            authority = None if authorize is None else await authorize(connection, source, target)
            if rule != "stopped" and not await self.delivery_policy.grant_active(connection, authority, source, target):
                raise SourceSharingError(403, "authority_revoked")
            if (
                current is not None
                and current["revision"] == expected + 1
                and (current["rule"], current["subject_id"], current["purpose"]) == (rule, subject, purpose)
                and same_principal(current["authority"], authority)
            ):
                return _public(current)
            if expected != (0 if current is None else current["revision"]):
                raise SourceSharingError(409, "revision_conflict")
            if rule == "stopped" and (not current or current["rule"] == "stopped"):
                raise SourceSharingError(409, "subscription_not_active")
            if current is not None and current["stop_after"] is None:
                await connection.execute(
                    update(_SUB)
                    .where(_pair(source, target), _SUB.c.revision == expected)
                    .values(
                        stop_after=high,
                        needs_scan=subscription_needs_scan(
                            high, current["distribution_watermark"], current["blocked_reason"]
                        ),
                    )
                )
            values = {
                "source_scope_id": source,
                "target_scope_id": target,
                "revision": expected + 1,
                "rule": rule,
                "subject_id": subject,
                "purpose": purpose,
                "authority": authority,
                "start_after": high,
                "distribution_watermark": high,
                "needs_scan": rule != "stopped",
                "stop_after": high if rule == "stopped" else None,
                "blocked_position": None,
                "blocked_reason": None,
                "conflict_count": 0,
                "last_conflict_position": None,
                "last_conflict_reason": None,
            }
            await connection.execute(insert(_SUB).values(**values))
            return _public(values)

    async def list_subscriptions(
        self, scope_id: str, source_scope_id: str, *, before_revision: int | None = None, limit: int = 50
    ) -> dict[str, Any]:
        statement = select(_SUB).where(_pair(source_scope_id, scope_id))
        # A cursor above the signed BIGINT range includes every stored revision.
        if before_revision is not None and before_revision < 1 << 63:
            statement = statement.where(_SUB.c.revision < before_revision)
        async with self._database.transaction() as connection:
            rows = (
                (await connection.execute(statement.order_by(_SUB.c.revision.desc()).limit(limit + 1))).mappings().all()
            )
        return {
            "items": [_public(row) for row in rows[:limit]],
            "next_before_revision": rows[limit - 1]["revision"] if len(rows) > limit else None,
        }

    async def _pending(self) -> list[tuple[str, str]]:
        source, target = _SUB.c.source_scope_id, _SUB.c.target_scope_id
        statement = (
            select(source, target)
            .distinct()
            .select_from(_SUB.join(_HEAD, _HEAD.c.scope_id == source))
            # Closed intervals stay in the index's active range only while they have
            # a backlog. Recheck the exact cutoff and grant under lock in _drain_pair.
            .where(_SUB.c.needs_scan == true(), _SUB.c.distribution_watermark < _HEAD.c.position)
            .order_by(source, target)
            .limit(_PAGE_SIZE + 1)
        )
        if self._after is not None:
            statement = statement.where(tuple_(source, target) > self._after)
        async with self._database.transaction() as connection:
            pairs = [(row[0], row[1]) for row in await connection.execute(statement)]
        self._after = pairs[_PAGE_SIZE - 1] if len(pairs) > _PAGE_SIZE else None
        return pairs[:_PAGE_SIZE]

    async def drain_once(self, *, stopping: asyncio.Event | None = None) -> int:
        """Visit one page fairly. Separate transactions isolate a blocked pair from its peers."""
        pairs = await self._pending()
        groups = [list(group) for _, group in groupby(pairs, key=itemgetter(0))]
        checked = 0
        if self._database.engine.dialect.name == "sqlite":
            for group in groups:
                checked += await self._drain_group(group, _AudienceCache(), stopping)
            return checked
        for offset in range(0, len(groups), _MAX_ACTIVE_ORIGINS):
            async with asyncio.TaskGroup() as tasks:
                runs = []
                for index, group in enumerate(groups[offset : offset + _MAX_ACTIVE_ORIGINS]):
                    # Groups sharing the same members otherwise all start by
                    # waiting for the same recipient's journal lock.
                    start = index % len(group)
                    queue = iter(group[start:] + group[:start])
                    audiences = _AudienceCache()
                    runs.append(tasks.create_task(self._drain_group(queue, audiences, stopping)))
                    if len(groups) == 1 and len(group) > 1:
                        # When one origin fills the page, overlap the next
                        # checkout and lock acquisition with the prior commit.
                        runs.append(tasks.create_task(self._drain_group(queue, audiences, stopping)))
            checked += sum(task.result() for task in runs)
        return checked

    async def _drain_group(
        self, pairs: Iterable[tuple[str, str]], audiences: _AudienceCache, stopping: asyncio.Event | None
    ) -> int:
        checked = 0
        for source, target in pairs:
            if stopping is not None and stopping.is_set():
                break
            try:
                try:
                    checked += await self._drain_pair(source, target, audiences, probe=False)
                except _ReferenceConflict:
                    # The failed transaction, including any partial batch, was
                    # rolled back. Reacquire the heads and revalidate the grant.
                    checked += await self._drain_pair(source, target, audiences, probe=True)
            except _DELIVERY_FAILURES as error:
                reason = (
                    "authorization_unavailable" if isinstance(error, AccessUnavailableError) else "delivery_unavailable"
                )
                # On a disconnect even the diagnostic may be unavailable. The
                # uncommitted watermark remains the recovery point.
                with suppress(*_DELIVERY_FAILURES):
                    await self._record_failure(source, target, reason)
        return checked

    async def _record_failure(self, source: str, target: str, reason: str) -> None:
        # A failed transaction cannot persist its own diagnostic. Re-read the current interval.
        async with self._database.transaction() as connection:
            heads = await _heads(connection, source, target)
            sub = await _first_pending(connection, source, target, heads[source])
            if sub:
                await connection.execute(
                    update(_SUB)
                    .where(_pair(source, target), _SUB.c.revision == sub["revision"])
                    .values(blocked_position=sub["distribution_watermark"] + 1, blocked_reason=reason)
                )

    async def _drain_pair(self, source: str, target: str, audiences: _AudienceCache, *, probe: bool) -> int:
        async with self._subscription_slots, self._database.transaction() as connection:
            heads = await _heads(connection, source, target)
            sub = await _first_pending(connection, source, target, heads[source])
            if sub is None:
                return 0
            start = sub["distribution_watermark"]
            stop = sub["stop_after"] if sub["stop_after"] is not None else heads[source]
            end = min(start + _BATCH_SIZE, stop, heads[source])
            interval = {"origin": source, "recipient": target, "expected": sub["revision"]}
            if not await self.delivery_policy.grant_active(
                connection, sub["authority"], source, target, background=True
            ):
                await connection.execute(
                    _SAVE_INTERVAL.values(
                        blocked_reason="authority_revoked", blocked_position=start + 1, needs_scan=False
                    ),
                    interval,
                )
                return 0
            rows = (
                (await connection.execute(_ORIGINAL_WINDOW, {"origin": source, "start": start, "end": end}))
                .mappings()
                .all()
            )
            items = []
            watermark = start
            reason = None
            for row in rows:
                if row["journal_position"] != watermark + 1:
                    break
                try:
                    item = self._candidate(row, sub, audiences)
                except (PersistenceError, ValueError, TypeError):
                    reason = "invalid_source"
                    break
                if item is not None:
                    items.append(item)
                watermark += 1
            perspective = _envelope(sub["subject_id"], sub["purpose"], sub["revision"])
            results = await self._deliver(connection, source, target, heads[target], items, perspective, probe=probe)
            changes: dict[str, Any] = {
                "blocked_position": None,
                "blocked_reason": None,
                "distribution_watermark": watermark,
            }
            if watermark < end:
                changes.update(blocked_position=watermark + 1, blocked_reason=reason or "missing_source")
            conflicts = [
                (row["journal_position"], res["reason"])
                for (row, _), res in zip(items, results, strict=True)
                if res["status"] == "failed"
            ]
            if conflicts:
                changes.update(
                    conflict_count=sub["conflict_count"] + len(conflicts),
                    last_conflict_position=conflicts[-1][0],
                    last_conflict_reason=conflicts[-1][1],
                )
            if conflicts or watermark < end or watermark == sub["stop_after"]:
                changes["needs_scan"] = subscription_needs_scan(sub["stop_after"], watermark, changes["blocked_reason"])
                await connection.execute(_SAVE_INTERVAL.values(**changes), interval)
            else:
                await connection.execute(_ADVANCE, {**interval, "position": watermark})
            return watermark - start

    def _candidate(self, row: Row, sub: Row, audiences: _AudienceCache) -> tuple[Row, Row] | None:
        if row["origin_scope_id"] is not None:
            ReferenceEnvelope.read(row)
            return None
        if row["source_state"] == "purged" or row["source_type"] != "content":
            return None
        # The outer join keeps an original with missing evidence at its exact
        # journal position. Never skip it or treat it as a normal filter miss.
        binding = _joined_binding(row)
        if (
            binding is None
            or row["source_state"] != "active"
            or binding["scope_id"] != row["scope_id"]
            or binding["source_type"] != "content"
            or binding["source_id"] != row["source_id"]
        ):
            raise invalid_reference()
        audience = audiences.resolve(self._sources, row, binding)
        if audience is None or (sub["rule"] != "all" and sub["subject_id"] not in audience):
            return None
        return row, binding

    @asynccontextmanager
    async def worker(self) -> AsyncIterator[None]:
        """One polling task per server, independent of model configuration and Scope cache."""
        stopping = asyncio.Event()

        async def dispatch() -> None:
            while not stopping.is_set():
                try:
                    checked = await self.drain_once(stopping=stopping)
                except _DELIVERY_FAILURES:
                    checked = 0
                if checked:
                    await asyncio.sleep(0)
                else:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(stopping.wait(), timeout=0.5)

        task = asyncio.create_task(dispatch(), name="source-subscriptions")
        try:
            yield
        finally:
            stopping.set()
            await task


def _pending(high):
    return (
        (_SUB.c.needs_scan == true())
        & (_SUB.c.rule != "stopped")
        & or_(_SUB.c.blocked_reason.is_(None), _SUB.c.blocked_reason != "authority_revoked")
        & (_SUB.c.distribution_watermark < func.coalesce(_SUB.c.stop_after, high))
    )


_INTERVAL = _pair(bindparam("origin"), bindparam("recipient"))
_FIRST_PENDING = (
    select(_SUB).where(_INTERVAL, _pending(bindparam("high"))).order_by(_SUB.c.revision).limit(1).with_for_update()
)
_SAVE_INTERVAL = update(_SUB).where(_INTERVAL, _SUB.c.revision == bindparam("expected"))
_ADVANCE = _SAVE_INTERVAL.values(
    distribution_watermark=bindparam("position"), blocked_position=None, blocked_reason=None
)


async def _first_pending(connection: AsyncConnection, source: str, target: str, high: int) -> Row | None:
    result = await connection.execute(_FIRST_PENDING, {"origin": source, "recipient": target, "high": high})
    return result.mappings().first()


async def _append_references(
    connection: AsyncConnection,
    target: str,
    position: int,
    references: Sequence[dict[str, Any]],
    evidence: Sequence[dict[str, Any]],
    *,
    prechecked: bool,
) -> None:
    await connection.execute(_JOURNAL_HEAD_ADVANCE, {"requested_scope_id": target, "next_position": position})
    try:
        await connection.execute(insert(_SRC), references)
    except IntegrityError as error:
        # The primary and origin keys reject replays and collisions.
        # Only retry a known duplicate, never an ambiguous write.
        if not prechecked and (
            mysql_error_code(error) == 1062
            or getattr(error.orig, "sqlite_errorcode", None)
            in (sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY, sqlite3.SQLITE_CONSTRAINT_UNIQUE)
        ):
            raise _ReferenceConflict from error
        raise
    await connection.execute(insert(SOURCE_EVIDENCE_BINDINGS_TABLE), evidence)
    intents = ArtifactProcessingIntentRepository()
    await intents.mark_dirty_many(connection, target, SOURCE_PROCESSING_BINDINGS, increment=len(references))
    await _mark_plugin_bindings_dirty(connection, target, intents, increment=len(references))
    await ArtifactProcessingPendingRepository().note_source(
        connection, target, TOPIC_MEMORY_SOURCE_WINDOW_BINDING, position
    )


async def _existing_references(
    connection: AsyncConnection, target: str, ids: Sequence[str], keys: Sequence[bytes]
) -> tuple[dict[str, Row], set[bytes]]:
    # Both Scope heads are locked. Keep the two identity checks on their
    # respective indexes so each batch only probes incoming identities.
    existing = (
        (
            await connection.execute(
                select(_SRC)
                .where(_SRC.c.scope_id == target, _SRC.c.source_type == "content", _SRC.c.source_id.in_(ids))
                .with_for_update()
            )
        )
        .mappings()
        .all()
    )
    by_id: dict[str, Row] = {row["source_id"]: row for row in existing}
    missing = [key for local_id, key in zip(ids, keys, strict=True) if local_id not in by_id]
    occupied = set()
    if missing:
        occupied.update(
            await connection.scalars(
                select(_SRC.c.origin_key)
                .where(_SRC.c.scope_id == target, _SRC.c.origin_key.in_(missing))
                .with_for_update()
            )
        )
    return by_id, occupied


def _reference_conflict(
    source: str, prior: Row, original: str, key: bytes, perspective: ReferenceEnvelope
) -> str | None:
    if (
        prior["origin_key"] != key
        or prior["origin_scope_id"] != source
        or prior["origin_source_type"] != "content"
        or prior["origin_source_id"] != original
    ):
        return "identity_conflict"
    envelope = ReferenceEnvelope.read(prior)
    if (envelope.subject_id, envelope.purpose) != (perspective.subject_id, perspective.purpose):
        return "context_conflict"
    return None
