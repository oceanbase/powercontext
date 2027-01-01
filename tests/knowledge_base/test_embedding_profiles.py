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

"""Deployment-wide compatibility of local document embeddings."""

import asyncio
import importlib.metadata
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import ContentError
from pc_knowledge_base.embedding import Embedding
from pc_knowledge_base.models import KBCreate, Retrieve, identity
from pc_knowledge_base.service import KnowledgeBase
from pc_knowledge_base.store import Store

from powercontext.builtin.plugins.storage import SQLitePluginStorage
from powercontext.plugins import ApiError
from tests.knowledge_base.test_retrieval_optimization import indexed_library

CHINESE = "BAAI/bge-small-zh-v1.5"
ENGLISH = "BAAI/bge-small-en-v1.5"


def test_pinned_models_preserve_the_default_profile_and_reject_other_fastembed_models(tmp_path):
    pytest.importorskip("fastembed")
    chinese = Embedding(CHINESE, tmp_path)
    assert chinese.profile == identity(
        "fastembed-v1",
        CHINESE,
        512,
        "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
        importlib.metadata.version("fastembed"),
        "passage_embed/query_embed;reject-overlong",
    )
    english = Embedding(ENGLISH, tmp_path)
    assert english.profile != chinese.profile
    assert english.dimension == 384
    assert english.revision == "aa8f8b060edb00e03bfdd08813a2949946c8ba55"
    with pytest.raises(ValueError, match="POWERCONTEXT_KB_MODEL") as error:
        Embedding("BAAI/bge-large-en-v1.5", tmp_path)
    assert ENGLISH in str(error.value) and CHINESE in str(error.value)


def test_same_dimension_does_not_allow_search_publication_or_new_scope_under_another_profile(tmp_path):
    async def scenario():
        # A library created before deployment-wide profile registration, with persisted vectors and settings.
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("doc", "books", "guide.md", "backup verification")
            ctx = SimpleNamespace(
                caller=SimpleNamespace(principal_id="admin"),
                require=AsyncMock(),
                reads=kb.ctx.reads,
                scopes=SimpleNamespace(create=AsyncMock(return_value=SimpleNamespace(scope_id="s2"))),
            )
            original = KnowledgeBase(ctx, store, None, kb.embedding)
            space = (await original.default())["space_scope_id"]
            create = SimpleNamespace(body=KBCreate(title="Other", space_scope_id=space, idempotency_key="other"))
            # Even a new space shares the underlying vector storage.
            other = SimpleNamespace(profile="different", dimension=kb.embedding.dimension)
            wrong = KnowledgeBase(ctx, store, None, other)
            for mode in ("fts", "vector", "hybrid"):
                with pytest.raises(ApiError, match="Embedding profile") as error:
                    await wrong.retrieve(SimpleNamespace(scope_id="s1", body=Retrieve(query="backup", mode=mode)))
                assert error.value.status == 409
            with pytest.raises(ApiError, match="Embedding profile"):
                await wrong.accept("s1", "new", b"new document", "new.md", "books", "upload")
            with pytest.raises(ApiError, match="Embedding profile"):
                await wrong.kb_create(create)
            ctx.scopes.create.assert_not_awaited()
            assert (await original.kb_create(create))["scope_id"] == "s2"
            assert await original.search(["s1"], "backup", "vector", 1)
            with pytest.raises(ApiError, match="Embedding profile"):
                await wrong.kb_create(create)

    asyncio.run(scenario())


def test_concurrent_initial_registrations_cannot_mix_models(tmp_path):
    async def scenario():
        storage = SQLitePluginStorage(tmp_path / "shared.sqlite3")
        try:
            store = Store(storage, 2)
            await store.initialize()
            ctx = SimpleNamespace(
                caller=SimpleNamespace(principal_id="admin"),
                require=AsyncMock(),
                scopes=SimpleNamespace(
                    create=AsyncMock(side_effect=lambda **kw: SimpleNamespace(scope_id=kw["title"]))
                ),
            )
            services = [KnowledgeBase(ctx, store, None, SimpleNamespace(profile=p)) for p in ("left", "right")]
            space = (await services[0].default())["space_scope_id"]

            async def register(service):
                key = service.embedding.profile
                request = SimpleNamespace(body=KBCreate(title=key, space_scope_id=space, idempotency_key=key))
                try:
                    return (await service.kb_create(request))["scope_id"]
                except ApiError as error:
                    assert error.status == 409 and "Embedding profile" in error.message
                    return None

            results = await asyncio.gather(*(register(service) for service in services))
            assert results in (["left", None], [None, "right"])
            assert [await register(service) for service in services] == results
        finally:
            await storage.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("model", [CHINESE, ENGLISH])
def test_local_model_keeps_complete_input_or_reports_token_limit(model):
    setting = "POWERCONTEXT_TEST_KB_MODELS" if model == CHINESE else "POWERCONTEXT_TEST_KB_EN_MODELS"
    if not (directory := os.getenv(setting)):
        pytest.skip("requires downloaded local embedding models")
    pytest.importorskip("fastembed")
    embedding = Embedding(model, str(Path(directory) / "models"))
    # Both tokenizers use one token per 'a', plus two special tokens.
    body = "a " * 510

    async def scenario():
        passage = await embedding.embed_passages(["source\n" + body], [body])
        assert len(passage[0]) == embedding.dimension
        assert passage == await embedding.embed([body])
        assert len((await embedding.embed([body], query=True))[0]) == embedding.dimension
        with pytest.raises(ContentError, match="token limit"):
            await embedding.embed([body + "b"], query=True)
        with pytest.raises(ContentError, match="token limit"):
            await embedding.embed_passages(["source\n" + body + "b"], [body + "b"])

    asyncio.run(scenario())
