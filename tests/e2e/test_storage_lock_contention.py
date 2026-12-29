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

"""A request that loses a database lock is answered as retryable only while it has stored nothing."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing, contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.pool import Pool

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, McpConfig, ServerSettings


def _app(database, *, journal_mode="WAL", token=None):
    """A Server that gives up on a lock quickly. A ``token`` turns access control on."""
    return create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}", busy_timeout_ms=50, journal_mode=journal_mode),
            runtime=RuntimeConfig(artifact_processing_families=()),
            auth=BearerAuthConfig(enabled=token is not None, token=token),
            access=AccessControlConfig(mode="disabled" if token is None else "enforced"),
            mcp=McpConfig(enabled=False),
        )
    )


@contextmanager
def _write_lock(database):
    """Another process that keeps SQLite's single write lock."""
    with closing(sqlite3.connect(database, isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        yield
        holder.execute("ROLLBACK")


@contextmanager
def _lock_after_first_commit(database):
    """Another process that locks the database as soon as the Server has committed something."""
    with closing(sqlite3.connect(database, isolation_level=None, check_same_thread=False)) as holder:

        def data_version():
            return holder.execute("PRAGMA data_version").fetchone()[0]

        before = data_version()

        def lock(_connection, _record):
            if not holder.in_transaction and data_version() != before:
                holder.execute("BEGIN EXCLUSIVE")

        event.listen(Pool, "checkin", lock)
        try:
            yield
        finally:
            event.remove(Pool, "checkin", lock)
        assert holder.in_transaction
        holder.execute("ROLLBACK")


@contextmanager
def _open_read(database):
    """Another process in the middle of a read, which stops a commit under a rollback journal."""
    with closing(sqlite3.connect(database, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM pc_scopes").fetchone()
        yield
        reader.execute("ROLLBACK")


def _topic(title):
    return {"title": title, "summary": f"{title} summary", "detail": f"# {title}\n{title} detail"}


def _assert_retryable(response):
    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == "1"
    assert response.headers["X-PowerContext-Request-ID"]
    assert response.json() == {
        "error": {
            "code": "storage_lock_contention",
            "message": "The database is busy with another write. Retry the request.",
            "details": None,
        }
    }


def test_a_create_that_loses_the_lock_stores_nothing_and_succeeds_when_repeated(tmp_path, caplog) -> None:
    database = tmp_path / "powercontext.db"
    with TestClient(_app(database)) as client:
        scope = client.get("/v1/scopes/default").json()["scope_id"]
        path = f"/v1/scopes/{scope}/artifacts"
        body = {"family": "topic-memory", "content": _topic("Build")}

        with _write_lock(database), caplog.at_level(logging.ERROR, logger="powercontext.server.app"):
            rejected = client.post(path, json=body)

        _assert_retryable(rejected)
        assert client.get(f"{path}/topic-memory").json()["items"] == []
        assert client.post(path, json=body).status_code == 201
        assert len(client.get(f"{path}/topic-memory").json()["items"]) == 1

    record = next(record for record in caplog.records if record.event == "application.operation.completed")
    assert (record.operation, record.outcome) == ("create_artifact", "failure")
    assert (record.error_code, record.status_code) == ("storage_lock_contention", 503)
    assert record.request_id == rejected.headers["X-PowerContext-Request-ID"]


def test_an_edit_that_loses_the_lock_keeps_its_precondition_usable(tmp_path) -> None:
    database = tmp_path / "powercontext.db"
    with TestClient(_app(database)) as client:
        scope = client.get("/v1/scopes/default").json()["scope_id"]
        created = client.post(
            f"/v1/scopes/{scope}/artifacts", json={"family": "topic-memory", "content": _topic("Before")}
        )
        path = created.headers["Location"]
        edit, precondition = {"content": _topic("After")}, {"If-Match": created.headers["ETag"]}

        with _write_lock(database):
            rejected = client.put(path, json=edit, headers=precondition)
            during = client.get(path)

        _assert_retryable(rejected)
        assert (during.status_code, during.json()["content"]["title"]) == (200, "Before")
        assert client.put(path, json=edit, headers=precondition).status_code == 200
        assert client.get(path).json()["content"]["title"] == "After"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/scopes", {"title": "Team", "summary": "Team", "idempotency_key": "team"}),
        ("/v1/sources/content", {"source_id": "note-1", "content": "The build uses uv."}),
        ("/v1/memory/remember", {"kind": "fact", "text": "The build uses uv."}),
    ],
)
def test_other_writes_answer_a_lost_lock_the_same_way(tmp_path, path, body) -> None:
    database = tmp_path / "powercontext.db"
    with TestClient(_app(database)) as client:
        scope = client.get("/v1/scopes/default").json()["scope_id"]
        body = body if path == "/v1/scopes" else {"scope_id": scope, **body}

        with _write_lock(database):
            rejected = client.post(path, json=body)

        _assert_retryable(rejected)
        assert client.post(path, json=body).is_success


def test_a_commit_that_loses_the_lock_to_a_reader_stores_nothing_and_succeeds_when_repeated(tmp_path) -> None:
    database = tmp_path / "powercontext.db"
    with TestClient(_app(database, journal_mode="DELETE")) as client:
        scope = client.get("/v1/scopes/default").json()["scope_id"]
        path = f"/v1/scopes/{scope}/artifacts"
        body = {"family": "topic-memory", "content": _topic("Build")}

        with _open_read(database):
            rejected = client.post(path, json=body)

        _assert_retryable(rejected)
        assert client.get(f"{path}/topic-memory").json()["items"] == []
        assert client.post(path, json=body).status_code == 201
        assert len(client.get(f"{path}/topic-memory").json()["items"]) == 1


def test_a_stored_memory_whose_result_cannot_be_read_does_not_invite_a_repeat(tmp_path) -> None:
    database = tmp_path / "powercontext.db"
    # Under a rollback journal, another process that commits also stops reads.
    app = _app(database, journal_mode="DELETE")
    with TestClient(app, raise_server_exceptions=False) as client:
        scope = client.get("/v1/scopes/default").json()["scope_id"]

        with _lock_after_first_commit(database):
            answer = client.post(
                "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": "The build uses uv."}
            )

        assert (answer.status_code, answer.json()["error"]["code"]) == (500, "internal_error")
        assert "Retry-After" not in answer.headers
        assert len(client.get(f"/v1/scopes/{scope}/artifacts/atomic-memory").json()["items"]) == 1


def test_an_audited_request_that_loses_the_lock_stays_retryable(tmp_path) -> None:
    database = tmp_path / "powercontext.db"
    with TestClient(_app(database, token="administrator")) as client:  # noqa: S106
        client.headers["Authorization"] = "Bearer administrator"
        scope = client.get("/v1/scopes/default").json()["scope_id"]
        path = f"/v1/scopes/{scope}/artifacts"
        # The first request for a Scope also stores the static administrator's access to it.
        assert client.post(path, json={"family": "topic-memory", "content": _topic("Test")}).status_code == 201
        body = {"family": "topic-memory", "content": _topic("Build")}

        # The audit of the request is committed before its business write.
        with _lock_after_first_commit(database):
            rejected = client.post(path, json=body)

        _assert_retryable(rejected)
        assert len(client.get(f"{path}/topic-memory").json()["items"]) == 1
        assert client.post(path, json=body).status_code == 201
        assert len(client.get(f"{path}/topic-memory").json()["items"]) == 2
