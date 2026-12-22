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

"""SDK and HTTP acceptance for authoritative revision times in prepared context."""

from __future__ import annotations

import asyncio
import hashlib
import json

import time_machine

from powercontext.http import (
    CreateScopeRequest,
    PrepareContextRequest,
    RememberMemoryRequest,
    ReplaceArtifactRequest,
)
from tests.e2e.test_context_text_assembly import _server


def test_prepared_context_shows_exact_revision_times_and_effective_dates(tmp_path):
    async def scenario():
        async with _server(tmp_path) as (_, transport, client):
            scope = await client.create_scope(
                CreateScopeRequest(title="Revision times", summary="Conflict chronology", idempotency_key="times")
            )
            scope_id = scope.scope_id
            with time_machine.travel("2026-05-01T09:00:00Z", tick=False):
                first = await client.remember_memory(
                    RememberMemoryRequest(
                        scope_id=scope_id,
                        kind="policy",
                        text="The rollback policy is permitted. Effective 2025-01-01.",
                    )
                )
            with time_machine.travel("2026-05-02T10:30:00Z", tick=False):
                second = await client.remember_memory(
                    RememberMemoryRequest(
                        scope_id=scope_id,
                        kind="policy",
                        text="The rollback policy now requires approval.",
                    )
                )
            first_ref = first.records[0].artifact.model_dump(mode="json")
            second_ref = second.records[0].artifact.model_dump(mode="json")
            first_revision = await client.get_artifact_revision(
                scope_id, first_ref["family"], first_ref["artifact_id"], first_ref["revision"]
            )
            second_revision = await client.get_artifact_revision(
                scope_id, second_ref["family"], second_ref["artifact_id"], second_ref["revision"]
            )
            assert first_revision.created_at is not None and second_revision.created_at is not None

            request = PrepareContextRequest.model_validate({
                "scope_id": scope_id,
                "query": "rollback policy",
                "assembly": {"sections": [{"family": "memory", "limit": 2}]},
                "include_receipt": True,
            })
            prepared = await client.prepare_context(request)
            assert prepared.content is not None
            assert "Published: 2026-05-01T09:00:00Z" in prepared.content
            assert "Published: 2026-05-02T10:30:00Z" in prepared.content
            assert "Effective: 2025-01-01" in prepared.content
            assert "Effective: unknown" in prepared.content
            assert prepared.content_bytes == len(prepared.content.encode("utf-8")) <= request.max_bytes
            assert prepared.receipt is not None
            assert {item.artifact_address.artifact.artifact_id for item in prepared.receipt.selected} == {
                first_ref["artifact_id"],
                second_ref["artifact_id"],
            }
            assert all(item.rendered_bytes > 0 for item in prepared.receipt.selected)
            assert prepared.receipt.used_bytes == prepared.content_bytes
            assert prepared.receipt.content_digest == (
                "sha256:" + hashlib.sha256(prepared.content.encode("utf-8")).hexdigest()
            )

            response = await transport.post(
                "/v1/context/prepare",
                json={"scope_id": scope_id, "query": "rollback policy", "include_receipt": True},
            )
            assert response.status_code == 200, response.text
            payload = response.json()
            items = json.loads(payload["content"].splitlines()[-2])["items"]
            by_id = {item["citation"]["artifact_ref"]["artifact_id"]: item for item in items}
            assert by_id[first_ref["artifact_id"]]["published_at"] == "2026-05-01T09:00:00Z"
            assert by_id[first_ref["artifact_id"]]["effective_at"] == "2025-01-01"
            assert by_id[second_ref["artifact_id"]]["published_at"] == "2026-05-02T10:30:00Z"
            assert by_id[second_ref["artifact_id"]]["effective_at"] is None
            assert payload["content_bytes"] == len(payload["content"].encode("utf-8"))
            assert payload["receipt"]["selected"][0]["rendered_bytes"] > 0

            head = await transport.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{first_ref['artifact_id']}")
            head.raise_for_status()
            with time_machine.travel("2026-05-03T11:45:00Z", tick=False):
                revised = await client.replace_artifact(
                    scope_id,
                    first_ref["family"],
                    first_ref["artifact_id"],
                    ReplaceArtifactRequest.model_validate({
                        "content": {"kind": "policy", "text": "The rollback policy requires two approvals."}
                    }),
                    expected_etag=head.headers["ETag"],
                )
            assert revised.revision == 2
            historical = await client.get_artifact_revision(scope_id, first_ref["family"], first_ref["artifact_id"], 1)
            assert historical.created_at is not None and historical.created_at == first_revision.created_at
            current = await client.prepare_context(
                PrepareContextRequest.model_validate({
                    "scope_id": scope_id,
                    "query": "rollback policy requires two approvals",
                    "assembly": {"sections": [{"family": "memory", "limit": 1}]},
                })
            )
            assert current.content is not None
            assert "Published: 2026-05-03T11:45:00Z" in current.content
            assert f'Artifact: family="atomic-memory", id="{first_ref["artifact_id"]}", revision=2' in current.content
            assert "Published: 2026-05-01T09:00:00Z" not in current.content

    asyncio.run(scenario())
