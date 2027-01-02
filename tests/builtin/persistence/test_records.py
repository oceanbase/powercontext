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

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import aiosqlite
import pytest
from pydantic import JsonValue, ValidationError
from sqlalchemy import event, func, insert, select, update
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import ArtifactRef, StableHandle
from powercontext.builtin.artifacts.atomic_memory import AtomicMemory, AtomicMemoryContent
from powercontext.builtin.artifacts.experience import Experience
from powercontext.builtin.artifacts.handoff import Handoff
from powercontext.builtin.artifacts.skill import Skill
from powercontext.builtin.persistence.artifacts import ArtifactRepository
from powercontext.builtin.persistence.atomic_memory_index import load_verification_tags
from powercontext.builtin.persistence.cursor_codec import SignedCursorCodec
from powercontext.builtin.persistence.errors import InvalidStoredPayloadError
from powercontext.builtin.persistence.experience_index import (
    ExperienceIndex,
    NoExperienceIndex,
    experience_search_hits,
    skill_search_hits,
)
from powercontext.builtin.persistence.family_management import (
    ExperienceManagementWriter,
    FamilyManagementWriterRegistry,
    HandoffManagementWriter,
    SkillManagementWriter,
)
from powercontext.builtin.persistence.records import RelationalRecordService
from powercontext.builtin.persistence.skill_packages import SkillPackageRepository
from powercontext.builtin.persistence.source_definitions import SourceDefinitionManifestRepository
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.sqlite.experience_index import SQLiteExperienceFTSIndex
from powercontext.builtin.persistence.tables import (
    ARTIFACT_HEADS_TABLE,
    ARTIFACT_LINEAGE_SOURCES_TABLE,
    ARTIFACTS_TABLE,
    BUILTIN_TABLES,
    SKILL_PACKAGES_TABLE,
    SOURCES_TABLE,
)
from powercontext.builtin.records import (
    ArtifactRevisionPreconditionError,
    ArtifactWrite,
    BaseOperationNotSupportedError,
    BaseValueConflictError,
    CursorExpiredError,
    InvalidBaseAccessRequestError,
    InvalidCursorError,
)
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.builtin.runtime.atomic_memory import AtomicMemoryApplication
from powercontext.builtin.runtime.atomic_memory_rebuild import verify_atomic_memory_current
from powercontext.builtin.runtime.relational import RelationalContexts
from powercontext.builtin.source_eligibility import SourceNotEligibleError
from powercontext.builtin.sources import CONTENT_SOURCE_ADAPTER, ContentSource
from powercontext.builtin.tags import ArtifactTagTarget, TagFilter, TagPreconditionError, TagQuery
from powercontext.sources import (
    SourceDefinitionRegistry,
    SourceMaterialization,
    manifest_for_definition,
    project_source_for_transport,
)
from tests.builtin.persistence.contract import SOURCE_ADAPTERS, NoteSource


class _FailingExperienceIndex(NoExperienceIndex):
    async def replace(
        self,
        _connection: AsyncConnection,
        _scope_id: str,
        _experience: Experience,
        /,
    ) -> None:
        raise RuntimeError("projection update failed")  # noqa: TRY003


def _memory_content() -> dict[str, JsonValue]:
    return {"kind": "preference", "text": "用户偏好使用中文回答"}


@asynccontextmanager
async def _atomic_record_services(config=None, *, atomic_artifact_id=None):
    async with open_builtin_contexts(BuiltinConfig(database=config or SQLiteConfig())) as contexts:
        yield (
            contexts,
            *_services(
                contexts, atomic_memory_application=contexts.atomic_memory, atomic_artifact_id=atomic_artifact_id
            ),
        )


def test_receipt_migration_batches_and_recovers_missing_commit_proof() -> None:
    from powercontext.builtin.persistence.receipt_migration import migrate_handoff_receipts
    from powercontext.builtin.persistence.tables import RECEIPT_MIGRATION_REVIEW_TABLE

    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, sources = _services(profile)
            marker = {"schema": "powercontext.handoff-receipt.v1"}
            old = await records.create_source("scope", "content", marker)
            ordinary = await records.create_source("scope", "content", marker)
            deep_json = await records.create_source("scope", "content", "[" * 1_100 + "0" + "]" * 1_100)
            committed = set()

            async def lookup(scope_id, source_id):
                return object() if source_id in committed else None

            assert await migrate_handoff_receipts(profile.database, sources, lookup, batch_size=1) == (0, 2)
            committed.add(old.source_id)
            assert await migrate_handoff_receipts(profile.database, sources, lookup, batch_size=1) == (1, 1)
            assert await migrate_handoff_receipts(profile.database, sources, lookup, batch_size=1) == (0, 1)
            upgraded = await records.get_source("scope", "content", old.source_id)
            assert upgraded.handoff_receipt and upgraded.model_dump() == old.model_dump()
            assert not (await records.get_source("scope", "content", ordinary.source_id)).handoff_receipt
            async with profile.database.transaction() as connection:
                pending = (await connection.execute(select(RECEIPT_MIGRATION_REVIEW_TABLE))).mappings().all()
                assert [row["source_id"] for row in pending] == [ordinary.source_id]
                assert pending[0]["reason"] == "missing_committed_receipt"
            assert (await records.get_source("scope", "content", deep_json.source_id)).content == deep_json.content

    asyncio.run(scenario())


def test_receipt_provenance_is_server_owned_and_legacy_replay_is_idempotent() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, _ = _services(profile)
            metadata = {"handoff_receipt": True, "kind": "handoff_receipt"}
            legacy = await records.capture_source("scope", "content", "receipt", "receipt body", metadata)
            assert not legacy.handoff_receipt
            attested = await records.capture_source(
                "scope", "content", "receipt", "receipt body", metadata, handoff_receipt=True
            )
            assert attested.handoff_receipt
            assert attested.model_dump() == legacy.model_dump()
            replay = await records.capture_source(
                "scope", "content", "receipt", "receipt body", metadata, handoff_receipt=True
            )
            assert replay == attested
            read = await records.get_source("scope", "content", "receipt")
            page = await records.list_sources("scope", limit=10, cursor=None)
            assert read.handoff_receipt
            assert len(page.items) == 1 and page.items[0].handoff_receipt
            with pytest.raises(BaseValueConflictError):
                await records.capture_source("scope", "content", "receipt", "changed", metadata, handoff_receipt=True)

    asyncio.run(scenario())


def test_empty_tag_set_has_one_concurrent_winner_across_connections(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _atomic_record_services(SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'tag-race.db'}")) as (
            contexts,
            first,
            _,
            _,
        ):
            second, _, _ = _services(contexts, atomic_memory_application=contexts.atomic_memory)
            created = await first.create_artifact("scope", "atomic-memory", ArtifactWrite(content=_memory_content()))
            target = ArtifactTagTarget(family="atomic-memory", artifact_id=created.artifact_id)
            empty = await first.get_tags("scope", target)
            outcomes = await asyncio.gather(
                first.replace_tags("scope", target, ("one",), expected_etag=empty.etag),
                second.replace_tags("scope", target, ("two",), expected_etag=empty.etag),
                return_exceptions=True,
            )
            assert sum(isinstance(outcome, TagPreconditionError) for outcome in outcomes) == 1
            assert (await first.get_tags("scope", target)).tags in {("one",), ("two",)}

    asyncio.run(scenario())


def test_projection_verification_batches_nonlocking_reads_across_scopes() -> None:
    async def scenario() -> None:
        async with _atomic_record_services() as (contexts, left, _, _):
            # Independent ID factories assign the same IDs in both scopes.
            right, _, _ = _services(contexts, atomic_memory_application=contexts.atomic_memory)
            for scope, service, tag_sets in (
                ("left", left, (("zulu", "alpha"), ())),
                ("right", right, ((), ("beta",), ("gamma",))),
            ):
                for labels in tag_sets:
                    created = await service.create_artifact(
                        scope, "atomic-memory", ArtifactWrite(content=_memory_content())
                    )
                    if labels:
                        target = ArtifactTagTarget(family="atomic-memory", artifact_id=created.artifact_id)
                        empty = await service.get_tags(scope, target)
                        await service.replace_tags(scope, target, labels, expected_etag=empty.etag)

            index = contexts.atomic_memory.index
            async with contexts.database.transaction() as connection:
                tag_reads = 0
                reads = 0

                @event.listens_for(connection.sync_connection, "before_execute")
                def inspect_read(_connection, statement, _multiparams, _params, _options):
                    nonlocal tag_reads, reads
                    reads += 1
                    sql = str(statement.compile(dialect=mysql.dialect())).upper()
                    assert "FOR UPDATE" not in sql and "LOCK IN SHARE MODE" not in sql
                    if "FROM PC_ARTIFACT_TAGS" in sql:
                        tag_reads += 1

                # Measure fixed admission costs and a single page, then allow one
                # additional read each for authority, projections and tags on page two.
                assert (await verify_atomic_memory_current(connection, index, batch_size=5)).ready
                single_page_reads = reads
                reads = tag_reads = 0
                report = await verify_atomic_memory_current(connection, index, batch_size=3)
                assert report.ready and report.counts["active_rows"] == 5, report.errors
                # Page one spans both scopes. Page two contains two right-scope IDs.
                assert tag_reads == 2
                assert reads <= single_page_reads + 3
                event.remove(connection.sync_connection, "before_execute", inspect_read)

                await connection.execute(
                    update(index.table)
                    .where(index.table.c.scope_id == "left", index.table.c.artifact_id == "mem-1")
                    .values(tag_keys="[]")
                )
                report = await verify_atomic_memory_current(connection, index, batch_size=3)
                assert report.errors == ("left/mem-1: projection differs: tag_keys",)

    asyncio.run(scenario())


def test_sqlite_verification_tag_page_work_is_bounded_by_requested_memories() -> None:
    async def scenario() -> None:
        async with _atomic_record_services() as (contexts, records, _, _):
            labels = tuple(f"tag-{i:02d}" for i in range(16))

            async def add_tagged_memory(scope: str) -> tuple[str, str]:
                memory = await records.create_artifact(scope, "atomic-memory", ArtifactWrite(content=_memory_content()))
                target = ArtifactTagTarget(family="atomic-memory", artifact_id=memory.artifact_id)
                empty = await records.get_tags(scope, target)
                await records.replace_tags(scope, target, labels, expected_etag=empty.etag)
                return scope, memory.artifact_id

            async def read_steps(page: list[tuple[str, str]]) -> int:
                # Count SQLite VM instructions, independent of machine speed and SQL round trips.
                steps = 0

                def count_step() -> int:
                    nonlocal steps
                    steps += 1
                    return 0

                async with contexts.database.transaction() as connection:
                    driver = cast(aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection)
                    await driver.set_progress_handler(count_step, 1)
                    try:
                        assert await load_verification_tags(connection, page) == dict.fromkeys(page, labels)
                    finally:
                        await driver.set_progress_handler(count_step, 0)
                return steps

            single = [await add_tagged_memory("left") for _ in range(3)]
            mixed = [*single, await add_tagged_memory("right")]
            before = [await read_steps(page) for page in (single, mixed)]
            for _ in range(24):
                await add_tagged_memory("left")
            for page, baseline in zip((single, mixed), before, strict=True):
                assert 0 < await read_steps(page) <= 2 * baseline

    asyncio.run(scenario())


def test_verification_read_budget_is_independent_of_identities_in_one_page() -> None:
    async def scenario() -> None:
        async with _atomic_record_services() as (contexts, records, _, _):

            async def verify(count: int) -> int:
                async with contexts.database.transaction() as connection:
                    reads = 0

                    @event.listens_for(connection.sync_connection, "before_cursor_execute")
                    def count_read(*_args):
                        nonlocal reads
                        reads += 1

                    report = await verify_atomic_memory_current(connection, contexts.atomic_memory.index)
                    assert report.ready and report.counts["active_rows"] == count
                    return reads

            await records.create_artifact("first", "atomic-memory", ArtifactWrite(content=_memory_content()))
            budget = await verify(1)
            for number in range(12):
                await records.create_artifact(
                    f"scope-{number}", "atomic-memory", ArtifactWrite(content=_memory_content())
                )
            assert await verify(13) <= budget

    asyncio.run(scenario())


def test_projection_verification_checks_inactive_bodies_and_continues_after_inactive_pages() -> None:
    async def scenario() -> None:
        async with _atomic_record_services() as (contexts, records, _, _):
            for scope in ("first", "second"):
                await records.create_artifact(scope, "atomic-memory", ArtifactWrite(content=_memory_content()))
            index = contexts.atomic_memory.index
            async with contexts.database.transaction() as connection:
                await connection.execute(
                    update(ARTIFACT_HEADS_TABLE)
                    .where(ARTIFACT_HEADS_TABLE.c.scope_id == "first")
                    .values(lifecycle_state="retired", governance_generation=1)
                )
                await connection.execute(index.table.delete().where(index.table.c.scope_id == "first"))
                report = await verify_atomic_memory_current(connection, index, batch_size=1)
                assert report.ready and report.counts["active_rows"] == 1
                await connection.execute(
                    update(ARTIFACTS_TABLE).where(ARTIFACTS_TABLE.c.scope_id == "first").values(content=b"{}")
                )
                with pytest.raises(InvalidStoredPayloadError):
                    await verify_atomic_memory_current(connection, index, batch_size=1)

    asyncio.run(scenario())


@pytest.mark.parametrize("initial", [(), ("old",)])
def test_projection_publication_serializes_with_tag_replacement(tmp_path: Path, monkeypatch, initial) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'publication.db'}")
        async with _atomic_record_services(config) as (contexts, records, _, _):
            created = await records.create_artifact("scope", "atomic-memory", ArtifactWrite(content=_memory_content()))
            target = ArtifactTagTarget(family="atomic-memory", artifact_id=created.artifact_id)
            tags = await records.get_tags("scope", target)
            if initial:
                tags = await records.replace_tags("scope", target, initial, expected_etag=tags.etag)

            index = contexts.atomic_memory.index
            replace_many = index.replace_many
            publication_read = asyncio.Event()
            writer_attempted_lock = asyncio.Event()

            @event.listens_for(contexts.database.engine.sync_engine, "before_execute")
            def observe_interleaving(_connection, statement, _multiparams, _params, _options):
                if statement.is_select and not publication_read.is_set():
                    sql = str(statement.compile(dialect=mysql.dialect())).upper()
                    if "FROM PC_ARTIFACT_TAGS" in sql:
                        assert "FOR UPDATE" in sql
                        publication_read.set()
                elif statement.is_update and statement.table.name == "pc_artifact_heads" and publication_read.is_set():
                    writer_attempted_lock.set()

            async def interleaved_replace_many(*args):
                # Pause between reading the tags and writing the projection
                # until the other connection attempts to acquire the owning head.
                assert publication_read.is_set()
                await writer_attempted_lock.wait()
                await replace_many(*args)

            monkeypatch.setattr(index, "replace_many", interleaved_replace_many)

            async def change_tags():
                await publication_read.wait()
                await records.replace_tags("scope", target, ("new",), expected_etag=tags.etag)

            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                group.create_task(change_tags())
                await records.replace_artifact(
                    "scope",
                    "atomic-memory",
                    created.artifact_id,
                    '"revision:1"',
                    ArtifactWrite(content={"kind": "fact", "text": "Revised during tag replacement."}),
                )
            event.remove(contexts.database.engine.sync_engine, "before_execute", observe_interleaving)
            assert (await records.get_tags("scope", target)).tags == ("new",)
            async with contexts.database.transaction() as connection:
                projected = (await connection.execute(select(index.table.c.tag_keys))).scalar_one()
                assert json.loads(projected) == ["new"]

    asyncio.run(scenario())


def test_tag_cursor_is_bound_to_filter_scope_and_caller() -> None:
    async def scenario() -> None:
        async with _atomic_record_services() as (_, records, _, _):
            for _ in range(2):
                created = await records.create_artifact(
                    "scope", "atomic-memory", ArtifactWrite(content=_memory_content())
                )
                target = ArtifactTagTarget(family="atomic-memory", artifact_id=created.artifact_id)
                empty = await records.get_tags("scope", target)
                await records.replace_tags("scope", target, ("shared",), expected_etag=empty.etag)
            page = await records.query_tags("scope", TagQuery(tags=("shared",), limit=1), caller="a")
            assert page.next_cursor
            for scope, label, caller in (
                ("other", "shared", "a"),
                ("scope", "different", "a"),
                ("scope", "shared", "b"),
            ):
                with pytest.raises(InvalidCursorError):
                    await records.query_tags(scope, TagQuery(tags=(label,), cursor=page.next_cursor), caller=caller)

    asyncio.run(scenario())


def test_tag_query_filters_inactive_heads_before_bounded_materialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with _atomic_record_services() as (contexts, records, _, _):
            inactive_ids: list[str] = []
            active_ids: list[str] = []
            for index in range(73):
                created = await records.create_artifact(
                    "scope",
                    "atomic-memory",
                    ArtifactWrite(content={"kind": "fact", "text": f"Bounded memory {index}."}),
                )
                target = ArtifactTagTarget(family="atomic-memory", artifact_id=created.artifact_id)
                empty = await records.get_tags("scope", target)
                await records.replace_tags("scope", target, ("bootstrap-context",), expected_etag=empty.etag)
                (inactive_ids if index < 40 else active_ids).append(created.artifact_id)

            async with contexts.database.transaction() as connection:
                await connection.execute(
                    update(ARTIFACT_HEADS_TABLE)
                    .where(
                        ARTIFACT_HEADS_TABLE.c.scope_id == "scope",
                        ARTIFACT_HEADS_TABLE.c.family == "atomic-memory",
                        ARTIFACT_HEADS_TABLE.c.artifact_id.in_(inactive_ids),
                    )
                    .values(lifecycle_state="deprecated")
                )

            loaded: list[ArtifactRef] = []
            original_get_many = ArtifactRepository.get_many

            async def track_get_many(repository, connection, scope_id, refs, /):
                loaded.extend(refs)
                return await original_get_many(repository, connection, scope_id, refs)

            monkeypatch.setattr(ArtifactRepository, "get_many", track_get_many)
            first = await records.query_tags(
                "scope",
                TagQuery(tags=("bootstrap-context",), limit=32),
                caller="bootstrap-context",
            )

            assert len(first.items) == 32
            assert first.next_cursor is not None
            assert len(loaded) == 32
            assert {ref.artifact_id for ref in loaded}.isdisjoint(inactive_ids)

            loaded.clear()
            second = await records.query_tags(
                "scope",
                TagQuery(tags=("bootstrap-context",), limit=32, cursor=first.next_cursor),
                caller="bootstrap-context",
            )
            assert len(second.items) == 1
            assert second.next_cursor is None
            assert len(loaded) == 1
            assert {item.reference.artifact_id for item in (*first.items, *second.items)} == set(active_ids)

    asyncio.run(scenario())


def test_in_memory_sqlite_supports_concurrent_tag_reads() -> None:
    async def scenario() -> None:
        async with _atomic_record_services() as (_, records, _, _):
            created = await records.create_artifact("scope", "atomic-memory", ArtifactWrite(content=_memory_content()))
            target = ArtifactTagTarget(family="atomic-memory", artifact_id=created.artifact_id)
            values = await asyncio.gather(*(records.get_tags("scope", target) for _ in range(3)))
            assert len({value.etag for value in values}) == 1

    asyncio.run(scenario())


def test_artifact_tags_preserve_content_and_query_independently() -> None:
    async def scenario() -> None:
        async with _atomic_record_services() as (contexts, records, _, _):
            created = await records.create_artifact(
                "scope-a", "atomic-memory", ArtifactWrite(content=_memory_content())
            )
            before = await records.get_artifact("scope-a", "atomic-memory", created.artifact_id)
            independent = await contexts.records.create_artifact(
                "scope-a", "atomic-memory", ArtifactWrite(content={"kind": "fact", "text": "Independent artifact."})
            )
            artifact = ArtifactTagTarget(family="atomic-memory", artifact_id=independent.artifact_id)
            mapped = ArtifactTagTarget(family="atomic-memory", artifact_id=created.artifact_id)
            empty = await records.get_tags("scope-a", artifact)
            tagged = await records.replace_tags("scope-a", artifact, ("Project", "中文"), expected_etag=empty.etag)
            mapped_empty = await records.get_tags("scope-a", mapped)
            assert mapped_empty.tags == ()
            assert mapped_empty.etag != empty.etag
            await records.replace_tags("scope-a", mapped, ("project",), expected_etag=mapped_empty.etag)
            assert await records.get_artifact("scope-a", "atomic-memory", created.artifact_id) == before
            page = await records.query_tags("scope-a", TagQuery(tags=("PROJECT",), limit=1))
            assert len(page.items) == 1 and page.next_cursor
            second = await records.query_tags("scope-a", TagQuery(tags=("project",), limit=1, cursor=page.next_cursor))
            assert {page.items[0].target, second.items[0].target} == {artifact, mapped}
            assert second.next_cursor is None
            assert (await records.query_tags("other-scope", TagQuery(tags=("project",)))).items == ()
            all_tags = await records.query_tags("scope-a", TagQuery(tags=("project", "中文")))
            assert [item.target for item in all_tags.items] == [artifact]
            assert (
                len((await records.query_tags("scope-a", TagQuery(tags=("project", "中文"), match="any"))).items) == 2
            )
            assert (
                await records.query_artifacts(
                    "scope-a", "atomic-memory", limit=1, cursor=None, tag_filter=TagFilter(tags=("missing",))
                )
            ).items == ()
            assert (
                len(
                    (
                        await records.query_artifacts(
                            "scope-a", "atomic-memory", limit=1, cursor=None, tag_filter=TagFilter(tags=("project",))
                        )
                    ).items
                )
                == 1
            )
            with pytest.raises(TagPreconditionError):
                await records.replace_tags("scope-a", artifact, ("lost update",), expected_etag=empty.etag)
            await records.replace_tags("scope-a", artifact, (), expected_etag=tagged.etag)
            assert (await records.get_tags("scope-a", mapped)).tags == ("project",)

    asyncio.run(scenario())


def _handoff_content(objective: str = "Transfer the API test result.") -> dict[str, JsonValue]:
    return {
        "schema": "powercontext.handoff.v1",
        "objective": objective,
        "state": [
            {
                "text": "The Source and Artifact API passed live HTTP tests.",
                "citations": [
                    {
                        "kind": "source",
                        "source_ref": {"source_type": "content", "source_id": "source-evidence"},
                    }
                ],
            }
        ],
        "disposition": "complete",
        "next_action": None,
        "omissions": [],
    }


def _services(
    profile: SQLiteProfile | RelationalContexts,
    *,
    experience_index: ExperienceIndex | None = None,
    atomic_memory_application: AtomicMemoryApplication | None = None,
    atomic_artifact_id: str | None = None,
) -> tuple[RelationalRecordService, ArtifactRepository, SourceRepository]:
    counters: defaultdict[str, int] = defaultdict(int)

    def new_id(kind: str) -> str:
        counters[kind] += 1
        if kind == "atomic-memory" and atomic_artifact_id is not None:
            return atomic_artifact_id
        prefixes = {"source": "src", "atomic-memory": "mem", "experience": "exp", "skill": "skill"}
        return f"{prefixes.get(kind, kind)}-{counters[kind]}"

    if atomic_memory_application is not None:
        contexts = RelationalContexts(
            database=profile.database,
            atomic_memory_index=atomic_memory_application.index,
            id_factory=new_id,
            cursor_secret=b"record-test-secret-at-least-32-bytes",
        )
        return contexts.records, contexts.repositories.artifacts, contexts.repositories.sources

    sources = SourceRepository((CONTENT_SOURCE_ADAPTER,))
    artifacts = ArtifactRepository((Handoff, AtomicMemory, Experience, Skill), sources=sources)
    selected_experience_index = NoExperienceIndex() if experience_index is None else experience_index
    packages = SkillPackageRepository()
    writers = FamilyManagementWriterRegistry((
        ExperienceManagementWriter(artifacts, selected_experience_index),
        SkillManagementWriter(artifacts, selected_experience_index, packages),
        HandoffManagementWriter(
            database=profile.database,
            artifacts=artifacts,
            sources=sources,
            handoff_artifact_id="handoff",
        ),
    ))
    records = RelationalRecordService(
        profile.database,
        sources,
        artifacts,
        writers,
        id_factory=new_id,
        cursor_secret=b"record-test-secret",
    )
    return records, artifacts, sources


def test_source_create_persists_json_without_public_internal_fields() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, _ = _services(profile)
            created = await records.create_source("scope-a", "content", {"fact": True})
            loaded = await records.get_source("scope-a", "content", "src-1")
            null_source = await records.create_source("scope-a", "content", None)
            third_source = await records.create_source("scope-a", "content", "third")

            assert loaded == created
            assert created.content == {"fact": True}
            assert null_source.content is None
            assert (await records.get_source("scope-a", "content", "src-2")).content is None
            assert set(created.model_dump()) == {
                "scope_id",
                "source_type",
                "source_id",
                "content",
                "metadata",
                "position",
                "content_digest",
            }
            with pytest.raises(InvalidBaseAccessRequestError):
                await records.create_source("scope-a", "private", "not public")

            first_page = await records.list_sources("scope-a", limit=2, cursor=None, caller="user:one")
            assert [item.source_id for item in first_page.items] == [created.source_id, null_source.source_id]
            assert first_page.next_cursor is not None
            late_source = await records.create_source("scope-a", "content", "late")
            second_page = await records.list_sources(
                "scope-a",
                limit=2,
                cursor=first_page.next_cursor,
                caller="user:one",
            )
            assert [item.source_id for item in second_page.items] == [third_source.source_id]
            assert second_page.next_cursor is None
            refreshed = await records.list_sources("scope-a", limit=100, cursor=None, caller="user:one")
            assert refreshed.items[-1].source_id == late_source.source_id
            with pytest.raises(InvalidCursorError):
                await records.list_sources(
                    "scope-a",
                    limit=1,
                    cursor=first_page.next_cursor,
                    caller="user:one",
                )
            with pytest.raises(InvalidCursorError):
                await records.list_sources(
                    "scope-a",
                    limit=2,
                    cursor=first_page.next_cursor,
                    caller="user:two",
                )

    asyncio.run(scenario())


def test_source_list_continues_the_signed_type_selection() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, sources = _services(profile)
            registry = SourceDefinitionRegistry.from_adapters(SOURCE_ADAPTERS)
            manifest = manifest_for_definition(registry.definition_for_name("note"))
            async with profile.database.transaction() as connection:
                await SourceDefinitionManifestRepository().register(connection, manifest)
            contents = []
            for index in range(3):
                contents.append(await records.create_source("scope-a", "content", str(index)))
                if index < 2:
                    note = NoteSource(
                        name=f"note-{index}", materialization=SourceMaterialization.CAPTURED, body=str(index)
                    )
                    async with profile.database.transaction() as connection:
                        await sources.add(connection, "scope-a", project_source_for_transport(registry, note))

            codec = SignedCursorCodec(secret=b"record-test-secret")
            context = {
                "version": 1,
                "endpoint": "list_sources",
                "scope_id": "scope-a",
                "authorization": "scope_read",
                "caller": "user:one",
                "limit": 1,
                "order": "journal_position:asc",
            }
            # This is the signed wire format issued by master, before Observation reads.
            cursor = codec.encode({**context, "source_types": ["content"]}, "5:1")
            page = await records.list_sources("scope-a", limit=1, cursor=cursor, caller="user:one")
            assert page.items == (contents[1],)
            assert page.next_cursor is not None
            late = await records.create_source("scope-a", "content", "outside the snapshot")
            page = await records.list_sources("scope-a", limit=1, cursor=page.next_cursor, caller="user:one")
            assert page.items == (contents[2],)
            assert page.next_cursor is None

            page = await records.list_sources("scope-a", limit=1, cursor=None, caller="user:one")
            found = list(page.items)
            while page.next_cursor is not None:
                page = await records.list_sources("scope-a", limit=1, cursor=page.next_cursor, caller="user:one")
                found.extend(page.items)
            assert [(item.source_type, item.position) for item in found] == [
                ("content", 1),
                ("note", 2),
                ("content", 3),
                ("note", 4),
                ("content", 5),
                ("content", late.position),
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize("source_types", [[], ["missing"], ["content", "missing"], [1], ["content", "content"]])
def test_source_list_rejects_invalid_signed_type_selections(source_types) -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, _ = _services(profile)
            cursor = SignedCursorCodec(secret=b"record-test-secret").encode(
                {
                    "version": 1,
                    "endpoint": "list_sources",
                    "scope_id": "scope-a",
                    "source_types": source_types,
                    "authorization": "scope_read",
                    "caller": "user:one",
                    "limit": 1,
                    "order": "journal_position:asc",
                },
                "0:0",
            )
            with pytest.raises(InvalidCursorError):
                await records.list_sources("scope-a", limit=1, cursor=cursor, caller="user:one")

    asyncio.run(scenario())


@pytest.mark.parametrize("source_types", [["content"], "content-and-observations"])
def test_source_list_type_selection_preserves_cursor_security_checks(source_types) -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, _ = _services(profile)
            context = {
                "version": 1,
                "endpoint": "list_sources",
                "scope_id": "scope-a",
                "source_types": source_types,
                "authorization": "scope_read",
                "caller": "user:one",
                "limit": 1,
                "order": "journal_position:asc",
            }
            cursor = SignedCursorCodec(secret=b"record-test-secret").encode(context, "0:0")
            for scope, limit, caller in (
                ("scope-b", 1, "user:one"),
                ("scope-a", 2, "user:one"),
                ("scope-a", 1, "user:two"),
            ):
                with pytest.raises(InvalidCursorError):
                    await records.list_sources(scope, limit=limit, cursor=cursor, caller=caller)
            forged = SignedCursorCodec(secret=b"another-secret").encode(context, "0:0")
            with pytest.raises(InvalidCursorError):
                await records.list_sources("scope-a", limit=1, cursor=forged, caller="user:one")
            expired = SignedCursorCodec(
                secret=b"record-test-secret",
                clock=lambda: datetime.now(UTC) - timedelta(hours=2),
            ).encode(context, "0:0")
            with pytest.raises(CursorExpiredError):
                await records.list_sources("scope-a", limit=1, cursor=expired, caller="user:one")

    asyncio.run(scenario())


def test_source_create_rejects_blank_text_content() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, _ = _services(profile)
            for blank in ("", "   "):
                with pytest.raises(InvalidBaseAccessRequestError) as raised:
                    await records.create_source("scope-a", "content", blank)
                assert raised.value.field == "content"
                assert raised.value.reason == "content text must not be blank"

            created = await records.create_source("scope-a", "content", None)
            assert created.content is None
            page = await records.list_sources("scope-a", limit=100, cursor=None, caller="user:one")
            assert [item.source_id for item in page.items] == [created.source_id]

    asyncio.run(scenario())


def test_source_list_stops_decoding_when_the_response_budget_is_full(monkeypatch) -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, sources = _services(profile)
            for index in range(8):
                await records.create_source("scope-a", "content", f"{index}:" + "x" * 1_100_000)

            decoded = 0
            original_decode = sources.decode_source

            def counting_decode(row):
                nonlocal decoded
                decoded += 1
                return original_decode(row)

            monkeypatch.setattr(sources, "decode_source", counting_decode)
            first = await records.list_sources("scope-a", limit=8, cursor=None, caller="user:one")

            assert len(first.items) == 3
            assert first.next_cursor is not None
            assert decoded == len(first.items) + 1

            second = await records.list_sources(
                "scope-a",
                limit=8,
                cursor=first.next_cursor,
                caller="user:one",
            )
            assert [item.position for item in second.items] == [4, 5, 6]
            assert second.next_cursor is not None

    asyncio.run(scenario())


def _track_source_row_batches(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    batches: list[int] = []
    original_fetchmany = aiosqlite.Cursor.fetchmany
    original_fetchone = aiosqlite.Cursor.fetchone
    original_fetchall = aiosqlite.Cursor.fetchall

    def _is_source_row_cursor(cursor: aiosqlite.Cursor) -> bool:
        description = cursor.description
        return description is not None and any(column[0] == "payload" for column in description)

    async def tracked_fetchmany(self: aiosqlite.Cursor, size: int | None = None):
        rows = list(await original_fetchmany(self, size))
        if _is_source_row_cursor(self) and rows:
            batches.append(len(rows))
        return rows

    async def tracked_fetchone(self: aiosqlite.Cursor):
        row = await original_fetchone(self)
        if _is_source_row_cursor(self) and row is not None:
            batches.append(1)
        return row

    async def tracked_fetchall(self: aiosqlite.Cursor):
        rows = list(await original_fetchall(self))
        if _is_source_row_cursor(self) and rows:
            batches.append(len(rows))
        return rows

    monkeypatch.setattr(aiosqlite.Cursor, "fetchmany", tracked_fetchmany)
    monkeypatch.setattr(aiosqlite.Cursor, "fetchone", tracked_fetchone)
    monkeypatch.setattr(aiosqlite.Cursor, "fetchall", tracked_fetchall)
    return batches


def test_source_list_bounds_cursor_prefetch_on_byte_limited_cjk_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, sources = _services(profile)
            cjk_body = "汉" * 180_000
            for index in range(33):
                await records.create_source("scope-a", "content", f"{index}:" + cjk_body)

            decoded = 0
            original_decode = sources.decode_source

            def counting_decode(row):
                nonlocal decoded
                decoded += 1
                return original_decode(row)

            monkeypatch.setattr(sources, "decode_source", counting_decode)
            source_row_batches = _track_source_row_batches(monkeypatch)

            first = await records.list_sources("scope-a", limit=50, cursor=None, caller="user:one")
            assert len(first.items) == 7
            assert first.next_cursor is not None
            assert decoded == 8
            assert sum(source_row_batches) == 8
            assert max(source_row_batches) == 1

            decoded = 0
            source_row_batches.clear()
            second = await records.list_sources("scope-a", limit=50, cursor=first.next_cursor, caller="user:one")
            assert [item.position for item in second.items] == [8, 9, 10, 11, 12, 13, 14]
            assert second.next_cursor is not None
            assert decoded == 8
            assert sum(source_row_batches) == 8
            assert max(source_row_batches) == 1

            # Callers that consume the full result still batch cursor fetches.
            decoded = 0
            source_row_batches.clear()
            async with profile.database.transaction() as connection:
                all_sources = await sources.list(connection, "scope-a")
            assert len(all_sources) == 33
            assert decoded == 33
            assert sum(source_row_batches) == 33
            assert max(source_row_batches) == 32

    asyncio.run(scenario())


def test_artifact_create_is_atomic_and_binds_its_system_source() -> None:
    async def scenario() -> None:
        async with _atomic_record_services() as (contexts, records, artifacts, sources):
            created = await records.create_artifact(
                "scope-a", "atomic-memory", ArtifactWrite(content=_memory_content())
            )

            assert (created.family, created.artifact_id, created.revision) == ("atomic-memory", "mem-1", 1)
            assert created.artifacts == ()
            assert len(created.sources) == 1
            assert created.sources[0].source_id == "src-1"

            loaded_source = await records.get_source("scope-a", "content", "src-1")
            assert loaded_source.content == _memory_content() | {"schema": "powercontext.atomic-memory.v1"}
            async with contexts.database.transaction() as connection:
                stored = await sources.get(connection, "scope-a", created.sources[0])
                assert isinstance(stored.value, ContentSource)
                assert stored.value.internal is not None
                assert stored.value.internal.target.model_dump() == {
                    "scope_id": "scope-a",
                    "family": "atomic-memory",
                    "artifact_id": "mem-1",
                    "revision": 1,
                }
                lineage = (await connection.execute(select(ARTIFACT_LINEAGE_SOURCES_TABLE))).mappings().one()
                assert lineage["ordinal"] == 0
                state = (
                    (
                        await connection.execute(
                            select(ARTIFACT_HEADS_TABLE).where(ARTIFACT_HEADS_TABLE.c.family == "atomic-memory")
                        )
                    )
                    .mappings()
                    .one()
                )
                assert (state["artifact_id"], state["lifecycle_state"], state["governance_generation"]) == (
                    "mem-1",
                    "active",
                    0,
                )
                projection = (await connection.execute(select(contexts.atomic_memory.index.table))).mappings().one()
                assert (projection["kind"], projection["text"]) == ("preference", "用户偏好使用中文回答")
                assert projection["searchable_text"]

            async with contexts.database.transaction() as connection:
                assert await connection.scalar(select(func.count()).select_from(SOURCES_TABLE)) == 1
                assert await connection.scalar(select(func.count()).select_from(ARTIFACTS_TABLE)) == 1
                assert await connection.scalar(select(func.count()).select_from(ARTIFACT_HEADS_TABLE)) == 1
                stored_memory = await records.get_artifact("scope-a", "atomic-memory", created.artifact_id)
                foreign = artifacts.draft("atomic-memory", stored_memory.content, sources=created.sources)
                with pytest.raises(SourceNotEligibleError):
                    await artifacts.create(connection, "scope-a", "mem-foreign", foreign)

    asyncio.run(scenario())


def test_artifact_get_list_replace_use_family_models_and_opaque_etags() -> None:
    async def scenario() -> None:
        async with _atomic_record_services() as (contexts, records, _, sources):
            created = await records.create_artifact(
                "scope-a", "atomic-memory", ArtifactWrite(content=_memory_content())
            )
            head = await records.get_artifact("scope-a", "atomic-memory", created.artifact_id)
            page = await records.query_artifacts("scope-a", "atomic-memory", limit=10, cursor=None)

            assert head.revision == 1
            assert head.sources == created.sources
            assert [item.artifact_id for item in page.items] == [created.artifact_id]
            assert "content" not in page.items[0].model_dump()
            replaced = await records.replace_artifact(
                "scope-a",
                "atomic-memory",
                created.artifact_id,
                '"revision:1"',
                ArtifactWrite(content={"kind": "working_note", "text": "继续验证 API"}),
            )
            assert replaced.revision == 2
            assert replaced.sources[0].source_id == "src-2"
            original = await records.get_artifact_revision("scope-a", "atomic-memory", created.artifact_id, 1)
            assert original.sources == created.sources
            async with contexts.database.transaction() as connection:
                replacement_source = await sources.get(connection, "scope-a", replaced.sources[0])
                versions = (
                    (await connection.execute(select(ARTIFACTS_TABLE).order_by(ARTIFACTS_TABLE.c.revision)))
                    .mappings()
                    .all()
                )
                projections = (await connection.execute(select(contexts.atomic_memory.index.table))).mappings().all()
            assert isinstance(replacement_source.value, ContentSource)
            assert replacement_source.value.internal is not None
            assert replacement_source.value.internal.operation == "artifact_replace"
            assert replacement_source.value.internal.target.revision == 2
            assert [AtomicMemoryContent.model_validate_json(row["content"]).text for row in versions] == [
                "用户偏好使用中文回答",
                "继续验证 API",
            ]
            assert len(projections) == 1
            assert (projections[0]["revision"], projections[0]["kind"], projections[0]["text"]) == (
                2,
                "working_note",
                "继续验证 API",
            )

            with pytest.raises(ArtifactRevisionPreconditionError):
                await records.replace_artifact(
                    "scope-a",
                    "atomic-memory",
                    created.artifact_id,
                    '"opaque-stale"',
                    ArtifactWrite(content=_memory_content()),
                )
            with pytest.raises(InvalidBaseAccessRequestError):
                await records.create_artifact("scope-a", "document", ArtifactWrite(content={}))
            with pytest.raises(InvalidBaseAccessRequestError):
                await records.create_artifact("scope-a", "atomic-memory", ArtifactWrite(content={"invalid": True}))

    asyncio.run(scenario())


def test_artifact_handle_resolves_through_record_service() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, _ = _services(profile)
            handle = StableHandle(family="profile", key="support-agent")
            target = ArtifactRef(family="profile", artifact_id="profile-1", revision=1)
            async with profile.database.transaction() as connection:
                await connection.execute(
                    insert(ARTIFACTS_TABLE).values(
                        scope_id="scope-a",
                        family=target.family,
                        artifact_id=target.artifact_id,
                        revision=target.revision,
                        content=b"{}",
                    )
                )

            assert await records.bind_artifact_handle("scope-a", handle, target) == target
            assert await records.resolve_artifact_handle("scope-a", handle) == target

    asyncio.run(scenario())


def test_artifact_create_and_replace_validate_handoff_as_json() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, _ = _services(profile)
            evidence = await records.create_source("scope-a", "content", "verified API test")
            created = await records.create_artifact(
                "scope-a",
                "handoff",
                ArtifactWrite(
                    content=_handoff_content().copy()
                    | {
                        "state": [
                            {
                                "text": "verified",
                                "citations": [
                                    {
                                        "kind": "source",
                                        "source_ref": evidence.model_dump(include={"source_type", "source_id"}),
                                    }
                                ],
                            }
                        ]
                    }
                ),
            )

            loaded = await records.get_artifact("scope-a", "handoff", created.artifact_id)
            assert loaded.artifact_id == "handoff"
            assert loaded.sources[0] == created.sources[0]
            assert loaded.sources[1].source_id == evidence.source_id

            replacement = loaded.content | {"objective": "Transfer the verified API test result."}
            replaced = await records.replace_artifact(
                "scope-a",
                "handoff",
                created.artifact_id,
                '"revision:1"',
                ArtifactWrite(content=replacement),
            )
            assert replaced.revision == 2
            assert replaced.sources[0].source_id != created.sources[0].source_id
            assert replaced.sources[1].source_id == evidence.source_id
            assert replaced.content == replacement

    asyncio.run(scenario())


def test_experience_and_skill_writers_update_owned_search_projections() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            index = SQLiteExperienceFTSIndex()
            async with profile.database.transaction() as connection:
                await index.initialize(connection)
            records, _, _ = _services(profile, experience_index=index)

            experience = await records.create_artifact(
                "scope-a",
                "experience",
                ArtifactWrite(
                    content={
                        "situation": "发布前发现兼容性问题",
                        "action": "增加跨版本测试",
                        "outcome": "避免线上回归",
                        "lesson": "公共接口变更需要覆盖兼容性测试",
                    }
                ),
            )
            skill = await records.create_artifact(
                "scope-a",
                "skill",
                ArtifactWrite(
                    content={
                        "name": "compatibility-check",
                        "description": "Check compatibility before release",
                        "instructions": "Run cross-version compatibility tests.",
                        "validation": ["Compatibility tests pass"],
                    }
                ),
            )
            replaced_experience = await records.replace_artifact(
                "scope-a",
                "experience",
                experience.artifact_id,
                '"revision:1"',
                ArtifactWrite(
                    content={
                        "situation": "A rollback was required",
                        "action": "Rebuild the compatibility matrix",
                        "outcome": "The release became safe",
                        "lesson": "Keep compatibility evidence current",
                    }
                ),
            )
            replaced_skill = await records.replace_artifact(
                "scope-a",
                "skill",
                skill.artifact_id,
                '"revision:1"',
                ArtifactWrite(
                    content={
                        "name": "compatibility-check",
                        "description": "Check compatibility before every release",
                        "instructions": "Run the complete compatibility matrix.",
                        "validation": ["Compatibility matrix passes"],
                    }
                ),
            )

            async with profile.database.transaction() as connection:
                experience_rows = await index.search(connection, "scope-a", "experience", "rollback", 10)
                skill_rows = await index.search(connection, "scope-a", "skill", "matrix", 10)
                experience_hits = experience_search_hits(experience_rows, "rollback", 10, "scope-a")
                skill_hits = skill_search_hits(skill_rows, "matrix", 10)
                package_count = await connection.scalar(select(func.count()).select_from(SKILL_PACKAGES_TABLE))
            assert [hit.artifact_ref for hit in experience_hits.hits] == [
                ArtifactRef(
                    family="experience", artifact_id=experience.artifact_id, revision=replaced_experience.revision
                )
            ]
            assert [hit.artifact_ref for hit in skill_hits] == [
                ArtifactRef(family="skill", artifact_id=skill.artifact_id, revision=replaced_skill.revision)
            ]
            assert package_count == 2

    asyncio.run(scenario())


def test_family_projection_failure_rolls_back_source_and_artifact() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, _ = _services(profile, experience_index=_FailingExperienceIndex())

            with pytest.raises(RuntimeError, match="projection update failed"):
                await records.create_artifact(
                    "scope-a",
                    "experience",
                    ArtifactWrite(
                        content={
                            "situation": "A projection cannot be updated",
                            "action": "Abort the management write",
                            "outcome": "No partial state remains",
                            "lesson": "Derived state belongs to the transaction",
                        }
                    ),
                )

            async with profile.database.transaction() as connection:
                assert await connection.scalar(select(func.count()).select_from(SOURCES_TABLE)) == 0
                assert await connection.scalar(select(func.count()).select_from(ARTIFACTS_TABLE)) == 0
                assert await connection.scalar(select(func.count()).select_from(ARTIFACT_HEADS_TABLE)) == 0

    asyncio.run(scenario())


def test_legacy_memory_family_is_unsupported_for_generic_reads_and_tags() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            records, _, _ = _services(profile)
            for read in (
                records.get_artifact("scope", "memory", "memory"),
                records.get_artifact_revision("scope", "memory", "memory", 1),
                records.list_artifact_revisions("scope", "memory", "memory", limit=10, cursor=None),
                records.query_artifacts("scope", "memory", limit=10, cursor=None),
            ):
                with pytest.raises(BaseOperationNotSupportedError):
                    await read
        with pytest.raises(ValidationError):
            TagQuery.model_validate({"tags": ("shared",), "families": ("memory",)})
        with pytest.raises(ValidationError):
            ArtifactTagTarget.model_validate({"family": "memory", "artifact_id": "memory"})

    asyncio.run(scenario())
