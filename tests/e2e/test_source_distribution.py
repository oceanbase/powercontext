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

"""Verify durable fan-out, identity conflicts, evidence and recovery across Scope journals."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select, update

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.persistence.atomic_memory_evidence import AtomicMemoryEvidenceRepository
from powercontext.builtin.persistence.errors import StoredPayloadConflictError
from powercontext.builtin.persistence.source_references import origin_key, reference_id
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.tables import SCOPES_TABLE, SOURCES_TABLE
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, open_builtin_runtime
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.sharing_errors import SourceSharingError
from powercontext.builtin.sources import BUILTIN_SOURCE_REGISTRY
from powercontext.sources import SourceRef


async def _scope(runtime, key):
    return (
        await runtime.scopes.create(ScopeDraft(title=key, summary=key, idempotency_key=key, processing_enabled=False))
    ).scope_id


async def _write(runtime, group, key, text="hello", **metadata):
    meta = {"publish_to_subscribers": True, **metadata}
    await runtime.sources.for_scope(group).capture(CaptureSource(source_id=key, content=text, metadata=meta))


async def _drain(service):
    for _ in range(10):
        if not await service.drain_once():
            return
    pytest.fail("reference redistribution did not converge")


def test_restart_drains_closed_intervals_in_order_without_filling_stop_gap_or_growing_scopes(tmp_path):
    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'discussion.db'}"))
        async with open_builtin_runtime(config) as runtime:
            sharing = runtime.source_sharing
            assert sharing is not None
            group, lin, chen, ye = [await _scope(runtime, k) for k in ("group", "lin", "chen", "ye")]
            async with runtime.primary_database.transaction() as c:
                before = await c.scalar(select(func.count()).select_from(SCOPES_TABLE))
            await _write(runtime, group, "history")
            for person, subject in [(lin, "lin"), (chen, "chen")]:
                await sharing.subscribe(group, [{"scope_id": person, "rule": "related", "subject_id": subject}])
            await sharing.subscribe(lin, [{"scope_id": group}])
            await _write(runtime, group, "m1", related_subject_ids=["lin", "chen"])
            await _write(runtime, group, "m2", related_subject_ids=["lin", None])
            await _write(runtime, group, "m3", related_subject_ids=["chen"])
            stop = await sharing.stop_subscription(lin, group, expected_revision=1)
            assert stop["start_after"] == stop["stop_after"] == 4
            await _write(runtime, group, "gap", related_subject_ids=["lin"])
            assert await sharing.stop_subscription(lin, group, expected_revision=1) == stop
            await sharing.subscribe(group, [{"scope_id": lin, "expected_revision": 2, "rule": "all"}])
            await _write(runtime, group, "m4", publish_to_subscribers=1)
            await _write(runtime, group, "m5", '{"kind":"task-outcome"}')
            await _write(runtime, group, "m6")
            await _write(runtime, group, "m7")
            await _write(runtime, lin, "local", publish_to_subscribers=False)
            conflict = await sharing.subscribe(group, [{"scope_id": lin, "purpose": "different"}], source_id="m6")
            assert conflict["results"][0]["status"] == "delivered"
            with pytest.raises(SourceSharingError, match="revision_conflict"):
                await sharing.stop_subscription(lin, group, expected_revision=1)
        async with open_builtin_runtime(config) as runtime:
            sharing = runtime.source_sharing
            assert sharing is not None
            await _drain(sharing)
            repo = SourceRepository(BUILTIN_SOURCE_REGISTRY)
            async with runtime.primary_database.transaction() as c:
                assert await c.scalar(select(func.count()).select_from(SCOPES_TABLE)) == before
                assert await repo.journal_position(c, group) == 9
                assert await repo.journal_position(c, ye) == 0
                assert [(r.origin_ref or r.ref).source_id for r in await repo.list(c, chen)] == ["m1", "m3"]
                assert [(r.origin_ref or r.ref).source_id for r in await repo.list(c, lin, after=1)] == [
                    "m6",
                    "m1",
                    "m7",
                ]
            current, stopped, first = (await sharing.list_subscriptions(lin, group))["items"]
            assert [r["distribution_watermark"] for r in (current, stopped, first)] == [9, 4, 4]
            assert current["conflict_count"] == 1 and current["last_conflict_reason"] == "context_conflict"
            assert current["last_conflict_position"] == 8

    asyncio.run(scenario())


@pytest.mark.parametrize("migration_backend", ["sqlite", "oceanbase"], indirect=True)
def test_small_source_pages_skip_purged_originals_and_references_without_moving_the_ceiling(migration_backend):
    async def scenario():
        async with open_builtin_runtime(BuiltinConfig(database=migration_backend.config)) as runtime:
            sharing = runtime.source_sharing
            assert sharing is not None
            group, other, user = [await _scope(runtime, key) for key in ("group", "other", "user")]
            for key in ("first", "second", "same"):
                await _write(runtime, group, key)
                await sharing.subscribe(group, [{"scope_id": user}], source_id=key)
                await sharing.purge(group, "content", key)
            await _write(runtime, other, "same", "Other group")
            await sharing.subscribe(other, [{"scope_id": user}], source_id="same")
            await _write(runtime, user, "removed")
            await sharing.purge(user, "content", "removed")
            await _write(runtime, user, "same", "Private note")

            records = runtime.records.for_scope(user)
            first = await records.list_sources(limit=1, cursor=None)
            assert [(item.position, item.content) for item in first.items] == [(4, "Other group")]
            assert first.next_cursor is not None
            await _write(runtime, user, "arrived-later")
            second = await records.list_sources(limit=1, cursor=first.next_cursor)
            assert [(item.position, item.content) for item in second.items] == [(6, "Private note")]
            assert second.next_cursor is None

    asyncio.run(scenario())


def test_shared_evidence_retains_order_and_each_purged_binding_only():
    async def scenario():
        repo = SourceRepository(BUILTIN_SOURCE_REGISTRY)
        evidence = AtomicMemoryEvidenceRepository()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig())) as runtime:
            group, user = [await _scope(runtime, k) for k in ("group", "person")]
            sharing = runtime.source_sharing
            assert sharing is not None
            refs = []
            for name, meta in [("Q", {}), ("R", {"context_ref": {"source_type": "content", "source_id": "Q"}})]:
                await _write(runtime, group, name, **meta)
                result = await sharing.subscribe(group, [{"scope_id": user}], source_id=name)
                refs.append(SourceRef.model_validate(result["results"][0]["source_ref"]))
            revisions = tuple(
                (ArtifactRef(family="atomic-memory", artifact_id="item", revision=i), order)
                for i, order in enumerate((refs, list(reversed(refs))), 1)
            )
            async with runtime.primary_database.transaction() as c:
                reply = await repo.get(c, user, refs[1])
                assert await repo.with_predecessors(c, user, [reply], through=2, limit=1) == (reply,)
                context = await repo.with_predecessors(c, user, [reply], through=2, limit=2)
                assert [v.ref for v in context] == [refs[1], refs[0]]
                await evidence.capture_many(c, user, revisions, sources=repo)
                original = await evidence.verify_many(c, user, revisions, sources=repo)
                question = await repo.get(c, group, SourceRef(source_type="content", source_id="Q"))
                with pytest.raises(StoredPayloadConflictError):
                    await repo.add(c, group, question.value.model_copy(update={"handoff_receipt": True}))
            await sharing.purge(group, "content", "Q")
            async with runtime.primary_database.transaction(consistent_snapshot=True) as c:
                verified = await evidence.verify_many(c, user, revisions, sources=repo)
                for before, after in zip(original, verified, strict=True):
                    assert [r.source_ref for r in before.sources] == [r.source_ref for r in after.sources]
                    assert [r.material_digest for r in before.sources] == [r.material_digest for r in after.sources]
                    for r in after.sources:
                        assert r.verification == ("historical_binding_only" if r.source_ref == refs[0] else None)
                assert [r.ref for r in await repo.list(c, user, limit=1)] == [refs[1]]
                assert [r.unavailable for r in await repo.list_window(c, user, after=0, through=2)] == [True, False]
                assert not await repo.check_inputs(c, user, refs)
                assert await repo.with_predecessors(c, user, [reply], through=2, limit=2) == (reply,)

    asyncio.run(scenario())


def test_corrupt_input_blocks_at_its_position_and_identity_conflict_does_not():
    async def scenario():
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig())) as runtime:
            group, user = [await _scope(runtime, k) for k in ("group", "person")]
            sharing = runtime.source_sharing
            assert sharing is not None
            await sharing.subscribe(group, [{"scope_id": user}])
            for k in ("one", "two", "three", "four"):
                await _write(runtime, group, k)
            await _write(runtime, user, reference_id(origin_key(group, "content", "three")))
            table = SOURCES_TABLE
            where = (table.c.scope_id == group) & (table.c.source_id == "two")
            async with runtime.primary_database.transaction() as c:
                saved = await c.scalar(select(table.c.payload).where(where))
                await c.execute(update(table).where(where).values(payload=b"corrupt"))
            await _drain(sharing)
            (state,) = (await sharing.list_subscriptions(user, group))["items"]
            assert (state["distribution_watermark"], state["blocked_position"]) == (1, 2)
            async with runtime.primary_database.transaction() as c:
                await c.execute(update(table).where(where).values(payload=saved))
            await _drain(sharing)
            (state,) = (await sharing.list_subscriptions(user, group))["items"]
            assert state["distribution_watermark"] == 4
            assert state["blocked_reason"] is None
            assert state["conflict_count"] == 1 and state["last_conflict_reason"] == "identity_conflict"

    asyncio.run(scenario())


def test_batch_reuses_deliveries_and_skips_an_origin_claimed_under_a_different_id():
    async def scenario():
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig())) as runtime:
            group, user = [await _scope(runtime, k) for k in ("group", "person")]
            sharing = runtime.source_sharing
            assert sharing is not None
            await sharing.subscribe(group, [{"scope_id": user}])
            for key in ("replay", "collision", "fresh"):
                await _write(runtime, group, key)
            for key in ("replay", "collision"):
                await sharing.subscribe(group, [{"scope_id": user}], source_id=key)
            # An inconsistent historical row still owns its origin key. Never
            # replace it or abort delivery of the rest of the batch.
            table = SOURCES_TABLE
            async with runtime.primary_database.transaction() as connection:
                await connection.execute(
                    update(table)
                    .where(table.c.scope_id == user, table.c.origin_source_id == "collision")
                    .values(source_id="other-id")
                )
            await _drain(sharing)
            (state,) = (await sharing.list_subscriptions(user, group))["items"]
            assert state["distribution_watermark"] == 3
            assert state["conflict_count"] == 1
            assert state["last_conflict_reason"] == "identity_conflict" and state["last_conflict_position"] == 2
            async with runtime.primary_database.transaction() as connection:
                rows = await connection.execute(
                    select(table.c.origin_source_id, table.c.source_id)
                    .where(table.c.scope_id == user)
                    .order_by(table.c.journal_position)
                )
                assert rows.all() == [
                    ("replay", reference_id(origin_key(group, "content", "replay"))),
                    ("collision", "other-id"),
                    ("fresh", reference_id(origin_key(group, "content", "fresh"))),
                ]

    asyncio.run(scenario())


@pytest.mark.parametrize("mutation", ["purge", "payload", "digest", "missing_binding"])
def test_each_subscriber_rechecks_original_and_binding_after_first_delivery(mutation):
    async def scenario():
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig())) as runtime:
            group, *members = [await _scope(runtime, key) for key in ("group", "lin", "chen")]
            sharing = runtime.source_sharing
            assert sharing is not None
            for member in members:
                await sharing.subscribe(group, [{"scope_id": member}])
            await _write(runtime, group, "one")
            # Change the original at the first delivery boundary, independent of
            # which subscriber the worker chooses first.
            change = {
                "purge": "UPDATE pc_sources SET source_state='purged',payload=x''",
                "payload": "UPDATE pc_sources SET payload=x'00'",
                "digest": "UPDATE pc_source_evidence_bindings SET material_digest='changed'",
                "missing_binding": "DELETE FROM pc_source_evidence_bindings",
            }[mutation]
            async with runtime.primary_database.transaction() as connection:
                await connection.exec_driver_sql(
                    "CREATE TRIGGER change_original AFTER INSERT ON pc_sources "
                    "WHEN NEW.origin_scope_id IS NOT NULL BEGIN "
                    f"{change} WHERE scope_id=NEW.origin_scope_id AND source_id=NEW.origin_source_id; END"
                )
            await _drain(sharing)
            states = [(await sharing.list_subscriptions(member, group))["items"][0] for member in members]
            async with runtime.primary_database.transaction() as connection:
                delivered = await connection.scalars(
                    select(SOURCES_TABLE.c.scope_id).where(SOURCES_TABLE.c.origin_scope_id == group)
                )
                (recipient,) = delivered.all()
            for member, state in zip(members, states, strict=True):
                if member == recipient or mutation == "purge":
                    assert state["distribution_watermark"] == 1
                    assert state["blocked_reason"] is None
                else:
                    assert state["distribution_watermark"] == 0
                    assert state["blocked_position"] == 1
                    assert state["blocked_reason"] == "invalid_source"

    asyncio.run(scenario())


@pytest.mark.parametrize("migration_backend", ["sqlite", "oceanbase"], indirect=True)
def test_members_stopping_and_rejoining_during_group_writes_observe_their_own_cutoffs(migration_backend):
    async def scenario():
        async with open_builtin_runtime(BuiltinConfig(database=migration_backend.config)) as runtime:
            assert runtime.source_sharing is not None
            sharing = runtime.source_sharing
            group = await _scope(runtime, "group")
            members = [await _scope(runtime, f"member-{i}") for i in range(12)]

            async def subscribe(revision):
                await asyncio.gather(
                    *(
                        sharing.subscribe(group, [{"scope_id": member, "expected_revision": revision, "rule": "all"}])
                        for member in members
                    )
                )

            async def stop(member):
                first, replay = await asyncio.gather(
                    *(sharing.stop_subscription(member, group, expected_revision=1) for _ in range(2))
                )
                assert first == replay

            await subscribe(0)
            await _write(runtime, group, "before")
            await asyncio.gather(
                _write(runtime, group, "at-stop"), sharing.drain_once(), *(stop(member) for member in members)
            )
            await _write(runtime, group, "outside")
            await asyncio.gather(subscribe(2), _write(runtime, group, "at-rejoin"), sharing.drain_once())
            await _write(runtime, group, "after")
            await _drain(sharing)

            repo = SourceRepository(BUILTIN_SOURCE_REGISTRY)
            for member in members:
                active, stopped, original = (await sharing.list_subscriptions(member, group))["items"]
                end = original["stop_after"]
                start = active["start_after"]
                assert end in (1, 2) and start in (3, 4)
                assert original["distribution_watermark"] == stopped["start_after"] == stopped["stop_after"] == end
                assert active["distribution_watermark"] == 5
                # Each racing message may land on either side of this member's cutoff.
                expected = [(group, pos) for pos in range(1, 6) if pos <= end or pos > start]
                async with runtime.primary_database.transaction() as connection:
                    received = await repo.list(connection, member)
                assert [(item.origin_scope_id, item.origin_journal_position) for item in received] == expected

    asyncio.run(scenario())
