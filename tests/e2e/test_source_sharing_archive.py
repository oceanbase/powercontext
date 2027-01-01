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

"""Sharing archives retain original journal positions, causal inputs and subscription grants."""

import asyncio
import base64
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from powercontext.builtin.artifacts.experience import ExperienceContent
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.tables import (
    SCOPES_TABLE,
    SOURCE_CURSORS_TABLE,
    SOURCE_SUBSCRIPTIONS_TABLE,
    SOURCES_TABLE,
)
from powercontext.builtin.portability import BundleFormatError
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.sources import ContentCapture
from powercontext.sources import SourceRef
from tests.e2e.test_portable_archive import _rewrite_archive_records
from tests.e2e.test_source_sharing_api import _app


async def _authorize(_scopes: tuple[str, ...]) -> None:
    pass


def _config(path: Path) -> BuiltinConfig:
    return BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))


async def _snapshot(contexts):
    async with contexts.database.transaction() as connection:
        return [
            (await connection.execute(select(table).order_by(*table.primary_key.columns))).all()
            for table in (SCOPES_TABLE, SOURCES_TABLE, SOURCE_CURSORS_TABLE, SOURCE_SUBSCRIPTIONS_TABLE)
        ]


async def _sharing_archive(directory: Path):
    path = directory / "shared.pcb"
    async with open_builtin_contexts(_config(directory / "source.db")) as contexts:
        source = (
            await contexts.scopes.create(
                ScopeDraft(title="Source", summary="Archive", idempotency_key="source", processing_enabled=False)
            )
        ).scope_id
        target = (
            await contexts.scopes.create(ScopeDraft(title="Target", summary="Archive", idempotency_key="target"))
        ).scope_id
        context = await contexts.get(source)
        sharing = contexts.source_sharing

        async def capture(source_id: str):
            value = await context.sources.resolve(
                ContentCapture(
                    source_id=source_id, content=f"Body for {source_id}", metadata={"publish_to_subscribers": True}
                )
            )
            await context.sources.add(value)

        await capture("direct")
        result = await sharing.subscribe(source, [{"scope_id": target}], source_id="direct")
        assert result["results"][0]["status"] == "delivered"
        async with contexts.database.transaction() as connection:
            assert await connection.scalar(select(SOURCE_SUBSCRIPTIONS_TABLE.c.revision)) is None
            candidates = contexts.repositories.candidates
            ref = SourceRef.model_validate(result["results"][0]["source_ref"])
            candidate = await candidates.create(
                connection,
                target,
                "proposal",
                "experience",
                ExperienceContent(situation="Archive", action="Validate", outcome="Readable", lesson="Check inputs."),
                sources=(ref,),
                artifacts=(),
                target=None,
                reason=None,
            )
            await candidates.bind_inputs(connection, target, [candidate], contexts.repositories.sources, [ref])
        await sharing.purge(source, "content", "direct")
        await sharing.subscribe(source, [{"scope_id": target, "purpose": "Delivery"}])
        await capture("delivered")
        await sharing.drain_once()
        await capture("pending")
        await sharing.stop_subscription(target, source, expected_revision=1)
        async with contexts.database.transaction() as connection:
            await connection.execute(
                insert(SOURCE_CURSORS_TABLE).values(
                    scope_id=target, binding_name="example", cursor=b'{"sequence":1}', generation=1
                )
            )
        with pytest.raises(BundleFormatError, match="origin scope"):
            await contexts.portability.export([target], path, authorize=_authorize)
        assert not path.exists()
        await contexts.portability.export([source, target], path, authorize=_authorize)
        return path, source, target, await _snapshot(contexts)


def test_restored_grant_cannot_block_a_new_subscription_or_release_its_backlog(tmp_path: Path) -> None:
    headers = {"Authorization": "Bearer test-sharing"}
    archive = tmp_path / "delivery.pcb"
    restored = tmp_path / "restored"
    restored.mkdir()

    with TestClient(_app(tmp_path, enforced=True), headers=headers) as client:
        origin, target = (
            client.post("/v1/scopes", json={"title": name, "summary": name, "idempotency_key": name}).json()["scope_id"]
            for name in ("Group", "Recipient")
        )
        request = {"source_scope_id": origin, "targets": [{"scope_id": target}]}
        result = client.post("/v1/source-subscriptions", json=request).json()["results"][0]
        assert result["status"] == "subscribed"
        grants = [
            binding
            for scope in (origin, target)
            for binding in client.post(
                "/v1/access/bindings/list", json={"management_resource": {"type": "scope", "scope_id": scope}}
            ).json()["items"]
        ]

    async def transfer():
        # Queue a message with the server stopped so the archive contains an undelivered interval.
        async with open_builtin_contexts(_config(tmp_path / "sharing.db")) as contexts:
            group = await contexts.get(origin)
            pending = ContentCapture(
                source_id="pending", content="Before backup", metadata={"publish_to_subscribers": True}
            )
            await group.sources.add(await group.sources.resolve(pending))
            await contexts.portability.export([origin, target], archive, authorize=_authorize)
        async with open_builtin_contexts(_config(restored / "sharing.db")) as contexts:
            await contexts.portability.restore(archive)

    # Initialize the managed Server schema before restoring the archive offline.
    with TestClient(_app(restored, enforced=True), headers=headers):
        pass
    asyncio.run(transfer())
    with TestClient(_app(restored, enforced=True), headers=headers) as client:
        for grant in grants:
            response = client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": grant["subject"],
                    "resource": grant["resource"],
                    "role": grant["role"],
                    "idempotency_key": "restore-" + grant["binding_id"],
                },
            )
            assert response.status_code == 201, response.text
        renewal = {"scope_id": target, "expected_revision": 1, "rule": "all"}
        result = client.post("/v1/source-subscriptions", json={**request, "targets": [renewal]}).json()["results"][0]
        assert result["subscription"]["start_after"] == 1
        message = {
            "scope_id": origin,
            "source_id": "new",
            "content": "After restore",
            "metadata": {"publish_to_subscribers": True},
        }
        assert client.post("/v1/sources/content", json=message).status_code == 202

        deadline = time.monotonic() + 10
        while True:
            current, old = client.get(f"/v1/scopes/{target}/source-subscriptions/{origin}").json()["items"]
            if current["distribution_watermark"] == 2:
                break
            assert time.monotonic() < deadline, (current, old)
            time.sleep(0.1)
        assert old["blocked_reason"] == "authority_revoked"
        assert old["distribution_watermark"] == 0 and old["stop_after"] == 1
        (received,) = client.get(f"/v1/scopes/{target}/sources").json()["items"]
        assert received["origin_ref"]["source_id"] == "new"


def test_archive_restores_originals_before_references_and_resumes_closed_interval(tmp_path: Path) -> None:
    async def scenario():
        path, source, target, expected = await _sharing_archive(tmp_path)
        _rewrite_archive_records(path, lambda records: list(reversed(records)))
        config = _config(tmp_path / "restored.db")
        async with open_builtin_contexts(config) as contexts:
            await contexts.portability.restore(path)
            assert not (await contexts.portability.restore(path)).inserted
            actual = await _snapshot(contexts)
            for rows in (actual, expected):
                rows[0] = [row for row in rows[0] if row.scope_id in (source, target)]
            assert actual == expected
        async with open_builtin_contexts(config) as contexts:
            async with contexts.database.transaction() as connection:
                candidates = contexts.repositories.candidates
                candidate = await candidates.get(connection, target, "proposal")
                assert not await candidates.inputs_available(
                    connection, target, candidate, contexts.repositories.sources
                )
            await contexts.source_sharing.drain_once()
            _, sources, _, subscriptions = await _snapshot(contexts)
            assert sorted(
                (row.origin_source_id, row.journal_position) for row in sources if row.scope_id == target
            ) == [("delivered", 2), ("direct", 1), ("pending", 3)]
            for row in sources:
                if row.scope_id == target:
                    assert "authority" not in json.loads(row.payload)
            assert next(row for row in sources if row.scope_id == source and row.source_id == "direct").payload == b""
            assert [(row.revision, row.stop_after, row.distribution_watermark) for row in subscriptions] == [
                (1, 3, 3),
                (2, 3, 3),
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "damage",
    ["evidence", "gap", "watermark", "origin", "candidate", "body", "pending-body", "perspective", "reference-grant"],
)
def test_archive_rejects_missing_sharing_dependencies_before_restore(tmp_path: Path, damage: str) -> None:
    async def scenario():
        path, source, target, _ = await _sharing_archive(tmp_path)

        def corrupt(records):
            if damage in ("perspective", "reference-grant"):
                ref = next(
                    item["payload"]["payload"]
                    for item in records
                    if item["record_type"] == "source" and item["payload"]["origin_source_id"] == "delivered"
                )
                envelope = json.loads(base64.b64decode(ref["base64"]))
                if damage == "perspective":
                    envelope["purpose"] = "Different purpose"
                else:
                    # Never silently convert a grant-bound draft reference into unconditional delivery.
                    envelope["authority"] = None
                ref["base64"] = base64.b64encode(json.dumps(envelope).encode()).decode()
                return records
            if damage in ("body", "pending-body"):
                original = "pending" if damage == "pending-body" else "delivered"
                row = next(
                    item
                    for item in records
                    if item["record_type"] == "source" and item["identity"]["source_id"] == original
                )
                body = row["payload"]["payload"]
                data = base64.b64decode(body["base64"])
                assert b"Body for" in data
                body["base64"] = base64.b64encode(data.replace(b"Body for", b"Edited for")).decode()
                return records
            if damage == "candidate":
                version = next(row["payload"] for row in records if row["record_type"] == "candidate_version")
                inputs = json.loads(base64.b64decode(version["input_sources"]["base64"]))
                inputs[0]["origin_scope_id"] = target
                version["input_sources"]["base64"] = base64.b64encode(json.dumps(inputs).encode()).decode()
                return records
            if damage == "evidence":
                return [
                    row
                    for row in records
                    if row["record_type"] != "source_evidence_binding" or row["identity"]["scope_id"] != target
                ]
            if damage in ("origin", "gap"):
                remove_id = "direct" if damage == "origin" else "pending"
                return [
                    row
                    for row in records
                    if not (
                        row["record_type"] in ("source", "source_evidence_binding")
                        and row["identity"]["scope_id"] == source
                        and row["identity"]["source_id"] == remove_id
                    )
                ]
            subscription = next(
                row
                for row in records
                if row["record_type"] == "source_subscription" and row["identity"]["revision"] == 1
            )
            subscription["payload"]["distribution_watermark"] = 1
            return records

        _rewrite_archive_records(path, corrupt)
        async with open_builtin_contexts(_config(tmp_path / "target.db")) as contexts:
            before = await _snapshot(contexts)
            with pytest.raises(BundleFormatError):
                await contexts.portability.restore(path)
            assert await _snapshot(contexts) == before

    asyncio.run(scenario())
