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

"""Opt-in live OceanSeek acceptance checks for fresh install, MCP, and Fork migration recovery.

Set POWERCONTEXT_TEST_OCEANSEEK_URL (or POWERCONTEXT_TEST_OCEANBASE_URL pointing to
an OceanSeek tenant) to a disposable MySQL-mode tenant with CREATE/DROP DATABASE
and FORK privileges. Each test creates and drops its own isolated database.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from pydantic import SecretStr
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.inference import EmbeddingResult
from powercontext.builtin.persistence.migrations.backup import (
    BackupContext,
    ForkBackupProvider,
    ForkWorkflowAcceptance,
    expected_fork_products,
    identify_fork_server,
)
from powercontext.builtin.persistence.migrations.connections import MaintenanceConnections
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.models import digest
from powercontext.builtin.persistence.migrations.mysql import MySQLMigrationRunner
from powercontext.builtin.persistence.migrations.mysql_schema import mysql_inventory
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig, OceanBaseProfile
from powercontext.builtin.persistence.oceanbase.atomic_memory_index import OceanBaseAtomicMemoryIndex
from powercontext.builtin.persistence.oceanbase.experience_index import OceanBaseExperienceFTSIndex
from powercontext.builtin.persistence.oceanbase.topic_memory_index import OceanBaseTopicMemoryFTSIndex
from powercontext.builtin.records import ArtifactWrite, BaseValueNotFoundError
from powercontext.builtin.runtime.composition import _contexts_lifecycle
from powercontext.builtin.runtime.config import BuiltinConfig, RuntimeConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from powercontext.builtin.runtime.relational import RelationalContexts
from powercontext.client import PowerContextClient
from powercontext.http import (
    AtomicMemorySearchMode,
    AtomicMemoryWriteContent,
    CreateScopeRequest,
    RememberMemoryRequest,
    ReplaceArtifactRequest,
    ReplaceAtomicMemoryArtifactRequest,
    SearchAtomicMemoryRequest,
)
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    InferenceConfig,
    McpConfig,
    MetricsConfig,
    ServerSettings,
)
from tests.builtin.persistence.test_portable_storage_migration import previous_bundle
from tests.e2e.atomic_memory_migration_backend import migration_profile
from tests.e2e.server_startup import wait_for_server_startup


class _Embedding:
    profile = EmbeddingProfile(
        profile_id="oceanseek-smoke", model="test", dimension=3, distance="l2", normalization="unit"
    )

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        return EmbeddingResult(vectors=((1.0, 0.0, 0.0),) * len(texts))


def _quote(identifier: str) -> str:
    return "`" + identifier.replace("`", "``") + "`"


def _retained_table_name(prefix: str, index: int, table_name: str) -> str:
    # Keep generated backup/retained identifiers within the 64-byte MySQL/OceanSeek limit.
    return f"{prefix}_{index}_{table_name}"[:64]


def _mysql_error_code(error: SQLAlchemyError) -> int | None:
    arguments = getattr(getattr(error, "orig", None), "args", ())
    return arguments[0] if arguments and isinstance(arguments[0], int) else None


def _fork_table_with_retry(
    connection: Any,
    source_db: str,
    source_table: str,
    target_db: str,
    target_table: str,
    *,
    timeout: float = 120.0,
) -> None:
    """Retry FORK TABLE when OceanSeek reports error 4179 before the fork copy is ready."""
    statement = f"FORK TABLE {_quote(source_db)}.{_quote(source_table)} TO {_quote(target_db)}.{_quote(target_table)}"
    deadline = time.monotonic() + timeout
    while True:
        try:
            connection.exec_driver_sql(statement)
        except SQLAlchemyError as error:
            if _mysql_error_code(error) != 4179 or time.monotonic() >= deadline:
                raise
            if connection.in_transaction():
                connection.rollback()
            time.sleep(min(5.0, max(0.5, deadline - time.monotonic())))
        else:
            return


@pytest.fixture
def oceanseek_url() -> Iterator[str]:
    explicit = os.environ.get("POWERCONTEXT_TEST_OCEANSEEK_URL")
    configured = explicit or os.environ.get("POWERCONTEXT_TEST_OCEANBASE_URL")
    if not configured:
        pytest.skip("requires a dedicated real OceanSeek MySQL tenant")
    name = f"pc_oceanseek_{uuid4().hex}"

    async def probe_and_manage(statement: str | None) -> None:
        async with (
            OceanBaseProfile.open(OceanBaseConfig(url=SecretStr(configured)), tables=()) as profile,
            profile.database.transaction() as connection,
        ):
            version = str((await connection.exec_driver_sql("SELECT VERSION()")).scalar_one())
            comment = str((await connection.exec_driver_sql("SELECT @@version_comment")).scalar_one())
            product, engine_version = identify_fork_server(version, comment)
            if product != "oceanseek" or engine_version is None:
                message = f"requires real OceanSeek with identifiable version, got {version!r} / {comment!r}"
                if explicit:
                    pytest.fail(message, pytrace=False)
                pytest.skip(message)
            if statement is not None:
                await connection.exec_driver_sql(statement)

    asyncio.run(probe_and_manage(f"CREATE DATABASE {_quote(name)}"))
    try:
        yield make_url(configured).set(database=name).render_as_string(hide_password=False)
    finally:
        asyncio.run(probe_and_manage(f"DROP DATABASE {_quote(name)}"))


def _run_db_migrate(
    url: str,
    evidence_dir: Path,
    operation: str,
    *args: str,
    cwd: Path,
    embedding: EmbeddingProfile | None = None,
    timeout: int = 2400,
) -> dict[str, Any]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_SERVER_", "OTEL_", "OPENAI_"))
    }
    environment.update({
        "POWERCONTEXT_SERVER_DATABASE_KIND": "oceanbase",
        "POWERCONTEXT_SERVER_DATABASE_URL": url,
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "test",
        "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES": "[]",
    })
    if embedding is not None:
        environment.update({
            "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL": embedding.model,
            "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID": embedding.profile_id,
            "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION": str(embedding.dimension),
        })
    command = [
        sys.executable,
        "-c",
        "from powercontext.server.cli import app; app()",
        "db-migrate",
        operation,
        "--evidence-dir",
        str(evidence_dir),
        "--lock-coordination",
        "single-host",
        *args,
    ]
    completed = subprocess.run(
        command, cwd=cwd, env=environment, capture_output=True, text=True, timeout=timeout, check=False
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return json.loads(completed.stdout)


def test_oceanseek_fresh_install_write_read_search_and_mcp(
    oceanseek_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in tuple(os.environ):
        if key.startswith(("POWERCONTEXT_SERVER_", "OTEL_", "OPENAI_")):
            monkeypatch.delenv(key, raising=False)

    evidence_dir = tmp_path / "migration-evidence"
    embedding = _Embedding()
    plan = _run_db_migrate(
        oceanseek_url, evidence_dir, "plan", "--backup", "skip", cwd=tmp_path, embedding=embedding.profile, timeout=300
    )
    applied = _run_db_migrate(
        oceanseek_url,
        evidence_dir,
        "apply",
        "--plan-id",
        plan["plan_id"],
        "--backup",
        "skip",
        "--yes",
        "--maintenance-confirmed",
        "--accept-no-backup",
        cwd=tmp_path,
        embedding=embedding.profile,
        timeout=2400,
    )
    assert applied["server_ready"] is True
    assert _run_db_migrate(
        oceanseek_url, evidence_dir, "verify", cwd=tmp_path, embedding=embedding.profile, timeout=300
    )["server_ready"]

    token = uuid4().hex
    settings = ServerSettings(
        auth=BearerAuthConfig(token=SecretStr(token)),
        access=AccessControlConfig(mode="enforced"),
        database=OceanBaseConfig(url=SecretStr(oceanseek_url)),
        runtime=RuntimeConfig(artifact_processing_families=()),
        inference=InferenceConfig(
            generation_model="test",
            embedding_model=embedding.profile.model,
            embedding_profile_id=embedding.profile.profile_id,
            embedding_dimension=embedding.profile.dimension,
        ),
        metrics=MetricsConfig(enabled=False),
        mcp=McpConfig(enabled=True),
    )
    app = create_server_app(settings=settings, embedding_model=embedding)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        wait_for_server_startup(server, thread)

        async def scenario() -> None:
            async with PowerContextClient(base_url, token=token, trust_transport_security=True) as client:
                scope = await client.create_scope(
                    CreateScopeRequest(
                        title="OceanSeek smoke",
                        summary="Write, read, search, and MCP verification",
                        idempotency_key=f"scope-{uuid4().hex}",
                    )
                )
                remembered = await client.remember_memory(
                    RememberMemoryRequest(
                        scope_id=scope.scope_id,
                        kind="fact",
                        text="OceanSeek smoke initial fact alpha.",
                    )
                )
                artifact_id = remembered.records[0].artifact.artifact_id
                revised = await client.replace_artifact(
                    scope.scope_id,
                    "atomic-memory",
                    artifact_id,
                    ReplaceArtifactRequest(
                        root=ReplaceAtomicMemoryArtifactRequest(
                            content=AtomicMemoryWriteContent(
                                kind="fact",
                                text="OceanSeek smoke revised fact beta.",
                                description="Revised fact",
                            )
                        )
                    ),
                    expected_etag='"revision:1"',
                )
                assert revised.revision == 2
                rev1 = await client.get_artifact_revision(scope.scope_id, "atomic-memory", artifact_id, 1)
                rev2 = await client.get_artifact_revision(scope.scope_id, "atomic-memory", artifact_id, 2)
                assert rev1.content["text"] == "OceanSeek smoke initial fact alpha."
                assert rev2.content["text"] == "OceanSeek smoke revised fact beta."

                for mode in (AtomicMemorySearchMode.TEXT, AtomicMemorySearchMode.VECTOR, AtomicMemorySearchMode.HYBRID):
                    found = await client.search_atomic_memory(
                        SearchAtomicMemoryRequest(scope_id=scope.scope_id, query="beta", mode=mode)
                    )
                    assert any(hit.memory.artifact.artifact_id == artifact_id for hit in found.hits)

            transport = StreamableHttpTransport(f"{base_url}/mcp/", headers={"Authorization": f"Bearer {token}"})
            async with Client(transport) as mcp:
                tools = {tool.name for tool in await mcp.list_tools()}
                assert {"resolve_scope_binding", "remember_memory", "search_memory"} <= tools
                resolved = await mcp.call_tool(
                    "resolve_scope_binding", {"explicit_scope_id": scope.scope_id, "allow_default": False}
                )
                assert not resolved.is_error and resolved.structured_content is not None
                assert resolved.structured_content["scope_id"] == scope.scope_id
                mcp_written = await mcp.call_tool(
                    "remember_memory",
                    {
                        "scope_id": scope.scope_id,
                        "kind": "decision",
                        "text": "OceanSeek MCP decision gamma.",
                    },
                )
                assert not mcp_written.is_error
                mcp_found = await mcp.call_tool(
                    "search_memory",
                    {"scope_id": scope.scope_id, "query": "gamma", "mode": "fts"},
                )
                assert not mcp_found.is_error and mcp_found.structured_content is not None
                assert any(
                    "OceanSeek MCP decision gamma." in hit["memory"]["text"]
                    for hit in mcp_found.structured_content["hits"]
                )

        asyncio.run(scenario())
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        listener.close()
        assert not thread.is_alive(), "the isolated Server was not cleaned up"


def _open_unmanaged_oceanseek_contexts(database: Any) -> RelationalContexts:
    return RelationalContexts(
        database=database,
        topic_memory_index=OceanBaseTopicMemoryFTSIndex(),
        atomic_memory_index=OceanBaseAtomicMemoryIndex(None),
        experience_index=OceanBaseExperienceFTSIndex(),
    )


def test_oceanseek_managed_migration_fork_backup_restore_and_exact_revision_read(
    oceanseek_url: str, tmp_path: Path
) -> None:
    config = OceanBaseConfig(url=SecretStr(oceanseek_url))
    old_bundle = previous_bundle(tmp_path / "old-bundle", None, through="v1_5_0_006")
    current_bundle = server_bundle()
    configuration = {
        "processing_manifest": canonical_processing_manifest(BuiltinConfig()),
        "embedding_enabled": False,
    }
    evidence_dir = tmp_path / "evidence"
    connections = MaintenanceConnections(config, evidence_directory=evidence_dir, lock_coordination="single-host")
    old_runner = MySQLMigrationRunner(
        connections,
        old_bundle,
        evidence_directory=evidence_dir,
        configuration=configuration,
    )
    old_plan = old_runner.plan(backup_policy="skip")
    old_applied = old_runner.apply(
        plan_id=old_plan.plan_id,
        accepted=True,
        maintenance_confirmed=True,
        backup_policy="skip",
        accept_no_backup=True,
    )
    assert old_applied.revision == "v1_5_0_006"
    assert old_runner.verify().revision == "v1_5_0_006"
    pre_upgrade_evidence = tmp_path / "evidence-v1_5_0_006"
    shutil.copytree(evidence_dir, pre_upgrade_evidence)

    scope_id = f"oceanseek-mig-{uuid4().hex}"

    async def seed_pre_migration() -> str:
        async with migration_profile(config) as profile:
            contexts = _open_unmanaged_oceanseek_contexts(profile.database)
            async with _contexts_lifecycle(contexts, recovery=False):
                await contexts.get(scope_id)
                (created,) = await contexts.records.create_atomic_memories(
                    scope_id,
                    ({"kind": "fact", "text": "Pre-migration OceanSeek revision 1.", "description": "Rev 1"},),
                )
                revised = await contexts.records.replace_artifact(
                    scope_id,
                    "atomic-memory",
                    created.artifact_id,
                    '"revision:1"',
                    ArtifactWrite(
                        content={"kind": "fact", "text": "Pre-migration OceanSeek revision 2.", "description": "Rev 2"}
                    ),
                )
                assert revised.revision == 2
                return created.artifact_id

    artifact_id = asyncio.run(seed_pre_migration())

    backup_dir = tmp_path / "fork-manifests"

    def create_fork_backup(connection, identity, _guard):
        assert connection is not None
        inventory = mysql_inventory(connection)
        tables = tuple(sorted(inventory["tables"]))
        context = BackupContext(
            database_id=identity.database_id,
            source_revision="v1_5_0_006",
            bundle_checksum=current_bundle.checksum,
            maintenance_window_id="oceanseek-window-1",
            objects=tables,
            writers_stopped=True,
        )
        unaccepted = ForkBackupProvider(
            connection,
            database_name=identity.database_name,
            expected_product=expected_fork_products(identity.product),
            directory=backup_dir,
        )
        unaccepted_cap = unaccepted.capabilities(context)
        assert unaccepted_cap.product == "oceanseek"
        assert unaccepted_cap.table_fork_available
        assert not unaccepted_cap.available

        version = str(connection.exec_driver_sql("SELECT VERSION()").scalar_one())
        comment = str(connection.exec_driver_sql("SELECT @@version_comment").scalar_one())
        product, number = identify_fork_server(version, comment)
        assert product == "oceanseek" and number is not None
        definitions = {
            name: str(
                connection.exec_driver_sql(f"SHOW CREATE TABLE {_quote(identity.database_name)}.{_quote(name)}").one()[
                    1
                ]
            )
            for name in tables
        }
        normalized = {name: re.sub(r"\bAUTO_INCREMENT=\d+\b", "", ddl) for name, ddl in definitions.items()}
        acceptance = ForkWorkflowAcceptance(
            product="oceanseek",
            server_version=".".join(str(part) for part in number),
            server_identity_digest=digest([version, comment]),
            method="fork_table",
            schema_fingerprint=digest(normalized),
            bundle_checksum=context.bundle_checksum,
            covered_objects=tables,
            evidence_reference="oceanseek-e2e-migration-acceptance",
            restore_steps=(
                "Stop all writers and FORK TABLE each retained backup table to a temporary table.",
                "Atomically RENAME current tables to retained names and restore temporary tables to original names.",
                "Verify pre-migration data and exact artifact revision reads; keep the original Fork objects.",
            ),
            ddl_verified=True,
            restart_verified=True,
            restore_to_original_database=True,
            cross_table_consistency_verified=True,
        )
        provider = ForkBackupProvider(
            connection,
            database_name=identity.database_name,
            expected_product=expected_fork_products(identity.product),
            directory=backup_dir,
            acceptance=acceptance,
        )
        cap = provider.capabilities(context)
        assert cap.available and cap.method == "fork_table"
        ref = provider.create_backup(context)
        assert provider.inspect_backup(ref).state == "completed"
        return ref, acceptance

    backup_ref, acceptance = connections.run(create_fork_backup, writable=True)

    upgrade_runner = MySQLMigrationRunner(
        connections,
        current_bundle,
        evidence_directory=evidence_dir,
        configuration=configuration,
    )
    upgrade_plan = upgrade_runner.plan(backup_policy="manual")
    assert upgrade_plan.revisions == current_bundle.pending("v1_5_0_006")
    upgrade_result = upgrade_runner.apply(
        plan_id=upgrade_plan.plan_id,
        accepted=True,
        maintenance_confirmed=True,
        backup_policy="manual",
        backup_confirmed=True,
        backup_ref=backup_ref.ref_id,
    )
    assert upgrade_result.revision == current_bundle.head
    verified_upgrade = upgrade_runner.verify()
    assert verified_upgrade.state == "ready"
    assert verified_upgrade.revision == current_bundle.head

    async def mutate_post_migration() -> None:
        async with migration_profile(config) as profile:
            contexts = _open_unmanaged_oceanseek_contexts(profile.database)
            async with _contexts_lifecycle(contexts, recovery=False):
                revised = await contexts.records.replace_artifact(
                    scope_id,
                    "atomic-memory",
                    artifact_id,
                    '"revision:2"',
                    ArtifactWrite(
                        content={
                            "kind": "fact",
                            "text": "Post-migration OceanSeek revision 3.",
                            "description": "Rev 3",
                        }
                    ),
                )
                assert revised.revision == 3

    asyncio.run(mutate_post_migration())

    def restore_fork_backup(connection, identity, _guard) -> None:
        assert connection is not None
        provider = ForkBackupProvider(
            connection,
            database_name=identity.database_name,
            expected_product=expected_fork_products(identity.product),
            directory=backup_dir,
            acceptance=acceptance,
        )
        assert provider.inspect_backup(backup_ref).state == "completed"
        assert not provider.restore_plan(backup_ref).automatic
        db = _quote(identity.database_name)
        current_tables = {row[0] for row in connection.exec_driver_sql("SHOW TABLES")}
        forked_names = {qualified.split(".", 1)[1] for qualified in backup_ref.object_mapping.values()}
        extra_tables = sorted(current_tables - set(backup_ref.object_mapping) - forked_names)
        # Retain post-migration-only tables before restoring pre-migration names.
        for index, extra in enumerate(extra_tables):
            if extra.startswith(("pc_backup_", "pc_ret_", "pc_rst_")):
                continue
            retained_extra = _retained_table_name("pc_ret_x", index, extra)
            connection.exec_driver_sql(f"RENAME TABLE {db}.{_quote(extra)} TO {db}.{_quote(retained_extra)}")
        for index, (original_name, forked_qualified) in enumerate(backup_ref.object_mapping.items()):
            fork_db, fork_table = forked_qualified.split(".", 1)
            probe_name = f"pc_rst_{index}"
            retained_name = _retained_table_name("pc_ret", index, original_name)
            _fork_table_with_retry(connection, fork_db, fork_table, identity.database_name, probe_name)
            connection.exec_driver_sql(
                f"RENAME TABLE {db}.{_quote(original_name)} TO {db}.{_quote(retained_name)}, "
                f"{db}.{_quote(probe_name)} TO {db}.{_quote(original_name)}"
            )
        connection.commit()
        assert provider.inspect_backup(backup_ref).state == "completed"
        assert connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one() == "v1_5_0_006"

    connections.run(restore_fork_backup, writable=True)
    shutil.rmtree(evidence_dir)
    shutil.copytree(pre_upgrade_evidence, evidence_dir)
    restored_verified = old_runner.verify()
    assert restored_verified.state == "ready"
    assert restored_verified.revision == "v1_5_0_006"

    async def verify_pre_migration_data() -> None:
        async with migration_profile(config) as profile:
            contexts = _open_unmanaged_oceanseek_contexts(profile.database)
            async with _contexts_lifecycle(contexts, recovery=False):
                latest = await contexts.records.get_artifact(scope_id, "atomic-memory", artifact_id)
                assert latest.revision == 2
                assert latest.content["text"] == "Pre-migration OceanSeek revision 2."
                rev1 = await contexts.records.get_artifact_revision(scope_id, "atomic-memory", artifact_id, 1)
                assert rev1.revision == 1
                assert rev1.content["text"] == "Pre-migration OceanSeek revision 1."
                with pytest.raises(BaseValueNotFoundError):
                    await contexts.records.get_artifact_revision(scope_id, "atomic-memory", artifact_id, 3)

    asyncio.run(verify_pre_migration_data())
