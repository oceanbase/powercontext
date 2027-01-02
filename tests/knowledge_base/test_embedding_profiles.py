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

"""Deployment profile isolation, with deterministic test vectors and optional local inference."""

import asyncio
import importlib.metadata
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import ContentError
from pc_knowledge_base.embedding import DEFAULT_MODEL, Embedding
from pc_knowledge_base.models import identity
from pc_knowledge_base.store import Store, chunks, deployment

from powercontext.builtin.plugins.storage import SQLitePluginStorage
from tests.knowledge_base.test_retrieval_optimization import indexed_library

ENGLISH = "BAAI/bge-small-en-v1.5"


def test_reject_unknown_model_before_download(tmp_path):
    with pytest.raises(ValueError, match="POWERCONTEXT_KB_MODEL") as exc:
        Embedding("arbitrary-model", tmp_path)
    assert DEFAULT_MODEL in str(exc.value)
    assert ENGLISH in str(exc.value)
    assert not list(tmp_path.iterdir())


def test_preserve_default_identity_and_pin_english(tmp_path):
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
    assert english.profile != default.profile
    assert english.dimension == 384
    assert english.repository == "Qdrant/bge-small-en-v1.5-onnx-Q"
    assert english.revision == "aa8f8b060edb00e03bfdd08813a2949946c8ba55"
    assert not list(tmp_path.iterdir())


def test_legacy_profile_must_match_before_and_after_first_upgrade(tmp_path, monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("Full-text search must not invoke the model")

    async def scenario():
        storage = SQLitePluginStorage(tmp_path / "legacy.db")
        async with indexed_library(tmp_path, storage) as (kb, store, ingest):
            await ingest("guide", "manuals", "guide.md", "Database backup procedure.")
            before = await store.rows(chunks)
            for pinned in (False, True):
                for name, width in [("other", 2), ("other", 3), ("stub-v1", 3)]:
                    with pytest.raises(RuntimeError, match="Restore the original model"):
                        await Store(storage, width).initialize(embedding_profile=name)
                    assert bool(await store.rows(deployment)) is pinned
                    assert await store.rows(chunks) == before
                await store.initialize(embedding_profile="stub-v1")

            monkeypatch.setattr(kb.embedding, "embed", forbidden)
            hits = await kb.search(["s1"], "backup", "fts", 1)
            assert hits[0]["document"]["artifact_id"] == "guide"
            assert await store.rows(chunks) == before

    asyncio.run(scenario())


def test_concurrent_servers_cannot_choose_different_profiles_on_empty_storage(tmp_path):
    async def scenario():
        first, second = (SQLitePluginStorage(tmp_path / "shared.db") for _ in range(2))
        try:
            stores = [Store(first, 2), Store(second, 2)]
            results = await asyncio.gather(
                *(store.initialize(embedding_profile=name) for store, name in zip(stores, ("a", "b"), strict=True)),
                return_exceptions=True,
            )
            assert results.count(None) == 1
            (failure,) = [r for r in results if r is not None]
            assert isinstance(failure, RuntimeError) and "Embedding profile" in str(failure)
            (row,) = await stores[0].rows(deployment)
            assert row["embedding_profile"] == ("a", "b")[results.index(None)]
        finally:
            await first.aclose()
            await second.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("model", [DEFAULT_MODEL, ENGLISH])
def test_token_limit_preserves_body_and_rejects_long_queries(monkeypatch, model):
    data = os.environ.get("POWERCONTEXT_TEST_KB_MODELS")
    if not data:
        pytest.skip("requires local FastEmbed models")
    pytest.importorskip("fastembed")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    embedding = Embedding(model, Path(data) / "models")

    async def scenario():
        body = "Backup procedure"
        long = "database " * 600
        (vector,) = await embedding.embed_passages([long + body], [body])
        assert len(vector) == embedding.dimension
        with pytest.raises(ContentError, match="token limit"):
            await embedding.embed_passages([long], [long])
        with pytest.raises(ContentError, match="token limit"):
            await embedding.embed([long], query=True)
        embedding.dimension += 1
        with pytest.raises(RuntimeError, match="dimension"):
            await embedding.embed([body], query=True)

    asyncio.run(scenario())
