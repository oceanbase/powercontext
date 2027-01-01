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

"""Public sharing operations through the real Server, client, and SQLite journal."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.artifacts.profile.service import ProfileGenerator
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.client import PowerContextClient, ServerResponseError
from powercontext.http import (
    CaptureContentSourceRequest,
    CreateScopeRequest,
    ListSourceSubscriptionsRequest,
    ScopeDescriptor,
    SourceSubscriptionRule,
    SourceSubscriptionTarget,
    StopSourceSubscriptionRequest,
    SubscribeSourcesRequest,
)
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    McpConfig,
    ServerSettings,
)

_SUBSCRIBE = "/v1/source-subscriptions"


def _app(
    directory: Path,
    *,
    enforced: bool = False,
    worker: str | None = None,
    profile_generator: ProfileGenerator | None = None,
):
    return create_server_app(
        profile_generator=profile_generator,
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{directory / 'sharing.db'}"),
            auth=BearerAuthConfig(enabled=enforced, token=SecretStr("test-sharing") if enforced else None),
            access=AccessControlConfig(mode="enforced" if enforced else "disabled", background_principal_id=worker),
            runtime=RuntimeConfig(artifact_processing_families=()),
            mcp=McpConfig(enabled=False),
        ),
    )


def test_scope_processing_survives_legacy_updates_and_creation_replay(tmp_path: Path) -> None:
    draft = {"title": "Group", "summary": "Shared journal", "idempotency_key": "group"}
    with TestClient(_app(tmp_path)) as client:
        default = client.post("/v1/scopes", json=draft)
        assert default.status_code == 201 and "processing_enabled" not in default.json()
        replay = client.post("/v1/scopes", json={**draft, "processing_enabled": True})
        assert replay.json()["scope_id"] == default.json()["scope_id"]
        disabled = {**draft, "processing_enabled": False}
        assert client.post("/v1/scopes", json=disabled).status_code == 409
        created = client.post("/v1/scopes", json={**disabled, "idempotency_key": "disabled"}).json()
        assert created["processing_enabled"] is False
        path = f"/v1/scopes/{created['scope_id']}"
        update = {"title": "Updated", "summary": "Still disabled", "expected_version": created["version"]}
        changed = client.put(path, json=update)
        assert changed.status_code == 200 and changed.json()["processing_enabled"] is False
        assert client.put(path, json={**update, "processing_enabled": True}).status_code == 409
    with TestClient(_app(tmp_path)) as client:
        assert client.get(path).json()["processing_enabled"] is False
        scopes = {item["scope_id"]: item for item in client.get("/v1/scopes").json()["items"]}
        assert scopes[created["scope_id"]]["processing_enabled"] is False
        updated = client.put(
            path, json={**update, "expected_version": changed.json()["version"], "processing_enabled": True}
        )
        assert updated.status_code == 200 and "processing_enabled" not in updated.json()


def test_enabled_scope_responses_keep_the_legacy_wire_shape(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        draft = {"title": "Normal", "summary": "Enabled", "idempotency_key": "normal", "processing_enabled": True}
        created = client.post("/v1/scopes", json=draft).json()
        scope_id = created["scope_id"]
        path = f"/v1/scopes/{scope_id}"
        updated = client.put(path, json={"title": "New", "summary": "Enabled", "expected_version": created["version"]})
        for response in (
            created,
            updated.json(),
            client.get(path).json(),
            client.put("/v1/scopes/default", json={"scope_id": scope_id}).json(),
            client.get("/v1/scopes/default").json(),
            client.post("/v1/scope-bindings/resolve", json={"explicit_scope_id": scope_id}).json(),
        ):
            assert response["scope_id"] == scope_id and "processing_enabled" not in response
            assert ScopeDescriptor.model_validate(response).processing_enabled is True
        selection = {"selection": {"mode": "exact", "scope_ids": [scope_id]}}
        for page in (
            client.get("/v1/scopes").json(),
            client.get("/v1/scopes?limit=100").json(),
            client.post("/v1/scopes/selection/resolve", json=selection).json(),
        ):
            assert scope_id in {item["scope_id"] for item in page["items"]}
            assert all("processing_enabled" not in item for item in page["items"])


def test_client_shares_one_origin_and_purges_without_reviving_it(tmp_path: Path) -> None:
    app = _app(tmp_path)

    async def run() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
        ):
            client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
            origin = (await client.get_default_scope()).scope_id
            consumer = await client.create_scope(
                CreateScopeRequest(title="Receiving", summary="Delivery", idempotency_key="A", processing_enabled=False)
            )
            assert not consumer.processing_enabled
            target = consumer.scope_id
            source_id = "call/周五 17"
            await client.capture_content_source(
                CaptureContentSourceRequest(scope_id=origin, source_id=source_id, content="Please collect the samples.")
            )
            request = SubscribeSourcesRequest(
                source_scope_id=origin,
                source_id=source_id,
                targets=[
                    SourceSubscriptionTarget(scope_id=target, subject_id="A", purpose="Receive"),
                    SourceSubscriptionTarget(scope_id=origin),
                ],
            )
            first, failed = (await client.subscribe_sources(request)).results
            assert first.status == "delivered" and first.source_ref is not None
            assert first.subscription is None
            assert failed.status == "failed" and failed.reason == "self_delivery" and failed.source_ref is None
            second = (await client.subscribe_sources(request)).results[0]
            assert second.status == "existing" and second.source_ref == first.source_ref
            assert second.journal_position == first.journal_position
            assert (await client.list_source_subscriptions(target, origin)).items == []
            ref = first.source_ref
            record = await client.get_source(target, ref.source_type, ref.source_id)
            assert record.content == "Please collect the samples."
            assert record.storage_kind == "scope_reference" and record.reference_state == "active"
            assert record.origin_scope_id == origin and record.origin_ref is not None
            assert record.origin_ref.source_id == source_id
            assert record.subject_id == "A" and record.purpose == "Receive"
            assert (await client.list_sources(target)).items == [record]
            for _ in range(2):
                assert (await client.purge_source(origin, "content", source_id)).source_state == "purged"
            assert (await client.list_sources(target)).items == []
            for scope_id, identity in [(origin, source_id), (target, ref.source_id)]:
                with pytest.raises(ServerResponseError) as error:
                    await client.get_source(scope_id, "content", identity)
                assert error.value.status_code == 410
            after = await client.subscribe_sources(request)
            assert all(item.status == "failed" and item.reason == "source_purged" for item in after.results)

    asyncio.run(run())


@pytest.mark.parametrize("shared", [False, True])
def test_handoff_keeps_available_evidence_after_purge(tmp_path: Path, shared: bool) -> None:
    with TestClient(_app(tmp_path)) as client:
        origin = client.get("/v1/scopes/default").json()["scope_id"]
        scope = origin
        if shared:
            request = {"title": "Inbox", "summary": "Release review", "idempotency_key": "inbox"}
            scope = client.post("/v1/scopes", json=request).json()["scope_id"]
        citations = []
        for name in ("plan", "schedule"):
            source = {"scope_id": origin, "source_id": name, "content": f"Release {name}"}
            ref = client.post("/v1/sources/content", json=source).json()["source"]
            if shared:
                payload = {"source_scope_id": origin, "source_id": name, "targets": [{"scope_id": scope}]}
                ref = client.post(_SUBSCRIBE, json=payload).json()["results"][0]["source_ref"]
                ref = {"name": ref["source_type"], "source_id": ref["source_id"]}
            citations.append({"kind": "source", "source_ref": ref})
        draft = {
            "objective": "Ship the release.",
            "state": [{"text": "Plan and schedule agreed.", "citations": citations}],
            "next_action": {"text": "Check the plan.", "citations": citations[:1]},
            "disposition": "continuable",
            "omissions": [],
        }
        prepared = client.post("/v1/handoff/finalize", json={"scope_id": scope, "draft": draft})
        assert prepared.status_code == 200, prepared.text
        committed = client.post("/v1/handoff/commit", json={"scope_id": scope, "handoff": prepared.json()})
        assert committed.status_code == 200, committed.text
        assert client.post(f"/v1/scopes/{origin}/sources/content/schedule/purge").status_code == 200
        selection = {"scope_id": scope, "selection": "latest"}
        continued = client.post("/v1/handoff/continue", json=selection)
        assert continued.status_code == 200, continued.text
        checks = continued.json()["evidence_checks"]
        assert checks[0]["unavailable_evidence"] == citations[1:]
        assert checks[1]["status"] == "available"
        hint = client.post("/v1/handoff/hint", json=selection)
        assert hint.status_code == 200, hint.text
        assert hint.json()["status"] == "empty" and hint.json()["content"] is None


def test_mixed_origins_keep_their_own_material_when_source_ids_collide(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path, enforced=True), headers={"Authorization": "Bearer test-sharing"}) as client:

        def scope(title: str) -> str:
            request = {"title": title, "summary": "Delivery", "idempotency_key": title, "processing_enabled": False}
            return client.post("/v1/scopes", json=request).json()["scope_id"]

        target = scope("Receiver")
        first, second = scope("Chat A"), scope("Chat B")
        expected = {first: "Garden", second: "Station"}
        for owner, content in expected.items():
            payload = {"scope_id": owner, "source_id": "same", "content": content}
            assert client.post("/v1/sources/content", json=payload).status_code == 202
            share = {"source_scope_id": owner, "source_id": "same", "targets": [{"scope_id": target}]}
            result = client.post(_SUBSCRIBE, json=share).json()["results"][0]
            assert result["status"] == "delivered"

        def visible() -> dict[str, str]:
            items = client.get(f"/v1/scopes/{target}/sources").json()["items"]
            assert all(item["origin_ref"]["source_id"] == "same" for item in items)
            assert len({item["source_id"] for item in items}) == len(items)
            return {item["origin_scope_id"]: item["content"] for item in items}

        assert visible() == expected
        assert client.post(f"/v1/scopes/{first}/sources/content/same/purge").status_code == 200
        assert visible() == {second: "Station"}


def test_subscription_revision_replay_and_keyset_pagination(tmp_path: Path) -> None:
    app = _app(tmp_path)

    async def run() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
        ):
            client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
            origin = (await client.get_default_scope()).scope_id
            target = (
                await client.create_scope(CreateScopeRequest(title="Lin", summary="Tasks", idempotency_key="Lin"))
            ).scope_id
            path = f"/v1/scopes/{target}/source-subscriptions/{origin}"
            first = SubscribeSourcesRequest(source_scope_id=origin, targets=[SourceSubscriptionTarget(scope_id=target)])
            with pytest.raises(ServerResponseError) as invalid:
                await client.subscribe_sources(
                    SubscribeSourcesRequest(source_scope_id=origin, source_id=None, targets=first.targets)
                )
            assert invalid.value.status_code == 422
            (created,) = (await client.subscribe_sources(first)).results
            assert created.status == "subscribed" and created.subscription is not None
            assert created.subscription.revision == 1 and created.subscription.rule == "all"
            assert (await client.subscribe_sources(first)).results == [created]
            same = {"scope_id": target, "expected_revision": 0, "rule": "all"}
            replay = await transport.post(_SUBSCRIBE, json={"source_scope_id": origin, "targets": [same]})
            assert replay.status_code == 200
            revision = replay.json()["results"][0]["subscription"]
            assert revision["revision"] == 1 and "authority" not in revision
            stopped = await client.stop_source_subscription(
                target, origin, StopSourceSubscriptionRequest(expected_revision=1)
            )
            assert stopped.revision == 2 and stopped.rule == "stopped"
            assert stopped.start_after == stopped.stop_after
            (late,) = (await client.subscribe_sources(first)).results
            assert late.status == "failed" and late.reason == "revision_conflict"
            resume = SubscribeSourcesRequest(
                source_scope_id=origin,
                targets=[
                    SourceSubscriptionTarget(
                        scope_id=target, rule=SourceSubscriptionRule.RELATED, subject_id="lin", expected_revision=2
                    )
                ],
            )
            (new,) = (await client.subscribe_sources(resume)).results
            assert (
                new.subscription is not None and new.subscription.revision == 3 and new.subscription.rule == "related"
            )
            assert (await transport.post(path + "/stop", json={"expected_revision": 1})).status_code == 409
            page = await client.list_source_subscriptions(target, origin, ListSourceSubscriptionsRequest(limit=2))
            assert [item.revision for item in page.items] == [3, 2]
            assert page.next_before_revision == 2
            above_all = await client.list_source_subscriptions(
                target, origin, ListSourceSubscriptionsRequest(limit=2, before_revision=1 << 63)
            )
            assert above_all == page
            rest = await client.list_source_subscriptions(
                target, origin, ListSourceSubscriptionsRequest(before_revision=page.next_before_revision)
            )
            assert [item.revision for item in rest.items] == [1] and rest.next_before_revision is None

    asyncio.run(run())


@pytest.mark.parametrize("enforced", [False, True])
def test_invalid_subscription_batches_reject_all_targets_before_writing(tmp_path: Path, enforced: bool) -> None:
    headers = {"Authorization": "Bearer test-sharing"} if enforced else {}
    with TestClient(_app(tmp_path, enforced=enforced), headers=headers) as client:
        origin = client.get("/v1/scopes/default").json()["scope_id"]
        target = client.post(
            "/v1/scopes", json={"title": "Recipient", "summary": "Call", "idempotency_key": "recipient"}
        ).json()["scope_id"]
        evidence = {"scope_id": origin, "source_id": "one", "content": "Team decision"}
        assert client.post("/v1/sources/content", json=evidence).status_code == 202
        valid = {"scope_id": target}
        minimal = {"source_scope_id": origin, "targets": [valid]}
        assert client.post(f"{_SUBSCRIBE}?source_id=one", json=minimal).status_code == 422
        for source_id in (None, "", "   "):
            assert client.post(_SUBSCRIBE, json={**minimal, "source_id": source_id}).status_code == 422
        for extra, invalid in (
            ({}, valid),
            ({}, {"scope_id": "other "}),
            ({"source_id": "one"}, {"scope_id": " other"}),
            ({}, {"scope_id": "other", "rule": None}),
            ({}, {"scope_id": "other", "expected_revision": None}),
            ({}, {"scope_id": "other", "expected_revision": 1}),
            ({}, {"scope_id": "other", "rule": "related"}),
            ({"source_id": "one"}, {"scope_id": "other", "rule": "all"}),
            ({"source_id": "one"}, {"scope_id": "other", "expected_revision": 0}),
        ):
            request = {"source_scope_id": origin, **extra, "targets": [valid, invalid]}
            response = client.post(_SUBSCRIBE, json=request)
            assert response.status_code == 422, (request, response.text)
        assert client.post(_SUBSCRIBE, json={**minimal, "source_scope_id": f"{origin} "}).status_code == 422
        assert client.get(f"/v1/scopes/{target}/source-subscriptions/{origin}").json()["items"] == []
        assert client.get(f"/v1/scopes/{target}/sources").json()["items"] == []


def test_subscriptions_distribute_per_target_and_manual_backfill_preserves_progress(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        origin = client.get("/v1/scopes/default").json()["scope_id"]

        def recipient(name: str) -> str:
            data = {"title": name, "summary": "Project updates", "idempotency_key": name}
            return client.post("/v1/scopes", json=data).json()["scope_id"]

        def publish(identity: str, subject: str) -> None:
            data = {
                "scope_id": origin,
                "source_id": identity,
                "content": f"Update for {subject}",
                "metadata": {"publish_to_subscribers": True, "related_subject_ids": [subject]},
            }
            assert client.post("/v1/sources/content", json=data).status_code == 202

        def received(scope: str) -> set[str]:
            items = client.get(f"/v1/scopes/{scope}/sources").json()["items"]
            return {item["origin_ref"]["source_id"] for item in items}

        team, lin = recipient("Team"), recipient("Lin")
        publish("old", "lin")
        targets = [{"scope_id": team}, {"scope_id": lin, "rule": "related", "subject_id": "lin"}]
        request = {"source_scope_id": origin, "targets": targets}
        created = client.post(_SUBSCRIBE, json=request).json()["results"]
        assert [(r["scope_id"], r["status"]) for r in created] == [(team, "subscribed"), (lin, "subscribed")]
        assert [r["subscription"]["rule"] for r in created] == ["all", "related"]
        start = created[0]["subscription"]["start_after"]
        publish("login", "lin")
        publish("tests", "chen")
        deadline = time.monotonic() + 10
        for target in (team, lin):
            path = f"/v1/scopes/{target}/source-subscriptions/{origin}"
            while True:
                (revision,) = client.get(path).json()["items"]
                if revision["distribution_watermark"] == start + 2:
                    break
                assert time.monotonic() < deadline, revision
                time.sleep(0.1)
        assert received(team) == {"login", "tests"}
        assert received(lin) == {"login"}
        replay = client.post(_SUBSCRIBE, json=request).json()["results"]
        assert [r["subscription"]["start_after"] for r in replay] == [start, start]
        lin_path = f"/v1/scopes/{lin}/source-subscriptions/{origin}"
        before = client.get(lin_path).json()["items"]
        backfill = {"source_scope_id": origin, "source_id": "old", "targets": [{"scope_id": lin, "subject_id": "lin"}]}
        assert client.post(_SUBSCRIBE, json=backfill).json()["results"][0]["status"] == "delivered"
        duplicate = client.post(_SUBSCRIBE, json={**backfill, "source_id": "login"}).json()["results"][0]
        assert duplicate["status"] == "existing"
        assert received(lin) == {"login", "old"}
        assert client.get(lin_path).json()["items"] == before

        change = {"scope_id": team, "rule": "related", "subject_id": "chen", "expected_revision": 1}
        mixed = {"source_scope_id": origin, "targets": [{"scope_id": lin}, change]}
        conflict, revised = client.post(_SUBSCRIBE, json=mixed).json()["results"]
        assert conflict["status"] == "failed" and conflict["reason"] == "revision_conflict"
        assert revised["subscription"]["revision"] == 2 and revised["subscription"]["rule"] == "related"
        assert client.get(lin_path).json()["items"] == before


def test_revoking_delivery_preserves_received_sources_but_regrant_does_not_resume_subscription(tmp_path: Path) -> None:
    headers = {"Authorization": "Bearer test-sharing"}
    with TestClient(_app(tmp_path, enforced=True), headers=headers) as client:
        origin = client.get("/v1/scopes/default").json()["scope_id"]
        target = client.post(
            "/v1/scopes", json={"title": "Recipient", "summary": "Group tasks", "idempotency_key": "recipient"}
        ).json()["scope_id"]
        request = {"source_scope_id": origin, "targets": [{"scope_id": target}]}
        subscriptions = f"/v1/scopes/{target}/source-subscriptions/{origin}"
        delivery = {**request, "source_id": "one"}
        evidence = {"scope_id": origin, "source_id": "one", "content": "Private note"}
        assert client.post("/v1/sources/content", json=evidence).status_code == 202
        first = client.post(_SUBSCRIBE, json=delivery).json()["results"][0]
        assert first["status"] == "delivered", first
        sources = f"/v1/scopes/{target}/sources"
        subscription = client.post(_SUBSCRIBE, json=request).json()["results"][0]["subscription"]
        published = {
            "scope_id": origin,
            "source_id": "news",
            "content": "Team decision",
            "metadata": {"publish_to_subscribers": True},
        }
        assert client.post("/v1/sources/content", json=published).status_code == 202
        deadline = time.monotonic() + 10
        while True:
            current = client.get(subscriptions).json()["items"][0]
            if current["distribution_watermark"] == subscription["start_after"] + 1:
                break
            assert time.monotonic() < deadline, current
            time.sleep(0.1)
        received = client.get(sources).json()["items"]
        assert {item["origin_ref"]["source_id"]: item["content"] for item in received} == {
            "one": evidence["content"],
            "news": published["content"],
        }
        resource = {"type": "scope", "scope_id": target}
        bindings = client.post(
            "/v1/access/bindings/list",
            json={"management_resource": resource, "role": "scope.contributor"},
        ).json()["items"]
        assert bindings
        for binding in bindings:
            response = client.post(
                "/v1/access/bindings/revoke",
                json={
                    "binding_id": binding["binding_id"],
                    "expected_version": binding["version"],
                    "idempotency_key": "revoke-" + binding["binding_id"],
                },
            )
            assert response.status_code == 200, response.text
        assert client.get(sources).json()["items"] == received
        for item in received:
            reference = f"{sources}/content/{item['source_id']}"
            assert client.get(reference).json()["content"] == item["content"]
        revision = {"scope_id": target, "expected_revision": 1, "rule": "all"}
        for payload in (delivery, {"source_scope_id": origin, "targets": [revision]}):
            denied = client.post(_SUBSCRIBE, json=payload).json()["results"][0]
            assert denied["status"] == "failed" and denied["reason"] == "access_denied"
        for binding in bindings:
            response = client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": binding["subject"],
                    "resource": resource,
                    "role": "scope.contributor",
                    "idempotency_key": "grant-" + binding["binding_id"],
                },
            )
            assert response.status_code == 201, response.text
        queued = {**published, "source_id": "queued"}
        assert client.post("/v1/sources/content", json=queued).status_code == 202
        deadline = time.monotonic() + 10
        while True:
            current = client.get(subscriptions).json()["items"][0]
            if current["blocked_reason"] == "authority_revoked":
                break
            assert time.monotonic() < deadline, current
            time.sleep(0.1)
        assert current["distribution_watermark"] == subscription["start_after"] + 1
        assert current["blocked_position"] == current["distribution_watermark"] + 1
        assert client.get(sources).json()["items"] == received
        assert client.post(subscriptions + "/stop", json={"expected_revision": 1}).status_code == 200
    with TestClient(_app(tmp_path, enforced=True), headers=headers) as client:
        assert client.get(sources).json()["items"] == received
        for item in received:
            replay = {**request, "source_id": item["origin_ref"]["source_id"]}
            result = client.post(_SUBSCRIBE, json=replay).json()["results"][0]
            assert result["status"] == "existing" and result["source_ref"]["source_id"] == item["source_id"]
            assert result["journal_position"] == item["position"]
        assert client.get(sources).json()["items"] == received
        backfill = client.post(_SUBSCRIBE, json={**request, "source_id": "queued"})
        assert backfill.json()["results"][0]["status"] == "delivered"
        assert client.post(f"/v1/scopes/{origin}/sources/content/news/purge").status_code == 200
        visible = client.get(sources).json()["items"]
        assert {item["origin_ref"]["source_id"] for item in visible} == {"one", "queued"}


def test_subscription_worker_needs_its_own_permissions_before_advancing(tmp_path: Path) -> None:
    worker = "distribution"
    with TestClient(
        _app(tmp_path, enforced=True, worker=worker), headers={"Authorization": "Bearer test-sharing"}
    ) as client:
        origin = client.get("/v1/scopes/default").json()["scope_id"]
        target = client.post(
            "/v1/scopes", json={"title": "Recipient", "summary": "Group tasks", "idempotency_key": "recipient"}
        ).json()["scope_id"]
        path = f"/v1/scopes/{target}/source-subscriptions/{origin}"
        request = {"source_scope_id": origin, "targets": [{"scope_id": target}]}
        subscription = client.post(_SUBSCRIBE, json=request).json()["results"][0]["subscription"]
        start = subscription["start_after"]
        evidence = {
            "scope_id": origin,
            "source_id": "news",
            "content": "Catch the 4pm shuttle",
            "metadata": {"publish_to_subscribers": True},
        }
        assert client.post("/v1/sources/content", json=evidence).status_code == 202

        def wait_until(*, blocked: bool):
            end = time.monotonic() + 10
            while True:
                revision = client.get(path).json()["items"][0]
                if blocked and revision["blocked_reason"] == "authorization_unavailable":
                    assert revision["distribution_watermark"] == start and revision["blocked_position"] == start + 1
                    return
                if not blocked and revision["distribution_watermark"] == start + 1:
                    assert revision["blocked_reason"] is None and revision["blocked_position"] is None
                    return
                assert time.monotonic() < end, revision
                time.sleep(0.1)

        wait_until(blocked=True)
        assert client.get(f"/v1/scopes/{target}/sources").json()["items"] == []
        for scope, role in [(origin, "scope.viewer"), (target, "scope.contributor")]:
            grant = client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": "service", "id": worker},
                    "resource": {"type": "scope", "scope_id": scope},
                    "role": role,
                    "idempotency_key": "grant-" + role,
                },
            )
            assert grant.status_code == 201, grant.text
        wait_until(blocked=False)
        (record,) = client.get(f"/v1/scopes/{target}/sources").json()["items"]
        assert record["origin_scope_id"] == origin and record["content"] == evidence["content"]
