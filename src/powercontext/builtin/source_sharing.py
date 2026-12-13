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
import base64
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from itertools import groupby
from operator import itemgetter
from typing import Any

from sqlalchemy import func, insert, or_, select, tuple_, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING
from powercontext.builtin.authz.errors import AccessDeniedError, AccessUnavailableError
from powercontext.builtin.persistence.atomic_memory_evidence_schema import SOURCE_EVIDENCE_BINDINGS_TABLE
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
    validate_binding,
)
from powercontext.builtin.persistence.sources import (
    SOURCE_PROCESSING_BINDINGS,
    SourceRepository,
    _lock_journal_head,
    _mark_plugin_bindings_dirty,
)
from powercontext.builtin.persistence.tables import (
    SCOPES_TABLE,
    SOURCE_JOURNAL_HEADS_TABLE,
    SOURCE_SUBSCRIPTIONS_TABLE,
    SOURCES_TABLE,
)
from powercontext.builtin.sharing_errors import SourceSharingError
from powercontext.builtin.source_sharing_authority import grant_active, same_principal
from powercontext.builtin.sources.content import ContentSource

Authorize = Callable[[AsyncConnection, str, str], Awaitable[bytes | None]]
_SUB = SOURCE_SUBSCRIPTIONS_TABLE
_SRC = SOURCES_TABLE
_HEAD = SOURCE_JOURNAL_HEADS_TABLE
_BATCH_SIZE = 128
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


def _public(row: Row) -> dict[str, Any]:
    return {k: row[k] for k in row if k != "authority"}


def _pair(source: str, target: str):
    return (_SUB.c.source_scope_id == source) & (_SUB.c.target_scope_id == target)


def _matches(source: ContentSource, subscription: Row) -> bool:
    if source.metadata.get("publish_to_subscribers") is not True:
        return False
    if subscription["rule"] == "all":
        return True
    related = source.metadata.get("related_subject_ids")
    return (
        isinstance(related, list)
        and all(isinstance(s, str) and s.strip() for s in related)
        and subscription["subject_id"] in related
    )


async def _heads(connection: AsyncConnection, *scopes: str) -> dict[str, int]:
    """All writers take allocator locks in the same order, including reverse deliveries."""
    heads = {scope: await _lock_journal_head(connection, scope) for scope in sorted(set(scopes))}
    found = (
        await connection.execute(select(SCOPES_TABLE.c.scope_id).where(SCOPES_TABLE.c.scope_id.in_(heads.keys())))
    ).scalars()
    if set(found) != set(heads):
        # Roll back newly allocated heads as well. Delivery never provisions a Scope.
        raise SourceSharingError(404, "scope_not_found")
    return heads


def _check_context(subject_id: str | None, purpose: str | None) -> None:
    for value, limit in ((subject_id, 256), (purpose, 512)):
        if value is not None and (not value.strip() or len(value) > limit):
            raise SourceSharingError(422, "invalid_context")


def _envelope(
    subject_id: str | None,
    purpose: str | None,
    revision: int | None,
    authority: bytes | None,
) -> ReferenceEnvelope:
    return ReferenceEnvelope(
        encoding="scope-reference-v1",
        subject_id=subject_id,
        purpose=purpose,
        revision=revision,
        authority=None if authority is None else base64.b64encode(authority).decode("ascii"),
    )


def _failed(target: str, reason: str) -> dict[str, Any]:
    return {"scope_id": target, "status": "failed", "reason": reason}


class SourceSharingService:
    """Only explicit existing Scope identities are accepted on either side."""

    def __init__(self, database: AsyncDatabase, sources: SourceRepository) -> None:
        self._database = database
        self._sources = sources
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

    async def share(
        self,
        scope_id: str,
        source_type: str,
        source_id: str,
        targets: Sequence[Mapping[str, Any]],
        *,
        authorize: Authorize | None = None,
    ) -> dict[str, Any]:
        if not 1 <= len(targets) <= 100:
            raise SourceSharingError(422, "invalid_targets")
        async with self._database.transaction() as connection:
            original, _ = await self._original(connection, scope_id, source_type, source_id)
            if original["source_state"] == "purged":
                return {"results": [_failed(entry["scope_id"], "source_purged") for entry in targets]}
        results = []
        for entry in targets:
            target = entry["scope_id"]
            try:
                result = await self._share_one(scope_id, source_type, source_id, entry, authorize)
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
        source_type: str,
        source_id: str,
        entry: Mapping[str, Any],
        authorize: Authorize | None,
    ) -> dict[str, Any]:
        target = entry["scope_id"]
        async with self._database.transaction() as connection:
            if target == scope_id:
                raise SourceSharingError(422, "self_delivery")
            _check_context(entry.get("subject_id"), entry.get("purpose"))
            heads = await _heads(connection, scope_id, target)
            authority = None if authorize is None else await authorize(connection, scope_id, target)
            if not await grant_active(connection, authority, scope_id, target, for_update=True):
                raise SourceSharingError(403, "authority_revoked")
            row, binding = await self._original(connection, scope_id, source_type, source_id, lock=True)
            if binding is None:
                raise SourceSharingError(410, "source_purged")
            perspective = _envelope(entry.get("subject_id"), entry.get("purpose"), None, authority)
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
    ) -> list[dict[str, Any]]:
        if not items:
            return []
        keys = [origin_key(source, "content", row["source_id"]) for row, _ in items]
        ids = [reference_id(key) for key in keys]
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
        by_id = {row["source_id"]: row for row in existing}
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
        accepted = await self._sources.bindings(connection, target, tuple(("content", k) for k in by_id))
        references = []
        evidence = []
        freezing = []
        results = []
        grants: dict[bytes | None, bool] = {}
        payload = perspective.model_dump_json().encode()
        for (row, binding), key, local_id in zip(items, keys, ids, strict=True):
            original = row["source_id"]
            prior = by_id.get(local_id)
            if prior is not None or key in occupied:
                reason = await _existing(connection, source, target, prior, original, key, perspective, grants)
                if reason or prior is None:
                    results.append(_failed(target, reason or "identity_conflict"))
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
            await connection.execute(update(_HEAD).where(_HEAD.c.scope_id == target).values(position=position))
            await connection.execute(insert(_SRC), references)
            await connection.execute(insert(SOURCE_EVIDENCE_BINDINGS_TABLE), evidence)
            intents = ArtifactProcessingIntentRepository()
            await intents.mark_dirty_many(connection, target, SOURCE_PROCESSING_BINDINGS, increment=len(references))
            await _mark_plugin_bindings_dirty(connection, target, intents, increment=len(references))
            await ArtifactProcessingPendingRepository().note_source(
                connection, target, TOPIC_MEMORY_SOURCE_WINDOW_BINDING, position
            )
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
                for scope in sorted([scope_id, *consumers]):
                    await intents.mark_dirty_many(connection, scope, SOURCE_PROCESSING_BINDINGS, increment=1)
                    await _mark_plugin_bindings_dirty(connection, scope, intents, increment=1)
        return {"source_state": "purged"}

    async def put_subscription(
        self,
        scope_id: str,
        source_scope_id: str,
        *,
        expected_revision: int,
        rule: str,
        subject_id: str | None = None,
        purpose: str | None = None,
        authorize: Authorize | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if rule not in ("all", "related") or (rule == "related" and not subject_id):
            raise SourceSharingError(422, "invalid_rule")
        _check_context(subject_id, purpose)
        return await self._revise(source_scope_id, scope_id, expected_revision, rule, subject_id, purpose, authorize)

    async def stop_subscription(
        self,
        scope_id: str,
        source_scope_id: str,
        *,
        expected_revision: int,
        authorize: Authorize | None = None,
    ) -> dict[str, Any]:
        current, _ = await self._revise(source_scope_id, scope_id, expected_revision, "stopped", None, None, authorize)
        return current

    async def _revise(
        self,
        source: str,
        target: str,
        expected: int,
        rule: str,
        subject: str | None,
        purpose: str | None,
        authorize: Authorize | None,
    ) -> tuple[dict[str, Any], bool]:
        if source == target:
            raise SourceSharingError(422, "self_delivery")
        async with self._database.transaction() as connection:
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
            if rule != "stopped" and not await grant_active(connection, authority, source, target, for_update=True):
                raise SourceSharingError(403, "authority_revoked")
            if (
                current is not None
                and current["revision"] == expected + 1
                and (current["rule"], current["subject_id"], current["purpose"]) == (rule, subject, purpose)
                and same_principal(current["authority"], authority)
            ):
                return _public(current), False
            if expected != (0 if current is None else current["revision"]):
                raise SourceSharingError(409, "revision_conflict")
            if rule == "stopped" and (not current or current["rule"] == "stopped"):
                raise SourceSharingError(409, "subscription_not_active")
            if current is not None and current["stop_after"] is None:
                await connection.execute(
                    update(_SUB).where(_pair(source, target), _SUB.c.revision == expected).values(stop_after=high)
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
                "stop_after": high if rule == "stopped" else None,
                "blocked_position": None,
                "blocked_reason": None,
                "conflict_count": 0,
                "last_conflict_position": None,
                "last_conflict_reason": None,
            }
            await connection.execute(insert(_SUB).values(**values))
            return _public(values), current is None

    async def list_subscriptions(
        self, scope_id: str, source_scope_id: str, *, before_revision: int | None = None, limit: int = 50
    ) -> dict[str, Any]:
        statement = select(_SUB).where(_pair(source_scope_id, scope_id))
        if before_revision is not None:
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
            .where(_pending(_HEAD.c.position))
            .order_by(source, target)
            .limit(_PAGE_SIZE)
        )
        if self._after is not None:
            statement = statement.where(tuple_(source, target) > self._after)
        async with self._database.transaction() as connection:
            pairs = [(row[0], row[1]) for row in await connection.execute(statement)]
        self._after = pairs[-1] if len(pairs) == _PAGE_SIZE else None
        return pairs

    async def drain_once(self, *, stopping: asyncio.Event | None = None) -> int:
        """Visit one page fairly. Separate transactions isolate a blocked pair from its peers."""
        # Never queue competing deliveries on the same source head. Different
        # origins can progress independently on a pooled database.
        pairs = await self._pending()
        if self._database.engine.dialect.name == "sqlite":
            return await self._drain_group(pairs, stopping)
        groups = [list(group) for _, group in groupby(pairs, key=itemgetter(0))]
        checked = 0
        for offset in range(0, len(groups), _MAX_ACTIVE_ORIGINS):
            async with asyncio.TaskGroup() as tasks:
                runs = [
                    tasks.create_task(self._drain_group(group, stopping))
                    for group in groups[offset : offset + _MAX_ACTIVE_ORIGINS]
                ]
            checked += sum(task.result() for task in runs)
        return checked

    async def _drain_group(self, pairs: Sequence[tuple[str, str]], stopping: asyncio.Event | None) -> int:
        checked = 0
        for source, target in pairs:
            if stopping is not None and stopping.is_set():
                break
            try:
                checked += await self._drain_pair(source, target)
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

    async def _drain_pair(self, source: str, target: str) -> int:
        async with self._database.transaction() as connection:
            heads = await _heads(connection, source, target)
            sub = await _first_pending(connection, source, target, heads[source])
            if sub is None:
                return 0
            start = sub["distribution_watermark"]
            stop = sub["stop_after"] if sub["stop_after"] is not None else heads[source]
            end = min(start + _BATCH_SIZE, stop, heads[source])
            save = update(_SUB).where(_pair(source, target), _SUB.c.revision == sub["revision"])
            if not await grant_active(connection, sub["authority"], source, target, delivery=True, for_update=True):
                await connection.execute(save.values(blocked_reason="authority_revoked", blocked_position=start + 1))
                return 0
            rows = (
                (
                    await connection.execute(
                        select(_SRC)
                        .where(
                            _SRC.c.scope_id == source, _SRC.c.journal_position > start, _SRC.c.journal_position <= end
                        )
                        .order_by(_SRC.c.journal_position)
                        .with_for_update()
                    )
                )
                .mappings()
                .all()
            )
            keys = tuple(
                (row["source_type"], row["source_id"])
                for row in rows
                if row["source_type"] == "content" and row["origin_scope_id"] is None
            )
            bindings = await self._sources.bindings(connection, source, keys)
            items = []
            watermark = start
            reason = None
            for row in rows:
                if row["journal_position"] != watermark + 1:
                    break
                try:
                    item = self._candidate(row, bindings, sub)
                except (PersistenceError, ValueError, TypeError):
                    reason = "invalid_source"
                    break
                if item is not None:
                    items.append(item)
                watermark += 1
            perspective = _envelope(sub["subject_id"], sub["purpose"], sub["revision"], sub["authority"])
            results = await self._deliver(connection, source, target, heads[target], items, perspective)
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
            await connection.execute(save.values(**changes))
            return watermark - start

    def _candidate(self, row: Row, bindings: Mapping[tuple[str, str], Row], sub: Row) -> tuple[Row, Row] | None:
        if row["origin_scope_id"] is not None:
            ReferenceEnvelope.read(row)
            return None
        if row["source_state"] == "purged" or row["source_type"] != "content":
            return None
        binding = bindings.get(("content", row["source_id"]))
        if binding is None or row["source_state"] != "active":
            raise invalid_reference()
        value = self._sources.verified_original(row, binding).value
        if not isinstance(value, ContentSource) or not shareable(value) or not _matches(value, sub):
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
        (_SUB.c.rule != "stopped")
        & or_(_SUB.c.blocked_reason.is_(None), _SUB.c.blocked_reason != "authority_revoked")
        & (_SUB.c.distribution_watermark < func.coalesce(_SUB.c.stop_after, high))
    )


async def _first_pending(connection: AsyncConnection, source: str, target: str, high: int) -> Row | None:
    return (
        (
            await connection.execute(
                select(_SUB)
                .where(_pair(source, target), _pending(high))
                .order_by(_SUB.c.revision)
                .limit(1)
                .with_for_update()
            )
        )
        .mappings()
        .first()
    )


async def _existing(
    connection: AsyncConnection,
    source: str,
    target: str,
    prior: Row | None,
    original: str,
    key: bytes,
    perspective: ReferenceEnvelope,
    grants: dict[bytes | None, bool],
) -> str | None:
    if (
        prior is None
        or prior["origin_key"] != key
        or prior["origin_scope_id"] != source
        or prior["origin_source_type"] != "content"
        or prior["origin_source_id"] != original
    ):
        return "identity_conflict"
    envelope = ReferenceEnvelope.read(prior)
    grant = envelope.grant
    if grant not in grants:
        grants[grant] = await grant_active(connection, grant, source, target, for_update=True)
    if not grants[grant]:
        return "authority_revoked"
    if (envelope.subject_id, envelope.purpose) != (perspective.subject_id, perspective.purpose):
        return "context_conflict"
    return None
