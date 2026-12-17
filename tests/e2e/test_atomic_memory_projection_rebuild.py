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
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import cast

import aiosqlite
import pytest
from sqlalchemy import select, text

from powercontext.builtin.artifacts.atomic_memory import AtomicMemoryContent
from powercontext.builtin.artifacts.atomic_memory.errors import AtomicMemoryRelationError
from powercontext.builtin.persistence.atomic_memory_index import AtomicMemoryIndexError, load_verification_tags
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.migrations.atomic_memory_v1 import AtomicMemoryMigrationError
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.sqlite.atomic_memory_index import SQLiteAtomicMemoryIndex
from powercontext.builtin.persistence.tables import ARTIFACT_HEADS_TABLE, ARTIFACTS_TABLE
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.builtin.runtime.atomic_memory_rebuild import (
    rebuild_atomic_memory_projection,
    verify_atomic_memory_current,
)
from powercontext.builtin.sources import CONTENT_SOURCE_DEFINITION
from powercontext.builtin.tags import ArtifactTagTarget
from powercontext.sources import SourceDefinitionRegistry
from powercontext.sources.evidence import MemoryEvidenceDeclaration
from tests.e2e.atomic_memory_migration_backend import MigrationBackend
from tests.e2e.atomic_memory_migration_fixture import SCOPE, _atomic, _seed_and_migrate
from tests.legacy_memory import add_legacy_citation_columns


def test_verification_tag_page_preserves_sparse_scoped_identities(migration_backend: MigrationBackend) -> None:
    async def scenario() -> None:
        async with open_builtin_contexts(BuiltinConfig(database=migration_backend.config)) as contexts:
            service = contexts.atomic_memory.service
            for scope, artifact_id, labels in (
                ("left", "a", ("zulu", "alpha")),
                ("left", "b", ("excluded",)),
                ("left", "c", ()),
                ("middle", "a", ("shared",)),
                ("right", "a", ("other",)),
                ("right", "b", ("beta",)),
            ):
                async with contexts.database.transaction() as connection:
                    plan = await service.inspect_change(
                        connection,
                        scope,
                        artifact_id,
                        AtomicMemoryContent(kind="fact", text=f"{scope} {artifact_id}"),
                        None,
                    )
                prepared = await service.prepare_change(plan)
                async with contexts.database.transaction() as connection:
                    await service.commit(connection, prepared, None)
                if labels:
                    target = ArtifactTagTarget(family="atomic-memory", artifact_id=artifact_id)
                    empty = await contexts.records.get_tags(scope, target)
                    await contexts.records.replace_tags(scope, target, labels, expected_etag=empty.etag)

            # Only the right Scope requests b, which lies inside the left Scope's range.
            page = [("left", "c"), ("right", "b"), ("left", "a"), ("right", "a"), ("middle", "a")]
            async with contexts.database.transaction() as connection:
                assert await load_verification_tags(connection, page) == {
                    ("left", "a"): ("alpha", "zulu"),
                    ("left", "c"): (),
                    ("middle", "a"): ("shared",),
                    ("right", "a"): ("other",),
                    ("right", "b"): ("beta",),
                }
                if not isinstance(migration_backend.config, SQLiteConfig):
                    # A maximum-size page with one identity per Scope must fit native query memory.
                    wide = [("left", "a"), *((f"mid-{n}", "a") for n in range(998)), ("right", "b")]
                    expected: dict[tuple[str, str], tuple[str, ...]] = dict.fromkeys(wide, ())
                    expected["left", "a"] = ("alpha", "zulu")
                    expected["right", "b"] = ("beta",)
                    assert await load_verification_tags(connection, wide) == expected

    asyncio.run(scenario())


def test_projection_verification_checks_every_page_with_sqlite_variable_limit(tmp_path: Path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'bounded-verification.db'}")

    async def scenario() -> None:
        async with open_builtin_contexts(BuiltinConfig(database=config)) as contexts:
            service = contexts.atomic_memory.service
            for number in range(501):
                async with contexts.database.transaction() as connection:
                    plan = await service.inspect_change(
                        connection,
                        SCOPE,
                        f"memory-{number:04d}",
                        AtomicMemoryContent(kind="fact", text=f"Retained fact {number}."),
                        None,
                    )
                prepared = await service.prepare_change(plan)
                async with contexts.database.transaction() as connection:
                    await service.commit(connection, prepared, None)
            async with contexts.database.transaction() as connection:
                driver = cast(aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection)
                previous_limit = await driver._execute(driver._conn.setlimit, sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
                try:
                    report = await verify_atomic_memory_current(
                        connection, SQLiteAtomicMemoryIndex(), batch_size=1000, require_evidence_projection=True
                    )
                    assert report.ready and report.counts["active_rows"] == 501
                    assert report.counts["historical_revisions"] == 501
                    await connection.execute(
                        text("DELETE FROM pc_atomic_memory_current WHERE scope_id = :scope AND artifact_id = :id"),
                        {"scope": SCOPE, "id": "memory-0500"},
                    )
                    report = await verify_atomic_memory_current(connection, SQLiteAtomicMemoryIndex(), batch_size=1000)
                    assert not report.ready and report.counts["active_rows"] == 501
                    assert report.errors == (f"{SCOPE}/memory-0500: active projection is missing",)
                finally:
                    await driver._execute(driver._conn.setlimit, sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous_limit)

    asyncio.run(scenario())


@pytest.mark.parametrize("retention", ["complete", "archive_only", "entries_only", "removed", "unreadable"])
def test_rebuild_uses_current_authority_independently_of_legacy_retention(tmp_path: Path, retention: str) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'projection.db'}")
    strong_registry = SourceDefinitionRegistry((
        replace(
            CONTENT_SOURCE_DEFINITION,
            memory_evidence=MemoryEvidenceDeclaration(authority="system_attested", verification="verified"),
        ),
    ))

    async def scenario() -> None:
        await _seed_and_migrate(config)
        async with open_builtin_contexts(BuiltinConfig(database=config)) as contexts:
            memory = contexts.atomic_memory.for_scope(SCOPE)
            current = await memory.get(_atomic("alpha", 2).artifact_id)
            historical = await memory.get(_atomic("alpha", 1).artifact_id, revision=1)
            annotation = await memory.evidence(historical.ref.artifact_id, revision=1)
            assert all(source.declaration == MemoryEvidenceDeclaration() for source in annotation.sources)
        async with SQLiteProfile.open(config, tables=()) as profile:
            async with profile.database.transaction() as connection:
                if retention in {"entries_only", "removed"}:
                    await connection.execute(text("DROP TABLE pc_memory_artifact_archive"))
                if retention in {"archive_only", "removed"}:
                    await connection.execute(text("DROP TABLE pc_memory_entry_heads"))
                    await connection.execute(text("DROP TABLE pc_memory_entry_versions"))
                if retention == "unreadable":
                    await connection.execute(
                        text("UPDATE pc_memory_artifact_archive SET metadata = :bad"), {"bad": b"invalid"}
                    )
                    await connection.execute(
                        text("UPDATE pc_memory_entry_versions SET source_refs = :bad"), {"bad": b"invalid"}
                    )
                await connection.execute(text("DELETE FROM pc_atomic_memory_current"))
            report = await rebuild_atomic_memory_projection(
                profile.database, SQLiteAtomicMemoryIndex(), maintenance_confirmed=True
            )
            assert report.ready, report.errors
            assert report.counts["rebuilt_rows"] == 2
            assert report.counts["historical_revisions"] == 3
            assert report.counts["neutral_sources"] == 4
        async with open_builtin_contexts(BuiltinConfig(database=config), source_registry=strong_registry) as contexts:
            memory = contexts.atomic_memory.for_scope(SCOPE)
            assert await memory.get(current.ref.artifact_id) == current
            assert await memory.get(historical.ref.artifact_id, revision=1) == historical
            assert await memory.evidence(historical.ref.artifact_id, revision=1) == annotation
            result = await memory.search("Tasks A and C", mode="text")
            assert current.ref in tuple(hit.hit.artifact_ref for hit in result.hits)

    asyncio.run(scenario())


@pytest.mark.parametrize("residual", ["collection", "citations", "foreign_key"])
def test_public_migration_residual_blocks_startup_and_rebuild(tmp_path: Path, residual: str) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'residual.db'}")

    async def scenario() -> None:
        await _seed_and_migrate(config)
        async with SQLiteProfile.open(config, tables=()) as profile:
            async with profile.database.transaction() as connection:
                if residual == "collection":
                    await connection.execute(
                        text(
                            "INSERT INTO pc_artifacts (scope_id, family, artifact_id, revision, content) "
                            "VALUES (:scope, 'memory', 'unmigrated', 1, :content)"
                        ),
                        {"scope": SCOPE, "content": b"{}"},
                    )
                elif residual == "citations":
                    await add_legacy_citation_columns(connection)
                else:
                    await connection.execute(text("DROP TABLE pc_memory_entry_heads"))
                    await connection.execute(
                        text(
                            "CREATE TABLE pc_memory_entry_heads (scope_id TEXT, family TEXT, memory_artifact_id TEXT, "
                            "head_revision INTEGER, FOREIGN KEY (scope_id, family, memory_artifact_id, head_revision) "
                            "REFERENCES pc_artifacts (scope_id, family, artifact_id, revision))"
                        )
                    )
                before = (await connection.execute(select(ARTIFACT_HEADS_TABLE))).all()
            with pytest.raises(AtomicMemoryIndexError, match="migration is not ready"):
                await rebuild_atomic_memory_projection(
                    profile.database, SQLiteAtomicMemoryIndex(), maintenance_confirmed=True
                )
            async with profile.database.transaction() as connection:
                assert (await connection.execute(select(ARTIFACT_HEADS_TABLE))).all() == before
        with pytest.raises(AtomicMemoryMigrationError):
            async with open_builtin_contexts(BuiltinConfig(database=config)):
                pytest.fail("Public migration residuals must prevent startup")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "corruption",
    ["missing_head", "orphan_history", "head_behind", "content"],
)
def test_rebuild_rejects_damaged_current_authority_without_legacy_history(tmp_path: Path, corruption: str) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'authority.db'}")

    async def scenario() -> None:
        await _seed_and_migrate(config)
        async with SQLiteProfile.open(config, tables=()) as profile:
            async with profile.database.transaction() as connection:
                await connection.execute(text("DROP TABLE pc_memory_artifact_archive"))
                await connection.execute(text("DROP TABLE pc_memory_entry_heads"))
                await connection.execute(text("DROP TABLE pc_memory_entry_versions"))
                identity = {"scope": SCOPE, "id": _atomic("alpha", 2).artifact_id}
                if corruption in {"missing_head", "orphan_history"}:
                    if corruption == "orphan_history":
                        await connection.execute(
                            text("DELETE FROM pc_atomic_memory_current WHERE scope_id = :scope AND artifact_id = :id"),
                            identity,
                        )
                    statement = "DELETE FROM pc_artifact_heads WHERE scope_id = :scope AND family = 'atomic-memory' AND artifact_id = :id"
                elif corruption == "head_behind":
                    statement = "UPDATE pc_artifact_heads SET revision = 1 WHERE scope_id = :scope AND family = 'atomic-memory' AND artifact_id = :id"
                else:
                    statement = "UPDATE pc_artifacts SET content = :bad WHERE scope_id = :scope AND family = 'atomic-memory' AND artifact_id = :id AND revision = 2"
                    identity["bad"] = b"{}"
                await connection.execute(text(statement), identity)
                before = (await connection.execute(select(ARTIFACTS_TABLE))).all()
            expected = {
                "missing_head": "history has no head",
                "orphan_history": "history has no head",
                "head_behind": "head does not select its latest revision",
                "content": "invalid stored artifact payload",
            }
            with pytest.raises(
                (AtomicMemoryIndexError, AtomicMemoryRelationError, PersistenceError), match=expected[corruption]
            ):
                await rebuild_atomic_memory_projection(
                    profile.database, SQLiteAtomicMemoryIndex(), maintenance_confirmed=True
                )
            async with profile.database.transaction() as connection:
                assert (await connection.execute(select(ARTIFACTS_TABLE))).all() == before

    asyncio.run(scenario())
