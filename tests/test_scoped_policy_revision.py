# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import event
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.util import await_only

from powercontext.builtin.authz import (
    AccessAction,
    AccessAuditContext,
    AccessConflictError,
    AccessDeniedError,
    AccessInvalidRequestError,
    AccessResourceType,
    AccessRole,
    AccessUnavailableError,
    AuditSearchRequest,
    BindingSearchRequest,
    CreateBinding,
    PrincipalRef,
    ReplaceBinding,
    ResourceRef,
)
from powercontext.builtin.authz.composition import open_builtin_access_control, open_casbin_access_control
from powercontext.builtin.authz.repository import ACCESS_TABLES, RelationalAccessRepository
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from powercontext.builtin.persistence.oceanbase.profile import _register_official_dialect
from powercontext.builtin.persistence.seekdb import SeekDBConfig
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile

ADMIN = PrincipalRef(type="service", id="admin")
ALICE = PrincipalRef(type="user", id="alice")
BOB = PrincipalRef(type="user", id="bob")
AUDIT = AccessAuditContext(transport="http", operation="test")
A, B = ResourceRef.scope("a"), ResourceRef.scope("b")

pytestmark = pytest.mark.parametrize("open_access", [open_builtin_access_control, open_casbin_access_control])


@pytest.mark.parametrize("mutation", ["revoke", "replace"])
def test_prefetch_tracks_the_checked_scopes_and_inherited_server_authority(tmp_path: Path, open_access, mutation):
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'policy.db'}")
        async with (
            open_access(config, bootstrap_administrators=(ADMIN,)) as service,
            SQLiteProfile.open(config, tables=ACCESS_TABLES) as reader,
        ):
            grant = await service.create_binding(
                ADMIN, CreateBinding(ALICE, A, AccessRole.SCOPE_VIEWER, "read-a"), context=AUDIT
            )
            await service.create_binding(ADMIN, CreateBinding(BOB, B, AccessRole.SCOPE_VIEWER, "read-b"), context=AUDIT)
            before_b = await service.check(ALICE, AccessAction.SCOPE_READ, B, context=AUDIT)

            async def prefetched(scope, action, resources, *, observed_revision=None):
                async with reader.database.transaction(consistent_snapshot=True) as connection:
                    bound = service.with_connection(connection)
                    async with bound.prefetch_point_decisions(
                        connection, ALICE, resources, context=AUDIT, observed_revision=observed_revision
                    ) as ready:
                        if observed_revision is None and len(resources) == 1:
                            assert ready
                        return await bound.check(ALICE, action, scope, context=AUDIT)

            async with service.point_decision_batch(ALICE, context=AUDIT):
                # A and B each have one change. After one more mutation, A alone has the old A+B count.
                first = await prefetched(A, AccessAction.SCOPE_READ, (A, B))
                assert first.allowed
                if mutation == "replace":
                    await service.replace_binding(
                        ADMIN, ReplaceBinding(grant.binding_id, grant.version, BOB, "replace-a"), context=AUDIT
                    )
                    await service.require(BOB, AccessAction.SCOPE_READ, A, context=AUDIT)
                else:
                    await service.revoke_binding(
                        ADMIN,
                        grant.binding_id,
                        expected_version=grant.version,
                        idempotency_key="revoke-a",
                        context=AUDIT,
                    )
                current = await service.check(ALICE, AccessAction.SCOPE_READ, A, context=AUDIT)
                assert not current.allowed and current.policy_revision is not None
                assert first.policy_revision != current.policy_revision
                # Recheck a model input with the new observation before refreshing the batch normally.
                observed = await prefetched(A, AccessAction.SCOPE_READ, (A,), observed_revision=current.policy_revision)
                assert not observed.allowed
                assert not (await prefetched(A, AccessAction.SCOPE_READ, (A,))).allowed
                after_b = await prefetched(B, AccessAction.SCOPE_READ, (B,))
                assert not after_b.allowed
                assert not (await prefetched(B, AccessAction.SCOPE_ADMIN, (B,))).allowed
                server = await service.create_binding(
                    ADMIN, CreateBinding(ALICE, ResourceRef.server(), AccessRole.SERVER_ADMIN, "admin"), context=AUDIT
                )
                assert (await prefetched(B, AccessAction.SCOPE_ADMIN, (B,))).allowed
                await service.revoke_binding(
                    ADMIN,
                    server.binding_id,
                    expected_version=server.version,
                    idempotency_key="revoke-admin",
                    context=AUDIT,
                )
                assert not (await prefetched(B, AccessAction.SCOPE_ADMIN, (B,))).allowed
                assert before_b.policy_revision is not None and after_b.policy_revision == before_b.policy_revision

    asyncio.run(scenario())


def test_cross_scope_owners_invalidate_resource_discovery(open_access):
    async def scenario():
        async with open_access(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            repository = service.relationships
            assert isinstance(repository, RelationalAccessRepository)
            start = int(await repository.policy_revision())
            owners = (
                (ResourceRef.artifact("b", family="skill", artifact_id="same"), "owner-b"),
                (ResourceRef.artifact("a", family="skill", artifact_id="same"), "owner-a"),
            )
            created = await service.establish_artifact_owners(owners, ALICE, context=AUDIT)
            assert tuple(item.resource for item in created) == tuple(resource for resource, _ in owners)
            assert int(await repository.policy_revision()) == start + 2
            assert await service.establish_artifact_owners(owners, ALICE, context=AUDIT) == created
            assert int(await repository.policy_revision()) == start + 2

            async def discover(cursor=None):
                return await service.list_resources(
                    ALICE,
                    action=AccessAction.ARTIFACT_READ,
                    resource_type=AccessResourceType.ARTIFACT,
                    family="skill",
                    cursor=cursor,
                    limit=1,
                    context=AUDIT,
                )

            page = await discover()
            assert page.total == 2 and page.next_cursor
            owned = owners[0][0]
            before = await service.require(ALICE, AccessAction.ARTIFACT_READ, owned, context=AUDIT)
            await service.establish_artifact_owner(
                ResourceRef.artifact("c", family="skill", artifact_id="same"),
                ALICE,
                idempotency_key="owner-c",
                context=AUDIT,
            )
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await discover(page.next_cursor)
            assert (await discover()).total == 3
            after = await service.require(ALICE, AccessAction.ARTIFACT_READ, owned, context=AUDIT)
            assert before.policy_revision is not None and after.policy_revision == before.policy_revision

    asyncio.run(scenario())


@pytest.mark.parametrize("listing", ["bindings", "audit"])
def test_server_pages_follow_server_authority_across_scope_writes(open_access, listing):
    async def scenario():
        async with open_access(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            server = ResourceRef.server()
            grant = await service.create_binding(
                ADMIN, CreateBinding(ALICE, server, AccessRole.SERVER_ADMIN, "alice-admin"), context=AUDIT
            )
            await service.create_binding(ADMIN, CreateBinding(BOB, A, AccessRole.SCOPE_VIEWER, "view-a"), context=AUDIT)

            async def page(cursor=None, actor=ALICE):
                if listing == "bindings":
                    query = BindingSearchRequest(management_resource=server, cursor=cursor, limit=1)
                    return await service.list_bindings(actor, query, context=AUDIT)
                audit = AuditSearchRequest(resource=server, cursor=cursor, limit=1)
                return await service.list_audit(actor, audit, context=AUDIT)

            first = await page()
            assert first.next_cursor
            await service.create_binding(ADMIN, CreateBinding(BOB, B, AccessRole.SCOPE_VIEWER, "view-b"), context=AUDIT)
            await service.establish_artifact_owner(
                ResourceRef.artifact("a", family="skill", artifact_id="new"),
                BOB,
                idempotency_key="owner",
                context=AUDIT,
            )
            second = await page(first.next_cursor)
            assert second.items and second.items != first.items
            with pytest.raises(AccessInvalidRequestError):
                await page(first.next_cursor, actor=ADMIN)

            await service.create_binding(
                ADMIN, CreateBinding(BOB, server, AccessRole.SERVER_ADMIN, "bob-admin"), context=AUDIT
            )
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await page(first.next_cursor)
            fresh = await page()
            assert fresh.next_cursor
            await service.revoke_binding(
                ADMIN,
                grant.binding_id,
                expected_version=grant.version,
                idempotency_key="revoke-alice-admin",
                context=AUDIT,
            )
            with pytest.raises(AccessDeniedError):
                await page(fresh.next_cursor)

    asyncio.run(scenario())


def test_scope_pages_ignore_unrelated_writes_but_expire_after_local_or_server_changes(open_access):
    async def scenario():
        async with open_access(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            for user in (ALICE, BOB):
                await service.create_binding(
                    ADMIN, CreateBinding(user, A, AccessRole.SCOPE_VIEWER, "read-" + user.id), context=AUDIT
                )
            query = BindingSearchRequest(management_resource=A, limit=1)

            async def page(cursor=None):
                return await service.list_bindings(ADMIN, replace(query, cursor=cursor), context=AUDIT)

            first = await page()
            assert first.next_cursor
            await service.create_binding(
                ADMIN, CreateBinding(ALICE, B, AccessRole.SCOPE_VIEWER, "other"), context=AUDIT
            )
            assert (await page(first.next_cursor)).items
            await service.create_binding(
                ADMIN, CreateBinding(ALICE, A, AccessRole.SCOPE_CONTRIBUTOR, "local"), context=AUDIT
            )
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await page(first.next_cursor)
            fresh = await page()
            assert fresh.next_cursor
            await service.create_binding(
                ADMIN, CreateBinding(BOB, ResourceRef.server(), AccessRole.SERVER_ADMIN, "server"), context=AUDIT
            )
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await page(fresh.next_cursor)

    asyncio.run(scenario())


def test_discovery_tracks_the_principals_grants_without_invalidating_unrelated_pages(open_access):
    async def scenario():
        async with open_access(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:

            async def discover(cursor=None):
                return await service.list_resources(
                    ALICE,
                    action=AccessAction.SCOPE_READ,
                    resource_type=AccessResourceType.SCOPE,
                    cursor=cursor,
                    limit=1,
                    context=AUDIT,
                )

            async def grant(subject, resource, key):
                return await service.create_binding(
                    ADMIN, CreateBinding(subject, resource, AccessRole.SCOPE_VIEWER, key), context=AUDIT
                )

            await grant(ALICE, A, "alice-a")
            b = await grant(ALICE, B, "alice-b")
            first = await discover()
            assert first.next_cursor and first.total == 2
            await grant(BOB, ResourceRef.scope("other"), "bob-other")
            second = await discover(first.next_cursor)
            assert set(first.items + second.items) == {A, B}

            await grant(ALICE, ResourceRef.scope("new"), "alice-new")
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await discover(first.next_cursor)
            fresh = await discover()
            assert fresh.next_cursor and fresh.total == 3
            await service.revoke_binding(
                ADMIN, b.binding_id, expected_version=b.version, idempotency_key="revoke-b", context=AUDIT
            )
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await discover(fresh.next_cursor)
            latest = await discover()
            assert latest.next_cursor and latest.total == 2
            assert B not in latest.items + (await discover(latest.next_cursor)).items

    asyncio.run(scenario())


def test_parallel_scope_idempotent_mutations_advance_only_that_scope_once(tmp_path: Path, open_access):
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'parallel-policy.db'}")
        async with open_access(config, bootstrap_administrators=(ADMIN,)) as service:
            repository = service.relationships
            assert isinstance(repository, RelationalAccessRepository)
            await service.create_binding(ADMIN, CreateBinding(BOB, B, AccessRole.SCOPE_VIEWER, "seed-b"), context=AUDIT)
            server_before = int(await repository.revision_for_scopes(frozenset()))
            b_before = int(await repository.revision_for_scopes(frozenset(("b",))))
            a_before = int(await repository.revision_for_scopes(frozenset(("a",))))

            created = await asyncio.gather(
                *(
                    service.create_binding(
                        ADMIN, CreateBinding(ALICE, A, AccessRole.SCOPE_VIEWER, "same-create"), context=AUDIT
                    )
                    for _ in range(8)
                )
            )
            assert all(item == created[0] for item in created)
            assert int(created[0].policy_revision) == a_before + 1

            replaced = await asyncio.gather(
                *(
                    service.replace_binding(
                        ADMIN,
                        ReplaceBinding(created[0].binding_id, created[0].version, BOB, "same-replace"),
                        context=AUDIT,
                    )
                    for _ in range(8)
                )
            )
            assert all(item == replaced[0] for item in replaced)
            assert int(replaced[0].current.policy_revision) == a_before + 2

            revoked = await asyncio.gather(
                *(
                    service.revoke_binding(
                        ADMIN,
                        replaced[0].current.binding_id,
                        expected_version=replaced[0].current.version,
                        idempotency_key="same-revoke",
                        context=AUDIT,
                    )
                    for _ in range(8)
                )
            )
            assert all(item == revoked[0] for item in revoked)
            assert int(revoked[0].policy_revision) == a_before + 3
            assert int(await repository.revision_for_scopes(frozenset(("a",)))) == a_before + 3
            assert int(await repository.revision_for_scopes(frozenset(("b",)))) == b_before
            assert int(await repository.revision_for_scopes(frozenset())) == server_before

    asyncio.run(scenario())


class _RawFairy:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {}


class _MySQLResult:
    def __init__(self, rows: list[dict[str, Any]] | None = None, *, scalar: Any = None) -> None:
        self._rows = rows or []
        self._scalar = scalar

    def mappings(self) -> list[dict[str, Any]]:
        return self._rows

    def scalar_one(self) -> Any:
        return self._scalar


class _FakeMySQLConnection:
    dialect = mysql.dialect()

    def __init__(
        self,
        engine: Any,
        *,
        isolation_level: str,
        raw: _RawFairy,
        on_epoch_read: Callable[[], Any] | None = None,
    ) -> None:
        self.engine = engine
        self.info: dict[str, Any] = {}
        self._isolation_level = isolation_level
        self._raw = raw
        self._on_epoch_read = on_epoch_read
        self.isolation_checks = 0
        self.sql: list[str] = []
        self._head_revision = 0

    async def get_raw_connection(self) -> _RawFairy:
        return self._raw

    async def get_isolation_level(self) -> str:
        self.isolation_checks += 1
        return self._isolation_level

    async def execute(self, statement: Any, parameters: Any = None) -> _MySQLResult:
        compiled = str(statement.compile(dialect=self.dialect))
        self.sql.append(compiled)
        upper = compiled.upper()
        if "ON DUPLICATE KEY UPDATE" in upper:
            self._head_revision += 1
            return _MySQLResult()
        if "PC_ACCESS_RELATIONSHIP_HEADS" in upper and upper.lstrip().startswith("SELECT"):
            if self._on_epoch_read is not None:
                await self._on_epoch_read()
            return _MySQLResult(scalar=2 + self._head_revision)
        return _MySQLResult([])


def test_mysql_policy_writes_require_read_committed_and_interleave_without_share_locks(open_access):
    async def scenario():
        async with open_access(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            repository = service.relationships
            assert isinstance(repository, RelationalAccessRepository)
            engine = repository._database.engine

            rr_conn = _FakeMySQLConnection(engine, isolation_level="REPEATABLE READ", raw=_RawFairy())
            with pytest.raises(AccessUnavailableError) as rejected:
                await service.with_connection(cast(AsyncConnection, rr_conn)).establish_artifact_owner(
                    ResourceRef.artifact("a", family="skill", artifact_id="rr"),
                    ALICE,
                    idempotency_key="rr-owner",
                    context=AUDIT,
                )
            assert isinstance(rejected.value.__cause__, PersistenceError)
            assert "READ COMMITTED" in str(rejected.value.__cause__)
            assert all(s.lstrip().upper().startswith("SELECT") for s in rr_conn.sql)

            paused = asyncio.Event()
            resume = asyncio.Event()

            async def pause_a() -> None:
                paused.set()
                await resume.wait()

            shared_raw_a = _RawFairy()
            conn_a = _FakeMySQLConnection(
                engine, isolation_level="READ COMMITTED", raw=shared_raw_a, on_epoch_read=pause_a
            )
            conn_b = _FakeMySQLConnection(engine, isolation_level="READ COMMITTED", raw=_RawFairy())

            write_a = asyncio.create_task(
                service.with_connection(cast(AsyncConnection, conn_a)).establish_artifact_owner(
                    ResourceRef.artifact("a", family="skill", artifact_id="item-a"),
                    ALICE,
                    idempotency_key="owner-a",
                    context=AUDIT,
                )
            )
            await paused.wait()
            owner_b = await service.with_connection(cast(AsyncConnection, conn_b)).establish_artifact_owner(
                ResourceRef.artifact("b", family="skill", artifact_id="item-b"),
                BOB,
                idempotency_key="owner-b",
                context=AUDIT,
            )
            resume.set()
            owner_a = await write_a

            assert owner_a.resource.scope_id == "a"
            assert owner_b.resource.scope_id == "b"
            for recorded in (*conn_a.sql, *conn_b.sql):
                assert "FOR SHARE" not in recorded.upper()
                assert "LOCK IN SHARE MODE" not in recorded.upper()
            assert conn_a.isolation_checks == 1

            conn_a_reuse = _FakeMySQLConnection(engine, isolation_level="READ COMMITTED", raw=shared_raw_a)
            await service.with_connection(cast(AsyncConnection, conn_a_reuse)).establish_artifact_owner(
                ResourceRef.artifact("a", family="skill", artifact_id="item-a2"),
                ALICE,
                idempotency_key="owner-a2",
                context=AUDIT,
            )
            assert conn_a_reuse.isolation_checks == 0

    asyncio.run(scenario())


@asynccontextmanager
async def _native_access_config(backend: str) -> AsyncIterator[SeekDBConfig | OceanBaseConfig]:
    if backend == "seekdb":
        pytest.importorskip("pylibseekdb")
        with TemporaryDirectory(prefix="pc-authz-", dir="/var/tmp") as directory:
            yield SeekDBConfig(path=Path(directory) / "db")
        return
    value = os.environ.get("POWERCONTEXT_TEST_OCEANBASE_URL")
    if not value:
        pytest.skip("set POWERCONTEXT_TEST_OCEANBASE_URL for the live OceanBase policy interleaving contract")
    base = make_url(value).update_query_dict({"charset": "utf8mb4"})
    database = "pc_authz_" + uuid4().hex[:12]
    _register_official_dialect()
    admin_engine = create_async_engine(base, connect_args={"init_command": "SET autocommit = 0"}, hide_parameters=True)
    try:
        async with admin_engine.begin() as connection:
            await connection.exec_driver_sql(f"CREATE DATABASE {database} CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
        yield OceanBaseConfig(url=SecretStr(base.set(database=database).render_as_string(hide_password=False)))
    finally:
        async with admin_engine.begin() as connection:
            await connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {database}")
        await admin_engine.dispose()


@pytest.mark.parametrize("backend", ("seekdb", "oceanbase"))
def test_native_interleaved_single_owner_writes_across_scopes_commit_at_read_committed(backend: str, open_access):
    async def scenario():
        async with (
            _native_access_config(backend) as config,
            open_access(config, bootstrap_administrators=(ADMIN,)) as service,
        ):
            repository = service.relationships
            assert isinstance(repository, RelationalAccessRepository)
            database: AsyncDatabase = repository._database
            paused = asyncio.Event()
            resume = asyncio.Event()
            pauses = 0

            async def pause_after_epoch_read() -> None:
                paused.set()
                await resume.wait()

            def after_execute(conn, _cursor, statement, _parameters, _context, _executemany):
                nonlocal pauses
                if (
                    pauses == 0
                    and conn.info.get("interleave_role") == "writer_a"
                    and "pc_access_relationship_heads" in statement
                    and statement.lstrip().upper().startswith("SELECT")
                ):
                    pauses += 1
                    await_only(pause_after_epoch_read())

            event.listen(database.engine.sync_engine, "after_cursor_execute", after_execute)
            try:

                async def write_scope_a():
                    async with database.transaction() as conn_a:
                        conn_a.info["interleave_role"] = "writer_a"
                        return await service.with_connection(conn_a).establish_artifact_owner(
                            ResourceRef.artifact("a", family="skill", artifact_id="item-a"),
                            ALICE,
                            idempotency_key="owner-a",
                            context=AUDIT,
                        )

                task_a = asyncio.create_task(write_scope_a())
                await asyncio.wait_for(paused.wait(), timeout=10.0)
                async with database.transaction() as conn_b:
                    owner_b = await service.with_connection(conn_b).establish_artifact_owner(
                        ResourceRef.artifact("b", family="skill", artifact_id="item-b"),
                        BOB,
                        idempotency_key="owner-b",
                        context=AUDIT,
                    )
                resume.set()
                owner_a = await asyncio.wait_for(task_a, timeout=10.0)
            finally:
                event.remove(database.engine.sync_engine, "after_cursor_execute", after_execute)

            assert pauses == 1
            assert owner_a.resource.scope_id == "a"
            assert owner_b.resource.scope_id == "b"

            # Even if the server/tenant global default was changed to REPEATABLE READ,
            # profile-managed pooled sessions open at READ COMMITTED and keep one-transaction
            # consistent snapshots working without changing the session default.
            async with database.transaction() as global_conn:
                prior_global = str(
                    (await global_conn.exec_driver_sql("SELECT @@global.transaction_isolation")).scalar_one()
                )
            try:
                async with database.transaction() as global_conn:
                    await global_conn.exec_driver_sql("SET GLOBAL transaction_isolation = 'REPEATABLE-READ'")
                async with (
                    database.transaction() as _held_a,
                    database.transaction() as _held_b,
                    database.transaction() as managed_conn,
                ):
                    owner_managed = await service.with_connection(managed_conn).establish_artifact_owner(
                        ResourceRef.artifact("m", family="skill", artifact_id="item-m"),
                        ALICE,
                        idempotency_key="owner-m",
                        context=AUDIT,
                    )
                    assert owner_managed.resource.scope_id == "m"
                async with database.transaction(consistent_snapshot=True) as snap_conn:
                    snapshot_seen = await repository.with_connection(snap_conn).get_artifact_owner(
                        ResourceRef.artifact("m", family="skill", artifact_id="item-m")
                    )
                    assert snapshot_seen is not None
                async with database.transaction() as after_snap:
                    session_level = str(
                        (await after_snap.exec_driver_sql("SELECT @@session.transaction_isolation")).scalar_one()
                    )
                    assert session_level.upper().replace("-", " ") == "READ COMMITTED"
            finally:
                async with database.transaction() as global_conn:
                    await global_conn.exec_driver_sql(f"SET GLOBAL transaction_isolation = '{prior_global}'")

            # Hold all three previously checked pooled sessions so rr_conn opens a fresh physical session,
            # simulating a caller-attached engine whose session runs at REPEATABLE READ.
            with pytest.raises(AccessUnavailableError) as rejected:
                async with (
                    database.transaction() as _held_a,
                    database.transaction() as _held_b,
                    database.transaction() as _held_m,
                    database.transaction() as rr_conn,
                ):
                    await rr_conn.exec_driver_sql("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    try:
                        await service.with_connection(rr_conn).establish_artifact_owner(
                            ResourceRef.artifact("c", family="skill", artifact_id="item-c"),
                            ALICE,
                            idempotency_key="owner-c",
                            context=AUDIT,
                        )
                    finally:
                        await rr_conn.exec_driver_sql("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
            assert isinstance(rejected.value.__cause__, PersistenceError)
            assert "READ COMMITTED" in str(rejected.value.__cause__)

    asyncio.run(scenario())
