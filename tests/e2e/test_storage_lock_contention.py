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

"""A write that loses a database lock is answered as retryable, and the repeat stores it once."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing, contextmanager

import pytest
from fastapi.testclient import TestClient

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, McpConfig, ServerSettings


def _app(database):
    return create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}", busy_timeout_ms=50),
            runtime=RuntimeConfig(artifact_processing_families=()),
            auth=BearerAuthConfig(enabled=False),
            access=AccessControlConfig(mode="disabled"),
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
