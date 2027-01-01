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

"""Behavior tests for POWERCONTEXT_KB_MODEL selection and profile isolation (#3452 Task 12)."""

from __future__ import annotations

import asyncio
import importlib.metadata
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pc_knowledge_base.content import ContentError
from pc_knowledge_base.embedding import DEFAULT_MODEL, PINNED_MODELS, Embedding, _fit_input, resolve_pinned_model
from pc_knowledge_base.models import KBCreate, Retrieve, identity
from pc_knowledge_base.service import ApiError, KnowledgeBase
from pc_knowledge_base.store import Store


class _FakeStorage:
    backend = "sqlite"

    def __init__(self, path: Path) -> None:
        self.path = path

    def engine(self):
        from sqlalchemy.ext.asyncio import create_async_engine

        return create_async_engine(f"sqlite+aiosqlite:///{self.path}")


class _FakeEmbedding:
    """Controlled fixture embedding for profile/dimension mismatch checks (NOT a real model)."""

    def __init__(self, model_name: str, dimension: int, revision: str = "rev-fixture") -> None:
        self.model_name = model_name
        self.dimension = dimension
        self.revision = revision
        self.profile = identity(
            "fastembed-v1",
            model_name,
            dimension,
            revision,
            "fixture",
            "passage_embed/query_embed;reject-overlong",
        )
        self.calls = 0

    async def embed(self, values, query=False):
        self.calls += 1
        return [[1.0] + [0.0] * (self.dimension - 1) for _ in values]

    async def embed_passages(self, values, bodies):
        return await self.embed(values, query=False)


class _FakeCtx:
    def __init__(self, storage: _FakeStorage) -> None:
        self.storage = storage
        self.caller = SimpleNamespace(principal_id="user:tester")
        self.heads: dict[tuple[str, str], object] = {}
        self.scopes = SimpleNamespace(
            create=AsyncMock(side_effect=lambda **kwargs: SimpleNamespace(scope_id=kwargs["idempotency_key"]))
        )

    async def require(self, *_args, **_kwargs) -> None:
        return None

    async def allowed(self, *_args, **_kwargs) -> bool:
        return True

    def reads(self, scope: str):
        heads = self.heads

        class _Reader:
            async def get(self, document: str):
                return heads.get((scope, document))

        return _Reader()


def test_default_and_additional_pinned_models_and_unknown_rejection() -> None:
    zh = resolve_pinned_model(DEFAULT_MODEL)
    assert zh.model_name == "BAAI/bge-small-zh-v1.5"
    assert zh.repo_id == "Qdrant/bge-small-zh-v1.5"
    assert zh.revision == "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59"
    assert zh.dimension == 512

    en = resolve_pinned_model("BAAI/bge-small-en-v1.5")
    assert en.model_name == "BAAI/bge-small-en-v1.5"
    assert en.repo_id == "Qdrant/bge-small-en-v1.5-onnx-Q"
    assert en.revision == "aa8f8b060edb00e03bfdd08813a2949946c8ba55"
    assert en.dimension == 384
    assert en.cache_dir_name == "models--Qdrant--bge-small-en-v1.5-onnx-Q"
    assert set(PINNED_MODELS) == {"BAAI/bge-small-zh-v1.5", "BAAI/bge-small-en-v1.5"}

    for bad in ("", "  ", "BAAI/bge-large-en-v1.5", "unknown/model"):
        with pytest.raises(ValueError, match="Unsupported POWERCONTEXT_KB_MODEL") as exc_info:
            resolve_pinned_model(bad)
        assert "BAAI/bge-small-zh-v1.5" in str(exc_info.value)
        assert "BAAI/bge-small-en-v1.5" in str(exc_info.value)


def test_default_profile_identity_matches_legacy_formula(monkeypatch: pytest.MonkeyPatch) -> None:
    fastembed = pytest.importorskip("fastembed")
    del fastembed
    expected = identity(
        "fastembed-v1",
        "BAAI/bge-small-zh-v1.5",
        512,
        "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
        importlib.metadata.version("fastembed"),
        "passage_embed/query_embed;reject-overlong",
    )
    emb = Embedding("BAAI/bge-small-zh-v1.5", "/nonexistent-cache")
    assert emb.profile == expected
    assert emb.dimension == 512


def test_fit_input_rejects_overlong_body_and_query_without_silent_truncation() -> None:
    class _CharTokenizer:
        def encode(self, text: str):
            return SimpleNamespace(ids=list(text))

    tok = _CharTokenizer()
    assert _fit_input(tok, 10, "short", None) == "short"
    with pytest.raises(ContentError, match="token limit"):
        _fit_input(tok, 5, "toolongquery", None)
    with pytest.raises(ContentError, match="token limit"):
        _fit_input(tok, 5, "title\nbodytoolong", "bodytoolong")
    # Fits body verbatim by trimming only the synthetic prefix.
    fitted = _fit_input(tok, 8, "longprefix\nbody", "body")
    assert fitted.endswith("body")
    assert len(fitted) <= 8


def test_profile_mismatch_same_dimension_and_dimension_mismatch_and_restore(tmp_path: Path) -> None:
    async def scenario() -> None:
        db = tmp_path / "kb.db"
        storage = _FakeStorage(db)
        ctx = _FakeCtx(storage)
        scope = "scope-default"
        space = "space-1"

        # 1. Populate with controlled 384d profile A (simulated fixture embeddings).
        emb_a = _FakeEmbedding("model-a", 384, revision="rev-a")
        store_a = Store(storage, emb_a.dimension)
        await store_a.initialize()
        await store_a.add_resource(
            scope,
            "scope",
            "settings",
            {"title": "KB", "summary": "", "chunking": {}, "embedding_profile": emb_a.profile},
            space,
        )
        block = {"chunk_id": "c1", "text": "rollback checklist steps", "heading_path": ["Ops"]}
        vec_a = [1.0] + [0.0] * 383
        await store_a.prepare(
            scope,
            "doc-1",
            "res-1",
            [block],
            [vec_a],
            index_texts=["rollback checklist steps"],
            doc_index_entry={
                "collection_id": "",
                "relative_path": "ops.md",
                "doc_title": "Ops",
                "embedding_profile": emb_a.profile,
                "identifiers_json": [],
                "outline_json": [],
                "abstract_text": None,
            },
        )
        # Dimension mismatch rejected by Store.prepare
        with pytest.raises(ValueError, match="dimension mismatch"):
            await store_a.prepare(scope, "doc-bad", "res-bad", [block], [[1.0] * 512])

        # Matching profile reuses cached vectors and FTS does not invoke embedding.
        reused = await store_a.cached_vectors(scope, "doc-1", "res-1", embedding_profile=emb_a.profile)
        assert isinstance(reused, dict)
        kb_a = KnowledgeBase(ctx, store_a, SimpleNamespace(), emb_a)
        assert (await kb_a.settings(scope))["value"]["embedding_profile"] == emb_a.profile
        emb_a.calls = 0
        await kb_a.search_with_signals([scope], "rollback", "fts", 5)
        assert emb_a.calls == 0

        # 2. Different profile with SAME dimension (384d) is rejected across settings/retrieve/reuse/publish.
        emb_same_dim = _FakeEmbedding("model-b", 384, revision="rev-b")
        store_b = Store(storage, emb_same_dim.dimension)
        kb_same_dim = KnowledgeBase(ctx, store_b, SimpleNamespace(), emb_same_dim)
        with pytest.raises(ApiError, match="Embedding profile changed"):
            await kb_same_dim.settings(scope)
        assert await store_b.cached_vectors(scope, "doc-1", "res-1", embedding_profile=emb_same_dim.profile) == {}
        req_retrieve = SimpleNamespace(
            scope_id=scope,
            body=SimpleNamespace(
                space_scope_id=None,
                scope_ids=None,
                query="rollback",
                mode="vector",
                limit=5,
                path_prefix=None,
                collection_id=None,
                expand_document=False,
                expand_section=False,
                expand_links=False,
                include_outline=False,
                include_identifier_signals=False,
            ),
        )
        for mode in ("fts", "vector", "hybrid"):
            req_retrieve.body.mode = mode
            with pytest.raises(ApiError, match="Embedding profile changed"):
                await kb_same_dim.retrieve(req_retrieve)
        with pytest.raises(ApiError, match="Embedding profile changed"):
            await kb_same_dim.accept(scope, "k1", b"hello", "new.md", "", "upload")
        assert emb_same_dim.calls == 0

        # 3. Different dimension (512d) is also rejected without modifying stored data.
        emb_diff_dim = _FakeEmbedding("BAAI/bge-small-zh-v1.5", 512, revision="rev-zh")
        store_c = Store(storage, emb_diff_dim.dimension)
        kb_diff_dim = KnowledgeBase(ctx, store_c, SimpleNamespace(), emb_diff_dim)
        with pytest.raises(ApiError, match="Embedding profile changed"):
            await kb_diff_dim.settings(scope)
        assert await store_c.cached_vectors(scope, "doc-1", "res-1", embedding_profile=emb_diff_dim.profile) == {}

        # 4. Restoring original configuration makes the original index usable again unchanged.
        store_restored = Store(storage, emb_a.dimension)
        kb_restored = KnowledgeBase(ctx, store_restored, SimpleNamespace(), emb_a)
        settings_restored = await kb_restored.settings(scope)
        assert settings_restored["value"]["embedding_profile"] == emb_a.profile

    asyncio.run(scenario())


def test_deployment_profile_guard_before_scope_creation_and_publication(tmp_path: Path) -> None:
    async def scenario() -> None:
        storage = _FakeStorage(tmp_path / "deployment.db")
        ctx = _FakeCtx(storage)
        original = _FakeEmbedding("en", 384)
        store = Store(storage, original.dimension)
        await store.initialize()
        kb = KnowledgeBase(ctx, store, None, original)
        space = (await kb.default())["space_scope_id"]

        def request(name):
            return SimpleNamespace(body=KBCreate(title=name, idempotency_key=name, space_scope_id=space))

        # Existing deployments only have per-KB settings. A mismatch must not claim the deployment.
        await store.add_resource("legacy", "scope", "settings", {"embedding_profile": original.profile}, space)
        for model in (_FakeEmbedding("zh", 512), _FakeEmbedding("other", 384)):
            restarted = Store(storage, model.dimension)
            other = KnowledgeBase(ctx, restarted, None, model)
            with pytest.raises(ApiError, match="Embedding profile changed") as error:
                await other.kb_create(request("blocked"))
            assert error.value.status == 409
            ctx.scopes.create.assert_not_awaited()
            await restarted.engine.dispose()

        # Restoring the original model permits registration and pins subsequent writes.
        await kb.kb_create(request("restored"))
        ctx.scopes.create.assert_awaited_once()
        changed = _FakeEmbedding("zh", 512)
        other = KnowledgeBase(ctx, store, None, changed)
        with pytest.raises(ApiError, match="Embedding profile changed"):
            await other.kb_create(request("blocked-again"))
        ctx.scopes.create.assert_awaited_once()
        # An old worker may already have registered an incompatible library. Its own
        # settings match the changed worker, but publication must still fail before work.
        await store.add_resource("mixed", "scope", "settings", {"embedding_profile": changed.profile}, space)
        with pytest.raises(ApiError, match="Embedding profile changed"):
            await other.accept("mixed", "k1", b"hello", "new.md", "", "upload")
        with pytest.raises(ApiError, match="Embedding profile changed"):
            await other.generate(SimpleNamespace(scope_id="mixed", sources=[]), None)
        with pytest.raises(ApiError, match="Embedding profile changed"):
            await other.update_artifact(SimpleNamespace(scope_id="mixed"), None)
        assert changed.calls == 0
        await store.engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("dimension", [384, 512])
@pytest.mark.parametrize("pinned", [True, False])
def test_retrieval_rejects_incompatible_legacy_library_before_embedding(
    tmp_path: Path, dimension: int, pinned: bool
) -> None:
    async def scenario() -> None:
        storage = _FakeStorage(tmp_path / "mixed.db")
        ctx = _FakeCtx(storage)
        original = _FakeEmbedding("en", 384)
        store = Store(storage, original.dimension)
        await store.initialize()
        kb = KnowledgeBase(ctx, store, None, original)
        space = (await kb.default())["space_scope_id"]
        await store.add_resource("original", "scope", "settings", {"embedding_profile": original.profile}, space)
        # An upgrade read must validate existing registrations without pinning a model.
        await kb.retrieve(SimpleNamespace(scope_id="original", body=Retrieve(query="hello", mode="fts")))
        key = ("deployment", "deployment", "embedding-profile-v1")
        assert await store.resource(*key) is None
        if pinned:
            await kb.kb_create(SimpleNamespace(body=KBCreate(title="new", idempotency_key="new", space_scope_id=space)))

        changed = _FakeEmbedding("other", dimension)
        await store.add_resource("mixed", "scope", "settings", {"embedding_profile": changed.profile}, space)
        restarted = Store(storage, dimension)
        other = KnowledgeBase(ctx, restarted, None, changed)
        for mode in ("vector", "hybrid", "fts"):
            with pytest.raises(ApiError, match="Embedding profile changed") as error:
                await other.retrieve(SimpleNamespace(scope_id="mixed", body=Retrieve(query="hello", mode=mode)))
            assert error.value.status == 409
        with pytest.raises(ApiError, match="Embedding profile changed"):
            await other.search_artifacts(SimpleNamespace(scope_id="mixed", search={"query": "hello"}))
        assert changed.calls == 0
        pin = await store.resource(*key)
        if pinned:
            assert pin["value"]["embedding_profile"] == original.profile
        else:
            assert pin is None
        await restarted.engine.dispose()
        await store.engine.dispose()

    asyncio.run(scenario())


def test_concurrent_first_registrations_share_one_embedding_profile(tmp_path: Path) -> None:
    async def scenario() -> None:
        storage = _FakeStorage(tmp_path / "race.db")
        ctx = _FakeCtx(storage)
        stores = [Store(storage, dim) for dim in (384, 512)]
        await stores[0].initialize()
        libraries = [
            KnowledgeBase(ctx, store, None, _FakeEmbedding(str(store.dimension), store.dimension)) for store in stores
        ]
        space = (await libraries[0].default())["space_scope_id"]
        results = await asyncio.gather(
            *(
                kb.kb_create(SimpleNamespace(body=KBCreate(title=name, idempotency_key=name, space_scope_id=space)))
                for kb, name in zip(libraries, ("en", "zh"), strict=True)
            ),
            return_exceptions=True,
        )
        ctx.scopes.create.assert_awaited_once()
        assert sum(isinstance(result, ApiError) and result.status == 409 for result in results) == 1
        assert sum(isinstance(result, dict) for result in results) == 1
        for store in stores:
            await store.engine.dispose()

    asyncio.run(scenario())


def test_real_python_kb_plugin_dir_on_path() -> None:
    assert (
        str(Path(__file__).resolve().parents[2] / "plugins/knowledge-base") in sys.path
        or "pc_knowledge_base" in sys.modules
    )
