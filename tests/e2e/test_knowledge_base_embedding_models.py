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

"""Embedding model selection through a real Server and Worker, across restarts and storages.

``fixture-inference`` keeps the plugin's model registry, pins and profiles but replaces ONNX
inference with simulated vectors. ``real-inference`` runs the pinned FastEmbed models from
``POWERCONTEXT_TEST_KB_MODELS``. Both record each embedding call in a log file.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from tests.e2e.plugin_server import running_server, wait_for
from tests.e2e.test_knowledge_base import stage_kb_plugin

pytest.importorskip("opendal")
pytest.importorskip("fastembed")

P = "/v1/plugins/knowledge-base/api"
ENGLISH_MODEL = "BAAI/bge-small-en-v1.5"

RECORD_EMBEDDING = """
import os as _os
import pc_knowledge_base.embedding as _embedding
_inference = _embedding.Embedding._embed
def _recorded(self, values, query, bodies=None):
    with open(_os.environ["KB_TEST_EMBEDDING_LOG"], "a") as log:
        log.write(("query" if query else "passage") + "\\n")
    return _inference(self, values, query, bodies)
_embedding.Embedding._embed = _recorded
"""

SIMULATED_INFERENCE = """
import pc_knowledge_base.embedding as _embedding
def _simulated(self, values, query, bodies=None):
    vectors = []
    for value in values:
        lower = value.lower()
        vector = [0.05] * self.dimension
        vector[0 if "certificate" in lower else 1 if "archive" in lower else 2] = 1.0
        vectors.append(vector)
    return vectors
_embedding.Embedding._embed = _simulated
"""

TLS = "# TLS certificate rotation\n\nRotate each TLS certificate before it expires and reload the gateway.\n"
WAL = "# WAL archiving\n\nArchive every write-ahead log segment to object storage before pruning it.\n"


@pytest.mark.parametrize("real_model", [False, True], ids=["fixture-inference", "real-inference"])
def test_default_index_survives_model_selection_and_a_fresh_store_serves_the_english_model(tmp_path, real_model):
    if real_model and not os.environ.get("POWERCONTEXT_TEST_KB_MODELS"):
        pytest.skip("requires downloaded local embedding models")
    plugins = tmp_path / "plugins"
    entry = stage_kb_plugin(plugins / "knowledge-base") / "plugin.py"
    # Inference is replaced before the recorder wraps it, so both variants record the same calls.
    entry.write_text(entry.read_text() + ("" if real_model else SIMULATED_INFERENCE) + RECORD_EMBEDDING)
    calls = tmp_path / "embedding.log"
    data = os.environ.get("POWERCONTEXT_TEST_KB_MODELS") if real_model else None

    def started(workspace: Path, model: str | None):
        workspace.mkdir(exist_ok=True)
        return running_server(
            workspace,
            plugins,
            extra_env={
                "POWERCONTEXT_KB_DATA_DIR": data or str(workspace / "data"),
                "POWERCONTEXT_KB_MODEL": model,
                "KB_TEST_EMBEDDING_LOG": str(calls),
            },
        )

    def recorded():
        return calls.read_text().split() if calls.exists() else []

    async def call(client, method, path, status=200, **kwargs):
        response = await client.request(method, P + path, **kwargs)
        assert response.status_code == status, response.text
        return response.json()

    async def upload(client, scope, path, body):
        receipt = await call(
            client,
            "POST",
            f"/scopes/{scope}/uploads",
            params={"relative_path": path, "idempotency_key": path},
            content=body.encode(),
            headers={"Content-Type": "application/octet-stream"},
        )
        status = await wait_for(
            lambda: call(client, "GET", f"/scopes/{scope}/imports/{receipt['request_id']}"),
            lambda r: r["state"] in {"completed", "failed"},
            seconds=180,
        )
        assert status["state"] == "completed", status
        return receipt["document_id"]

    async def search(client, scope, query, mode):
        result = await call(client, "POST", f"/scopes/{scope}/retrieve", json={"query": query, "mode": mode})
        return [
            (hit["relative_path"], hit["document"]["artifact_id"], hit["source"]["source_type"])
            for hit in result["hits"]
        ]

    async def scenario():
        populated = tmp_path / "populated"
        async with started(populated, None) as client:
            client.timeout = 180
            space = (await call(client, "GET", "/me/default-space"))["space_scope_id"]
            body = {"title": "Operations", "space_scope_id": space, "idempotency_key": "operations"}
            scope = (await call(client, "POST", "/knowledge-bases", json=body))["scope_id"]
            document = await upload(
                client, scope, "restart.md", "# 重启流程\n\n重启 OceanBase 前必须检查备份时间戳。\n"
            )
            settings = await call(client, "GET", f"/scopes/{scope}/settings")
            original_fts = await search(client, scope, "备份", "fts")
            assert original_fts and original_fts[0][:2] == ("restart.md", document)
            chunks = await call(client, "GET", f"/scopes/{scope}/documents/{document}/revisions/1/chunks")

        # Explicitly naming the default keeps the profile and reuses the published index as is.
        passages = recorded().count("passage")
        async with started(populated, "BAAI/bge-small-zh-v1.5") as client:
            client.timeout = 180
            assert await call(client, "GET", f"/scopes/{scope}/settings") == settings
            assert (await search(client, scope, "重启前检查什么", "hybrid"))[0][:2] == ("restart.md", document)
            artifact = await client.get(f"/v1/scopes/{scope}/artifacts/document/{document}")
            assert artifact.json()["revision"] == 1
        assert recorded().count("passage") == passages

        # A different model on the populated store fails closed for every mode and for new knowledge bases.
        async with started(populated, ENGLISH_MODEL) as client:
            before = len(recorded())
            for mode in ("fts", "vector", "hybrid"):
                failure = await call(
                    client, "POST", f"/scopes/{scope}/retrieve", 409, json={"query": "备份", "mode": mode}
                )
                assert "POWERCONTEXT_KB_MODEL" in str(failure)
            failure = await call(client, "POST", "/knowledge-bases", 409, json={**body, "idempotency_key": "english"})
            assert "BAAI/bge-small-zh-v1.5 (512 dimensions" in str(failure)
            assert f"{ENGLISH_MODEL} (384 dimensions" in str(failure)
            await call(
                client,
                "POST",
                f"/scopes/{scope}/uploads",
                409,
                params={"relative_path": "manual.md", "idempotency_key": "manual"},
                content=TLS.encode(),
            )
            assert len(recorded()) == before

        # An unknown model never falls back to another one; the plugin stays unavailable.
        async with started(populated, "sentence-transformers/all-MiniLM-L6-v2") as client:
            response = await client.get(P + "/me/default-space")
            assert response.status_code == 503, response.text
        log = (populated / "server.log").read_text()
        assert "not a pinned knowledge-base embedding model" in log and ENGLISH_MODEL in log

        async with started(populated, None) as client:
            client.timeout = 180
            assert await call(client, "GET", f"/scopes/{scope}/settings") == settings
            assert await search(client, scope, "备份", "fts") == original_fts
            assert await call(client, "GET", f"/scopes/{scope}/documents/{document}/revisions/1/chunks") == chunks

        # The additional model starts on fresh plugin storage and keeps serving it after a restart.
        fresh = tmp_path / "fresh"
        async with started(fresh, ENGLISH_MODEL) as client:
            client.timeout = 180
            space = (await call(client, "GET", "/me/default-space"))["space_scope_id"]
            english = {"title": "Manuals", "space_scope_id": space, "idempotency_key": "manuals"}
            manuals = (await call(client, "POST", "/knowledge-bases", json=english))["scope_id"]
            tls = await upload(client, manuals, "manuals/tls-rotation.md", TLS)
            wal = await upload(client, manuals, "manuals/wal-archiving.md", WAL)
            assert await call(client, "GET", f"/scopes/{manuals}/settings") != settings
        async with started(fresh, ENGLISH_MODEL) as client:
            client.timeout = 180
            before = len(recorded())
            assert (await search(client, manuals, "archive", "fts"))[0] == (
                "manuals/wal-archiving.md",
                wal,
                "knowledge-base-file",
            )
            assert len(recorded()) == before
            for mode in ("vector", "hybrid"):
                assert (await search(client, manuals, "How do I rotate an expiring TLS certificate?", mode))[0] == (
                    "manuals/tls-rotation.md",
                    tls,
                    "knowledge-base-file",
                )
                assert (await search(client, manuals, "archive write-ahead log segments", mode))[0] == (
                    "manuals/wal-archiving.md",
                    wal,
                    "knowledge-base-file",
                )
            assert recorded()[before:] == ["query"] * 4

    asyncio.run(scenario())
