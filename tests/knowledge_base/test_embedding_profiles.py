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


"""用受控输入验证模型约束及旧索引保护。"""

import asyncio
import importlib.metadata
import os
import sys
from array import array
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import ContentError
from pc_knowledge_base.embedding import DEFAULT_MODEL, MODELS, Embedding, _fit_input
from pc_knowledge_base.models import identity
from pc_knowledge_base.store import Store, embedding_config

from powercontext.builtin.plugins.storage import SQLitePluginStorage

ENGLISH = "BAAI/bge-small-en-v1.5"


def test_default_identity_and_fixed_metadata(tmp_path):
    pytest.importorskip("fastembed")
    default = Embedding(DEFAULT_MODEL, tmp_path)
    assert default.profile == identity(
        "fastembed-v1",
        "BAAI/bge-small-zh-v1.5",
        512,
        "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
        importlib.metadata.version("fastembed"),
        "passage_embed/query_embed;reject-overlong",
    )
    english = Embedding(ENGLISH, tmp_path)
    assert english.profile != default.profile and english.dimension == 384
    assert english.spec.repository == "Qdrant/bge-small-en-v1.5-onnx-Q"
    with pytest.raises(ValueError, match="POWERCONTEXT_KB_MODEL"):
        Embedding("unsupported", tmp_path)


@pytest.mark.parametrize(
    ("model", "cache"), [(DEFAULT_MODEL, "POWERCONTEXT_TEST_KB_MODELS"), (ENGLISH, "POWERCONTEXT_TEST_KB_EN_MODELS")]
)
def test_real_tokenizer_bounds_and_dimension_guard(model, cache, monkeypatch):
    if not os.environ.get(cache):
        pytest.skip(f"Set {cache} to exercise the pinned tokenizer")
    pytest.importorskip("fastembed")
    embedding = Embedding(model, Path(os.environ[cache]) / "models")
    # 两个真实分词器均加入两个特殊标记。正文占满时可去掉标题。
    body = "a " * 510
    over = body + "a"
    plain = asyncio.run(embedding.embed_passages([body], [body]))
    assert len(plain[0]) == embedding.dimension
    assert asyncio.run(embedding.embed_passages(["title\n" + body], [body])) == plain
    with pytest.raises(ContentError, match="token limit"):
        asyncio.run(embedding.embed_passages([over], [over]))
    with pytest.raises(ContentError, match="token limit"):
        asyncio.run(embedding.embed([over], query=True))
    # 仅此分支模拟推理引擎实际返回的维度与声明不一致。
    monkeypatch.setattr(embedding._model, "query_embed", lambda _texts: [array("f", [1.0])])
    with pytest.raises(RuntimeError, match="dimension"):
        asyncio.run(embedding.embed(["password"], query=True))


def test_corrupt_local_snapshot_fails_before_inference(tmp_path):
    pytest.importorskip("fastembed")
    spec = MODELS[ENGLISH]
    cache = tmp_path / "models--Qdrant--bge-small-en-v1.5-onnx-Q" / "snapshots" / spec.revision
    cache.mkdir(parents=True)
    for name in spec.files:
        (cache / name).write_bytes(b"invalid")
    with pytest.raises(RuntimeError, match="Invalid pinned model file"):
        spec.snapshot(tmp_path)


def test_budget_preserves_body_and_rejects_overlong_query():
    tokenizer = SimpleNamespace(encode=lambda text: SimpleNamespace(ids=list(text)))
    body = "完整正文"
    assert _fit_input(tokenizer, 6, "a long title\n" + body, body) == "a\n" + body
    assert _fit_input(tokenizer, len(body), "title\n" + body, body) == body
    with pytest.raises(ContentError, match="token limit"):
        _fit_input(tokenizer, 3, body, body)
    with pytest.raises(ContentError, match="token limit"):
        _fit_input(tokenizer, 3, body, None)


async def _populate(store, profile):
    await store.initialize()
    block = {
        "chunk_id": "1",
        "text": "account password recovery",
        "heading_path": [],
        "locator": {},
        "manually_modified": False,
        "index_text_hash": "hash",
    }
    entry = {
        "collection_id": "one",
        "relative_path": "account.md",
        "doc_title": "Account",
        "embedding_profile": profile,
        "identifiers_json": [],
        "outline_json": [],
    }
    await store.prepare("first", "doc", "r1", [block], [[1.0, 0.0]], doc_index_entry=entry)
    return block, entry


@pytest.mark.parametrize(("profile", "dimension"), [("other", 2), ("original", 3)])
def test_legacy_profile_mismatch_rejects_without_changing_vectors(tmp_path, profile, dimension):
    async def scenario():
        storage = SQLitePluginStorage(tmp_path / "plugin.db")
        try:
            legacy = Store(storage, 2)
            block, entry = await _populate(legacy, "original")
            original = await legacy.blocks("first", "doc", "r1")
            with pytest.raises(RuntimeError, match="profile mismatch"):
                await Store(storage, dimension).initialize(embedding_profile=profile)
            assert await legacy.one(embedding_config, id=1) is None

            restored = Store(storage, 2)
            await restored.initialize(embedding_profile="original")
            assert await restored.blocks("first", "doc", "r1") == original
            assert await restored.cached_vectors("first", "doc", "r1", embedding_profile="original") == {
                "hash": [1.0, 0.0]
            }
            assert not await restored.cached_vectors("first", "doc", "r1", embedding_profile="other")
            with pytest.raises(RuntimeError, match="profile mismatch"):
                await Store(storage, dimension).initialize(embedding_profile=profile)
            with pytest.raises(RuntimeError, match="different embedding profile"):
                await restored.prepare(
                    "second", "doc", "r2", [block], [[1, 0]], doc_index_entry={**entry, "embedding_profile": "other"}
                )
            with pytest.raises(RuntimeError, match="dimension"):
                await restored.prepare("second", "doc", "r2", [block], [[1, 0, 0]], doc_index_entry=entry)
            assert await restored.doc_index_row("second", "doc", "r2") is None
            assert await restored.blocks("first", "doc", "r1") == original
            for mode in ("fts", "vector", "hybrid"):
                hits = await restored.candidates(["first"], "password", [1.0, 0.0], mode, 5)
                assert hits[0]["result_id"] == "r1"
        finally:
            await storage.aclose()

    asyncio.run(scenario())


def test_empty_legacy_knowledge_base_still_owns_its_profile(tmp_path):
    async def scenario():
        storage = SQLitePluginStorage(tmp_path / "empty.db")
        try:
            store = Store(storage, 2)
            await store.initialize()
            await store.add_resource("first", "scope", "settings", {"embedding_profile": "original"})
            with pytest.raises(RuntimeError, match="profile mismatch"):
                await Store(storage, 2).initialize(embedding_profile="different")
            await Store(storage, 2).initialize(embedding_profile="original")
        finally:
            await storage.aclose()

    asyncio.run(scenario())


def test_concurrent_startup_can_bind_only_one_profile(tmp_path):
    async def scenario():
        storage = SQLitePluginStorage(tmp_path / "shared.db")
        try:
            await Store(storage, 2).initialize()
            results = await asyncio.gather(
                Store(storage, 2).initialize(embedding_profile="one"),
                Store(storage, 2).initialize(embedding_profile="two"),
                return_exceptions=True,
            )
            assert results.count(None) == 1
            assert sum(isinstance(error, RuntimeError) and "profile mismatch" in str(error) for error in results) == 1
            winner = ("one", "two")[results.index(None)]
            await Store(storage, 2).initialize(embedding_profile=winner)
        finally:
            await storage.aclose()

    asyncio.run(scenario())
