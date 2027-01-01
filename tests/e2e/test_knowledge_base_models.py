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

"""Restart a real Server and Worker on persistent SQLite or embedded SeekDB storage with pinned local embeddings."""

import asyncio
import json
import os

import pytest

from tests.e2e.plugin_server import running_server, wait_for
from tests.e2e.test_knowledge_base import P, stage_kb_plugin

CHINESE = "BAAI/bge-small-zh-v1.5"
ENGLISH = "BAAI/bge-small-en-v1.5"


async def _index_documents(client, examples, log):
    receipts = {}
    space = (await client.get(P + "/me/default-space")).raise_for_status().json()["space_scope_id"]
    response = await client.post(
        P + "/knowledge-bases", json={"title": "Manuals", "space_scope_id": space, "idempotency_key": "kb"}
    )
    scope = response.raise_for_status().json()["scope_id"]
    base = f"{P}/scopes/{scope}"
    for name, text, _ in examples:
        upload = await client.post(
            base + "/uploads",
            params={"relative_path": name, "idempotency_key": name},
            content=text.encode(),
            headers={"Content-Type": "application/octet-stream"},
        )
        receipts[name] = upload.raise_for_status().json()

    async def status(key):
        response = await client.get(base + "/imports/" + key)
        return response.raise_for_status().json()

    for receipt in receipts.values():
        result = await wait_for(
            lambda key=receipt["request_id"]: status(key),
            lambda r: r["state"] in {"completed", "failed"},
            seconds=180,
            log=log,
        )
        assert result["state"] == "completed" and result["published_revision"] == 1
    return base, receipts


@pytest.mark.parametrize(
    ("model", "backend"),
    [(CHINESE, "sqlite"), (ENGLISH, "sqlite"), (ENGLISH, "seekdb")],
    ids=["default", "english", "english-seekdb"],
)
def test_local_model_reuses_index_and_returns_exact_sources_after_restart(tmp_path, model, backend):
    if model == CHINESE:
        directory = "POWERCONTEXT_TEST_KB_MODELS"
        examples = [
            ("restart.md", "重启数据库前应确认最近一次完整备份的时间。", "数据库重启前备份检查"),
            ("garden.md", "番茄幼苗需要充足的阳光和定期浇水。", "番茄幼苗如何浇水"),
        ]
    else:
        directory = "POWERCONTEXT_TEST_KB_EN_MODELS"
        examples = [
            ("restart.md", "Check the last database backup timestamp before restarting the server.", "database backup"),
            ("garden.md", "Tomato seedlings need sunlight and regular watering.", "watering tomato plants"),
        ]
    if not os.getenv(directory):
        pytest.skip(f"set {directory} to a local model data directory")
    pytest.importorskip("fastembed")
    env = {
        "POWERCONTEXT_KB_DATA_DIR": os.environ[directory],
        "POWERCONTEXT_KB_MODEL": None if model == CHINESE else model,
    }

    if backend == "seekdb":
        if os.getenv("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1":
            pytest.skip("real seekdb acceptance not enabled")
        pytest.importorskip("pylibseekdb")
        env["POWERCONTEXT_SERVER_DATABASE"] = json.dumps({"kind": "seekdb", "path": str(tmp_path / "seekdb")})

    plugins = tmp_path / "plugins"
    stage_kb_plugin(plugins / "knowledge-base")

    async def scenario():
        # Creating a fresh embedded SeekDB instance can take more than a minute.
        startup = 300 if backend == "seekdb" else 60
        async with running_server(tmp_path, plugins, extra_env=env, startup_seconds=startup) as client:
            base, receipts = await _index_documents(client, examples, tmp_path / "server.log")

        # A real 384/512 dimension mismatch must fail before inference or accepting another document.
        if model == ENGLISH:
            async with running_server(tmp_path, plugins, extra_env={**env, "POWERCONTEXT_KB_MODEL": None}) as client:
                search = await client.post(base + "/retrieve", json={"query": "backup", "mode": "vector"})
                upload = await client.post(
                    base + "/uploads",
                    params={"relative_path": "new.md", "idempotency_key": "new"},
                    content=b"new",
                    headers={"Content-Type": "application/octet-stream"},
                )
                if backend == "seekdb":
                    # The fixed-width native column rejects the model during plugin setup.
                    assert search.status_code == upload.status_code == 503
                    assert search.json()["error"]["code"] == "plugin_unavailable"
                    assert "POWERCONTEXT_KB_MODEL requires VECTOR(512)" in (tmp_path / "server.log").read_text()
                else:
                    assert search.status_code == upload.status_code == 409
                    assert "POWERCONTEXT_KB_MODEL" in search.text and "POWERCONTEXT_KB_MODEL" in upload.text

        async with running_server(tmp_path, plugins, extra_env={**env, "POWERCONTEXT_KB_MODEL": model}) as client:
            for name, _text, query in examples:
                for mode in ("fts", "vector", "hybrid"):
                    response = await client.post(base + "/retrieve", json={"mode": mode, "query": query}, timeout=180)
                    hit = response.raise_for_status().json()["hits"][0]
                    assert hit["document"]["artifact_id"] == receipts[name]["document_id"]
                    assert hit["document"]["revision"] == 1
                    assert hit["source"] == receipts[name]["source"]
                    assert hit["relative_path"] == name
            # A query beyond the tokenizer budget still works for lexical search.
            long_query = "!" * 512 + " " + examples[0][2]
            lexical = await client.post(base + "/retrieve", json={"mode": "fts", "query": long_query})
            assert lexical.raise_for_status().json()["hits"][0]["source"] == receipts["restart.md"]["source"]
            rejected = await client.post(base + "/retrieve", json={"mode": "vector", "query": long_query})
            assert rejected.status_code == 422 and "token limit" in rejected.text

    asyncio.run(scenario())
