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

"""Real local embedding smoke tests, opt-in with a populated FastEmbed cache."""

import asyncio
import os
import sqlite3
from contextlib import closing

import pytest

from tests.e2e.plugin_server import running_server, wait_for
from tests.e2e.test_knowledge_base import P, stage_kb_plugin


@pytest.mark.parametrize(
    ("model", "dimension"),
    [(None, 512), ("BAAI/bge-small-en-v1.5", 384)],
    ids=["default-to-explicit", "english"],
)
def test_local_model_survives_restart(tmp_path, model, dimension):
    data = os.environ.get("POWERCONTEXT_TEST_KB_MODELS")
    if not data:
        pytest.skip("requires local FastEmbed models")
    pytest.importorskip("fastembed")
    plugins = tmp_path / "plugins"
    stage_kb_plugin(plugins / "knowledge-base")
    env = {"POWERCONTEXT_KB_DATA_DIR": data, "POWERCONTEXT_KB_MODEL": model, "HF_HUB_OFFLINE": "1"}
    documents = {
        "backup.md": ("Database recovery requires a recent backup snapshot.", "database backup"),
        "garden.md": ("Tomato plants need sunlight and regular watering.", "tomato plants"),
    }

    def vectors():
        (plugin_db,) = tmp_path.rglob("knowledge-base.sqlite3")
        with closing(sqlite3.connect(plugin_db)) as db:
            return dict(db.execute("SELECT row_id, embedding FROM pc_knowledge_base_chunks"))

    async def scenario():
        async with running_server(tmp_path, plugins, extra_env=env) as client:
            client.timeout = 120
            space = (await client.get(P + "/me/default-space")).raise_for_status().json()
            kb = await client.post(
                P + "/knowledge-bases",
                json={"title": "Library", "space_scope_id": space["space_scope_id"], "idempotency_key": "kb"},
            )
            base = P + "/scopes/" + kb.raise_for_status().json()["scope_id"]
            ids = {}
            for path, (body, _) in documents.items():
                upload = await client.post(
                    base + "/uploads", params={"relative_path": path, "idempotency_key": path}, content=body.encode()
                )
                receipt = upload.raise_for_status().json()
                ids[path] = receipt["document_id"]

                async def status(request_id=receipt["request_id"]):
                    return (await client.get(base + "/imports/" + request_id)).raise_for_status().json()

                final = await wait_for(status, lambda r: r["state"] in {"completed", "failed"}, seconds=180)
                assert final["state"] == "completed", final

        before = vectors()
        assert len(before) == 2
        assert all(len(blob) == 4 * dimension for blob in before.values())
        env["POWERCONTEXT_KB_MODEL"] = model or "BAAI/bge-small-zh-v1.5"
        async with running_server(tmp_path, plugins, extra_env=env) as client:
            client.timeout = 120
            for path, (body, query) in documents.items():
                for mode in ("fts", "vector", "hybrid"):
                    response = await client.post(base + "/retrieve", json={"query": query, "mode": mode})
                    hit = response.raise_for_status().json()["hits"][0]
                    assert hit["document"]["artifact_id"] == ids[path]
                    assert hit["relative_path"] == path
                    assert hit["source"]["source_type"] == "knowledge-base-file"
                    assert hit["source"]["source_id"]
                    assert body in hit["text"]
        assert vectors() == before

    asyncio.run(scenario())
