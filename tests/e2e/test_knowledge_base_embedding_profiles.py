# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""在独立的临时存储上验证真实模型建库和重启检索。"""

import asyncio
import importlib.util
import json
import os

import pytest

from tests.e2e.plugin_server import running_server, wait_for
from tests.e2e.test_knowledge_base import P, stage_kb_plugin

ENGLISH = "BAAI/bge-small-en-v1.5"
CHINESE = "BAAI/bge-small-zh-v1.5"
MANUALS = [
    ("account.md", "Reset a forgotten account password using a one-time email link.", "forgotten account password"),
    ("backup.md", "Restore the database from a nightly backup after disk failure.", "database backup"),
]


@pytest.mark.parametrize(
    ("model", "cache", "backend"),
    [
        (CHINESE, "POWERCONTEXT_TEST_KB_MODELS", "sqlite"),
        (ENGLISH, "POWERCONTEXT_TEST_KB_EN_MODELS", "sqlite"),
        (ENGLISH, "POWERCONTEXT_TEST_KB_EN_MODELS", "seekdb"),
    ],
)
def test_local_embedding_restart(tmp_path, model, cache, backend):
    if not os.environ.get(cache):
        pytest.skip(f"Set {cache} to the local data directory for {model}")
    pytest.importorskip("fastembed")
    plugins = tmp_path / "plugins"
    installed = stage_kb_plugin(plugins / "knowledge-base")
    env = {"POWERCONTEXT_KB_DATA_DIR": os.environ[cache], "POWERCONTEXT_KB_MODEL": None if model == CHINESE else model}
    if backend == "seekdb":
        if importlib.util.find_spec("pylibseekdb") is None:
            pytest.skip("Install the seekdb extra to check the native vector projection")
        env["POWERCONTEXT_SERVER_DATABASE"] = json.dumps({"kind": "seekdb", "path": str(tmp_path / "native")})

    async def scenario():
        documents = {}
        async with running_server(tmp_path, plugins, extra_env=env) as client:
            client.timeout = 180
            space = (await client.get(P + "/me/default-space")).raise_for_status().json()["space_scope_id"]
            response = await client.post(
                P + "/knowledge-bases", json={"title": "Manuals", "space_scope_id": space, "idempotency_key": "kb"}
            )
            scope = response.raise_for_status().json()["scope_id"]
            base = f"{P}/scopes/{scope}"

            async def status(request_id):
                return (await client.get(f"{base}/imports/{request_id}")).raise_for_status().json()

            for path, body, _ in MANUALS:
                uploaded = await client.post(
                    base + "/uploads",
                    params={"relative_path": path, "idempotency_key": path},
                    content=body.encode(),
                    headers={"Content-Type": "application/octet-stream"},
                )
                receipt = uploaded.raise_for_status().json()
                completed = await wait_for(
                    lambda key=receipt["request_id"]: status(key),
                    lambda r: r["state"] in {"completed", "failed"},
                    seconds=180,
                    log=tmp_path / "server.log",
                )
                assert completed["state"] == "completed" and completed["published_revision"] == 1
                documents[path] = (receipt["document_id"], receipt["source"])

        # 第二次显式指定同一模型。仅允许查询调用向量模型以防重新嵌入文档。
        entry = installed / "plugin.py"
        with entry.open("a", encoding="utf-8") as stream:
            stream.write("""
from pc_knowledge_base.embedding import Embedding
_embedding = Embedding._embed
def _query_only(self, values, query, bodies=None):
    if not query or values == ["offline-query"]:
        raise RuntimeError("unexpected inference call")
    return _embedding(self, values, query, bodies)
Embedding._embed = _query_only
""")
        async with running_server(tmp_path, plugins, extra_env={**env, "POWERCONTEXT_KB_MODEL": model}) as client:
            client.timeout = 180

            async def search(query, mode):
                response = await client.post(base + "/retrieve", json={"query": query, "mode": mode})
                return response.raise_for_status().json()["hits"]

            assert not await search("offline-query", "fts")
            for path, _, query in MANUALS:
                for mode in ("vector", "hybrid", "fts"):
                    first = (await search(query, mode))[0]
                    assert first["relative_path"] == path and first["document"]["revision"] == 1
                    assert (first["document"]["artifact_id"], first["source"]) == documents[path]

    asyncio.run(scenario())
