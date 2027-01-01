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

"""Public prepare/check never turn an encrypted binding into lasting authority."""

import asyncio
import json
import sqlite3
from collections import Counter
from contextlib import closing
from hashlib import sha256
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from powercontext.builtin.inference.privacy import InferenceProtectionConfig, UpstreamProfile
from powercontext.builtin.runtime import InferenceConfig
from powercontext.builtin.runtime.application import ScopedContextApplication
from powercontext.builtin.scope import ScopeDraft
from powercontext.server.context import current_request_id
from powercontext.server.metrics import ServerMetrics
from tests.e2e.test_access_control_regressions import _grant, _scope, _server
from tests.e2e.test_atomic_memory_prepare_lifecycle import _change, _remember, _revoke


def _inference(mode="enforcing", *, max_payload_bytes=1_048_576, context_window_tokens=65536):
    return InferenceConfig(
        protection=InferenceProtectionConfig(
            mode=mode,
            max_payload_bytes=max_payload_bytes,
            forbidden_values=(SecretStr("synthetic-forbidden-value"),),
            targets={
                "model": UpstreamProfile(
                    endpoint="https://model.example/v1/chat/completions",
                    model="test",
                    protocol="openai-chat",
                    context_window_tokens=context_window_tokens,
                    max_output_tokens=64,
                    validated_utf8_token_bound=True,
                )
            },
        )
    )


def _send(scope_id, content, binding=None):
    return {
        "scope_id": scope_id,
        "phase": "before_send",
        "target_profile": "model",
        "payload": {
            "schema": "powercontext.model-json-payload.v1",
            "headers": {"content-type": "application/json"},
            "body": json.dumps({"model": "test", "max_tokens": 64, "messages": [{"role": "user", "content": content}]}),
        },
        "prepared_contexts": []
        if binding is None
        else [
            {
                "binding": binding,
                "location": {
                    "schema": "powercontext.model-json-text-location.v1",
                    "pointer": "/messages/0/content",
                    "start_byte": 0,
                    "end_byte": len(content.encode()),
                },
            }
        ],
    }


@pytest.mark.parametrize("limit", [512, 8 * 1024 * 1024])
def test_advertised_model_input_capacity_checks_the_full_utf8_body(tmp_path, limit):
    async def scenario():
        inference = _inference(max_payload_bytes=limit, context_window_tokens=limit + 1024)
        async with _server(tmp_path, inference=inference) as (_, client, _):
            capabilities = (await client.get("/v1/capabilities")).raise_for_status().json()
            assert capabilities["context_protection"]["limits"]["payload_bytes"] == limit
            scope_id = await _scope(client)
            request = _send(scope_id, "")
            document = json.loads(request["payload"]["body"])
            # Keep the extra byte within the character limit. Only UTF-8 accounting can reject it.
            text = "图" + "x" * (limit - len(request["payload"]["body"]) - 3)
            document["messages"][0]["content"] = text
            request["payload"]["body"] = json.dumps(document, ensure_ascii=False)
            response = await client.post("/v1/context/check", json=request)
            assert response.status_code == 200, response.text
            assert response.json()["decision"] == "allow" and response.json()["binding"]

            request["payload"]["body"] += " "
            oversized = await client.post("/v1/context/check", json=request)
            assert oversized.status_code == 413
            assert oversized.json()["error"]["code"] == "context_payload_too_large"

            forbidden = "synthetic-forbidden-value"
            document["messages"][0]["content"] = text[: -len(forbidden)] + forbidden
            request["payload"]["body"] = json.dumps(document, ensure_ascii=False)
            blocked = await client.post("/v1/context/check", json=request)
            assert blocked.status_code == 200, blocked.text
            assert blocked.json()["decision"] == "block" and "binding" not in blocked.json()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory"])
def test_non_enforcing_check_rejects_invalid_json_without_server_error(tmp_path, mode):
    async def scenario():
        async with _server(tmp_path, inference=_inference(mode)) as (_, client, _):
            scope_id = await _scope(client)
            request = _send(scope_id, "safe")
            for body in ('{"private-value":', '{"model":"one","model":"two"}', "[]"):
                request["payload"]["body"] = body
                response = await client.post("/v1/context/check", json=request)
                assert response.status_code == 422, response.text
                assert response.json()["error"]["code"] == "invalid_request"
                assert "private-value" not in response.text

    asyncio.run(scenario())


def test_public_responses_check_requires_explicit_non_storing_input(tmp_path):
    async def scenario():
        inference = _inference()
        target = inference.protection.targets["model"].model_copy(update={"protocol": "openai-responses"})
        inference = inference.model_copy(
            update={"protection": inference.protection.model_copy(update={"targets": {"model": target}})}
        )
        async with _server(tmp_path, inference=inference) as (_, client, _):
            scope_id = await _scope(client)
            request = _send(scope_id, "safe")
            body = {"model": "test", "max_output_tokens": 64, "input": "safe"}
            for storage in ({}, {"store": True}, {"store": None}, {"store": 0}, {"store": "false"}, {"store": False}):
                request["payload"]["body"] = json.dumps(body | storage)
                response = await client.post("/v1/context/check", json=request)
                assert response.status_code == 200, response.text
                result = response.json()
                if storage.get("store") is False:
                    assert result["decision"] == "allow" and result["coverage"]["complete"]
                    assert result["binding"]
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
                assert result["decision"] == "allow" and result["coverage"]["complete"] and result["binding"]

    asyncio.run(scenario())


def test_public_anthropic_check_only_binds_inspectable_document_sources(tmp_path):
    async def scenario():
        inference = _inference()
        target = inference.protection.targets["model"].model_copy(update={"protocol": "anthropic-messages"})
        inference = inference.model_copy(
            update={"protection": inference.protection.model_copy(update={"targets": {"model": target}})}
        )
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
                    response = await client.post("/v1/context/check", json=_send(scope_id, content))
                    assert response.status_code == 200, response.text
                    result = response.json()
                    assert result["decision"] == decision
                    assert result["coverage"]["complete"] is (decision != "withhold")
                    if decision == "allow":
                        assert result["binding"]
                    else:
                        assert "binding" not in result
                        reason = "content_unsupported" if decision == "withhold" else "forbidden_content"
                        assert result["reason_codes"] == [reason]

    asyncio.run(scenario())


async def _prepare(client, scope_id, *, headers=None, reuse=True, receipt=False, assembled=True):
    return await client.post(
        "/v1/context/prepare",
        headers=headers,
        json={
            "scope_id": scope_id,
            "query": "alpha",
            **({"assembly": {"sections": [{"family": "memory", "limit": 8}]}} if assembled else {}),
            "include_reuse": reuse,
            "include_receipt": receipt,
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


@pytest.mark.parametrize("route", ["get_scope", "prepare"])
def test_cold_static_preset_requires_a_durable_denial_before_granting_roles(tmp_path, route):
    async def scenario():
        async with _server(tmp_path) as (app, client, _):
            scope = await app.state.application.scopes.create(
                ScopeDraft(title="Existing", summary="No preset yet", idempotency_key="cold")
            )
            scope_id = scope.scope_id

            async def read():
                if route == "prepare":
                    return await _prepare(client, scope_id, reuse=False)
                return await client.get(f"/v1/scopes/{scope_id}")

            with closing(sqlite3.connect(tmp_path / "regressions.db")) as db:
                db.execute(
                    "CREATE TRIGGER reject_audit BEFORE INSERT ON pc_access_audit "
                    "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
                )
                failed = await read()
                assert failed.status_code == 503
                assert failed.json()["error"]["code"] == "access_unavailable"
                assert not db.execute(
                    "SELECT 1 FROM pc_access_relationships WHERE scope_id = ?", (scope_id,)
                ).fetchall()

                db.execute("DROP TRIGGER reject_audit")
                recovered = await read()
                assert recovered.status_code == 200, recovered.text
                reasons = [
                    row[0]
                    for row in db.execute(
                        "SELECT reason_code FROM pc_access_audit WHERE scope_id = ? ORDER BY cursor", (scope_id,)
                    )
                ]
                assert reasons[:6] == ["no-matching-binding", *(["binding-created"] * 4), "role-binding"]

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["allow", "deny", "audit-failure"])
def test_prepare_commits_referenced_scope_decisions_together(tmp_path, outcome):
    async def scenario():
        async with _server(tmp_path) as (app, client, access):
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
            metrics = ServerMetrics()
            app.state.metrics = metrics
            response = await _prepare(client, root, headers={"Authorization": "Bearer alice"}, reuse=False)
            rows = _request_decisions(tmp_path, response)
            assert rows[0] == ("scope.read", root, 1)
            app_success = metrics.application_operations.labels(
                operation="prepare_context", outcome="success"
            )._value.get()
            app_failure = metrics.application_operations.labels(
                operation="prepare_context", outcome="failure"
            )._value.get()
            if outcome == "audit-failure":
                assert response.status_code == 503, response.text
                assert response.json()["error"]["code"] == "access_unavailable"
                assert rows == [("scope.read", root, 1)]
                assert commits == [1]
                assert app_success == 0.0
                assert app_failure == 1.0
                assert metrics.retrieval_requests.labels("prepare_context", "context", "failure")._value.get() == 1.0
                assert metrics.retrieval_requests.labels("prepare_context", "context", "nonempty")._value.get() == 0.0
                assert metrics.retrieval_requests.labels("prepare_context", "context", "empty")._value.get() == 0.0
            elif outcome == "deny":
                assert response.status_code == 403, response.text
                assert rows == [("scope.read", root, 1), ("scope.read", root, 1), ("scope.read", shared, 0)]
                assert commits == [3]
                assert app_success == 0.0
                assert app_failure == 1.0
            else:
                assert response.status_code == 200, response.text
                assert "Alpha shared deployment." in response.json()["content"]
                assert rows[1:3] == [("scope.read", root, 1), ("scope.read", shared, 1)]
                assert len(rows) > 3 and all(allowed for _, _, allowed in rows)
                assert commits == [len(rows)]
                assert app_success == 1.0
                assert app_failure == 0.0

    asyncio.run(scenario())


@pytest.mark.parametrize("external_audit", [False, True], ids=["relational-audit", "external-audit"])
def test_prepare_reuse_and_check_preserve_ordered_decision_audits(tmp_path, external_audit):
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
            content = envelope["context"]["content"]
            assert envelope["context"]["receipt"]["selected"]
            rows = _request_decisions(tmp_path, prepared)
            assert rows.count(("scope.read", scope_id, 1)) > 2
            assert all(scope == scope_id and allowed for _, scope, allowed in rows)
            assert commits == ([1] * len(rows) if external_audit else [len(rows)])

            commits.clear()
            request = _send(scope_id, content, envelope["reuse"]["binding"])
            body = json.loads(request["payload"]["body"])
            body["messages"].append(body["messages"][0])
            request["payload"]["body"] = json.dumps(body)
            location = request["prepared_contexts"][0]["location"]
            request["prepared_contexts"].append({
                "binding": envelope["reuse"]["binding"],
                "location": location | {"pointer": "/messages/1/content"},
            })
            checked = await client.post("/v1/context/check", json=request)
            assert checked.status_code == 200, checked.text
            assert checked.json()["decision"] == "allow"
            rows = _request_decisions(tmp_path, checked)
            assert rows[:2] == [("scope.read", scope_id, 1)] * 2
            rechecks = rows[2:]
            midpoint = len(rechecks) // 2
            assert midpoint > 1 and rechecks[:midpoint] == rechecks[midpoint:]
            assert all(scope == scope_id and allowed for _, scope, allowed in rows)
            assert commits == ([1] * len(rows) if external_audit else [len(rows)])

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["builtin", "casbin"])
def test_check_batches_root_authority_and_heads_but_still_audits_every_read(tmp_path, backend):
    async def scenario():
        async with _server(tmp_path, backend, inference=_inference()) as (app, client, _):
            scope_id = await _scope(client)
            engine = app.state.application.primary_database.engine.sync_engine
            reads = Counter()

            def count_reads(_conn, _cursor, statement, *_args):
                if statement.lstrip().upper().startswith(("SELECT", "WITH")):
                    reads[current_request_id()] += 1

            async def check(count):
                prepared = await _prepare(client, scope_id, receipt=True)
                assert prepared.status_code == 200, prepared.text
                envelope = prepared.json()
                assert len(envelope["context"]["receipt"]["selected"]) == count
                request = _send(scope_id, envelope["context"]["content"], envelope["reuse"]["binding"])
                event.listen(engine, "before_cursor_execute", count_reads)
                try:
                    checked = await client.post("/v1/context/check", json=request)
                finally:
                    event.remove(engine, "before_cursor_execute", count_reads)
                assert checked.status_code == 200 and checked.json()["decision"] == "allow", checked.text
                assert _request_decisions(tmp_path, checked).count(("artifact.read", scope_id, 1)) == count * 2
                return reads[checked.headers["x-powercontext-request-id"]]

            await _remember(client, scope_id, "Alpha deployment uses port 8123.")
            single = await check(1)
            additional = ("Alpha stores logs.", "Alpha requires review.", "Alpha uses a separate cluster.")
            for text in additional:
                await _remember(client, scope_id, text)
            # Each additional root needs at most its exact body, direct lineage and Source.
            assert 0 < await check(1 + len(additional)) <= single + 3 * len(additional)

    asyncio.run(scenario())


def test_check_reports_unavailable_when_root_policy_read_fails(tmp_path):
    async def scenario():
        async with _server(tmp_path, inference=_inference()) as (app, client, _):
            scope_id = await _scope(client)
            await _remember(client, scope_id, "Alpha deployment uses port 8123.")
            prepared = await _prepare(client, scope_id)
            assert prepared.status_code == 200, prepared.text
            envelope = prepared.json()
            request = _send(scope_id, envelope["context"]["content"], envelope["reuse"]["binding"])

            def fail_policy_read(_conn, _cursor, statement, *_args):
                if "pc_access_owners" in statement:
                    raise OperationalError("private query", None, RuntimeError("private error"))  # noqa: TRY003

            engine = app.state.application.primary_database.engine.sync_engine
            event.listen(engine, "before_cursor_execute", fail_policy_read)
            try:
                checked = await client.post("/v1/context/check", json=request)
            finally:
                event.remove(engine, "before_cursor_execute", fail_policy_read)
            assert checked.status_code == 503, checked.text
            assert checked.json()["error"]["code"] == "access_unavailable"
            assert "private" not in checked.text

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
            pending = asyncio.create_task(_prepare(client, scope_id, reuse=False))
            await asyncio.wait_for(entered.wait(), timeout=20)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert request_id
            assert _decision_rows(tmp_path, request_id) == [("scope.read", scope_id, 1)] * 2
            assert commits == [2]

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
            pending = asyncio.create_task(_prepare(client, scope_id, reuse=False))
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


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("assembled", [False, True], ids=["context", "text"])
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
def test_public_envelope_send_release_and_exact_revision_invalidation(tmp_path, receipt, assembled, mode):
    async def scenario():
        async with _server(tmp_path, inference=_inference(mode)) as (_, client, _):
            scope_id = await _scope(client)
            record = await _remember(client, scope_id, "Alpha deployment uses port 8123.")
            ordinary = await _prepare(client, scope_id, reuse=False, assembled=assembled)
            assert ordinary.status_code == 200, ordinary.text
            assert set(ordinary.json()) == {"schema", "status", "content", "content_bytes"}
            prepared = await _prepare(client, scope_id, receipt=receipt, assembled=assembled)
            assert prepared.status_code == 200, prepared.text
            envelope = prepared.json()
            assert envelope["schema"] == "powercontext.prepared-context-with-reuse.v1"
            assert {key: value for key, value in envelope["context"].items() if key != "receipt"} == ordinary.json()
            if receipt:
                recorded = envelope["context"]["receipt"]
                assert (
                    recorded["content_digest"]
                    == "sha256:" + sha256(envelope["context"]["content"].encode()).hexdigest()
                )
                assert recorded["used_bytes"] == envelope["context"]["content_bytes"]
                assert recorded["selected"][0]["artifact_address"]["scope_id"] == scope_id
            else:
                assert "receipt" not in envelope["context"]
            request = _send(scope_id, envelope["context"]["content"], envelope["reuse"]["binding"])
            sent = await client.post("/v1/context/check", json=request)
            assert sent.status_code == 200, sent.text
            assert sent.json()["decision"] == "allow"
            assert sent.json()["coverage"]["complete"] is (mode == "enforcing")
            release = {
                "scope_id": scope_id,
                "phase": "before_release",
                "target_profile": "model",
                "request_binding": sent.json()["binding"],
                "completion": "complete",
                "payload": {
                    "schema": "powercontext.model-json-payload.v1",
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps({
                        "model": "test",
                        "choices": [
                            {
                                "message": {"role": "assistant", "content": "Use port 8123."},
                                "finish_reason": "stop",
                            }
                        ],
                    }),
                },
            }
            response = await client.post("/v1/context/check", json=release)
            assert response.status_code == 200, response.text
            assert response.json()["decision"] == "allow"
            assert response.json()["coverage"]["complete"] is (mode == "enforcing")
            assert "correlate_until" not in response.json()
            await _change(client, scope_id, record, "revise")
            stale = await client.post("/v1/context/check", json=request)
            assert stale.status_code == 200, stale.text
            assert stale.json()["decision"] == "withhold" and "binding" not in stale.json()
            stale_output = await client.post("/v1/context/check", json=release)
            assert stale_output.status_code == 200, stale_output.text
            assert stale_output.json()["decision"] == "withhold"

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
def test_current_authorization_and_identity_are_required_for_each_check(tmp_path, mode):
    async def scenario():
        async with _server(tmp_path, inference=_inference(mode)) as (_, client, _):
            scope_id = await _scope(client)
            await _remember(client, scope_id, "Alpha uses isolated deployment.")
            grant = await _grant(client, scope_id, "alice", "scope.viewer")
            await _grant(client, scope_id, "bob", "scope.viewer")
            alice, bob = {"Authorization": "Bearer alice"}, {"Authorization": "Bearer bob"}
            prepared = await _prepare(client, scope_id, headers=alice)
            assert prepared.status_code == 200, prepared.text
            envelope = prepared.json()
            request = _send(scope_id, envelope["context"]["content"], envelope["reuse"]["binding"])
            wrong_identity = await client.post("/v1/context/check", headers=bob, json=request)
            assert wrong_identity.status_code == 200, wrong_identity.text
            assert wrong_identity.json()["decision"] == "withhold"
            good = await client.post("/v1/context/check", headers=alice, json=request)
            assert good.status_code == 200 and good.json()["decision"] == "allow", good.text
            await _revoke(client, grant)
            revoked = await client.post("/v1/context/check", headers=alice, json=request)
            assert revoked.status_code == 403, revoked.text

    asyncio.run(scenario())


def test_public_check_rejects_missing_bindings_and_blocks_without_reflecting_secrets(tmp_path):
    async def scenario():
        async with _server(tmp_path, inference=_inference()) as (_, client, _):
            scope_id = await _scope(client)
            await _remember(client, scope_id, "Alpha deployment.")
            prepared = await _prepare(client, scope_id)
            assert prepared.status_code == 200, prepared.text
            missing = await client.post(
                "/v1/context/check", json=_send(scope_id, prepared.json()["context"]["content"])
            )
            assert missing.status_code == 422, missing.text
            assert missing.json()["error"]["details"] == {"reason": "context-binding-required"}
            blocked = await client.post("/v1/context/check", json=_send(scope_id, "synthetic-forbidden-value"))
            assert blocked.status_code == 200, blocked.text
            assert blocked.json()["decision"] == "block" and "binding" not in blocked.json()
            assert "synthetic-forbidden-value" not in blocked.text
            invalid = _send(scope_id, "safe")
            invalid["request_binding"] = "wrong-phase"
            rejected = await client.post("/v1/context/check", json=invalid)
            assert rejected.status_code == 422, rejected.text
            for invalid in (
                _send(scope_id, "safe") | {"phase": "synthetic-sensitive-phase"},
                _send(scope_id, "safe") | {"synthetic-sensitive-field-name": "safe"},
            ):
                rejected = await client.post("/v1/context/check", json=invalid)
                assert rejected.status_code == 422
                assert "synthetic-sensitive" not in rejected.text

    asyncio.run(scenario())


@pytest.mark.parametrize("protocol", ["openai-chat", "openai-responses", "anthropic-messages"])
@pytest.mark.parametrize("assembled", [False, True], ids=["context-marker", "text-marker"])
def test_public_check_rejects_prepared_context_in_tool_schema_keys(tmp_path, protocol, assembled):
    async def scenario():
        inference = _inference()
        target = inference.protection.targets["model"].model_copy(update={"protocol": protocol})
        inference = inference.model_copy(
            update={"protection": inference.protection.model_copy(update={"targets": {"model": target}})}
        )
        async with _server(tmp_path, inference=inference) as (_, client, _):
            scope_id = await _scope(client)
            await _remember(client, scope_id, "Alpha deployment uses port 8123.")
            prepared = await _prepare(client, scope_id, assembled=assembled)
            assert prepared.status_code == 200, prepared.text
            envelope = prepared.json()
            text = envelope["context"]["content"]
            collection = "input" if protocol == "openai-responses" else "messages"
            text_type = "input_text" if protocol == "openai-responses" else "text"

            async def check(property_name, *, bound):
                content = text if bound else "Continue the task."
                schema = {"type": "object", "properties": {property_name: {"type": "string"}}}
                if protocol == "anthropic-messages":
                    tool = {"name": "inspect", "input_schema": schema}
                elif protocol == "openai-responses":
                    tool = {"type": "function", "name": "inspect", "parameters": schema}
                else:
                    tool = {"type": "function", "function": {"name": "inspect", "parameters": schema}}
                body: dict[str, Any] = {
                    "model": "test",
                    collection: [{"role": "user", "content": [{"type": text_type, "text": content}]}],
                    "tools": [tool],
                }
                if protocol == "openai-responses":
                    body.update(max_output_tokens=64, store=False)
                else:
                    body["max_tokens"] = 64
                request = _send(scope_id, content, envelope["reuse"]["binding"] if bound else None)
                if bound:
                    request["prepared_contexts"][0]["location"]["pointer"] = f"/{collection}/0/content/0/text"
                request["payload"]["body"] = json.dumps(body)
                return await client.post("/v1/context/check", json=request)

            for bound in (False, True):
                allowed = await check("input", bound=bound)
                assert allowed.status_code == 200 and allowed.json()["decision"] == "allow", allowed.text
                assert allowed.json()["coverage"]["complete"] and allowed.json()["binding"]
                rejected = await check("history~/" + text, bound=bound)
                assert rejected.status_code == 422, rejected.text
                assert rejected.json()["error"]["code"] == "invalid_request"
                assert "binding" not in rejected.json()
                assert text not in rejected.text

    asyncio.run(scenario())


@pytest.mark.parametrize("protocol", ["openai-chat", "openai-responses", "anthropic-messages"])
@pytest.mark.parametrize("assembled", [False, True], ids=["context-marker", "text-marker"])
def test_public_check_rejects_stale_context_markers_split_between_native_blocks(tmp_path, protocol, assembled):
    async def scenario():
        inference = _inference()
        target = inference.protection.targets["model"].model_copy(
            update={"protocol": protocol, "require_prepared_contexts": True}
        )
        inference = inference.model_copy(
            update={"protection": inference.protection.model_copy(update={"targets": {"model": target}})}
        )
        async with _server(tmp_path, inference=inference) as (_, client, _):
            scope_id = await _scope(client)
            record = await _remember(client, scope_id, "Alpha deployment uses port 8123.")
            prepare: dict[str, Any] = {"scope_id": scope_id, "query": "alpha", "include_reuse": True}
            if assembled:
                prepare["assembly"] = {"sections": [{"family": "memory", "limit": 8}]}
            old = await client.post("/v1/context/prepare", json=prepare)
            assert old.status_code == 200, old.text
            retained = old.json()
            await _change(client, scope_id, record, "revise")
            fresh = await client.post("/v1/context/prepare", json=prepare)
            assert fresh.status_code == 200, fresh.text
            current = fresh.json()
            collection = "input" if protocol == "openai-responses" else "messages"
            text_type = "input_text" if protocol == "openai-responses" else "text"

            async def check(envelope, extra=()):
                content = envelope["context"]["content"]
                body: dict[str, Any] = {
                    "model": "test",
                    collection: [
                        {
                            "role": "user",
                            "content": [
                                {"type": text_type, "text": "Continue using this history:\n"},
                                {"type": text_type, "text": content},
                                {"type": text_type, "text": "\nAnswer the current task."},
                            ],
                        }
                    ],
                }
                if protocol == "openai-responses":
                    body.update(max_output_tokens=64, store=False)
                else:
                    body["max_tokens"] = 64
                if extra:
                    if protocol == "anthropic-messages":
                        body["system"] = extra
                    else:
                        body[collection].append({"role": "system", "content": extra})
                request = _send(scope_id, content, envelope["reuse"]["binding"])
                request["payload"]["body"] = json.dumps(body)
                request["prepared_contexts"][0]["location"]["pointer"] = f"/{collection}/0/content/1/text"
                return await client.post("/v1/context/check", json=request)

            stale = await check(retained)
            assert stale.status_code == 200 and stale.json()["decision"] == "withhold", stale.text
            assert stale.json()["reason_codes"] == ["context-refresh-required"]
            allowed = await check(current)
            assert allowed.status_code == 200 and allowed.json()["decision"] == "allow", allowed.text
            text = retained["context"]["content"]
            whole = await check(current, [{"type": text_type, "text": text}])
            assert whole.status_code == 422, whole.text
            boundary = text.index("BEGIN_POWERCONTEXT_") + len("BEGIN_PO")
            for chunks in (
                (text[:boundary], text[boundary:]),
                (text[:boundary], "", text[boundary : boundary + 1], text[boundary + 1 :]),
            ):
                split = await check(current, [{"type": text_type, "text": chunk} for chunk in chunks])
                assert split.status_code == 422, split.json().get("decision")
                assert split.json()["error"]["code"] == "invalid_request"

    asyncio.run(scenario())


@pytest.mark.parametrize("role", ["user", "assistant"])
@pytest.mark.parametrize("assembled", [False, True], ids=["context-marker", "text-marker"])
def test_public_anthropic_check_rejects_prepared_markers_across_merged_turns(tmp_path, role, assembled):
    async def scenario():
        inference = _inference()
        target = inference.protection.targets["model"].model_copy(update={"protocol": "anthropic-messages"})
        inference = inference.model_copy(
            update={"protection": inference.protection.model_copy(update={"targets": {"model": target}})}
        )
        async with _server(tmp_path, inference=inference) as (_, client, _):
            scope_id = await _scope(client)
            await _remember(client, scope_id, "Alpha deployment uses port 8123.")
            prepare: dict[str, Any] = {"scope_id": scope_id, "query": "alpha", "include_reuse": True}
            if assembled:
                prepare["assembly"] = {"sections": [{"family": "memory", "limit": 8}]}
            prepared = await client.post("/v1/context/prepare", json=prepare)
            assert prepared.status_code == 200, prepared.text
            envelope = prepared.json()
            text = envelope["context"]["content"]
            boundary = text.index("BEGIN_POWERCONTEXT_") + len("BEGIN_PO")

            async def check(messages, *, bound=False):
                request = _send(scope_id, text, envelope["reuse"]["binding"] if bound else None)
                request["payload"]["body"] = json.dumps({"model": "test", "max_tokens": 64, "messages": messages})
                return await client.post("/v1/context/check", json=request)

            allowed = await check(
                [{"role": "user", "content": text}, {"role": "user", "content": "Continue the task."}],
                bound=True,
            )
            assert allowed.status_code == 200 and allowed.json()["decision"] == "allow", allowed.text
            assert allowed.json()["coverage"]["complete"] and allowed.json()["binding"]

            for contents in (
                [text[:boundary], text[boundary:]],
                [[{"type": "text", "text": text[:boundary]}], [{"type": "text", "text": text[boundary:]}]],
                [
                    text[:boundary],
                    [],
                    [{"type": "text", "text": ""}],
                    text[boundary : boundary + 1],
                    text[boundary + 1 :],
                ],
            ):
                messages = [{"role": role, "content": content} for content in contents]
                messages.append({"role": "user", "content": "Continue the task."})
                rejected = await check(messages)
                assert rejected.status_code == 422, rejected.text
                assert rejected.json()["error"]["code"] == "invalid_request"

    asyncio.run(scenario())
