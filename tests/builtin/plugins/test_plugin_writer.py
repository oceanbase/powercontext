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

"""Plugin writes commit with the consumption cursor, or not at all."""

import asyncio
import json
import os
from uuid import uuid4

import pytest
from sqlalchemy import select

from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.errors import RepositoryNotFoundError
from powercontext.builtin.persistence.tables import ARTIFACTS_TABLE
from powercontext.builtin.plugins.manifest import load_plugin
from powercontext.builtin.runtime.composition import open_builtin_contexts
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig, SQLiteConfig
from powercontext.builtin.runtime.errors import InvalidRuntimeRequestError
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.sources import ContentCapture
from tests.plugin_support import current, invoke, write_plugin

REPORTS = """
from powercontext.plugins import ArtifactWriter, GenerateRequest


class Reports:
    def __init__(self, ctx):
        self.fail = (ctx.plugin_dir / "fail").exists()

    async def generate(self, request: GenerateRequest, writer: ArtifactWriter) -> None:
        async with writer.transaction() as tx:
            for source in request.sources:
                text = source.projection["content"]
                ref = await tx.put(
                    writer.stable_id(source.ref.source_id), content={"text": text}, source_refs=[source.ref]
                )
                summary = await tx.get("summary")
                count = 0 if summary is None else summary.content["count"]
                await tx.put("summary", content={"count": count + 1}, source_refs=[source.ref])
                # A plugin-owned store would be written here, after the real revision is known.
                assert ref.ref.revision >= 1
            if self.fail:
                raise RuntimeError("model output rejected")


async def setup(ctx):
    return Reports(ctx)
"""


@pytest.fixture
def runtime(tmp_path):
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'plugin.db'}"))
    return config


async def _scope(contexts) -> str:
    draft = ScopeDraft(title="Plugins", summary="Plugins", idempotency_key=str(uuid4()))
    return (await contexts.scopes.create(draft)).scope_id


@pytest.mark.parametrize("shared", [False, True])
def test_incremental_plugin_counts_each_source_once_across_a_reply(tmp_path, runtime, shared):
    directory = write_plugin(tmp_path / "plugins", "reports", REPORTS)

    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            consumer = await _scope(contexts)
            origin = await _scope(contexts) if shared else consumer
            question = ContentCapture(source_id="Q", content="Ship on Friday?")
            reply = ContentCapture(
                source_id="R", content="Yes.", metadata={"context_ref": {"source_type": "content", "source_id": "Q"}}
            )
            for count, item in enumerate((question, reply), start=1):
                await contexts.records.capture_sources(origin, [item])
                if shared:
                    await contexts.source_sharing.subscribe(origin, [{"scope_id": consumer}], source_id=item.source_id)
                await invoke(contexts.database, directory, consumer)
                summary = await current(contexts.database, "reports", consumer, "summary")
                assert summary.content.content == {"count": count}

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["generate", "embed", "minimax-batch"])
def test_plugin_provider_retry_or_next_batch_does_not_resend_purged_evidence(tmp_path, runtime, operation):
    code = """
    from powercontext.plugins import ChatMessage

    class Report:
        def __init__(self, models):
            self.models = models

        async def generate(self, request, writer):
            text = request.sources[0].projection["content"]
            if OPERATION == "generate":
                await self.models.generate([ChatMessage(role="user", content=text)])
            else:
                await self.models.embed([text, text])

    async def setup(ctx):
        return Report(ctx.models)
    """
    directory = write_plugin(tmp_path / "plugins", "reports", code.replace("OPERATION", repr(operation)))

    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            origin, consumer = await _scope(contexts), await _scope(contexts)
            source = await contexts.records.create_source(origin, "content", "Friday delivery.")
            await contexts.source_sharing.subscribe(origin, [{"scope_id": consumer}], source_id=source.source_id)
            requests = []

            async def provider(reader, writer):
                headers = (await reader.readuntil(b"\r\n\r\n")).decode().splitlines()
                size = next(int(h.split(":")[1]) for h in headers if h.lower().startswith("content-length:"))
                requests.append(await reader.readexactly(size))
                if len(requests) == 1:
                    await contexts.source_sharing.purge(origin, "content", source.source_id)
                if operation == "minimax-batch":
                    body = b'{"vectors":[[1,0,0]]}'
                    writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
                else:
                    writer.write(b"HTTP/1.1 500 Retry\r\nRetry-After-Ms: 10\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                writer.close()

            async with await asyncio.start_server(provider, "127.0.0.1", 0) as server:
                endpoint = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
                inference = InferenceConfig.model_validate({
                    "generation_model": "openai-chat:test",
                    "generation_base_url": endpoint,
                    "embedding_model": "minimax:embo-01"
                    if operation == "minimax-batch"
                    else "openai:text-embedding-3-small",
                    "embedding_batch_size": 1,
                    "embedding_base_url": endpoint,
                    "embedding_profile_id": "test",
                    "embedding_dimension": 3,
                })
                with pytest.raises(InvalidRuntimeRequestError, match="no longer"):
                    await invoke(contexts.database, directory, consumer, inference=inference)
            assert len(requests) == 1 and b"Friday delivery." in requests[0]
            async with contexts.database.transaction() as connection:
                assert await SourceCursorRepository().load(connection, consumer, "plugin:reports") is None

    asyncio.run(scenario())


def test_writes_commit_with_cursor_and_failures_leave_both_unchanged(tmp_path, runtime):
    directory = write_plugin(tmp_path / "plugins", "reports", REPORTS)

    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            database = contexts.database
            scope = await _scope(contexts)
            first = await contexts.records.create_source(scope, "content", "Deploy to east")
            await contexts.records.create_source(scope, "content", "Rotate keys")

            (directory / "fail").touch()
            with pytest.raises(RuntimeError, match="model output rejected"):
                await invoke(database, directory, scope)
            async with database.transaction() as connection:
                assert await SourceCursorRepository().load(connection, scope, "plugin:reports") is None
            with pytest.raises(RepositoryNotFoundError):
                await current(database, "reports", scope, "summary")

            (directory / "fail").unlink()
            await invoke(database, directory, scope)
            summary = await current(database, "reports", scope, "summary")
            assert summary.content.content == {"count": 2}
            assert summary.revision == 2
            # Each revision records the plugin and code version that wrote it.
            manifest, _ = load_plugin(directory)
            async with database.transaction() as connection:
                metadata = await connection.scalar(
                    select(ARTIFACTS_TABLE.c.metadata).where(
                        ARTIFACTS_TABLE.c.scope_id == scope,
                        ARTIFACTS_TABLE.c.family == "reports",
                        ARTIFACTS_TABLE.c.artifact_id == "summary",
                        ARTIFACTS_TABLE.c.revision == 2,
                    )
                )
            assert metadata is not None
            assert json.loads(metadata) == {"plugin": "reports", "version": manifest.fingerprint}
            async with database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, scope, "plugin:reports")
            assert cursor is not None and cursor.cursor.sequence == 2

            # The committed window is never delivered again.
            await invoke(database, directory, scope)
            assert (await current(database, "reports", scope, "summary")).revision == 2
            assert first.source_id

    asyncio.run(scenario())


# Each Source carries a JSON list of writer operations, so one window drives one transaction.
LIFECYCLE = """
import json

from powercontext.plugins import ArtifactWriter, GenerateRequest


class Lifecycle:
    async def generate(self, request: GenerateRequest, writer: ArtifactWriter) -> None:
        results = {}
        async with writer.transaction() as tx:
            commands = [item for source in request.sources for item in json.loads(source.projection["content"])]
            for command in commands:
                op = command["op"]
                if op == "put":
                    await tx.put(command["id"], content={"text": command["text"]})
                elif op == "merge":
                    await tx.merge(command["inputs"], into=command["into"], content={"text": command["text"]})
                elif op == "undo":
                    await tx.undo_merge(command["id"])
                elif op == "lifecycle":
                    await tx.set_lifecycle(command["id"], command["state"])
                elif op == "revert":
                    await tx.revert(command["id"], to_revision=command["revision"])
                elif op == "tags":
                    await tx.set_tags(command["id"], command["tags"])
                elif op == "handle":
                    snapshot = await tx.get(command["id"])
                    await tx.bind_handle(command["key"], snapshot.ref)
                elif op == "find":
                    # Active Artifacts whose text contains the query, read inside the open transaction.
                    page = await tx.list(limit=200)
                    results[command["query"]] = [
                        item.ref.artifact_id for item in page.items if command["query"] in item.content.get("text", "")
                    ]
            if results:
                await tx.put("search-log", content={"results": results})


async def setup(ctx):
    return Lifecycle()
"""


def test_writer_covers_shared_lifecycle_merge_and_reads(tmp_path, runtime):
    directory = write_plugin(tmp_path / "plugins", "facts", LIFECYCLE)

    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            database = contexts.database
            scope = await _scope(contexts)

            async def run(database, scope, *commands):
                await contexts.records.create_source(scope, "content", json.dumps(commands))
                await invoke(database, directory, scope)

            await run(
                database,
                scope,
                {"op": "put", "id": "a", "text": "region east"},
                {"op": "put", "id": "b", "text": "region north"},
                {"op": "put", "id": "a", "text": "region east"},
                {"op": "find", "query": "region"},
            )
            log = await current(database, "facts", scope, "search-log")
            # Reads inside the transaction see writes not yet committed.
            assert sorted(log.content.content["results"]["region"]) == ["a", "b"]
            assert (await current(database, "facts", scope, "a")).revision == 1

            await run(
                database, scope, {"op": "merge", "inputs": ["a", "b"], "into": "c", "text": "region east and north"}
            )
            await run(
                database, scope, {"op": "merge", "inputs": ["a", "b"], "into": "c", "text": "region east and north"}
            )
            await run(database, scope, {"op": "find", "query": "region"})
            log = await current(database, "facts", scope, "search-log")
            assert log.content.content["results"]["region"] == ["c"]

            await run(database, scope, {"op": "undo", "id": "c"})
            await run(database, scope, {"op": "find", "query": "region"})
            log = await current(database, "facts", scope, "search-log")
            assert sorted(log.content.content["results"]["region"]) == ["a", "b"]
            assert (await current(database, "facts", scope, "a")).revision == 2

            await run(
                database,
                scope,
                {"op": "put", "id": "a", "text": "region west"},
                {"op": "revert", "id": "a", "revision": 1},
                {"op": "lifecycle", "id": "b", "state": "deprecated"},
                {"op": "tags", "id": "a", "tags": ["Ops", "region"]},
                {"op": "handle", "id": "a", "key": "primary-region"},
                {"op": "find", "query": "region"},
            )
            log = await current(database, "facts", scope, "search-log")
            assert log.content.content["results"]["region"] == ["a"]
            reverted = await current(database, "facts", scope, "a")
            assert reverted.revision == 4 and reverted.content.content == {"text": "region east"}

            await run(database, scope, {"op": "lifecycle", "id": "b", "state": "active"})
            await run(database, scope, {"op": "lifecycle", "id": "b", "state": "retired"})
            with pytest.raises(Exception, match="retired"):
                await run(database, scope, {"op": "lifecycle", "id": "b", "state": "active"})

    asyncio.run(scenario())


def _writer(database, scope: str, **options):
    from powercontext.builtin.persistence.sources import SourceRepository
    from powercontext.builtin.plugins.families import register_plugin_family
    from powercontext.builtin.plugins.writer import PluginArtifactWriter
    from powercontext.builtin.sources import BUILTIN_SOURCE_REGISTRY

    register_plugin_family("notes")
    return PluginArtifactWriter(
        database=database, scope_id=scope, family="notes", sources=SourceRepository(BUILTIN_SOURCE_REGISTRY), **options
    )


def test_a_write_decided_on_a_stale_read_conflicts_instead_of_overwriting(runtime):
    from powercontext.builtin.plugins.writer import UserChange
    from powercontext.errors import RevisionConflictError

    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            database = contexts.database
            scope = await _scope(contexts)
            async with _writer(database, scope).transaction() as tx:
                await tx.put("a", content={"text": "first"})

            stale = _writer(database, scope)
            assert (await stale.get("a")).ref.revision == 1
            async with _writer(database, scope, change=UserChange("update", "a")).transaction() as tx:
                await tx.put("a", content={"text": "user edit"}, expected_revision=1)

            with pytest.raises(RevisionConflictError):
                async with stale.transaction() as tx:
                    await tx.put("a", content={"text": "derived from first"})
            assert (await current(database, "notes", scope, "a")).content.content == {"text": "user edit"}

    asyncio.run(scenario())


@pytest.mark.parametrize("forget_after_inspection", [False, True], ids=["before-inspection", "after-inspection"])
def test_a_forget_committed_during_put_rejects_the_stale_write(short_tmp_path, monkeypatch, forget_after_inspection):
    if os.environ.get("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1":
        pytest.skip("real seekdb acceptance not enabled")
    pytest.importorskip("pylibseekdb")
    from powercontext.builtin.artifacts.merge_models import ArtifactMergeConflictError
    from powercontext.builtin.persistence.seekdb import SeekDBConfig, SeekDBProfile
    from powercontext.builtin.persistence.tables import BUILTIN_TABLES
    from powercontext.builtin.scope import ScopeApplication

    async def scenario():
        config = SeekDBConfig(path=short_tmp_path / "seekdb")
        async with SeekDBProfile.open(config, tables=BUILTIN_TABLES) as profile:
            database = profile.database
            scope = (
                await ScopeApplication(database).create(
                    ScopeDraft(title="Concurrent forget", summary="Plugins", idempotency_key="concurrent-forget")
                )
            ).scope_id
            async with _writer(database, scope).transaction() as tx:
                await tx.put("draft", content={"text": "original"})

            stale = _writer(database, scope)
            original = await stale.get("draft")
            assert original is not None and original.lifecycle_state == "active"
            inspect_change = stale.service.inspect_change

            async def inspect_around_forget(*args, **kwargs):
                # Schedule a real second connection's commit after put's preliminary check,
                # on either side of inspection. Both windows must reject stale content.
                plan = await inspect_change(*args, **kwargs) if forget_after_inspection else None
                async with _writer(database, scope).transaction() as other:
                    await other.set_lifecycle("draft", "deprecated")
                if plan is not None:
                    return plan
                return await inspect_change(*args, **kwargs)

            monkeypatch.setattr(stale.service, "inspect_change", inspect_around_forget)
            with pytest.raises(ArtifactMergeConflictError):
                async with stale.transaction() as tx:
                    await tx.put("draft", content={"text": "generated from the active draft"})

            stored = await _writer(database, scope).get("draft")
            assert stored is not None
            assert stored.lifecycle_state == "deprecated"
            assert stored.ref.revision == original.ref.revision == 1
            assert stored.content == original.content
            assert stored.governance_generation == original.governance_generation + 1

    asyncio.run(scenario())


def test_user_changes_complete_exactly_their_write_and_always_record_a_revision(runtime):
    from powercontext.builtin.plugins.writer import PluginContractError, UserChange

    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            database = contexts.database
            scope = await _scope(contexts)
            async with _writer(database, scope).transaction() as tx:
                await tx.put("a", content={"text": "same"})
                await tx.put("b", content={"text": "other"})

            with pytest.raises(PluginContractError):
                async with _writer(database, scope, change=UserChange("update", "a")).transaction():
                    pass
            with pytest.raises(PluginContractError):
                async with _writer(database, scope, change=UserChange("update", "a")).transaction() as tx:
                    await tx.put("b", content={"text": "not the target"})
            assert (await current(database, "notes", scope, "b")).revision == 1

            # Unchanged content from a user still appends a revision bound to its lineage-only Source.
            async with _writer(database, scope, change=UserChange("update", "a")).transaction() as tx:
                edited = await tx.put("a", content={"text": "same"}, expected_revision=1)
            assert edited.ref.revision == 2
            assert [ref.source_type for ref in edited.lineage.sources] == ["content"]

            # Background writes with unchanged content add nothing, as in Atomic Memory.
            async with _writer(database, scope).transaction() as tx:
                kept = await tx.put("a", content={"text": "same"})
            assert kept.ref.revision == 2

    asyncio.run(scenario())


def test_a_forget_that_lands_between_the_writers_check_and_its_inspection_conflicts(runtime):
    from powercontext.builtin.artifacts.merge_models import ArtifactMergeConflictError

    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            database = contexts.database
            scope = await _scope(contexts)
            async with _writer(database, scope).transaction() as tx:
                await tx.put("a", content={"text": "first"})

            stale = _writer(database, scope)
            observed = await stale.get("a")
            service = stale.service
            inspect = service.inspect_change

            async def forget_then_inspect(connection, scope_id, artifact_id, *args, **kwargs):
                # Stands in for another connection's forget, committed after put compared the governance
                # state and visible to this transaction's next read, as under READ COMMITTED.
                plan = await service.inspect_forget(
                    connection,
                    scope_id,
                    artifact_id,
                    None,
                    expected_revision=observed.ref.revision,
                    expected_state_version=observed.governance_generation,
                )
                await service.commit(connection, await service.prepare_change(plan), None)
                return await inspect(connection, scope_id, artifact_id, *args, **kwargs)

            service.inspect_change = forget_then_inspect
            with pytest.raises(ArtifactMergeConflictError):
                async with stale.transaction() as tx:
                    await tx.put("a", content={"text": "derived from the active draft"})
            record = await current(database, "notes", scope, "a")
            assert (record.revision, record.content.content) == (1, {"text": "first"})

    asyncio.run(scenario())


def test_lifecycle_changes_report_the_target_and_its_group(runtime):
    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            database = contexts.database
            scope = await _scope(contexts)
            async with _writer(database, scope).transaction() as tx:
                await tx.put("a", content={"text": "a"})
                await tx.put("b", content={"text": "b"})
                await tx.merge(("a", "b"), into="ab", content={"text": "a and b"})
            async with _writer(database, scope).transaction() as tx:
                restored = await tx.set_lifecycle("a", "active")
            assert restored.artifact.lifecycle_state == "active"
            assert {ref.artifact_id for ref in restored.restored} == {"b"}
            assert {ref.artifact_id for ref in restored.retired} == {"ab"}

    asyncio.run(scenario())


def test_revert_returns_the_target_snapshot_and_lifecycle_changes(runtime):
    from typing import get_type_hints

    from powercontext.plugins import ArtifactChange, ArtifactTransaction

    for method in (ArtifactTransaction.revert, ArtifactTransaction.set_lifecycle):
        assert get_type_hints(method)["return"] is ArtifactChange

    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            database = contexts.database
            scope = await _scope(contexts)
            writer = _writer(database, scope)
            async with writer.transaction() as tx:
                await tx.put("a", content={"text": "original"})
                await tx.put("a", content={"text": "edited"})
            async with _writer(database, scope).transaction() as tx:
                result = await tx.revert("a", to_revision=1)
                assert isinstance(result, ArtifactChange)
                assert result.artifact.ref.revision == 3
                assert result.artifact.content == {"text": "original"}
                assert result.restored == result.retired == ()
            assert await writer.get("a") == result.artifact

    asyncio.run(scenario())


def test_plugin_listing_applies_the_configured_query_limit(runtime) -> None:
    from powercontext.builtin.records import InvalidBaseAccessRequestError

    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            scope = await _scope(contexts)
            database = contexts.database
            async with _writer(database, scope, tag_query_limit=40).transaction() as tx:
                page = await tx.list(tags=[f"label-{index}" for index in range(40)])
                assert page.items == ()
            with pytest.raises(InvalidBaseAccessRequestError, match="40-label query limit"):
                async with _writer(database, scope, tag_query_limit=40).transaction() as tx:
                    await tx.list(tags=[f"label-{index}" for index in range(41)])
            with pytest.raises(InvalidBaseAccessRequestError, match="16-label query limit"):
                async with _writer(database, scope).transaction() as tx:
                    await tx.list(tags=[f"label-{index}" for index in range(17)])

    asyncio.run(scenario())


def test_plugin_listing_keeps_the_requested_page_size(runtime) -> None:
    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            scope = await _scope(contexts)
            database = contexts.database
            writer = _writer(database, scope)
            async with writer.transaction() as tx:
                for index in range(20):
                    artifact_id = f"tagged-{index:02d}"
                    await tx.put(artifact_id, content={"text": f"tagged {index}"})
                    await tx.set_tags(artifact_id, ["selected"])

            first = await writer.list(tags=["selected"], limit=1)
            assert len(first.items) == 1
            assert first.next_cursor is not None
            second = await writer.list(tags=["selected"], limit=1, cursor=first.next_cursor)
            assert len(second.items) == 1
            assert second.items[0].ref.artifact_id != first.items[0].ref.artifact_id

            page = await writer.list(tags=["selected"], limit=20)
            assert len(page.items) == 20
            assert page.next_cursor is None

    asyncio.run(scenario())


def test_active_content_projection_tracks_rolling_writes_and_lifecycle(runtime):
    from collections import Counter

    from sqlalchemy import event

    from powercontext.builtin.artifacts.merge_models import ArtifactMergeConflictError
    from powercontext.errors import RevisionConflictError

    async def scenario():
        async with open_builtin_contexts(runtime) as contexts:
            database = contexts.database
            scope = await _scope(contexts)
            other = await _scope(contexts)
            writer = _writer(database, scope)
            fields = {"integer_field": "count", "equals": 0, "string_field": "result"}
            scans = Counter()

            @event.listens_for(database.engine.sync_engine, "before_cursor_execute")
            def track_projection(conn, cursor, sql, params, context, many):
                if "json_extract" in sql and "pc_artifact_heads" in sql:
                    scans["active_revisions"] += 1

            async with _writer(database, other).transaction() as tx:
                await tx.put("foreign", content={"count": 0, "result": "outside"})
            async with _writer(database, scope).transaction() as tx:
                await tx.put("a", content={"count": 1, "result": "full"})
            assert await writer.active_content_values(**fields) == ()
            cold = scans["active_revisions"]
            assert await writer.active_content_values(**fields) == ()
            assert cold == 1 and scans["active_revisions"] == cold

            # An independent connection publishes after the candidate's complete audit.
            # Holding the reader's connection out of the pool forces a different writer.
            async with database.engine.connect(), _writer(database, scope).transaction() as tx:
                await tx.put("a", content={"count": 0, "result": "empty"})
            assert await writer.active_content_values(**fields) == (("a", "empty"),)
            async with _writer(database, scope).transaction() as tx:
                await tx.put("b", content={"count": 0, "result": "other"})
                await tx.put("boolean", content={"count": False, "result": "wrong type"})
            assert await writer.active_content_values(**fields, limit=1, after="a") == (("b", "other"),)
            async with _writer(database, scope).transaction() as tx:
                await tx.set_lifecycle("a", "deprecated")
            assert await writer.active_content_values(**fields) == (("b", "other"),)
            with pytest.raises(RuntimeError, match="abort"):
                async with _writer(database, scope).transaction() as tx:
                    await tx.put("b", content={"count": 2, "result": "pending"})
                    assert await tx.active_content_values(**fields) == ()
                    raise RuntimeError("abort")
            assert await writer.active_content_values(**fields) == (("b", "other"),)

            # Materialized and cached projections both pin optimistic write dependencies.
            for governance_only in (False, True):
                stale = _writer(database, scope)
                assert await stale.active_content_values(**fields) == (("b", "other"),)
                async with _writer(database, scope).transaction() as tx:
                    if governance_only:
                        await tx.set_lifecycle("b", "deprecated")
                        await tx.set_lifecycle("b", "active")
                    else:
                        await tx.put("b", content={"count": 0, "result": "other", "updated": True})
                with pytest.raises(ArtifactMergeConflictError if governance_only else RevisionConflictError):
                    async with stale.transaction() as tx:
                        await tx.put("b", content={"count": 1, "result": "stale"})

    asyncio.run(scenario())
