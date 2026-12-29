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

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import BearerAuthConfig, McpConfig, ServerSettings


def test_artifact_handle_bind_and_resolve_public_path(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'handles.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        scope_id = client.get("/v1/scopes/default").json()["scope_id"]
        created = client.post(
            f"/v1/scopes/{scope_id}/artifacts",
            json={"family": "profile", "content": {"content": "# Chinese support agent"}},
        )
        assert created.status_code == 201
        artifact = created.json()
        path = f"/v1/scopes/{scope_id}/artifact-handles/profile/support-agent"
        expected = {
            "family": "profile",
            "key": "support-agent",
            "artifact": {
                "family": "profile",
                "artifact_id": artifact["artifact_id"],
                "revision": artifact["revision"],
            },
        }

        bound = client.put(
            path,
            json={"artifact_id": artifact["artifact_id"], "revision": artifact["revision"]},
        )
        assert bound.status_code == 200
        assert bound.json() == expected
        assert client.get(path).json() == expected

        artifact_path = f"/v1/scopes/{scope_id}/artifacts/profile/{artifact['artifact_id']}"
        revised = client.put(
            artifact_path,
            headers={"If-Match": created.headers["ETag"]},
            json={"content": {"content": "# English support agent"}},
        )
        assert revised.status_code == 200
        assert revised.json()["revision"] == 2
        assert client.get(path).json() == expected

        conflicting = client.put(
            path,
            json={"artifact_id": artifact["artifact_id"], "revision": revised.json()["revision"]},
        )
        assert conflicting.status_code == 409
        assert conflicting.json()["error"]["details"] == {"kind": "artifact_handle"}

        missing = client.get(f"/v1/scopes/{scope_id}/artifact-handles/profile/missing")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "artifact_handle_not_found"


@pytest.mark.parametrize("binding_kind", ["durable", "default"])
def test_missing_binding_target_is_a_conflict_without_fallback_or_replacement(tmp_path, binding_kind) -> None:
    database_path = tmp_path / "missing-target.db"
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database_path}"),
            mcp=McpConfig(enabled=False),
        )
    )
    key = {"integration": "test", "kind": "session", "external_id": "missing-target"}
    fallback_key = {**key, "external_id": "fallback"}
    with TestClient(app) as client:
        default_id = client.get("/v1/scopes/default").json()["scope_id"]
        missing_id = client.post(
            "/v1/scopes", json={"title": "Missing", "summary": "Lost scope", "idempotency_key": "missing"}
        ).json()["scope_id"]
        assert client.put("/v1/scope-bindings", json={"key": key, "scope_id": missing_id}).status_code == 200
        assert client.put("/v1/scope-bindings", json={"key": fallback_key, "scope_id": default_id}).status_code == 200
        if binding_kind == "default":
            assert client.put("/v1/scopes/default", json={"scope_id": missing_id}).status_code == 200

        # Simulate out-of-band data loss; normal writes enforce foreign keys.
        with sqlite3.connect(database_path) as connection:
            connection.execute("DELETE FROM pc_scopes WHERE scope_id = ?", (missing_id,))

        scope_count = len(client.get("/v1/scopes").json()["items"])
        request = {"binding_keys": [key, fallback_key]} if binding_kind == "durable" else {}
        for _ in range(2):
            response = client.post("/v1/scope-bindings/resolve", json=request)
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "scope_binding_target_missing"
        if binding_kind == "default":
            response = client.get("/v1/scopes/default")
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "scope_binding_target_missing"

        # Direct lookup has no persisted binding provenance and remains a 404.
        response = client.post("/v1/scope-bindings/resolve", json={"explicit_scope_id": missing_id})
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "scope_not_found"
        response = client.post("/v1/scope-bindings/resolve", json={"allow_default": False})
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "scope_not_found"
        assert len(client.get("/v1/scopes").json()["items"]) == scope_count


def test_subject_source_rejects_a_missing_persisted_binding_target(tmp_path) -> None:
    database_path = tmp_path / "subject-target.db"
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database_path}"),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        origin = client.get("/v1/scopes/default").json()["scope_id"]
        path = f"/v1/scopes/{origin}/subject-sources"
        request = {"content": "Prefer concise answers.", "subject_key": "user-1"}
        created = client.post(path, json=request)
        assert created.status_code == 201
        target = created.json()["subject_scope_id"]
        with sqlite3.connect(database_path) as connection:
            connection.execute("DELETE FROM pc_scopes WHERE scope_id = ?", (target,))
        scope_count = len(client.get("/v1/scopes").json()["items"])
        for _ in range(2):
            response = client.post(path, json=request)
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "scope_binding_target_missing"
        assert len(client.get("/v1/scopes").json()["items"]) == scope_count


def test_scope_discovery_filters_one_explicit_field_in_sql_and_paginates(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'scope-query.db'}"),
            auth=BearerAuthConfig(enabled=False),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        created = client.post(
            "/v1/scopes",
            json={
                "title": "ＰowerContext title",  # noqa: RUF001 - preserve database-native width semantics
                "summary": "Needle résumé 中文 %_*",
                "external_references": [{"kind": "repository", "value": "https://github.com/OceanBase/PowerContext"}],
                "idempotency_key": "needle",
            },
        ).json()
        scope_id = created["scope_id"]
        fragment = scope_id[4:12]
        second = client.post(
            "/v1/scopes",
            json={
                "title": "PowerContext child",
                "summary": "Child scope",
                "parent_scope_id": scope_id,
                "idempotency_key": "child",
            },
        ).json()
        binding_key = {"integration": "codex", "kind": "session", "external_id": "Workspace-PowerContext"}
        assert client.put("/v1/scope-bindings", json={"key": binding_key, "scope_id": scope_id}).status_code == 200

        matched = client.get(
            "/v1/scopes",
            params={"query": f"  {fragment}  ", "query_field": "scope_id"},
        )
        assert [item["scope_id"] for item in matched.json()["items"]] == [scope_id]
        assert client.get("/v1/scopes", params={"query": "ＰowerContext", "query_field": "title"}).json()["items"]  # noqa: RUF001
        assert client.get("/v1/scopes", params={"query": "powercontext", "query_field": "title"}).json()["items"] == []
        assert [
            item["scope_id"]
            for item in client.get("/v1/scopes", params={"query": "PowerContext", "query_field": "title"}).json()[
                "items"
            ]
        ] == [second["scope_id"]]
        for query in ("résumé", "中文", "%_*"):
            assert client.get("/v1/scopes", params={"query": query, "query_field": "summary"}).json()["items"]
        assert client.get("/v1/scopes", params={"query": "resume", "query_field": "summary"}).json()["items"] == []
        assert (
            client.get(
                "/v1/scopes", params={"query": "OceanBase/PowerContext", "query_field": "external_reference_value"}
            ).json()["items"][0]["scope_id"]
            == scope_id
        )
        assert (
            client.get(
                "/v1/scopes",
                params={
                    "query": "Workspace-PowerContext",
                    "query_field": "binding_external_id",
                    "binding_integration": "codex",
                    "binding_kind": "session",
                },
            ).json()["items"][0]["scope_id"]
            == scope_id
        )
        assert [
            item["scope_id"] for item in client.get("/v1/scopes", params={"parent_scope_id": scope_id}).json()["items"]
        ] == [second["scope_id"]]
        assert client.get("/v1/scopes", params={"query": "%_*", "query_field": "title"}).json()["items"] == []

        first_page = client.get("/v1/scopes", params={"limit": 1}).json()
        assert len(first_page["items"]) == 1
        assert first_page["next_cursor"]
        second_page = client.get("/v1/scopes", params={"limit": 1, "cursor": first_page["next_cursor"]}).json()
        assert second_page["items"][0]["scope_id"] > first_page["items"][0]["scope_id"]

        assert len(client.get("/v1/scopes", params={"query": "   "}).json()["items"]) == 3
        assert client.get("/v1/scopes", params={"query": fragment}).status_code == 422
        assert client.get("/v1/scopes", params={"query_field": "scope_id"}).status_code == 422
        assert client.get("/v1/scopes?query=one&query=two").status_code == 422
        assert client.get("/v1/scopes", params={"title": "Needle"}).status_code == 422


def test_scope_discovery_cursor_handles_expanding_unicode_query(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'unicode-query.db'}"),
            auth=BearerAuthConfig(enabled=False),
            mcp=McpConfig(enabled=False),
        )
    )
    query = "\ufdfa" * 256
    with TestClient(app) as client:
        scope_ids = set()
        for index in range(2):
            created = client.post(
                "/v1/scopes",
                json={"title": query, "summary": "Unicode pagination", "idempotency_key": f"unicode-{index}"},
            )
            assert created.status_code == 201, created.text
            scope_ids.add(created.json()["scope_id"])
        params = {"query": query, "query_field": "title", "limit": 1}
        first = client.get("/v1/scopes", params=params)
        assert first.status_code == 200, first.text
        cursor = first.json()["next_cursor"]
        assert cursor and len(cursor) <= 4096
        second = client.get("/v1/scopes", params=params | {"cursor": cursor})
        assert second.status_code == 200, second.text
        assert second.json()["next_cursor"] is None
        assert {item["scope_id"] for page in (first, second) for item in page.json()["items"]} == scope_ids
        changed = client.get("/v1/scopes", params=params | {"cursor": cursor, "query": "other"})
        assert changed.status_code == 400, changed.text
        assert changed.json()["error"]["code"] == "invalid_cursor"


def test_scope_http_flow_resolves_default_durable_and_observation_ranges(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        default = client.get("/v1/scopes/default")
        assert default.status_code == 200
        default_scope_id = default.json()["scope_id"]

        root = client.post(
            "/v1/scopes",
            json={"title": "Feature", "summary": "Feature result", "idempotency_key": "feature"},
        )
        assert root.status_code == 201
        root_scope_id = root.json()["scope_id"]
        child = client.post(
            "/v1/scopes",
            json={
                "title": "Validation",
                "summary": "Independent validation",
                "parent_scope_id": root_scope_id,
                "idempotency_key": "validation",
            },
        )
        assert child.status_code == 201
        child_scope_id = child.json()["scope_id"]

        binding_key = {"integration": "codex", "kind": "session", "external_id": "session-1"}
        workspace_key = {"integration": "codex", "kind": "workspace", "external_id": "workspace-1"}
        assert (
            client.put(
                "/v1/scope-bindings",
                json={"key": binding_key, "scope_id": child_scope_id},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/v1/scope-bindings",
                json={"key": workspace_key, "scope_id": root_scope_id},
            ).status_code
            == 200
        )
        resolved = client.post(
            "/v1/scope-bindings/resolve",
            json={"binding_keys": [binding_key, workspace_key]},
        )
        assert resolved.status_code == 200
        assert resolved.json()["scope_id"] == child_scope_id
        workspace = client.post(
            "/v1/scope-bindings/resolve",
            json={"binding_keys": [workspace_key]},
        )
        assert workspace.json()["scope_id"] == root_scope_id

        subtree = client.post(
            "/v1/scopes/selection/resolve",
            json={"selection": {"mode": "subtree", "root_scope_id": root_scope_id}},
        )
        assert [scope["scope_id"] for scope in subtree.json()["items"]] == [root_scope_id, child_scope_id]
        all_scopes = client.post(
            "/v1/scopes/selection/resolve",
            json={"selection": {"mode": "all"}},
        )
        assert {scope["scope_id"] for scope in all_scopes.json()["items"]} == {
            default_scope_id,
            root_scope_id,
            child_scope_id,
        }


def test_scope_http_flow_rejects_stale_metadata_and_invalid_selection(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        created = client.post(
            "/v1/scopes",
            json={"title": "Work", "summary": "Initial", "idempotency_key": "work"},
        ).json()
        request = {
            "expected_version": created["version"],
            "title": "Work",
            "summary": "Updated",
        }
        scope_path = f"/v1/scopes/{created['scope_id']}"
        fetched = client.get(scope_path)
        assert fetched.status_code == 200
        assert fetched.json() == created

        assert client.put(scope_path, json=request).status_code == 200
        stale = client.put(scope_path, json=request)
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "scope_version_conflict"

        invalid = client.post(
            "/v1/scopes/selection/resolve",
            json={"selection": {"mode": "exact", "scope_ids": []}},
        )
        assert invalid.status_code == 422


def test_scope_http_flow_rejects_incomplete_memory_publication(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        source_scope_id = client.post(
            "/v1/scopes",
            json={"title": "Source", "summary": "Working state", "idempotency_key": "source"},
        ).json()["scope_id"]
        target_scope_id = client.post(
            "/v1/scopes",
            json={"title": "Target", "summary": "Accepted state", "idempotency_key": "target"},
        ).json()["scope_id"]
        memory = client.post(
            "/v1/memory/remember",
            json={"scope_id": source_scope_id, "kind": "decision", "text": "Publish the accepted decision."},
        ).json()["records"][0]["artifact"]
        request = {
            "source": {"scope_id": source_scope_id, "artifact": memory},
            "target_scope_id": target_scope_id,
            "idempotency_key": "accepted-decision",
        }

        rejected = client.post("/v1/artifact-publications", json=request)
        repeated = client.post("/v1/artifact-publications", json=request)

        assert rejected.status_code == 422
        assert repeated.status_code == 422
        assert rejected.json() == repeated.json()
        assert rejected.json()["error"] == {
            "code": "artifact_publication_unsupported",
            "message": "The Artifact family cannot be published as complete target state.",
            "details": {"family": "atomic-memory"},
        }


@pytest.mark.parametrize("target_has_profile", [False, True])
def test_scope_http_rejects_profile_publication(tmp_path, target_has_profile) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'profile-copy.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        scope_ids = [
            client.post("/v1/scopes", json={"title": name, "summary": name, "idempotency_key": name}).json()["scope_id"]
            for name in ("Source", "Target")
        ]
        source_id, target_id = scope_ids
        for sid in scope_ids if target_has_profile else scope_ids[:1]:
            assert (
                client.post(
                    f"/v1/scopes/{sid}/artifacts", json={"family": "profile", "content": {"content": "# Profile"}}
                ).status_code
                == 201
            )
        target_path = f"/v1/scopes/{target_id}/artifacts/profile/profile"
        before = client.get(target_path)
        request = {
            "source": {
                "scope_id": source_id,
                "artifact": {"family": "profile", "artifact_id": "profile", "revision": 1},
            },
            "target_scope_id": target_id,
            "idempotency_key": "profile-copy",
        }
        for _ in range(2):
            response = client.post("/v1/artifact-publications", json=request)
            assert response.status_code == 422
            assert response.json()["error"] == {
                "code": "artifact_publication_unsupported",
                "message": "Profile artifacts cannot be copied or published across Scopes.",
                "details": {"family": "profile"},
            }
        after = client.get(target_path)
        assert after.status_code == before.status_code
        assert after.json() == before.json()


def test_data_plane_rejects_an_unknown_scope(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        response = client.post(
            "/v1/memory/search",
            json={"scope_id": "scp_unknown", "query": "prior decision"},
        )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "scope_not_found"


def _initialize_managed_database(settings: ServerSettings) -> None:
    from powercontext.builtin.persistence.migrations.deployment import deployment_runner

    runner = deployment_runner(settings)
    plan = runner.plan()
    runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)


def _run_scope_descriptors_maintenance(db_path: Path, env_file: Path, *, extra_env: str = "") -> None:
    import json

    from typer.testing import CliRunner

    from powercontext.server.database_migration import app as db_migrate_app

    env_file.write_text(
        f"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{db_path}\n{extra_env}",
        encoding="utf-8",
    )
    cli = CliRunner()

    plan_res = cli.invoke(db_migrate_app, ["plan", "--bundle", "scope-descriptors", "--env-file", str(env_file)])
    assert plan_res.exit_code == 0, plan_res.output
    plan_payload = json.loads(plan_res.stdout)
    assert plan_payload["state"] == "migration_required"

    apply_res = cli.invoke(
        db_migrate_app,
        [
            "apply",
            "--bundle",
            "scope-descriptors",
            "--env-file",
            str(env_file),
            "--backup",
            "auto",
            "--plan-id",
            plan_payload["plan_id"],
            "--yes",
            "--maintenance-confirmed",
        ],
    )
    assert apply_res.exit_code == 0, apply_res.output
    apply_payload = json.loads(apply_res.stdout)
    assert apply_payload["changed"] is True

    verify_res = cli.invoke(db_migrate_app, ["verify", "--bundle", "scope-descriptors", "--env-file", str(env_file)])
    assert verify_res.exit_code == 0, verify_res.output
    verify_payload = json.loads(verify_res.stdout)
    assert verify_payload["state"] == "ready"


def test_historical_scope_backfill_upgrades_without_422(tmp_path) -> None:
    db_path = tmp_path / "historical_upgrade.db"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        mcp=McpConfig(enabled=False),
    )
    _initialize_managed_database(settings)

    with TestClient(create_server_app(settings=settings)) as client:
        valid = client.post(
            "/v1/scopes",
            json={"title": "Valid Scope", "summary": "Valid Metadata", "idempotency_key": "valid-1"},
        )
        assert valid.status_code == 201
        valid_id = valid.json()["scope_id"]

    # Historical state: a source carries a scope ID before Scope was stored as separate entity
    historical_scope_id = "scp_historical_legacy"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO pc_sources (scope_id, source_type, source_id, payload, journal_position) "
            "VALUES (?, 'message', 'msg-1', ?, 1)",
            (historical_scope_id, b'{"text":"Legacy content"}'),
        )
        conn.execute("DELETE FROM pc_scopes WHERE scope_id = ?", (historical_scope_id,))

    # Upgrade through supported db-migrate maintenance
    _run_scope_descriptors_maintenance(db_path, tmp_path / "historical.env")

    # Calling unfiltered GET /v1/scopes must return 200 with both scopes
    with TestClient(create_server_app(settings=settings)) as client:
        response = client.get("/v1/scopes", params={"limit": 50})
        assert response.status_code == 200
        items = {item["scope_id"]: item for item in response.json()["items"]}

        assert valid_id in items
        assert items[valid_id]["title"] == "Valid Scope"
        assert items[valid_id]["summary"] == "Valid Metadata"

        assert historical_scope_id in items
        assert items[historical_scope_id]["title"] == historical_scope_id
        assert items[historical_scope_id]["summary"] == historical_scope_id


def test_ready_database_repairs_invalid_descriptors(tmp_path) -> None:
    db_path = tmp_path / "ready_repair.db"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        mcp=McpConfig(enabled=False),
    )
    _initialize_managed_database(settings)

    with TestClient(create_server_app(settings=settings)) as client:
        valid = client.post(
            "/v1/scopes",
            json={"title": "Keep Valid", "summary": "Keep Summary", "idempotency_key": "valid-2"},
        )
        assert valid.status_code == 201
        valid_id = valid.json()["scope_id"]

    # Inject an invalid descriptor with empty strings into a ready database
    invalid_id = "scp_needs_repair"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO pc_scopes (scope_id, title, summary, scope_id_search, title_search, summary_search, version) "
            "VALUES (?, '', '', ?, '', '', 1)",
            (invalid_id, invalid_id),
        )

    # Server restarts against the ready database; read fallback recovers the descriptor while startup stays read-only
    with TestClient(create_server_app(settings=settings)) as client:
        response = client.get("/v1/scopes", params={"limit": 50})
        assert response.status_code == 200
        items = {item["scope_id"]: item for item in response.json()["items"]}

        assert valid_id in items
        assert items[valid_id]["title"] == "Keep Valid"
        assert items[valid_id]["summary"] == "Keep Summary"

        assert invalid_id in items
        assert items[invalid_id]["title"] == invalid_id
        assert items[invalid_id]["summary"] == invalid_id

    # Managed startup did not write to the database (persistent repair belongs to explicit maintenance)
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT title, summary FROM pc_scopes WHERE scope_id = ?", (invalid_id,)).fetchone()
        assert row == ("", "")

    # Explicit managed maintenance persistently repairs the stored descriptor
    _run_scope_descriptors_maintenance(db_path, tmp_path / "ready.env")

    with sqlite3.connect(db_path) as conn:
        repaired = conn.execute("SELECT title, summary FROM pc_scopes WHERE scope_id = ?", (invalid_id,)).fetchone()
        assert repaired == (invalid_id, invalid_id)


def test_managed_startup_succeeds_under_concurrent_database_write(tmp_path) -> None:
    db_path = tmp_path / "concurrent_write.db"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        mcp=McpConfig(enabled=False),
    )

    with TestClient(create_server_app(settings=settings)) as client:
        res = client.post(
            "/v1/scopes",
            json={"title": "Primary Scope", "summary": "Primary Summary", "idempotency_key": "c-1"},
        )
        assert res.status_code == 201

    # Simulate an active write transaction
    with sqlite3.connect(db_path, timeout=1.0) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO pc_scopes (scope_id, title, summary, scope_id_search, title_search, summary_search, version) "
            "VALUES ('scp_concurrent', 'Concurrent', 'Summary', 'scp_concurrent', 'Concurrent', 'Summary', 1)"
        )

        # Managed startup remains read-only and succeeds without write-lock collisions
        with TestClient(create_server_app(settings=settings)) as client:
            response = client.get("/v1/scopes", params={"limit": 50})
            assert response.status_code == 200

        writer.execute("COMMIT")


def test_scope_descriptors_backfill_ignores_access_audit(tmp_path) -> None:
    db_path = tmp_path / "audit_probe.db"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        mcp=McpConfig(enabled=False),
    )
    _initialize_managed_database(settings)

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO pc_access_audit ("
            "event_id, occurred_at, transport, operation, principal_type, principal_id, "
            "action, resource_type, scope_id, allowed, reason_code"
            ") VALUES ("
            "'evt-1', '2026-12-01T00:00:00Z', 'http', 'access.check', 'user', 'u-1', "
            "'scope.read', 'scope', 'scp_denied_probe_only', 0, 'no-matching-binding'"
            ")"
        )
        # Also insert an invalid pc_scopes row so maintenance has work to apply
        conn.execute(
            "INSERT INTO pc_scopes (scope_id, title, summary, scope_id_search, title_search, summary_search, version) "
            "VALUES ('scp_blank', '', '', 'scp_blank', '', '', 1)"
        )

    _run_scope_descriptors_maintenance(db_path, tmp_path / "audit.env")

    with sqlite3.connect(db_path) as conn:
        probe_row = conn.execute("SELECT scope_id FROM pc_scopes WHERE scope_id = 'scp_denied_probe_only'").fetchone()
        assert probe_row is None


def test_scope_descriptors_repair_handles_unicode_and_control_whitespace(tmp_path) -> None:
    db_path = tmp_path / "whitespace.db"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        mcp=McpConfig(enabled=False),
    )
    _initialize_managed_database(settings)

    with sqlite3.connect(db_path) as conn:
        for sid, blank in (
            ("scp_empty", ""),
            ("scp_ctrl_ws", "\t\n"),
            ("scp_ideographic_ws", "\u3000"),
        ):
            conn.execute(
                "INSERT INTO pc_scopes (scope_id, title, summary, scope_id_search, title_search, summary_search, version) "
                "VALUES (?, ?, ?, ?, ?, ?, 1)",
                (sid, blank, blank, blank, blank, blank),
            )

    _run_scope_descriptors_maintenance(db_path, tmp_path / "ws.env")

    with sqlite3.connect(db_path) as conn:
        for sid in ("scp_empty", "scp_ctrl_ws", "scp_ideographic_ws"):
            row = conn.execute(
                "SELECT title, summary, scope_id_search, title_search, summary_search "
                "FROM pc_scopes WHERE scope_id = ?",
                (sid,),
            ).fetchone()
            assert row == (sid, sid, sid, sid, sid)


def test_scope_descriptors_repair_preserves_registered_vector_profile(tmp_path) -> None:
    from typer.testing import CliRunner

    from powercontext.builtin.persistence.migrations.vector_profile import read_embedding_profile
    from powercontext.builtin.runtime.config import InferenceConfig
    from powercontext.server.database_migration import app as db_migrate_app

    db_path = tmp_path / "vector_scope_repair.db"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        inference=InferenceConfig(
            embedding_model="openai:test-vector-1024",
            embedding_profile_id="test-vector-1024-unit",
            embedding_dimension=1024,
            embedding_normalization="unit",
        ),
        mcp=McpConfig(enabled=False),
    )
    _initialize_managed_database(settings)

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO pc_scopes (scope_id, title, summary, scope_id_search, title_search, summary_search, version) "
            "VALUES ('scp_vec_blank', '', '', 'scp_vec_blank', '', '', 1)"
        )

    # Omitting embedding config on a vector database must still fail admission cleanly.
    omitted_env = tmp_path / "omitted.env"
    omitted_env.write_text(
        f"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{db_path}\n",
        encoding="utf-8",
    )
    omitted_res = CliRunner().invoke(
        db_migrate_app,
        ["plan", "--bundle", "scope-descriptors", "--env-file", str(omitted_env)],
    )
    assert omitted_res.exit_code != 0

    vector_env = (
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL=openai:test-vector-1024\n"
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID=test-vector-1024-unit\n"
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION=1024\n"
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_NORMALIZATION=unit\n"
    )
    _run_scope_descriptors_maintenance(db_path, tmp_path / "vector.env", extra_env=vector_env)

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT title, summary, scope_id_search, title_search, summary_search "
            "FROM pc_scopes WHERE scope_id = 'scp_vec_blank'",
        ).fetchone()
        assert row == ("scp_vec_blank", "scp_vec_blank", "scp_vec_blank", "scp_vec_blank", "scp_vec_blank")

    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as sa_conn:
            stored = read_embedding_profile(sa_conn)
            assert stored is not None
            assert stored.profile_id == "test-vector-1024-unit"
            assert stored.dimension == 1024
    finally:
        engine.dispose()


def test_scope_descriptors_rejects_incompatible_processing_configuration(tmp_path) -> None:
    import json

    from typer.testing import CliRunner

    from powercontext.builtin.persistence.migrations import MigrationError
    from powercontext.builtin.persistence.migrations.deployment import deployment_runner
    from powercontext.server.database_migration import app as db_migrate_app
    from powercontext.server.settings import RuntimeConfig

    db_path = tmp_path / "incompatible_processing.db"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        mcp=McpConfig(enabled=False),
    )
    _initialize_managed_database(settings)

    env_file = tmp_path / "scope_descriptors.env"
    env_file.write_text(
        (
            f"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\n"
            f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{db_path}\n"
            "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SUPERVISOR_MODE=dedicated\n"
        ),
        encoding="utf-8",
    )
    cli = CliRunner()
    verify_res = cli.invoke(db_migrate_app, ["verify", "--bundle", "scope-descriptors", "--env-file", str(env_file)])
    assert verify_res.exit_code != 0, verify_res.output
    assert json.loads(verify_res.stdout)["error"] == "incompatible_processing_configuration"

    incompatible_settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        mcp=McpConfig(enabled=False),
        runtime=RuntimeConfig(artifact_processing_supervisor_mode="dedicated"),
    )
    with pytest.raises(MigrationError) as raised:
        deployment_runner(incompatible_settings, bundle="scope-descriptors").apply(
            accepted=True,
            maintenance_confirmed=True,
        )
    assert raised.value.code == "incompatible_processing_configuration"


def test_scope_descriptors_resource_versions_and_loads_after_freeze(tmp_path) -> None:
    import hashlib
    import json
    import shutil

    import schema_release as schema

    from powercontext.builtin.persistence.migrations import MigrationBundle
    from powercontext.builtin.persistence.migrations.maintenance import MaintenanceConnections
    from powercontext.builtin.persistence.migrations.scope_descriptors import ScopeDescriptorsMigrationRunner

    repo_root = Path(__file__).resolve().parents[1]
    copy_root = tmp_path / "repo"
    migrations_dir = copy_root / "src/powercontext/builtin/persistence/migrations"
    shutil.copytree(repo_root / schema.SERVER, copy_root / schema.SERVER)
    shutil.copytree(
        repo_root / "src/powercontext/builtin/persistence/migrations/server_sources",
        migrations_dir / "server_sources",
    )

    upgrade_support = json.loads((repo_root / "release/upgrade-support.json").read_text(encoding="utf-8"))
    upgrade_support["target_version"] = "1.6.5"
    (copy_root / "release").mkdir(parents=True, exist_ok=True)
    (copy_root / "release/upgrade-support.json").write_text(
        json.dumps(upgrade_support, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (copy_root / "openapi").mkdir(parents=True, exist_ok=True)
    (copy_root / "openapi/powercontext.yaml").write_text("info:\n  version: 1.6.5\n", encoding="utf-8")

    assert schema.freeze(copy_root, "1.6.5") == "v1_6_5"

    resources = copy_root / schema.SERVER
    frozen_module = resources / "scope_descriptors_v1_6_5.py"
    assert frozen_module.is_file()
    assert not (resources / "scope_descriptors_000.py").exists()

    manifest = json.loads((resources / "manifest.json").read_text(encoding="utf-8"))
    step = next(item for item in manifest["domain_steps"] if item["id"] == "scope_descriptors")
    assert step["revision"] == "v1_6_5"
    assert step["module"] == "scope_descriptors_v1_6_5.py"

    frozen_bundle = MigrationBundle(resources)
    runner = ScopeDescriptorsMigrationRunner(
        MaintenanceConnections(SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'frozen.db'}")),
        frozen_bundle,
        configuration={"processing_manifest": {}},
        evidence_directory=tmp_path / "evidence",
    )
    expected_impl = hashlib.sha256(
        (repo_root / "src/powercontext/builtin/persistence/migrations/scope_descriptors.py").read_bytes()
        + frozen_module.read_bytes()
    ).hexdigest()
    assert runner._checksum_inputs["implementation"] == expected_impl
    assert callable(runner._module["count_invalid_scope_descriptors"])
    assert callable(runner._module["repair_scope_descriptors"])


def test_scope_descriptors_excludes_retained_prepare_diagnostics(tmp_path) -> None:
    from sqlalchemy import create_engine

    from powercontext.builtin.persistence.migrations.scope_descriptors import (
        count_invalid_scope_descriptors,
        repair_scope_descriptors,
    )

    db_path = tmp_path / "retained_diag.db"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        mcp=McpConfig(enabled=False),
    )
    _initialize_managed_database(settings)

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO pc_context_prepare_diagnostics "
            "(record_id,scope_id,started_at,finished_at,duration_ms,status,query_digest,requested_max_bytes,"
            "diagnostics_payload,query_text) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "diag_1",
                "scp_deleted_diag",
                "2026-11-01",
                "2026-11-01",
                1.0,
                "empty",
                "sha256:" + "0" * 64,
                8000,
                b"{}",
                "query",
            ),
        )
        conn.commit()

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as sa_conn:
            assert count_invalid_scope_descriptors(sa_conn) == 0
            repair_scope_descriptors(sa_conn)
    finally:
        engine.dispose()

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT 1 FROM pc_scopes WHERE scope_id = 'scp_deleted_diag'").fetchone() is None


def test_scope_descriptors_allows_repairable_missing_scope_foreign_keys(tmp_path) -> None:
    from powercontext.builtin.persistence.migrations.deployment import deployment_runner

    db_path = tmp_path / "missing_scope_fk.db"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        mcp=McpConfig(enabled=False),
    )
    _initialize_managed_database(settings)

    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO pc_scope_bindings (integration, kind, external_id, external_id_search, scope_id) "
            "VALUES ('codex', 'workspace', 'ws-missing', 'ws-missing', 'scp_missing_fk')"
        )
        conn.commit()

    runner = deployment_runner(settings, bundle="scope-descriptors")
    plan = runner.plan(backup_policy="skip")
    assert plan.state != "ready"
    result = runner.apply(
        plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True, backup_policy="skip", accept_no_backup=True
    )
    assert result.changed is True

    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT title, summary FROM pc_scopes WHERE scope_id = 'scp_missing_fk'").fetchone()
        assert row == ("scp_missing_fk", "scp_missing_fk")


def test_scope_descriptors_rejects_missing_referenced_scope_foreign_key(tmp_path) -> None:
    from powercontext.builtin.persistence.migrations import MigrationError
    from powercontext.builtin.persistence.migrations.deployment import deployment_runner

    db_path = tmp_path / "missing_referenced_scope_fk.db"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        mcp=McpConfig(enabled=False),
    )
    _initialize_managed_database(settings)

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO pc_scopes (scope_id, title, summary, scope_id_search, title_search, summary_search, version) "
            "VALUES ('scp_owner', 'Owner', 'Owner', 'scp_owner', 'Owner', 'Owner', 1)"
        )
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO pc_scope_context_references (scope_id, referenced_scope_id) "
            "VALUES ('scp_owner', 'scp_missing_ref')"
        )
        conn.commit()

    runner = deployment_runner(settings, bundle="scope-descriptors")
    with pytest.raises(MigrationError, match="verification_failed"):
        runner.plan(backup_policy="skip")
    with pytest.raises(MigrationError, match="verification_failed"):
        runner.verify()


def test_server_bundle_upgrade_from_v1_6_4_repairs_and_backfills_scope_descriptors(tmp_path) -> None:
    import json
    import shutil

    from powercontext.builtin.persistence.migrations.bundle import MigrationBundle
    from powercontext.builtin.persistence.migrations.deployment import server_bundle
    from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
    from powercontext.builtin.runtime.config import BuiltinConfig
    from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest

    current = server_bundle()
    previous_dir = tmp_path / "v1_6_4_bundle"
    shutil.copytree(current.directory, previous_dir, ignore=shutil.ignore_patterns("__pycache__"))
    manifest_path = previous_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    appended = current.revisions[current.revisions.index("v1_6_4") + 1 :]
    removed_steps = [step for step in manifest["domain_steps"] if step["revision"] in appended]
    manifest["domain_steps"] = [step for step in manifest["domain_steps"] if step["revision"] not in appended]
    retained_resources = set()
    for rev in list(manifest["revision_resources"]):
        if rev in appended:
            manifest["revision_resources"].pop(rev)
    for resources in manifest["revision_resources"].values():
        retained_resources.update(resources)
    for step in manifest["domain_steps"]:
        retained_resources.update((step["module"], *step.get("resources", ())))
    for rev in appended:
        for step in removed_steps:
            if step["revision"] == rev:
                for rel in (step["module"], *step.get("resources", ())):
                    if rel not in retained_resources and (previous_dir / rel).exists():
                        (previous_dir / rel).unlink()
        script_rel = Path(current.script.get_revision(rev).path).relative_to(current.snapshot_directory)
        (previous_dir / script_rel).unlink()
        (previous_dir / "mysql" / "versions" / f"{rev}.py").unlink()
        manifest["sqlite_fingerprints"].pop(rev, None)
        manifest["domain_readiness"].pop(rev, None)
    manifest["mysql_state_layouts"] = [
        name for name in manifest["mysql_state_layouts"] if name != "schemas/mysql-000.json"
    ]
    manifest["affected_objects"] = [
        name for name in manifest["affected_objects"] if name != "ix_pc_dream_operation_list"
    ]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    previous = MigrationBundle(previous_dir)
    assert previous.head == "v1_6_4"

    configuration = {"processing_manifest": canonical_processing_manifest(BuiltinConfig()), "embedding_enabled": False}
    db_path = tmp_path / "upgrade_from_v1_6_4.db"
    old = SQLiteMigrationRunner(db_path, previous, configuration=configuration)
    assert old.apply(plan_id=old.plan().plan_id, accepted=True, maintenance_confirmed=True).revision == "v1_6_4"

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO pc_scopes (scope_id, title, summary, scope_id_search, title_search, summary_search, version) "
            "VALUES ('scp_valid', 'Valid Title', 'Valid Summary', 'scp_valid', 'Valid Title', 'Valid Summary', 1)"
        )
        conn.execute(
            "INSERT INTO pc_scopes (scope_id, title, summary, scope_id_search, title_search, summary_search, version) "
            "VALUES ('scp_blank', '', '', 'scp_blank', '', '', 1)"
        )
        conn.execute(
            "INSERT INTO pc_sources (scope_id, source_type, source_id, payload, journal_position) "
            "VALUES ('scp_missing', 'message', 'msg-1', ?, 1)",
            (b'{"text":"legacy"}',),
        )
        conn.commit()

    upgraded = SQLiteMigrationRunner(db_path, current, configuration=configuration)
    plan = upgraded.plan()
    assert plan.source_revision == "v1_6_4"
    assert plan.target_revision == "000"
    assert "scope_descriptors" in plan.domain_steps
    result = upgraded.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    assert result.revision == "000"
    assert upgraded.verify().state == "ready"

    with sqlite3.connect(db_path) as conn:
        rows = {
            row[0]: row[1:]
            for row in conn.execute(
                "SELECT scope_id, title, summary, scope_id_search, title_search, summary_search FROM pc_scopes"
            ).fetchall()
        }
        assert rows["scp_valid"] == ("Valid Title", "Valid Summary", "scp_valid", "Valid Title", "Valid Summary")
        assert rows["scp_blank"] == ("scp_blank", "scp_blank", "scp_blank", "scp_blank", "scp_blank")
        assert rows["scp_missing"] == ("scp_missing", "scp_missing", "scp_missing", "scp_missing", "scp_missing")
        assert [row[2] for row in conn.execute("PRAGMA index_info(ix_pc_dream_operation_list)")] == [
            "scope_id",
            "operation",
            "accepted_at",
            "run_id",
        ]


def test_scope_descriptors_plan_fingerprint_changes_when_missing_scope_changes(tmp_path) -> None:
    from powercontext.builtin.persistence.migrations import MigrationError
    from powercontext.builtin.persistence.migrations.deployment import deployment_runner

    db_path = tmp_path / "fingerprint_drift.db"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
        mcp=McpConfig(enabled=False),
    )
    _initialize_managed_database(settings)

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO pc_scopes (scope_id, title, summary, scope_id_search, title_search, summary_search, version) "
            "VALUES ('scp_blank_fp', '', '', 'scp_blank_fp', '', '', 1)"
        )
        conn.commit()

    runner = deployment_runner(settings, bundle="scope-descriptors")
    plan1 = runner.plan(backup_policy="skip")
    assert plan1.state != "ready"

    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO pc_scope_bindings (integration, kind, external_id, external_id_search, scope_id) "
            "VALUES ('codex', 'workspace', 'ws-drift', 'ws-drift', 'scp_missing_after_plan')"
        )
        conn.commit()

    plan2 = runner.plan(backup_policy="skip")
    assert plan2.plan_id != plan1.plan_id
    with pytest.raises(MigrationError) as raised:
        runner.apply(
            plan_id=plan1.plan_id,
            accepted=True,
            maintenance_confirmed=True,
            backup_policy="skip",
            accept_no_backup=True,
        )
    assert raised.value.code == "plan_changed"


def test_missing_scope_ids_uses_database_collation_not_exists(tmp_path) -> None:
    from sqlalchemy import create_engine

    from powercontext.builtin.persistence.migrations.scope_descriptors import _FROZEN_MODULE

    db_path = tmp_path / "rtrim_collation.db"
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TABLE pc_scopes ("
                "scope_id TEXT PRIMARY KEY COLLATE RTRIM, "
                "title TEXT, summary TEXT, scope_id_search TEXT, title_search TEXT, summary_search TEXT, version INT)"
            )
            conn.exec_driver_sql("CREATE TABLE pc_scope_settings (scope_id TEXT COLLATE RTRIM)")
            conn.exec_driver_sql(
                "INSERT INTO pc_scopes VALUES ('scp_x', 'Title', 'Summary', 'scp_x', 'Title', 'Summary', 1)"
            )
            conn.exec_driver_sql("INSERT INTO pc_scope_settings VALUES ('scp_x ')")
            assert _FROZEN_MODULE["_missing_scope_ids"](conn) == set()
            assert _FROZEN_MODULE["count_invalid_scope_descriptors"](conn) == 0

            conn.exec_driver_sql("INSERT INTO pc_scope_settings VALUES ('scp_y ')")
            assert _FROZEN_MODULE["_missing_scope_ids"](conn) == {"scp_y "}
            _FROZEN_MODULE["repair_scope_descriptors"](conn)
            assert _FROZEN_MODULE["count_invalid_scope_descriptors"](conn) == 0
    finally:
        engine.dispose()
