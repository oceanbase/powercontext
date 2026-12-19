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

"""Content scans keep HTTP and Scope authorization without reusable execution permits."""

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest
from pydantic import SecretStr
from sqlalchemy import event

from powercontext.builtin.inference.privacy import InferenceProtectionConfig
from powercontext.builtin.runtime import InferenceConfig
from powercontext.builtin.runtime.application import ScopedContextApplication
from powercontext.server.context import current_request_id
from tests.e2e.test_access_control_regressions import _grant, _scope, _server
from tests.e2e.test_atomic_memory_prepare_lifecycle import _remember, _revoke


def _inference(mode="enforcing"):
    return InferenceConfig(
        protection=InferenceProtectionConfig(
            mode=mode,
            forbidden_values=(SecretStr("synthetic-forbidden-value"),),
        )
    )


def _send(scope_id, content, *, protocol="openai-chat"):
    return {
        "scope_id": scope_id,
        "phase": "before_send",
        "protocol": protocol,
        "payload": {
            "schema": "powercontext.model-json-payload.v1",
            "headers": {"content-type": "application/json"},
            "body": json.dumps({"model": "test", "max_tokens": 64, "messages": [{"role": "user", "content": content}]}),
        },
    }


def _release(scope_id, content):
    request = _send(scope_id, content)
    request.update(phase="before_release", completion="complete")
    request["payload"]["body"] = json.dumps({
        "model": "test",
        "choices": [
            {
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
    })
    return request


@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
def test_check_reports_incomplete_scans_without_reflecting_content(tmp_path, mode):
    async def scenario():
        async with _server(tmp_path, inference=_inference(mode)) as (_, client, _):
            scope_id = await _scope(client)
            request = _send(scope_id, "safe")
            for body in ('{"private-value":', '{"model":"one","model":"two"}', "[]"):
                request["payload"]["body"] = body
                response = await client.post("/v1/context/check", json=request)
                assert response.status_code == 200, response.text
                assert response.json()["decision"] == ("withhold" if mode == "enforcing" else "allow")
                assert response.json()["coverage"]["complete"] is False
                assert "private-value" not in response.text

    asyncio.run(scenario())


def test_public_responses_check_requires_explicit_non_storing_input(tmp_path):
    async def scenario():
        inference = _inference()
        async with _server(tmp_path, inference=inference) as (_, client, _):
            scope_id = await _scope(client)
            request = _send(scope_id, "safe", protocol="openai-responses")
            body = {"model": "test", "max_output_tokens": 64, "input": "safe"}
            for storage in ({}, {"store": True}, {"store": None}, {"store": 0}, {"store": "false"}, {"store": False}):
                request["payload"]["body"] = json.dumps(body | storage)
                response = await client.post("/v1/context/check", json=request)
                assert response.status_code == 200, response.text
                result = response.json()
                if storage.get("store") is False:
                    assert result["decision"] == "allow" and result["coverage"]["complete"]
                else:
                    assert result["decision"] == "withhold" and not result["coverage"]["complete"]
                    assert result["reason_codes"] == ["provider_state_unsupported"]
                    assert "binding" not in result

            for discriminator in ({"type": "item_reference"}, {}, {"type": None}):
                request["payload"]["body"] = json.dumps(
                    body | {"store": False, "input": [{"id": "msg_prior_private", **discriminator}]}
                )
                response = await client.post("/v1/context/check", json=request)
                assert response.status_code == 200, response.text
                result = response.json()
                assert result["decision"] == "withhold" and not result["coverage"]["complete"]
                assert result["reason_codes"] == ["content_unsupported"]
                assert "binding" not in result

            for expanded in (
                [{"role": "user", "content": "safe"}],
                [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "safe"}]}],
                [
                    {
                        "type": "message",
                        "id": "msg_expanded",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "safe", "annotations": []}],
                        "status": "completed",
                    },
                    {"type": "function_call", "call_id": "call", "name": "test", "arguments": '{"id":"user-data"}'},
                    {"type": "function_call_output", "call_id": "call", "output": "safe"},
                ],
            ):
                request["payload"]["body"] = json.dumps(body | {"store": False, "input": expanded})
                response = await client.post("/v1/context/check", json=request)
                assert response.status_code == 200, response.text
                result = response.json()
                assert result["decision"] == "allow" and result["coverage"]["complete"]

    asyncio.run(scenario())


def test_public_anthropic_check_only_scans_inspectable_document_sources(tmp_path):
    async def scenario():
        inference = _inference()
        sources = [
            ({"type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQK"}, "withhold"),
            ({"type": "url", "url": "https://example.invalid/private.pdf"}, "withhold"),
            ({"type": "file", "file_id": "file_private"}, "withhold"),
            ({"type": "future-source"}, "withhold"),
            (None, "withhold"),
            ({"type": "text", "media_type": "text/plain"}, "withhold"),
            (
                {"type": "content", "content": [{"type": "image", "source": {"type": "url", "url": "image"}}]},
                "withhold",
            ),
            ({"type": "text", "media_type": "text/plain", "data": "safe"}, "allow"),
            ({"type": "content", "content": "safe"}, "allow"),
            ({"type": "content", "content": [{"type": "text", "text": "safe"}]}, "allow"),
            ({"type": "text", "media_type": "text/plain", "data": "synthetic-forbidden-value"}, "block"),
            (
                {
                    "type": "content",
                    "content": [{"type": "text", "text": "synthetic-"}, {"type": "text", "text": "forbidden-value"}],
                },
                "block",
            ),
        ]
        async with _server(tmp_path, inference=inference) as (_, client, _):
            scope_id = await _scope(client)
            for source, decision in sources:
                document = {"type": "document", "source": source}
                for content in ([document], [{"type": "tool_result", "tool_use_id": "tool", "content": [document]}]):
                    response = await client.post(
                        "/v1/context/check", json=_send(scope_id, content, protocol="anthropic-messages")
                    )
                    assert response.status_code == 200, response.text
                    result = response.json()
                    assert result["decision"] == decision
                    assert result["coverage"]["complete"] is (decision != "withhold")
                    if decision != "allow":
                        assert "binding" not in result
                        reason = "content_unsupported" if decision == "withhold" else "forbidden_content"
                        assert result["reason_codes"] == [reason]

    asyncio.run(scenario())


async def _prepare(client, scope_id, *, headers=None, receipt=False):
    return await client.post(
        "/v1/context/prepare",
        headers=headers,
        json={
            "scope_id": scope_id,
            "query": "alpha",
            "include_receipt": receipt,
            "assembly": {"sections": [{"family": "memory", "limit": 8}]},
        },
    )


def _decision_rows(tmp_path, request_id):
    with closing(sqlite3.connect(tmp_path / "regressions.db")) as connection:
        return connection.execute(
            "SELECT action, scope_id, allowed FROM pc_access_audit WHERE request_id = ? ORDER BY cursor",
            (request_id,),
        ).fetchall()


def _request_decisions(tmp_path, response):
    return _decision_rows(tmp_path, response.headers["x-powercontext-request-id"])


def _audit_commits(access):
    engine = access.audit._database.engine.sync_engine
    commits = []

    @event.listens_for(engine, "after_cursor_execute")
    def record_insert(connection, _cursor, statement, parameters, _context, executemany):
        if statement.startswith("INSERT INTO pc_access_audit "):
            connection.info["decision_rows"] = connection.info.get("decision_rows", 0) + (
                len(parameters) if executemany else 1
            )

    @event.listens_for(engine, "commit")
    def record_commit(connection):
        if count := connection.info.pop("decision_rows", 0):
            commits.append(count)

    return commits


@pytest.mark.parametrize("outcome", ["allow", "deny", "audit-failure"])
def test_prepare_commits_referenced_scope_decisions_together(tmp_path, outcome):
    async def scenario():
        async with _server(tmp_path) as (_, client, access):
            shared = await _scope(client)
            await _remember(client, shared, "Alpha shared deployment.")
            created = await client.post(
                "/v1/scopes",
                json={
                    "title": "Root",
                    "summary": "Prepare with a referenced scope",
                    "idempotency_key": "audit-root",
                    "context_references": [shared],
                },
            )
            assert created.status_code == 201, created.text
            root = created.json()["scope_id"]
            await _grant(client, root, "alice", "scope.viewer")
            if outcome != "deny":
                await _grant(client, shared, "alice", "scope.viewer")
            if outcome == "audit-failure":
                # Let ingress and the first handler insert succeed, then abort the batch.
                with closing(sqlite3.connect(tmp_path / "regressions.db")) as connection, connection:
                    connection.execute(
                        "CREATE TRIGGER reject_referenced_scope_audit BEFORE INSERT ON pc_access_audit "
                        "WHEN NEW.operation = 'prepare_context' AND NEW.scope_id != "
                        "(SELECT scope_id FROM pc_access_audit WHERE request_id = NEW.request_id ORDER BY cursor LIMIT 1) "
                        "BEGIN SELECT RAISE(ABORT, 'referenced scope audit unavailable'); END"
                    )
            commits = _audit_commits(access)
            response = await _prepare(client, root, headers={"Authorization": "Bearer alice"})
            rows = _request_decisions(tmp_path, response)
            assert rows[0] == ("scope.read", root, 1)
            if outcome == "audit-failure":
                assert response.status_code == 503, response.text
                assert response.json()["error"]["code"] == "access_unavailable"
                assert rows == [("scope.read", root, 1)]
                assert commits == [1]
            elif outcome == "deny":
                assert response.status_code == 403, response.text
                assert rows == [("scope.read", root, 1), ("scope.read", root, 1), ("scope.read", shared, 0)]
                assert commits == [1, 2]
            else:
                assert response.status_code == 200, response.text
                assert "Alpha shared deployment." in response.json()["content"]
                assert rows[1:3] == [("scope.read", root, 1), ("scope.read", shared, 1)]
                assert len(rows) > 3 and all(allowed for _, _, allowed in rows)
                assert commits == [1, len(rows) - 1]

    asyncio.run(scenario())


@pytest.mark.parametrize("external_audit", [False, True], ids=["relational-audit", "external-audit"])
def test_prepare_and_check_preserve_ordered_decision_audits(tmp_path, external_audit):
    async def scenario():
        async with _server(tmp_path, inference=_inference()) as (_, client, access):
            scope_id = await _scope(client)
            await _remember(client, scope_id, "Alpha deployment uses port 8123.")
            commits = _audit_commits(access)
            if external_audit:
                append_audit = access.audit.append_audit

                class ExternalAudit:
                    async def append_audit(self, decision):
                        return await append_audit(decision)

                access.audit = ExternalAudit()
            prepared = await _prepare(client, scope_id, receipt=True)
            assert prepared.status_code == 200, prepared.text
            envelope = prepared.json()
            content = envelope["content"]
            assert envelope["receipt"]["selected"]
            rows = _request_decisions(tmp_path, prepared)
            assert rows.count(("scope.read", scope_id, 1)) > 2
            assert all(scope == scope_id and allowed for _, scope, allowed in rows)
            assert commits == ([1] * len(rows) if external_audit else [1, len(rows) - 1])

            commits.clear()
            request = _send(scope_id, content)
            body = json.loads(request["payload"]["body"])
            body["messages"].append(body["messages"][0])
            request["payload"]["body"] = json.dumps(body)
            checked = await client.post("/v1/context/check", json=request)
            assert checked.status_code == 200, checked.text
            assert checked.json()["decision"] == "allow"
            rows = _request_decisions(tmp_path, checked)
            # A scan authorizes the requested Scope without replaying the materials' access history.
            assert rows == [("scope.read", scope_id, 1)] * 2
            assert commits == [1, 1]

    asyncio.run(scenario())


def test_check_audits_scope_revoked_after_ingress(tmp_path, monkeypatch):
    async def scenario():
        async with _server(tmp_path, inference=_inference()) as (_, client, _):
            scope_id = await _scope(client)
            grant = await _grant(client, scope_id, "alice", "scope.viewer")
            check = ScopedContextApplication.check
            entered = asyncio.Event()
            revoked = asyncio.Event()

            async def check_after_revocation(self, *args, **kwargs):
                entered.set()
                await revoked.wait()
                return await check(self, *args, **kwargs)

            monkeypatch.setattr(ScopedContextApplication, "check", check_after_revocation)
            pending = asyncio.create_task(
                client.post(
                    "/v1/context/check", headers={"Authorization": "Bearer alice"}, json=_send(scope_id, "safe")
                )
            )
            try:
                await asyncio.wait_for(entered.wait(), timeout=20)
                await _revoke(client, grant)
            finally:
                revoked.set()
            response = await asyncio.wait_for(pending, timeout=20)
            assert response.status_code == 403, response.text
            assert _request_decisions(tmp_path, response) == [
                ("scope.read", scope_id, 1),
                ("scope.read", scope_id, 0),
            ]

    asyncio.run(scenario())


def test_prepare_flushes_recorded_decisions_on_task_cancellation(tmp_path, monkeypatch):
    async def scenario():
        async with _server(tmp_path) as (_, client, access):
            scope_id = await _scope(client)
            commits = _audit_commits(access)
            request_id = None
            entered = asyncio.Event()

            async def pause_prepare(*_args, **_kwargs):
                nonlocal request_id
                request_id = current_request_id()
                entered.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(ScopedContextApplication, "_prepare", pause_prepare)
            pending = asyncio.create_task(_prepare(client, scope_id))
            await asyncio.wait_for(entered.wait(), timeout=20)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert request_id
            assert _decision_rows(tmp_path, request_id) == [("scope.read", scope_id, 1)] * 2
            assert commits == [1, 1]

    asyncio.run(scenario())


def test_prepare_completes_audit_drain_under_repeated_direct_task_cancellation(tmp_path, monkeypatch):
    async def scenario():
        async with _server(tmp_path) as (_, client, access):
            scope_id = await _scope(client)
            request_id = None
            entered_prepare = asyncio.Event()
            entered_flush = asyncio.Event()
            release_flush = asyncio.Event()
            original_append = access.audit.append_audits

            async def pause_prepare(*_args, **_kwargs):
                nonlocal request_id
                request_id = current_request_id()
                entered_prepare.set()
                await asyncio.Event().wait()

            async def slow_append(events):
                if events:
                    entered_flush.set()
                    await release_flush.wait()
                await original_append(events)

            monkeypatch.setattr(ScopedContextApplication, "_prepare", pause_prepare)
            monkeypatch.setattr(access.audit, "append_audits", slow_append)
            pending = asyncio.create_task(_prepare(client, scope_id))
            await asyncio.wait_for(entered_prepare.wait(), timeout=20)
            # First cancel interrupts the handler; second and third hit mid-drain while awaiting storage.
            pending.cancel()
            await asyncio.wait_for(entered_flush.wait(), timeout=20)
            pending.cancel()
            await asyncio.sleep(0)
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done()
            release_flush.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert request_id
            assert _decision_rows(tmp_path, request_id) == [("scope.read", scope_id, 1)] * 2

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
def test_current_scope_authorization_is_required_for_each_scan(tmp_path, mode):
    async def scenario():
        async with _server(tmp_path, inference=_inference(mode)) as (_, client, _):
            scope_id = await _scope(client)
            await _remember(client, scope_id, "Alpha uses isolated deployment.")
            grant = await _grant(client, scope_id, "alice", "scope.viewer")
            await _grant(client, scope_id, "bob", "scope.viewer")
            alice, bob = {"Authorization": "Bearer alice"}, {"Authorization": "Bearer bob"}
            prepared = await _prepare(client, scope_id, headers=alice)
            assert prepared.status_code == 200, prepared.text
            request = _send(scope_id, prepared.json()["content"])
            # Both principals can scan these bytes; there is no identity-bound reusable permit.
            for headers in (alice, bob):
                checked = await client.post("/v1/context/check", headers=headers, json=request)
                assert checked.status_code == 200 and checked.json()["decision"] == "allow", checked.text
            await _revoke(client, grant)
            for payload in (request, _release(scope_id, "safe")):
                revoked = await client.post("/v1/context/check", headers=alice, json=payload)
                assert revoked.status_code == 403, revoked.text
            denied_prepare = await _prepare(client, scope_id, headers=alice)
            assert denied_prepare.status_code == 403, denied_prepare.text
            created = await client.post(
                "/v1/scopes",
                json={
                    "title": "Other scope",
                    "summary": "Isolation",
                    "idempotency_key": "other-scope",
                },
            )
            assert created.status_code == 201, created.text
            other_scope = created.json()["scope_id"]
            denied_scope = await client.post("/v1/context/check", headers=bob, json=request | {"scope_id": other_scope})
            assert denied_scope.status_code == 403, denied_scope.text

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
def test_public_scan_modes_and_release_are_independent_of_send_permits(tmp_path, mode):
    async def scenario():
        async with _server(tmp_path, inference=_inference(mode)) as (_, client, _):
            scope_id = await _scope(client)
            for request in (
                _send(scope_id, "synthetic-forbidden-value"),
                _release(scope_id, "synthetic-forbidden-value"),
            ):
                checked = await client.post("/v1/context/check", json=request)
                assert checked.status_code == 200, checked.text
                result = checked.json()
                assert set(result) == {
                    "schema",
                    "phase",
                    "decision",
                    "reason_codes",
                    "coverage",
                    "policy_version",
                    "mode",
                }
                assert result["schema"] == "powercontext.context-check.v2"
                assert result["mode"] == mode
                assert result["decision"] == ("block" if mode == "enforcing" else "allow")
                assert "synthetic-forbidden-value" not in checked.text

    asyncio.run(scenario())


def test_public_contract_rejects_removed_permit_fields_and_preserves_receipts(tmp_path):
    async def scenario():
        async with _server(tmp_path, inference=_inference()) as (_, client, _):
            scope_id = await _scope(client)
            await _remember(client, scope_id, "Alpha deployment.")
            prepared = await _prepare(client, scope_id, receipt=True)
            assert prepared.status_code == 200, prepared.text
            assert prepared.json()["schema"] == "powercontext.prepared-context.v1"
            assert prepared.json()["receipt"]
            assert not {"reuse", "binding", "expires_at"} & set(prepared.json())
            legacy_prepare = await client.post(
                "/v1/context/prepare",
                json={
                    "scope_id": scope_id,
                    "query": "alpha",
                    "include_reuse": True,
                },
            )
            assert legacy_prepare.status_code == 422, legacy_prepare.text
            for legacy in ({"target_profile": "model"}, {"request_binding": "opaque"}, {"prepared_contexts": []}):
                rejected = await client.post("/v1/context/check", json=_send(scope_id, "safe") | legacy)
                assert rejected.status_code == 422, rejected.text
            for invalid in (
                _send(scope_id, "safe") | {"phase": "synthetic-sensitive-phase"},
                _send(scope_id, "safe") | {"synthetic-sensitive-field-name": "safe"},
            ):
                rejected = await client.post("/v1/context/check", json=invalid)
                assert rejected.status_code == 422
                assert "synthetic-sensitive" not in rejected.text

    asyncio.run(scenario())
