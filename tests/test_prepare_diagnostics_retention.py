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

"""Operator bounds and cleanup for the Server prepare diagnostic store."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from powercontext.builtin.persistence.context_prepare_diagnostics import ContextPrepareDiagnosticsRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.tables import CONTEXT_PREPARE_DIAGNOSTICS_TABLE
from powercontext.builtin.runtime import InferenceConfig, RuntimeConfig
from powercontext.server.cli import app as server_app
from powercontext.server.context_diagnostics import (
    DiagnosticsRetentionPolicy,
    DiagnosticsSweep,
    DiagnosticsSweepCapacityError,
    PrepareDiagnosticsRetention,
    _payload_bytes,
    _require_sweep_pool_capacity,
    _sqlite_lock_path,
    _sqlite_memory_identity,
    retention_monitor,
)
from powercontext.server.factory import create_server_app
from powercontext.server.settings import DiagnosticsConfig, ServerSettings


def _runtime(client: TestClient) -> Any:
    app = client.app
    assert isinstance(app, FastAPI)
    return app.state.application


def _app(tmp_path: Path, diagnostics: DiagnosticsConfig | None = None) -> FastAPI:
    return create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'diagnostics.db'}"),
            inference=InferenceConfig(generation_model="test"),
            runtime=RuntimeConfig(artifact_processing_families=()),
            diagnostics=diagnostics or DiagnosticsConfig(),
        )
    )


def _record(index: int, *, finished_at: datetime, content: str = "") -> dict[str, Any]:
    return {
        "record_id": f"record-{index}",
        "scope_id": "scope:diagnostics",
        "started_at": finished_at - timedelta(milliseconds=5),
        "finished_at": finished_at,
        "duration_ms": 5.0,
        "status": "ready",
        "query_digest": "sha256:" + "0" * 64,
        "requested_max_bytes": 8192,
        "receipt_payload": None,
        "prepared_content": content or None,
        "diagnostics_payload": {"stages": []},
        "query_text": f"query {index}",
    }


async def _seed(database, records: list[dict[str, Any]]) -> None:
    async with database.transaction() as connection:
        repository = ContextPrepareDiagnosticsRepository()
        for record in records:
            await repository.append(connection, record)


async def _count(database) -> int:
    async with database.transaction() as connection:
        return int(
            (await connection.execute(select(func.count()).select_from(CONTEXT_PREPARE_DIAGNOSTICS_TABLE))).scalar_one()
        )


def test_diagnostics_settings_defaults_and_derived_sweep() -> None:
    assert DiagnosticsConfig().has_bounds is False
    assert DiagnosticsConfig().sweep_seconds is None
    assert DiagnosticsConfig(retention_days=30).sweep_seconds == 3600
    assert DiagnosticsConfig(max_records=10, sweep_seconds=0).sweep_seconds == 0
    assert DiagnosticsConfig(max_bytes=0).has_bounds is True
    with pytest.raises(ValidationError):
        DiagnosticsConfig(retention_days=0)
    with pytest.raises(ValidationError):
        DiagnosticsConfig(retention_days=800_000)
    assert DiagnosticsConfig(retention_days=365_000).retention_days == 365_000


def test_diagnostics_env_can_disable_capture_and_bounds(monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_DIAGNOSTICS_ENABLED", "false")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DIAGNOSTICS_MAX_RECORDS", "7")
    settings = ServerSettings()

    assert settings.diagnostics.enabled is False
    assert settings.diagnostics.max_records == 7
    assert settings.diagnostics.sweep_seconds == 3600


def test_capture_switch_stops_new_diagnostic_rows(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path, DiagnosticsConfig(enabled=False))) as client:
        scope = client.post(
            "/v1/scopes", json={"title": "Diagnostics", "summary": "disabled", "idempotency_key": "disabled"}
        ).json()["scope_id"]
        prepared = client.post(
            "/v1/context/prepare", json={"scope_id": scope, "query": "hello", "assembly": {"sections": []}}
        )
        assert prepared.status_code == 200, prepared.text
        assert asyncio.run(_count(_runtime(client).primary_database)) == 0


def test_capture_on_still_records_prepare_diagnostics(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        scope = client.post(
            "/v1/scopes", json={"title": "Diagnostics", "summary": "enabled", "idempotency_key": "enabled"}
        ).json()["scope_id"]
        prepared = client.post(
            "/v1/context/prepare", json={"scope_id": scope, "query": "hello", "assembly": {"sections": []}}
        )
        assert prepared.status_code == 200, prepared.text
        assert asyncio.run(_count(_runtime(client).primary_database)) == 1


def test_age_and_record_bounds_delete_oldest_first(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database
        asyncio.run(
            _seed(
                database,
                [
                    _record(0, finished_at=now - timedelta(days=3)),
                    _record(1, finished_at=now - timedelta(days=2)),
                    _record(2, finished_at=now - timedelta(hours=3)),
                    _record(3, finished_at=now - timedelta(hours=2)),
                    _record(4, finished_at=now - timedelta(hours=1)),
                ],
            )
        )
        report = asyncio.run(
            PrepareDiagnosticsRetention(chunk_size=1).sweep(
                database, DiagnosticsRetentionPolicy(retention_days=1, max_records=2)
            )
        )
        assert report.deleted_rows == 3
        assert report.remaining_rows == 2
        rows = asyncio.run(_record_ids(database))
        assert rows == ["record-3", "record-4"]


async def _record_ids(database) -> list[str]:
    table = CONTEXT_PREPARE_DIAGNOSTICS_TABLE
    async with database.transaction() as connection:
        rows = (
            await connection.execute(select(table.c.record_id).order_by(table.c.finished_at, table.c.record_id))
        ).scalars()
        return list(rows)


def test_byte_bound_and_dry_run_do_not_delete(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database
        asyncio.run(
            _seed(
                database,
                [
                    _record(0, finished_at=now - timedelta(hours=3), content="a" * 200),
                    _record(1, finished_at=now - timedelta(hours=2), content="b" * 200),
                    _record(2, finished_at=now - timedelta(hours=1), content="c" * 200),
                ],
            )
        )
        planned = asyncio.run(
            PrepareDiagnosticsRetention(chunk_size=1).sweep(
                database, DiagnosticsRetentionPolicy(max_bytes=300), dry_run=True
            )
        )
        assert planned.deleted_rows > 0
        assert asyncio.run(_count(database)) == 3

        report = asyncio.run(
            PrepareDiagnosticsRetention(chunk_size=1).sweep(database, DiagnosticsRetentionPolicy(max_bytes=300))
        )
        assert report.deleted_rows >= 1
        assert asyncio.run(_count(database)) <= 3
        assert asyncio.run(_record_ids(database))[-1] == "record-2"


def test_byte_bound_counts_utf8_bytes_not_characters(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database
        asyncio.run(
            _seed(
                database,
                [
                    _record(0, finished_at=now - timedelta(hours=2), content="中" * 150),
                    _record(1, finished_at=now - timedelta(hours=1), content="😀" * 100),
                ],
            )
        )
        report = asyncio.run(
            PrepareDiagnosticsRetention(chunk_size=1).sweep(database, DiagnosticsRetentionPolicy(max_bytes=500))
        )
        assert report.deleted_rows == 1
        assert report.remaining_rows == 1
        assert asyncio.run(_record_ids(database)) == ["record-1"]


def test_record_bound_keeps_the_newest_rows_across_chunked_batches(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database
        asyncio.run(
            _seed(
                database,
                [_record(index, finished_at=now - timedelta(hours=5 - index)) for index in range(5)],
            )
        )
        report = asyncio.run(
            PrepareDiagnosticsRetention(chunk_size=1).sweep(database, DiagnosticsRetentionPolicy(max_records=2))
        )
        assert report.deleted_rows == 3
        assert report.remaining_rows == 2
        assert asyncio.run(_record_ids(database)) == ["record-3", "record-4"]


def test_cross_scope_cleanup_is_globally_oldest_first(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database
        rows = []
        for index in range(4):
            record = _record(index, finished_at=now - timedelta(hours=4 - index))
            record["scope_id"] = "scope:a" if index < 3 else "scope:b"
            rows.append(record)
        asyncio.run(_seed(database, rows))
        report = asyncio.run(
            PrepareDiagnosticsRetention(chunk_size=1).sweep(database, DiagnosticsRetentionPolicy(max_records=2))
        )
        assert report.deleted_rows == 2
        assert asyncio.run(_record_ids(database)) == ["record-2", "record-3"]


def test_one_startup_chunk_deletes_at_most_chunk_size(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database
        asyncio.run(
            _seed(database, [_record(index, finished_at=now - timedelta(hours=5 - index)) for index in range(5)])
        )
        report = asyncio.run(
            PrepareDiagnosticsRetention(chunk_size=1).sweep(
                database, DiagnosticsRetentionPolicy(max_records=2), max_chunks=1
            )
        )
        assert report.deleted_rows == 1
        assert report.remaining_rows == 4


def test_sweep_failure_logs_do_not_include_paths(monkeypatch, caplog, tmp_path: Path) -> None:
    async def fail(*args, **kwargs):
        raise PermissionError("/private/tenant/lock")

    monkeypatch.setattr(PrepareDiagnosticsRetention, "sweep", fail)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database

        async def run() -> None:
            async with retention_monitor(database, DiagnosticsConfig(max_records=1, sweep_seconds=3600)):
                await asyncio.sleep(0.1)

        with caplog.at_level(logging.WARNING):
            asyncio.run(run())
    messages = [record.getMessage() for record in caplog.records]
    assert "prepare diagnostics startup sweep failed" in messages
    assert "/private/tenant/lock" not in caplog.text
    assert any(getattr(record, "error_category", None) == "configuration" for record in caplog.records)


def test_sqlite_lock_path_resolves_uri_and_memory_urls(tmp_path: Path) -> None:
    file_path = (tmp_path / "pc.db").resolve()
    assert _sqlite_lock_path(make_url(f"sqlite+aiosqlite:///file:{file_path.as_posix()}?uri=true")) == file_path
    localhost_url = make_url(f"sqlite+aiosqlite:///file://localhost{file_path.as_posix()}?uri=true")
    assert _sqlite_lock_path(localhost_url) == file_path
    assert _sqlite_lock_path(make_url("sqlite+aiosqlite:///file::memory:?cache=shared&uri=true")) is None
    assert _sqlite_lock_path(make_url("sqlite+aiosqlite:///file:memdb1?mode=memory&cache=shared&uri=true")) is None
    assert _sqlite_lock_path(make_url("sqlite+aiosqlite:///file:memdb2?vfs=memdb&uri=true")) is None
    assert _sqlite_lock_path(make_url("sqlite+aiosqlite:///:memory:")) is None
    shared = make_url("sqlite+aiosqlite:///file:shared?mode=memory&cache=shared&uri=true")
    assert _sqlite_memory_identity(shared) == str((Path.cwd() / "shared").resolve())
    assert _sqlite_memory_identity(make_url("sqlite+aiosqlite:///file:memdb2?vfs=memdb&uri=true")) == str(
        (Path.cwd() / "memdb2").resolve()
    )
    assert _sqlite_memory_identity(make_url("sqlite+aiosqlite:///:memory:")) is None
    slash_name = make_url("sqlite+aiosqlite:///file:/name?mode=memory&cache=shared&uri=true")
    triple_slash_name = make_url("sqlite+aiosqlite:///file:///name?mode=memory&cache=shared&uri=true")
    localhost_name = make_url("sqlite+aiosqlite:///file://localhost/name?mode=memory&cache=shared&uri=true")
    assert _sqlite_memory_identity(slash_name) == _sqlite_memory_identity(triple_slash_name)
    assert _sqlite_memory_identity(slash_name) == _sqlite_memory_identity(localhost_name)

    literal = (tmp_path / "100%2Fdata.db").resolve()
    assert _sqlite_lock_path(make_url(f"sqlite+aiosqlite:///{literal.as_posix()}")) == literal
    uri = make_url(f"sqlite+aiosqlite:///file:{literal.as_posix()}?uri=true")
    assert _sqlite_lock_path(uri) == (tmp_path / "100" / "data.db").resolve()
    for alias in ("true", "t", "y", "yes", "on", "1"):
        alias_url = make_url(f"sqlite+aiosqlite:///file:/name?mode=memory&cache=shared&uri={alias}")
        assert _sqlite_memory_identity(alias_url) == _sqlite_memory_identity(slash_name)
        file_alias = make_url(f"sqlite+aiosqlite:///file:{file_path.as_posix()}?uri={alias}")
        assert _sqlite_lock_path(file_alias) == file_path

    nul_url = make_url("sqlite+aiosqlite:///file:%3Amemory%3A%00tail?uri=true")
    assert _sqlite_lock_path(nul_url) is None
    assert _sqlite_memory_identity(nul_url) == ":memory:"


def test_sweep_reports_minimum_pool_capacity_before_checkout(tmp_path: Path) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from powercontext.builtin.persistence.database import AsyncDatabase

    async def scenario() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'capacity.db'}", pool_size=1, max_overflow=0)
        database = AsyncDatabase.own(engine)
        try:
            with pytest.raises(DiagnosticsSweepCapacityError, match="at least two"):
                _require_sweep_pool_capacity(database)
        finally:
            await database.close()

    asyncio.run(scenario())


def test_sweep_counters_pass_the_logging_allowlist() -> None:
    from powercontext.server.logging import JsonFormatter

    record = logging.LogRecord(
        "powercontext.server.context_diagnostics",
        logging.INFO,
        __file__,
        1,
        "prepare diagnostics sweep",
        (),
        None,
    )
    record.trigger = "startup"
    record.deleted_rows = 3
    record.deleted_bytes = 60
    record.remaining_rows = 2
    payload = json.loads(JsonFormatter().format(record))
    assert payload["trigger"] == "startup"
    assert payload["deleted_rows"] == 3
    assert payload["deleted_bytes"] == 60
    assert payload["remaining_rows"] == 2


def test_dry_run_combines_bounds_without_double_counting(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database
        asyncio.run(
            _seed(
                database,
                [_record(index, finished_at=now - timedelta(days=5 - index)) for index in range(5)],
            )
        )
        policy = DiagnosticsRetentionPolicy(retention_days=2, max_records=2)
        planned = asyncio.run(PrepareDiagnosticsRetention(chunk_size=1).sweep(database, policy, dry_run=True))
        assert planned.deleted_rows == 4
        assert planned.remaining_rows == 1
        assert asyncio.run(_count(database)) == 5
        applied = asyncio.run(PrepareDiagnosticsRetention(chunk_size=1).sweep(database, policy))
        assert applied.deleted_rows == planned.deleted_rows
        assert applied.remaining_rows == planned.remaining_rows


async def _total_bytes(database) -> int:
    async with database.transaction() as connection:
        return int(
            (
                await connection.execute(
                    select(func.coalesce(func.sum(_payload_bytes()), 0)).select_from(CONTEXT_PREPARE_DIAGNOSTICS_TABLE)
                )
            ).scalar_one()
        )


def test_overlapping_sweeps_report_only_the_bytes_they_delete(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database
        asyncio.run(
            _seed(
                database,
                [
                    _record(index, finished_at=now - timedelta(hours=5 - index), content="x" * (100 * (index + 1)))
                    for index in range(5)
                ],
            )
        )
        before = asyncio.run(_total_bytes(database))

        async def run() -> tuple[DiagnosticsSweep, DiagnosticsSweep]:
            return await asyncio.gather(
                PrepareDiagnosticsRetention(chunk_size=1).sweep(database, DiagnosticsRetentionPolicy(max_records=2)),
                PrepareDiagnosticsRetention(chunk_size=3).sweep(database, DiagnosticsRetentionPolicy(max_records=2)),
            )

        reports = asyncio.run(run())
        after = asyncio.run(_total_bytes(database))
        assert sum(report.deleted_rows for report in reports) == 3
        assert sum(report.deleted_bytes for report in reports) == before - after


def test_overlapping_sweeps_cannot_delete_beyond_the_record_budget(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database
        asyncio.run(
            _seed(
                database,
                [_record(index, finished_at=now - timedelta(hours=5 - index)) for index in range(5)],
            )
        )

        async def sweep() -> DiagnosticsSweep:
            return await PrepareDiagnosticsRetention(chunk_size=1).sweep(
                database, DiagnosticsRetentionPolicy(max_records=2)
            )

        async def both() -> tuple[DiagnosticsSweep, DiagnosticsSweep]:
            return await asyncio.gather(sweep(), sweep())

        reports = asyncio.run(both())
        assert sum(report.deleted_rows for report in reports) == 3
        assert asyncio.run(_count(database)) == 2
        assert asyncio.run(_record_ids(database)) == ["record-3", "record-4"]


def test_large_dry_run_uses_a_bounded_boundary(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database
        asyncio.run(
            _seed(
                database,
                [_record(index, finished_at=now - timedelta(seconds=index)) for index in range(33_000)],
            )
        )
        planned = asyncio.run(
            PrepareDiagnosticsRetention(chunk_size=1000).sweep(
                database, DiagnosticsRetentionPolicy(max_records=0), dry_run=True
            )
        )
        assert planned.deleted_rows == 33_000
        assert planned.remaining_rows == 0
        assert asyncio.run(_count(database)) == 33_000

        # The accepted maximum chunk size must still fit backend parameter limits.
        applied = asyncio.run(
            PrepareDiagnosticsRetention(chunk_size=100_000).sweep(database, DiagnosticsRetentionPolicy(max_records=0))
        )
        assert applied.deleted_rows == 33_000
        assert applied.remaining_rows == 0
        assert asyncio.run(_count(database)) == 0


def test_cli_cleanup_dry_run_does_not_create_missing_sqlite_database(tmp_path: Path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from powercontext.cli.app import create_cli

    database_path = tmp_path / "missing.db"
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "sqlite")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DIAGNOSTICS_MAX_RECORDS", "1")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DIAGNOSTICS_SWEEP_SECONDS", "0")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(create_cli([server_app]), ["server", "diagnostics", "cleanup", "--dry-run"])

    assert result.exit_code != 0
    assert not database_path.exists()
    assert not list(tmp_path.glob("missing.db*"))


def test_dry_run_does_not_create_sqlite_lock_sidecar(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with TestClient(_app(tmp_path)) as client:
        database = _runtime(client).primary_database
        asyncio.run(_seed(database, [_record(index, finished_at=now - timedelta(hours=index)) for index in range(3)]))
        lock_path = tmp_path / "diagnostics.db.prepare-diagnostics.lock"
        assert not lock_path.exists()
        planned = asyncio.run(
            PrepareDiagnosticsRetention().sweep(database, DiagnosticsRetentionPolicy(max_records=1), dry_run=True)
        )
        assert planned.deleted_rows == 2
        assert not lock_path.exists()


def test_cli_cleanup_does_not_create_missing_sqlite_database(tmp_path: Path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from powercontext.cli.app import create_cli

    database_path = tmp_path / "missing.db"
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "sqlite")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DIAGNOSTICS_MAX_RECORDS", "1")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DIAGNOSTICS_SWEEP_SECONDS", "0")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(create_cli([server_app]), ["server", "diagnostics", "cleanup"])

    assert result.exit_code != 0
    assert not database_path.exists()
    assert not list(tmp_path.glob("missing.db*"))


@pytest.mark.parametrize("dry_run", [True, False])
def test_cli_cleanup_does_not_initialize_empty_sqlite_database(tmp_path: Path, monkeypatch, dry_run: bool) -> None:
    from typer.testing import CliRunner

    from powercontext.cli.app import create_cli

    database_path = tmp_path / "empty.db"
    database_path.write_bytes(b"")
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "sqlite")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DIAGNOSTICS_MAX_RECORDS", "1")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DIAGNOSTICS_SWEEP_SECONDS", "0")
    monkeypatch.chdir(tmp_path)

    argv = ["server", "diagnostics", "cleanup"] + (["--dry-run"] if dry_run else [])
    result = CliRunner().invoke(create_cli([server_app]), argv)

    assert result.exit_code != 0
    assert database_path.read_bytes() == b""


def test_cli_cleanup_reports_json_and_is_durable(tmp_path: Path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from powercontext.cli.app import create_cli

    now = datetime.now(UTC)
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'diagnostics.db'}"
    with TestClient(_app(tmp_path, DiagnosticsConfig(max_records=1, sweep_seconds=0))) as client:
        database = _runtime(client).primary_database
        asyncio.run(
            _seed(
                database,
                [_record(index, finished_at=now - timedelta(hours=index)) for index in range(3)],
            )
        )
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "sqlite")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", database_url)
    monkeypatch.setenv("POWERCONTEXT_SERVER_DIAGNOSTICS_MAX_RECORDS", "1")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DIAGNOSTICS_SWEEP_SECONDS", "0")
    # The maintenance CLI discovers ./.env with override=True; run from an
    # isolated directory so a local developer checkout cannot redirect it.
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    result = runner.invoke(create_cli([server_app]), ["server", "diagnostics", "cleanup", "--dry-run"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["deleted_rows"] == 2
    assert payload["remaining_rows"] == 1  # dry-run previews the post-sweep count

    applied = runner.invoke(create_cli([server_app]), ["server", "diagnostics", "cleanup"])
    assert applied.exit_code == 0, applied.output
    payload = json.loads(applied.output.strip().splitlines()[-1])
    assert payload["remaining_rows"] == 1
