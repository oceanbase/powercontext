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

"""Tests for cross-scope memory promotion."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings


def test_memory_promotion_moves_entries_between_scopes(tmp_path) -> None:
    """Memory entries move from source to target scope, preserving source evidence."""
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'promotion.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        # Create two scopes
        source_scope = client.post(
            "/v1/scopes",
            json={"title": "Source", "summary": "Source scope", "idempotency_key": "source-scope"},
        ).json()
        target_scope = client.post(
            "/v1/scopes",
            json={"title": "Target", "summary": "Target scope", "idempotency_key": "target-scope"},
        ).json()

        # Create a memory artifact in the source scope (entry_id is server-assigned)
        created = client.post(
            f"/v1/scopes/{source_scope['scope_id']}/artifacts",
            json={
                "family": "memory",
                "content": {
                    "entries": [
                        {
                            "kind": "fact",
                            "text": "Test memory entry",
                        }
                    ]
                },
            },
        )
        assert created.status_code == 201
        artifact_id = created.json()["artifact_id"]

        # Read the artifact to get the server-assigned entry_id
        artifact = client.get(
            f"/v1/scopes/{source_scope['scope_id']}/artifacts/memory/{artifact_id}"
        ).json()
        entry_id = artifact["content"]["entries"][0]["entry_id"]

        # Promote the memory entry to the target scope
        promotion = client.post(
            "/v1/scopes/memory/promote",
            json={
                "source_scope_id": source_scope["scope_id"],
                "target_scope_id": target_scope["scope_id"],
                "entry_ids": [entry_id],
            },
        )
        assert promotion.status_code == 200
        result = promotion.json()
        assert result["source_scope_id"] == source_scope["scope_id"]
        assert result["target_scope_id"] == target_scope["scope_id"]
        assert entry_id in result["promoted_entry_ids"]

        # Verify the entry is now in the target scope
        target_artifact = client.get(
            f"/v1/scopes/{target_scope['scope_id']}/artifacts/memory/{artifact_id}"
        )
        assert target_artifact.status_code == 200
        target_entries = target_artifact.json()["content"]["entries"]
        assert any(e["entry_id"] == entry_id for e in target_entries)


def test_memory_promotion_rejects_missing_entry(tmp_path) -> None:
    """Promotion fails when a requested entry does not exist in the source scope."""
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'missing-entry.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        source_scope = client.post(
            "/v1/scopes",
            json={"title": "Source", "summary": "Source scope", "idempotency_key": "source-scope"},
        ).json()
        target_scope = client.post(
            "/v1/scopes",
            json={"title": "Target", "summary": "Target scope", "idempotency_key": "target-scope"},
        ).json()

        promotion = client.post(
            "/v1/scopes/memory/promote",
            json={
                "source_scope_id": source_scope["scope_id"],
                "target_scope_id": target_scope["scope_id"],
                "entry_ids": ["nonexistent-entry"],
            },
        )
        assert promotion.status_code == 404


def test_memory_promotion_rejects_same_scope(tmp_path) -> None:
    """Promotion fails when source and target scope are the same."""
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'same-scope.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        scope = client.post(
            "/v1/scopes",
            json={"title": "Test", "summary": "Test scope", "idempotency_key": "test-scope"},
        ).json()

        promotion = client.post(
            "/v1/scopes/memory/promote",
            json={
                "source_scope_id": scope["scope_id"],
                "target_scope_id": scope["scope_id"],
                "entry_ids": ["test-entry"],
            },
        )
        assert promotion.status_code == 422
