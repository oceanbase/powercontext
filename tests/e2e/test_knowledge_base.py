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

"""Knowledge-base workflows through a real Server, Worker and local embedding model."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE, running_server, wait_for

pytest.importorskip("opendal")

P = "/v1/plugins/knowledge-base/api"
PLUGIN = Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"


def stage_kb_plugin(destination: Path) -> Path:
    """Copy the installable plugin files without frontend sources or node_modules."""
    shutil.copytree(
        PLUGIN,
        destination,
        ignore=shutil.ignore_patterns("frontend", "node_modules", "__pycache__"),
    )
    return destination


@pytest.mark.parametrize("real_model", [False, True], ids=["fixture-embedding", "real-embedding"])
def test_knowledge_base_import_edit_forget_and_space_selection(tmp_path, real_model):  # noqa: C901 - one end-to-end lifecycle
    if real_model and not os.environ.get("POWERCONTEXT_TEST_KB_MODELS"):
        pytest.skip("requires downloaded local embedding model")
    if real_model:
        pytest.importorskip("fastembed")
    directory = tmp_path / "plugins"
    installed = stage_kb_plugin(directory / "knowledge-base")
    assert (installed / "plugin.py").is_file()
    assert (installed / ".pluginignore").is_file()
    assert not (installed / "runtime").exists()
    assert not (PLUGIN / "node_modules").exists()
    assert not (installed / "frontend").exists()
    assert not (installed / "node_modules").exists()
    if not real_model:
        entry = directory / "knowledge-base" / "plugin.py"
        entry.write_text(entry.read_text() + FIXTURE_MODEL)

    async def scenario():
        async with running_server(
            tmp_path,
            plugins=directory,
            extra_env={
                "POWERCONTEXT_KB_DATA_DIR": os.environ.get("POWERCONTEXT_TEST_KB_MODELS", str(tmp_path / "data")),
                "POWERCONTEXT_KB_IMPORT_ROOTS": str(tmp_path),
                "POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true",
                **(
                    {"POWERCONTEXT_SERVER_DATABASE": os.environ["POWERCONTEXT_TEST_KB_SERVER_DATABASE"]}
                    if os.environ.get("POWERCONTEXT_TEST_KB_SERVER_DATABASE")
                    else {}
                ),
            },
        ) as client:
            client.timeout = 180

            async def call(method, path, **kwargs):
                response = await client.request(method, P + path, **kwargs)
                assert response.is_success, response.text
                return response.json()

            default = await call("GET", "/me/default-space")
            # An empty search universe can be answered even when the query model is unavailable.
            empty = await call("POST", "/retrieve", json={"query": "offline-query"})
            assert empty["scope_ids"] == [] and empty["hits"] == []
            schema_response = await client.get("/v1/plugins/knowledge-base/openapi.json")
            assert schema_response.is_success, schema_response.text
            operations = [
                operation["operationId"]
                for path in schema_response.json()["paths"].values()
                for operation in path.values()
            ]
            assert operations and len(operations) == len(set(operations))
            assert (await call("GET", "/me/default-space"))["space_scope_id"] == default["space_scope_id"]
            selected_space = await call(
                "POST", "/spaces", json={"title": "Acceptance space", "idempotency_key": uuid4().hex}
            )
            default = await call(
                "PUT",
                "/me/default-space",
                json={"space_scope_id": selected_space["space_scope_id"], "version": default["version"]},
            )
            space = default["space_scope_id"]
            body = {"title": "Operations", "space_scope_id": space, "idempotency_key": "kb"}
            if not real_model:
                interrupted = await client.post(P + "/knowledge-bases", json=body)
                assert interrupted.status_code == 500
                assert not (await call("GET", "/knowledge-bases", params={"space_scope_id": space}))["items"]
                other = await call(
                    "POST", "/spaces", json={"title": "Interrupted creation", "idempotency_key": "interruption"}
                )
                default = await call(
                    "PUT",
                    "/me/default-space",
                    json={"space_scope_id": other["space_scope_id"], "version": default["version"]},
                )
            kb = await call("POST", "/knowledge-bases", json=body)
            assert (await call("POST", "/knowledge-bases", json=body))["scope_id"] == kb["scope_id"]
            scope = kb["scope_id"]
            base = f"/scopes/{scope}"
            missing_space = await client.post(P + "/knowledge-bases", json={"title": "x", "idempotency_key": "x"})
            assert missing_space.status_code == 422
            another = await call("POST", "/spaces", json={"title": "Development", "idempotency_key": "space"})
            await call(
                "PUT",
                "/me/default-space",
                json={"space_scope_id": another["space_scope_id"], "version": default["version"]},
            )
            assert (await call("POST", "/knowledge-bases", json=body))["scope_id"] == scope
            second = await call("POST", "/knowledge-bases", json={**body, "space_scope_id": another["space_scope_id"]})
            assert second["scope_id"] != scope
            stale = await client.put(
                P + "/me/default-space", json={"space_scope_id": space, "version": default["version"]}
            )
            assert stale.status_code == 409
            uploaded = await call(
                "POST",
                base + "/uploads",
                params={"relative_path": "restart.md", "idempotency_key": "upload"},
                content="# 重启流程\n\n重启 OceanBase 前必须检查备份。\n\n## 验证\n检查服务健康。".encode(),
                headers={"Content-Type": "application/octet-stream"},
            )
            document = uploaded["document_id"]
            artifact = f"/v1/scopes/{scope}/artifacts/document/{document}"

            async def status():
                return await call("GET", base + "/imports/" + uploaded["request_id"])

            completed = await wait_for(
                status, lambda r: r["state"] in {"completed", "failed"}, seconds=180, log=tmp_path / "server.log"
            )
            assert completed["state"] == "completed", completed
            assert completed["published_revision"] == 1
            current = (await client.get(artifact)).json()
            assert current["revision"] == 1
            chunks = base + f"/documents/{document}/revisions/1/chunks"
            listing = await call("GET", chunks)
            assert listing["total"] >= 2
            chunk = listing["items"][1]
            assert "text" not in chunk
            content = await call("GET", chunks + "/" + chunk["chunk_id"])
            batch = await call("POST", chunks + "/batch-get", json={"chunk_ids": [chunk["chunk_id"]]})
            assert batch["items"] == [content]
            duplicate = await client.post(
                P + chunks + "/batch-get", json={"chunk_ids": [chunk["chunk_id"], chunk["chunk_id"]]}
            )
            assert duplicate.status_code == 422, duplicate.text
            selected = [item["chunk_id"] for item in reversed(listing["items"][:2])]
            batch = await call("POST", chunks + "/batch-get", json={"chunk_ids": selected})
            assert [item["chunk_id"] for item in batch["items"]] == selected
            assert content["text"]
            results = await call(
                "POST", "/retrieve", json={"space_scope_id": space, "query": "重启之前检查什么", "scope_ids": [scope]}
            )
            assert results["hits"]
            assert all(hit["scope_id"] == scope for hit in results["hits"])
            assert (await call("POST", base + "/retrieve", json={"query": "重启"}))["hits"]
            lexical_results = [
                await call("POST", base + "/retrieve", json={"query": query, "mode": "fts"})
                for query in ("备份", "重启", "重启之前检查什么")
            ]
            assert all(result["hits"] for result in lexical_results), lexical_results
            assert all(hit["scope_id"] == scope for result in lexical_results for hit in result["hits"])
            assert (await call("GET", base + "/settings"))["scope_id"] == scope
            conflicting = [
                await client.post(P + base + "/retrieve", json={"query": "重启", "scope_ids": selection})
                for selection in ([], [second["scope_id"]], [scope, second["scope_id"]])
            ]
            assert all(response.status_code == 422 for response in conflicting)
            assert (await call("POST", base + "/retrieve", json={"query": "重启", "scope_ids": [scope]}))["hits"]
            assert not (
                await call("POST", "/retrieve", json={"query": "offline-query", "scope_ids": [], "mode": "vector"})
            )["hits"]
            assert not (await call("POST", "/retrieve", json={"query": "重启"}))["hits"]
            wrong = await client.post(P + "/retrieve", json={"query": "重启", "scope_ids": [scope]})
            assert wrong.status_code == 422
            edited = await client.put(
                artifact,
                json={
                    "content": {
                        "operation": "edit_chunk",
                        "chunk_id": chunk["chunk_id"],
                        "text": "重启前必须获得值班工程师批准。",
                    }
                },
                headers={"If-Match": '"revision:1"'},
            )
            assert edited.status_code == 200, edited.text
            assert edited.json()["revision"] == 2
            revision = (await client.get(artifact + "/revisions/2")).json()
            evidence_ref = next(ref for ref in revision["sources"] if ref["source_type"] == "content")
            evidence = await client.get(f"/v1/scopes/{scope}/sources/content/{evidence_ref['source_id']}")
            assert evidence.status_code == 200, evidence.text
            assert evidence.json()["content"] == {
                "operation": "edit_chunk",
                "chunk_id": chunk["chunk_id"],
                "text": "重启前必须获得值班工程师批准。",
            }
            # The browser bridge forwards the same caller and exact revision precondition.
            async with httpx.AsyncClient(
                base_url=client.base_url, cookies={"powercontext_dashboard_token": ADMIN_AUTHORIZATION_VALUE}
            ) as browser:
                bridge = f"/dashboard/plugins/knowledge-base/artifacts/{scope}/{document}"
                assert (await browser.get(bridge, headers={"Sec-Fetch-Site": "same-origin"})).status_code == 200
                assert (await browser.get(bridge, headers={"Origin": "null"})).status_code == 403
                denied = await browser.put(
                    bridge,
                    json={"content": {"operation": "remove_chunk", "chunk_id": chunk["chunk_id"]}},
                    headers={"Sec-Fetch-Site": "same-origin", "If-Match": '"revision:1"'},
                )
                assert denied.status_code == 412, denied.text
            stale = await client.put(
                artifact,
                json={"content": {"operation": "remove_chunk", "chunk_id": chunk["chunk_id"]}},
                headers={"If-Match": '"revision:1"'},
            )
            assert stale.status_code == 412
            assert (await call("GET", chunks + "/" + chunk["chunk_id"]))["text"] == content["text"]
            hits = (
                await call("POST", "/retrieve", json={"space_scope_id": space, "query": "值班工程师", "mode": "fts"})
            )["hits"]
            assert hits and all(hit["document"]["revision"] == 2 for hit in hits)
            removed = await client.put(
                artifact,
                json={"content": {"operation": "remove_chunk", "chunk_id": chunk["chunk_id"]}},
                headers={"If-Match": '"revision:2"'},
            )
            assert removed.status_code == 200, removed.text
            assert removed.json()["revision"] == 3
            assert not (
                await call("POST", "/retrieve", json={"space_scope_id": space, "query": "值班工程师", "mode": "fts"})
            )["hits"]
            retry = await call(
                "POST", base + f"/documents/{document}/reprocess", json={"idempotency_key": "reprocess-protected"}
            )

            async def protected_status():
                return await call("GET", base + "/imports/" + retry["request_id"])

            outcome = await wait_for(
                protected_status, lambda r: r["state"] in {"completed", "failed"}, log=tmp_path / "server.log"
            )
            assert outcome["state"] == "failed" and outcome["current_revision"] == 3
            assert outcome["published_revision"] is None
            retry = await call(
                "POST",
                base + f"/documents/{document}/reprocess",
                json={"idempotency_key": "reprocess-replace", "manual_edits_policy": "replace"},
            )
            outcome = await wait_for(
                protected_status, lambda r: r["state"] in {"completed", "failed"}, log=tmp_path / "server.log"
            )
            assert outcome["state"] == "completed" and outcome["current_revision"] == 4
            old_status = await call("GET", base + "/imports/" + uploaded["request_id"])
            assert old_status["state"] == "completed"
            governance = (await client.get(artifact + "/governance")).json()
            forgotten = await client.post(
                artifact + "/forget", json={"revision": 4, "state_version": governance["state_version"]}
            )
            assert forgotten.status_code == 200, forgotten.text
            assert not (
                await call("POST", "/retrieve", json={"space_scope_id": space, "query": "重启", "mode": "hybrid"})
            )["hits"]
            assert (await call("GET", chunks + "/" + chunk["chunk_id"]))["text"] == content["text"]

            html = await call(
                "POST",
                base + "/uploads",
                params={"relative_path": "table.md", "idempotency_key": "html-table"},
                content=b"<table>\n<tr><td>Emergency shutdown procedure</td></tr>\n</table>\n",
            )

            async def html_status():
                return await call("GET", base + "/imports/" + html["request_id"])

            outcome = await wait_for(
                html_status, lambda result: result["state"] in {"completed", "failed"}, log=tmp_path / "server.log"
            )
            assert outcome["state"] == "completed", outcome
            hits = (await call("POST", base + "/retrieve", json={"query": "Emergency", "mode": "fts"}))["hits"]
            assert hits and "Emergency shutdown procedure" in hits[0]["text"]
            assert hits[0]["document"]["artifact_id"] == html["document_id"]

            guide = await call(
                "POST",
                base + "/uploads",
                params={"relative_path": "guide.html", "idempotency_key": "html-guide"},
                content=(
                    b"<html><body><article><h1>Knowledge base guide</h1>"
                    b"<p>Deployment requires checking the local backup before restarting the service.</p>"
                    b"<h2>Verification</h2><p>Check the health endpoint after the restart completes.</p>"
                    b"</article></body></html>"
                ),
            )

            async def guide_status():
                return await call("GET", base + "/imports/" + guide["request_id"])

            outcome = await wait_for(
                guide_status, lambda result: result["state"] in {"completed", "failed"}, log=tmp_path / "server.log"
            )
            assert outcome["state"] == "completed", outcome
            hits = (await call("POST", base + "/retrieve", json={"query": "health endpoint", "mode": "fts"}))["hits"]
            hit = next(item for item in hits if item["document"]["artifact_id"] == guide["document_id"])
            assert hit["heading_path"] == ["Knowledge base guide", "Verification"]
            assert hit["source_locator"]["path"].startswith("/doc/main/")
            assert "span_start" not in hit["locator"] and "span_unit" not in hit["locator"]
            assert hit["source"]["source_type"] == "knowledge-base-file"
            assert hit["source"]["source_id"]
            guide_chunks = base + f"/documents/{guide['document_id']}/revisions/1/chunks"
            listing = await call("GET", guide_chunks)
            assert listing["total"] >= 1
            detail = await call("GET", guide_chunks + "/" + listing["items"][0]["chunk_id"])
            assert detail["text"]
            assert detail["source_locator"]["path"].startswith("/doc/main/")

    asyncio.run(scenario())


# Deterministic embeddings belong only to the test plugin copy, never the installed plugin.
FIXTURE_EMBEDDING = """
import pc_knowledge_base.service as _service
class _FixtureEmbedding:
    dimension = 2
    profile = "fixture-model-v1"
    def __init__(self, model, cache): pass
    async def embed(self, values, query=False):
        if query and values == ["offline-query"]:
            raise RuntimeError("model unavailable")
        return [[1.0, float(len(value)%7+1)/10] for value in values]
_service.Embedding = _FixtureEmbedding
"""

FIXTURE_MODEL = (
    FIXTURE_EMBEDDING
    + """
_original_add_resource = _service.Store.add_resource
_registration_interrupted = False
async def _interrupted_registration(self, scope, kind, key, value, space=None):
    global _registration_interrupted
    if kind == "scope" and not _registration_interrupted:
        _registration_interrupted = True
        raise RuntimeError("injected registration interruption")
    return await _original_add_resource(self,scope,kind,key,value,space)
_service.Store.add_resource = _interrupted_registration
"""
)


def test_parser_profile_change_requires_an_explicit_reprocess(tmp_path):
    plugins = tmp_path / "plugins"
    shutil.copytree(PLUGIN, plugins / "knowledge-base")
    entry = plugins / "knowledge-base" / "plugin.py"
    entry.write_text(entry.read_text() + FIXTURE_EMBEDDING)
    parser = plugins / "knowledge-base" / "pc_knowledge_base" / "content.py"
    source = b"<html><body><article><h1>Guide</h1><p>Restart requires BACKUP_APPROVED.</p></article></body></html>"

    async def scenario():
        scope = None
        document = None

        async def publish(reprocess=False):
            nonlocal scope, document
            async with running_server(
                tmp_path, plugins, extra_env={"POWERCONTEXT_KB_DATA_DIR": str(tmp_path / "data")}
            ) as client:

                async def call(method, path, **kwargs):
                    response = await client.request(method, P + path, **kwargs)
                    assert response.is_success, response.text
                    return response.json()

                if scope is None:
                    space = await call("GET", "/me/default-space")
                    body = {"title": "Parser", "space_scope_id": space["space_scope_id"], "idempotency_key": "kb"}
                    scope = (await call("POST", "/knowledge-bases", json=body))["scope_id"]
                base = f"/scopes/{scope}"
                if reprocess:
                    receipt = await call(
                        "POST",
                        f"{base}/documents/{document}/reprocess",
                        json={"idempotency_key": uuid4().hex, "expected_revision": 1},
                    )
                else:
                    receipt = await call(
                        "POST",
                        base + "/uploads",
                        params={"relative_path": "guide.html", "idempotency_key": uuid4().hex},
                        content=source,
                        headers={"Content-Type": "application/octet-stream"},
                    )
                document = receipt["document_id"]
                status = await wait_for(
                    lambda: call("GET", base + "/imports/" + receipt["request_id"]),
                    lambda r: r["state"] in {"completed", "failed"},
                    log=tmp_path / "server.log",
                )
                artifact = f"/v1/scopes/{scope}/artifacts/document/{document}"
                return status, (await client.get(artifact)).json()["revision"]

        status, revision = await publish()
        assert (status["state"], revision) == ("completed", 1)
        # Unchanged bytes and an unchanged profile reuse the published revision.
        status, revision = await publish()
        assert (status["state"], revision) == ("completed", 1)
        parser.write_text(parser.read_text().replace('"cell": " ",', '"cell": "  ",'))
        # A moved parser profile is never applied silently to a published revision.
        status, revision = await publish()
        assert status["state"] == "failed"
        assert "explicitly reprocess" in (status.get("error") or "")
        assert revision == 1
        # Reprocessing the stored snapshot is the explicit caller decision.
        status, revision = await publish(reprocess=True)
        assert (status["state"], revision) == ("completed", 2)

    asyncio.run(scenario())


def test_local_embedding_model_selection_restart_and_restore(tmp_path):
    models_root = os.environ.get("POWERCONTEXT_TEST_KB_MODELS")
    if not models_root:
        pytest.skip("requires downloaded local embedding model")
    pytest.importorskip("fastembed")

    plugins = tmp_path / "plugins"
    stage_kb_plugin(plugins / "knowledge-base")
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cached_models = Path(models_root) / "models"
    if cached_models.is_dir():
        (data_dir / "models").symlink_to(cached_models, target_is_directory=True)
    else:
        data_dir = Path(models_root)

    async def scenario():
        env_en = {
            "POWERCONTEXT_KB_DATA_DIR": str(data_dir),
            "POWERCONTEXT_KB_MODEL": "BAAI/bge-small-en-v1.5",
        }
        env_zh = {
            "POWERCONTEXT_KB_DATA_DIR": str(data_dir),
            "POWERCONTEXT_KB_MODEL": "BAAI/bge-small-zh-v1.5",
        }

        async with running_server(tmp_path, plugins, extra_env=env_en) as client:
            client.timeout = 180

            async def call(method, path, **kwargs):
                response = await client.request(method, P + path, **kwargs)
                assert response.is_success, response.text
                return response.json()

            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            scope = (
                await call(
                    "POST",
                    "/knowledge-bases",
                    json={"title": "English Runbooks", "space_scope_id": space, "idempotency_key": "kb-en"},
                )
            )["scope_id"]
            base = f"/scopes/{scope}"
            backup_doc = await call(
                "POST",
                base + "/uploads",
                params={"relative_path": "runbooks/backup-verification.md", "idempotency_key": "en-backup"},
                content=(
                    b"# Backup Verification\n\n"
                    b"Verify the latest WAL archive and backup checksum before restarting the primary node.\n"
                ),
                headers={"Content-Type": "application/octet-stream"},
            )
            tls_doc = await call(
                "POST",
                base + "/uploads",
                params={"relative_path": "security/tls-rotation.md", "idempotency_key": "en-tls"},
                content=(
                    b"# TLS Certificate Rotation\n\n"
                    b"Rotate the mutual TLS client certificate and reload the ingress proxy before expiry.\n"
                ),
                headers={"Content-Type": "application/octet-stream"},
            )
            for receipt in (backup_doc, tls_doc):
                status = await wait_for(
                    lambda rid=receipt["request_id"]: call("GET", base + "/imports/" + rid),
                    lambda r: r["state"] in {"completed", "failed"},
                    seconds=180,
                    log=tmp_path / "server.log",
                )
                assert status["state"] == "completed", status
                assert status["published_revision"] == 1

        # Restart with the same English model in an offline data directory (no model cache) to prove
        # FTS succeeds with zero embedding model loads or calls when the profile matches.
        env_en_offline_fts = {
            "POWERCONTEXT_KB_DATA_DIR": str(tmp_path / "offline-fts-data"),
            "POWERCONTEXT_KB_MODEL": "BAAI/bge-small-en-v1.5",
            "HF_HUB_OFFLINE": "1",
        }
        async with running_server(tmp_path, plugins, extra_env=env_en_offline_fts) as client:
            res_backup_fts = await client.post(
                P + f"/scopes/{scope}/retrieve",
                json={"query": "WAL archive backup checksum", "mode": "fts", "limit": 5},
            )
            assert res_backup_fts.status_code == 200, res_backup_fts.text
            top_fts = res_backup_fts.json()["hits"][0]
            assert top_fts["document"]["artifact_id"] == backup_doc["document_id"]
            assert top_fts["relative_path"] == "runbooks/backup-verification.md"
            assert top_fts["source"] == backup_doc["source"]

            res_tls_fts = await client.post(
                P + f"/scopes/{scope}/retrieve",
                json={"query": "mutual TLS certificate ingress proxy", "mode": "fts", "limit": 5},
            )
            assert res_tls_fts.status_code == 200, res_tls_fts.text
            top_tls_fts = res_tls_fts.json()["hits"][0]
            assert top_tls_fts["document"]["artifact_id"] == tls_doc["document_id"]
            assert top_tls_fts["relative_path"] == "security/tls-rotation.md"
            assert top_tls_fts["source"] == tls_doc["source"]

        # Restart with the same English model and verify vector, hybrid, and fts retrieval.
        async with running_server(tmp_path, plugins, extra_env=env_en) as client:
            client.timeout = 180
            for mode in ("vector", "hybrid", "fts"):
                res_backup = await client.post(
                    P + f"/scopes/{scope}/retrieve",
                    json={"query": "WAL archive backup checksum", "mode": mode, "limit": 5},
                )
                assert res_backup.status_code == 200, res_backup.text
                top = res_backup.json()["hits"][0]
                assert top["document"]["artifact_id"] == backup_doc["document_id"]
                assert top["relative_path"] == "runbooks/backup-verification.md"
                assert top["source"] == backup_doc["source"]

                res_tls = await client.post(
                    P + f"/scopes/{scope}/retrieve",
                    json={"query": "mutual TLS certificate ingress proxy", "mode": mode, "limit": 5},
                )
                assert res_tls.status_code == 200, res_tls.text
                top_tls = res_tls.json()["hits"][0]
                assert top_tls["document"]["artifact_id"] == tls_doc["document_id"]
                assert top_tls["relative_path"] == "security/tls-rotation.md"
                assert top_tls["source"] == tls_doc["source"]

        # Restart with a mismatched model: queries (all modes), uploads, and new KBs fail closed.
        async with running_server(tmp_path, plugins, extra_env=env_zh) as client:
            for mode in ("vector", "hybrid", "fts"):
                mismatch = await client.post(
                    P + f"/scopes/{scope}/retrieve",
                    json={"query": "backup checksum", "mode": mode, "limit": 5},
                )
                assert mismatch.status_code == 409, mismatch.text
            upload_mismatch = await client.post(
                P + f"/scopes/{scope}/uploads",
                params={"relative_path": "blocked.md", "idempotency_key": "blocked"},
                content=b"# Blocked\n\nShould not accept under mismatched model.\n",
                headers={"Content-Type": "application/octet-stream"},
            )
            assert upload_mismatch.status_code == 409, upload_mismatch.text
            kb_mismatch = await client.post(
                P + "/knowledge-bases",
                json={"title": "Blocked KB", "space_scope_id": space, "idempotency_key": "kb-blocked"},
            )
            assert kb_mismatch.status_code == 409, kb_mismatch.text

        # Restore original configuration: populated index is usable again without rebuilding.
        async with running_server(tmp_path, plugins, extra_env=env_en) as client:
            client.timeout = 180
            for mode in ("vector", "hybrid", "fts"):
                res = await client.post(
                    P + f"/scopes/{scope}/retrieve",
                    json={"query": "WAL archive backup checksum", "mode": mode, "limit": 5},
                )
                assert res.status_code == 200, res.text
                top = res.json()["hits"][0]
                assert top["document"]["artifact_id"] == backup_doc["document_id"]
                assert top["document"]["revision"] == 1
                assert top["source"] == backup_doc["source"]

    asyncio.run(scenario())
