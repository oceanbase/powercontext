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
import os
import re
import sqlite3
from contextlib import AsyncExitStack

import pytest
from sqlalchemy import event, insert
from sqlalchemy.exc import IntegrityError

from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import BUILTIN_TABLES, SCOPES_TABLE
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.builtin.scope import (
    ScopeApplication,
    ScopeBindingKey,
    ScopeBindingNotFoundError,
    ScopeDraft,
    ScopeExternalReference,
    ScopeIdempotencyConflictError,
    ScopeMutation,
    ScopeNotFoundError,
    ScopeRelationshipError,
    ScopeSelection,
)
from powercontext.builtin.scope.repository import ScopeRepository


def test_scope_bootstrap_creates_one_ordinary_default() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            scopes = ScopeApplication(profile.database)

            first = await scopes.bootstrap_default()
            second = await scopes.bootstrap_default()

            assert first == second
            assert re.fullmatch(r"scp_[0-7][0-9a-hjkmnp-tv-z]{25}", first.scope_id)
            assert first.parent_scope_id is None
            assert first.context_references == ()
            assert await scopes.list() == (first,)

    asyncio.run(scenario())


def test_scope_creation_is_idempotent_but_not_ambiguous() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            scopes = ScopeApplication(profile.database)
            draft = ScopeDraft(title="Feature", summary="Implement search", idempotency_key="feature-search")

            assert await scopes.create(draft) == await scopes.create(draft)
            with pytest.raises(ScopeIdempotencyConflictError):
                await scopes.create(
                    ScopeDraft(title="Feature", summary="Different work", idempotency_key="feature-search")
                )

    asyncio.run(scenario())


def test_concurrent_scope_creation_returns_one_scope(tmp_path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}")
        async with SQLiteProfile.open(config, tables=BUILTIN_TABLES) as profile:
            scopes = tuple(ScopeApplication(profile.database) for _ in range(8))
            draft = ScopeDraft(title="Feature", summary="Concurrent creation", idempotency_key="concurrent")

            created = await asyncio.gather(*(application.create(draft) for application in scopes))

            assert len({scope.scope_id for scope in created}) == 1

    asyncio.run(scenario())


def test_concurrent_scope_creation_rejects_a_different_request(tmp_path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}")
        async with SQLiteProfile.open(config, tables=BUILTIN_TABLES) as profile:
            left = ScopeApplication(profile.database)
            right = ScopeApplication(profile.database)

            results = await asyncio.gather(
                left.create(ScopeDraft(title="Feature", summary="Left", idempotency_key="concurrent")),
                right.create(ScopeDraft(title="Feature", summary="Right", idempotency_key="concurrent")),
                return_exceptions=True,
            )

            assert sum(isinstance(result, ScopeIdempotencyConflictError) for result in results) == 1
            assert sum(not isinstance(result, BaseException) for result in results) == 1

    asyncio.run(scenario())


def test_scope_creation_does_not_hide_an_unrelated_integrity_error() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            scope_id = "scp_00000000000000000000000000"
            left = ScopeApplication(profile.database, id_factory=lambda: scope_id)
            right = ScopeApplication(profile.database, id_factory=lambda: scope_id)
            await left.create(ScopeDraft(title="Left", summary="Left", idempotency_key="left"))

            with pytest.raises(IntegrityError):
                await right.create(ScopeDraft(title="Right", summary="Right", idempotency_key="right"))

    asyncio.run(scenario())


@pytest.mark.parametrize("profile_count", (1, 8))
def test_concurrent_default_bootstrap_returns_one_scope(tmp_path, profile_count: int) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}")
        async with AsyncExitStack() as stack:
            profiles = [
                await stack.enter_async_context(SQLiteProfile.open(config, tables=BUILTIN_TABLES))
                for _ in range(profile_count)
            ]
            scopes = tuple(ScopeApplication(profiles[index % profile_count].database) for index in range(8))

            defaults = await asyncio.gather(*(application.bootstrap_default() for application in scopes))

            assert len({scope.scope_id for scope in defaults}) == 1
            assert await scopes[0].default_scope() == defaults[0]
            assert await scopes[0].list() == (defaults[0],)

    asyncio.run(scenario())


def test_concurrent_default_and_binding_writes_remain_valid(tmp_path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}")
        async with SQLiteProfile.open(config, tables=BUILTIN_TABLES) as profile:
            applications = tuple(ScopeApplication(profile.database) for _ in range(8))
            targets = []
            for index in range(len(applications)):
                targets.append(
                    await applications[0].create(
                        ScopeDraft(title=f"Target {index}", summary="Target", idempotency_key=f"target-{index}")
                    )
                )
            target_scopes = tuple(targets)
            key = ScopeBindingKey(integration="codex", kind="workspace", external_id="shared")

            defaults = await asyncio.gather(
                *(
                    application.set_default(target.scope_id)
                    for application, target in zip(applications, target_scopes, strict=True)
                )
            )
            bindings = await asyncio.gather(
                *(
                    application.bind(key, target.scope_id)
                    for application, target in zip(applications, target_scopes, strict=True)
                )
            )

            target_ids = {target.scope_id for target in target_scopes}
            persisted_default = await applications[0].default_scope()
            persisted_binding = await applications[0].binding(key)
            assert tuple(defaults) == target_scopes
            assert {binding.scope_id for binding in bindings} == target_ids
            assert persisted_default is not None
            assert persisted_default.scope_id in target_ids
            assert persisted_binding is not None
            assert persisted_binding.scope_id in target_ids

    asyncio.run(scenario())


def test_parent_organizes_without_sharing_and_cannot_form_a_cycle() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            scopes = ScopeApplication(profile.database)
            root = await scopes.create(ScopeDraft(title="Root", summary="Root result", idempotency_key="root"))
            child = await scopes.create(
                ScopeDraft(
                    title="Child",
                    summary="Independent result",
                    parent_scope_id=root.scope_id,
                    idempotency_key="child",
                )
            )

            assert child.context_references == ()
            with pytest.raises(ScopeRelationshipError, match="acyclic"):
                await scopes.update(
                    root.scope_id,
                    ScopeMutation(
                        expected_version=root.version,
                        title=root.title,
                        summary=root.summary,
                        parent_scope_id=child.scope_id,
                    ),
                )

    asyncio.run(scenario())


def test_concurrent_parent_updates_cannot_form_a_cycle(tmp_path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}")
        async with SQLiteProfile.open(config, tables=BUILTIN_TABLES) as profile:
            left_application = ScopeApplication(profile.database)
            right_application = ScopeApplication(profile.database)
            left = await left_application.create(ScopeDraft(title="Left", summary="Left", idempotency_key="left"))
            right = await left_application.create(ScopeDraft(title="Right", summary="Right", idempotency_key="right"))

            updates = await asyncio.gather(
                left_application.update(
                    left.scope_id,
                    ScopeMutation(
                        expected_version=left.version,
                        title=left.title,
                        summary=left.summary,
                        parent_scope_id=right.scope_id,
                    ),
                ),
                right_application.update(
                    right.scope_id,
                    ScopeMutation(
                        expected_version=right.version,
                        title=right.title,
                        summary=right.summary,
                        parent_scope_id=left.scope_id,
                    ),
                ),
                return_exceptions=True,
            )

            assert sum(isinstance(result, ScopeRelationshipError) for result in updates) == 1
            assert sum(not isinstance(result, BaseException) for result in updates) == 1
            persisted = {scope.scope_id: scope for scope in await left_application.list()}
            assert not (
                persisted[left.scope_id].parent_scope_id == right.scope_id
                and persisted[right.scope_id].parent_scope_id == left.scope_id
            )

    asyncio.run(scenario())


def test_context_reference_order_does_not_change_scope_creation() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            scopes = ScopeApplication(profile.database)
            shared = await scopes.create(ScopeDraft(title="Shared", summary="Shared facts", idempotency_key="shared"))
            middle = await scopes.create(
                ScopeDraft(
                    title="Middle",
                    summary="Direct reader",
                    context_references=(shared.scope_id,),
                    idempotency_key="middle",
                )
            )
            current = await scopes.create(
                ScopeDraft(
                    title="Current",
                    summary="Reads only Middle",
                    context_references=(middle.scope_id, shared.scope_id),
                    idempotency_key="current",
                )
            )

            assert current.context_references == tuple(sorted((middle.scope_id, shared.scope_id)))
            assert (
                await scopes.create(
                    ScopeDraft(
                        title="Current",
                        summary="Reads only Middle",
                        context_references=(shared.scope_id, middle.scope_id),
                        idempotency_key="current",
                    )
                )
                == current
            )

    asyncio.run(scenario())


def test_exact_scope_reads_refresh_values_and_keep_requested_id_sets_separate() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            scopes = ScopeApplication(profile.database)
            first = await scopes.create(ScopeDraft(title="First", summary="Shared", idempotency_key="first"))
            second = await scopes.create(
                ScopeDraft(
                    title="Second",
                    summary="Uses First",
                    context_references=(first.scope_id,),
                    idempotency_key="second",
                )
            )

            assert await scopes.list(scope_ids=(first.scope_id,)) == (first,)
            assert await scopes.list(scope_ids=(second.scope_id,)) == (second,)
            assert set(await scopes.list(scope_ids=(second.scope_id, first.scope_id))) == {first, second}
            assert await scopes.list(scope_ids=()) == ()

            changed = await scopes.update(
                second.scope_id,
                ScopeMutation(expected_version=second.version, title="Changed", summary="New summary"),
            )
            assert changed.context_references == ()
            assert await scopes.get(second.scope_id) == changed
            assert await scopes.list(scope_ids=(first.scope_id,)) == (first,)
            assert set(await scopes.list(scope_ids=(first.scope_id, second.scope_id))) == {first, changed}
            concurrent = await asyncio.gather(
                *(scopes.get(scope.scope_id) for scope in (first, changed, changed, first))
            )
            assert concurrent == [first, changed, changed, first]

    asyncio.run(scenario())


def test_exact_selection_is_a_canonical_set() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            scopes = ScopeApplication(profile.database)
            left = await scopes.create(ScopeDraft(title="Left", summary="Left", idempotency_key="left"))
            right = await scopes.create(ScopeDraft(title="Right", summary="Right", idempotency_key="right"))

            first = ScopeSelection(mode="exact", scope_ids=(left.scope_id, right.scope_id))
            second = ScopeSelection(mode="exact", scope_ids=(right.scope_id, left.scope_id))

            assert first == second
            assert await scopes.resolve_selection(first) == await scopes.resolve_selection(second)

    asyncio.run(scenario())


def test_subtree_selection_loads_only_matching_descendants_in_breadth_first_order(scope_storage) -> None:
    # Adapted from the reference change in oceanbase/powercontext#3122.
    class CountingRepository(ScopeRepository):
        def __init__(self) -> None:
            self.loaded: list[str] = []

        async def _load(self, connection, statement, parameters=None, /):
            descriptors = await super()._load(connection, statement, parameters)
            self.loaded.extend(scope.scope_id for scope in descriptors)
            return descriptors

    async def scenario() -> None:
        async with scope_storage as profile:
            repository = CountingRepository()
            identifiers = iter(
                f"scp_{index:026d}"
                for index in (
                    1,
                    3,
                    2,
                    5,
                    10,
                    *(range(100, 130)),
                )
            )
            scopes = ScopeApplication(
                profile.database,
                repository=repository,
                id_factory=lambda: next(identifiers),
            )
            root = await scopes.create(ScopeDraft(title="Root", summary="Root", idempotency_key="root"))
            first = await scopes.create(
                ScopeDraft(title="First", summary="First child", parent_scope_id=root.scope_id, idempotency_key="first")
            )
            second = await scopes.create(
                ScopeDraft(
                    title="Second", summary="Second child", parent_scope_id=root.scope_id, idempotency_key="second"
                )
            )
            first_leaf = await scopes.create(
                ScopeDraft(
                    title="First leaf",
                    summary="First descendant",
                    parent_scope_id=first.scope_id,
                    context_references=(root.scope_id,),
                    external_references=(ScopeExternalReference(kind="ticket", value="OPS-1"),),
                    processing_enabled=False,
                    idempotency_key="first-leaf",
                )
            )
            second_leaf = await scopes.create(
                ScopeDraft(
                    title="Second leaf",
                    summary="Second descendant",
                    parent_scope_id=second.scope_id,
                    idempotency_key="second-leaf",
                )
            )
            for index in range(100, 130):
                await scopes.create(
                    ScopeDraft(title=f"Unrelated {index}", summary="Unrelated", idempotency_key=f"unrelated-{index}")
                )

            # The second child precedes the first, but its descendant has a
            # larger identity: breadth-first order keeps parent order instead
            # of sorting every depth level by identity.
            expected = (root, second, first, second_leaf, first_leaf)
            repository.loaded.clear()

            resolved = await scopes.resolve_selection(ScopeSelection(mode="subtree", root_scope_id=root.scope_id))

            assert tuple(scope.scope_id for scope in resolved) == tuple(scope.scope_id for scope in expected)
            assert [scope.processing_enabled for scope in resolved] == [True, True, True, True, False]
            assert resolved[-1].context_references == (root.scope_id,)
            assert resolved[-1].external_references == (ScopeExternalReference(kind="ticket", value="OPS-1"),)
            assert sorted(repository.loaded) == sorted(scope.scope_id for scope in expected)

            repository.loaded.clear()
            with pytest.raises(ScopeNotFoundError):
                await scopes.resolve_selection(ScopeSelection(mode="subtree", root_scope_id="scp_missing"))
            assert repository.loaded == []

    asyncio.run(scenario())


@pytest.fixture(params=["sqlite", "seekdb"])
def scope_storage(request, tmp_path):
    if request.param == "sqlite":
        return SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES)
    if os.environ.get("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1":
        pytest.skip("real seekdb acceptance not enabled")
    pytest.importorskip("pylibseekdb")
    from powercontext.builtin.persistence.seekdb import SeekDBConfig, SeekDBProfile

    return SeekDBProfile.open(SeekDBConfig(path=tmp_path / "seekdb"), tables=BUILTIN_TABLES)


def test_deep_subtree_does_not_repeat_parent_table_reads(scope_storage) -> None:
    async def scenario() -> None:
        chain = tuple(f"scp_{index:026d}" for index in range(128))
        async with scope_storage as profile:
            async with profile.database.transaction() as connection:
                await connection.execute(
                    insert(SCOPES_TABLE),
                    [
                        {
                            "scope_id": scope_id,
                            "parent_scope_id": chain[index - 1] if index else None,
                            "title": scope_id,
                            "summary": "",
                            "scope_id_search": scope_id,
                            "title_search": scope_id,
                            "summary_search": "",
                            "version": 1,
                        }
                        for index, scope_id in enumerate(chain)
                    ],
                )
            reads = 0

            def count_scope_reads(_connection, _cursor, statement, _params, _context, _executemany):
                nonlocal reads
                if "FROM PC_SCOPES" in statement.upper():
                    reads += 1

            event.listen(profile.database.engine.sync_engine, "before_cursor_execute", count_scope_reads)
            scopes = await ScopeApplication(profile.database).resolve_selection(
                ScopeSelection(mode="subtree", root_scope_id=chain[0])
            )
            assert tuple(scope.scope_id for scope in scopes) == chain
            # Allow several statements for setup and projection; the read budget must not grow with depth.
            assert reads <= 8

    asyncio.run(scenario())


def test_binding_resolution_uses_explicit_durable_then_default_precedence() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            scopes = ScopeApplication(profile.database)
            default = await scopes.bootstrap_default()
            durable = await scopes.create(
                ScopeDraft(title="Durable", summary="Durable binding", idempotency_key="durable")
            )
            explicit = await scopes.create(
                ScopeDraft(title="Explicit", summary="Explicit binding", idempotency_key="explicit")
            )
            missing_key = ScopeBindingKey(integration="codex", kind="session", external_id="missing")
            durable_key = ScopeBindingKey(integration="codex", kind="workspace", external_id="workspace")
            await scopes.bind(durable_key, durable.scope_id)

            assert (
                await scopes.resolve_binding(
                    explicit_scope_id=explicit.scope_id,
                    binding_keys=(durable_key,),
                )
                == explicit
            )
            assert await scopes.resolve_binding(binding_keys=(missing_key, durable_key)) == durable
            assert await scopes.resolve_binding(binding_keys=(missing_key,)) == default

            await scopes.clear_binding(durable_key)
            assert await scopes.resolve_binding(binding_keys=(durable_key,)) == default

    asyncio.run(scenario())


def test_binding_resolution_fails_without_any_binding() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            scopes = ScopeApplication(profile.database)

            with pytest.raises(ScopeBindingNotFoundError):
                await scopes.resolve_binding()

    asyncio.run(scenario())


def test_scopes_listed_by_external_reference_match_kind_and_value_exactly(scope_storage) -> None:
    async def scenario() -> None:
        # SeekDB compares string columns without regard to case or accents by default.
        async with scope_storage as profile:
            scopes = ScopeApplication(profile.database)

            def draft(key: str, *references: tuple[str, str]) -> ScopeDraft:
                return ScopeDraft(
                    title=key,
                    summary="Referenced",
                    idempotency_key=key,
                    external_references=tuple(
                        ScopeExternalReference(kind=kind, value=value) for kind, value in references
                    ),
                )

            owned = await scopes.create(draft("owned", ("plugin", "rooms"), ("ticket", "OPS-1")))
            await scopes.create(draft("prefix", ("plugin", "rooms-archive")))
            await scopes.create(draft("other-case", ("plugin", "ROOMS")))
            await scopes.create(draft("accented", ("plugin", "róoms")))
            await scopes.create(draft("other-kind", ("ticket", "rooms")))
            await scopes.create(draft("plain"))

            reference = ScopeExternalReference(kind="plugin", value="rooms")
            assert await scopes.list(external_reference=reference) == (owned,)
            assert await scopes.list(external_reference=ScopeExternalReference(kind="plugin", value="none")) == ()

    asyncio.run(scenario())


def test_context_scope_reads_batch_within_sqlite_variable_limit(monkeypatch) -> None:
    connect = sqlite3.connect
    reads = 0

    def count_reads(sql):
        nonlocal reads
        if sql.startswith(("SELECT", "WITH")):
            reads += 1

    def limited_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        connection.set_trace_callback(count_reads)
        return connection

    monkeypatch.setattr(sqlite3, "connect", limited_connect)

    async def scenario() -> None:
        nonlocal reads
        scope_ids = tuple(f"scp_{index:026d}" for index in range(1001))
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as contexts:
            async with contexts.database.transaction() as connection:
                await connection.execute(
                    insert(SCOPES_TABLE),
                    [
                        {
                            "scope_id": scope_id,
                            "title": scope_id,
                            "summary": "",
                            "scope_id_search": scope_id,
                            "title_search": scope_id,
                            "summary_search": "",
                            "version": 1,
                        }
                        for scope_id in scope_ids
                    ],
                )
            for scope_id in scope_ids[::500]:
                await contexts.records.create_artifact(
                    scope_id, "profile", ArtifactWrite(content={"content": scope_id})
                )

            for size, budget in ((500, 1), (1000, 2), (1001, 3)):
                selected = scope_ids[:size]
                requested = selected[::-1]
                reads = 0
                descriptors = await contexts.scopes.list(scope_ids=requested)
                assert tuple(item.scope_id for item in descriptors) == selected
                assert reads == budget

                reads = 0
                profiles = await contexts.profiles.context_profiles(requested)
                assert {key: profile.content.content for key, profile in profiles.items()} == {
                    key: key + "\n" for key in selected[::500]
                }
                assert reads == budget

    asyncio.run(scenario())
