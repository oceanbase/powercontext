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

"""Pinned local embedding model selection and one embedding profile per plugin storage.

Profile-conflict scenarios use simulated embeddings (``FixtureEmbedding``) with the profile and
dimension contract of a pinned model. Tests that run real inference are opt-in through
``POWERCONTEXT_TEST_KB_MODELS``.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import ContentError, parse
from pc_knowledge_base.embedding import DEFAULT_MODEL, PINNED_MODELS, Embedding
from pc_knowledge_base.models import KBCreate, Retrieve, identity
from pc_knowledge_base.service import KnowledgeBase, setup
from pc_knowledge_base.store import Store, chunks, doc_index, resources

from powercontext.builtin.plugins.storage import SQLitePluginStorage
from powercontext.plugins import ApiError

ENGLISH_MODEL = "BAAI/bge-small-en-v1.5"


def _previous_release_profile():
    """The default profile identity that published documents and settings already store."""
    return identity(
        "fastembed-v1",
        "BAAI/bge-small-zh-v1.5",
        512,
        "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
        importlib.metadata.version("fastembed"),
        "passage_embed/query_embed;reject-overlong",
    )


@pytest.mark.parametrize("configured", [None, "", DEFAULT_MODEL])
def test_unset_or_explicit_default_keeps_the_existing_profile_identity(tmp_path, configured):
    pytest.importorskip("fastembed")
    embedding = Embedding(configured, str(tmp_path))
    assert (embedding.model_name, embedding.dimension) == (DEFAULT_MODEL, 512)
    assert embedding.profile == _previous_release_profile()


def test_additional_model_resolves_one_pinned_profile(tmp_path):
    pytest.importorskip("fastembed")
    embedding = Embedding(ENGLISH_MODEL, str(tmp_path))
    pin = PINNED_MODELS[ENGLISH_MODEL]
    assert (pin.repository, pin.revision) == (
        "Qdrant/bge-small-en-v1.5-onnx-Q",
        "aa8f8b060edb00e03bfdd08813a2949946c8ba55",
    )
    assert pin.weights in pin.files
    assert embedding.dimension == 384
    assert embedding.profile not in {_previous_release_profile(), Embedding(DEFAULT_MODEL, str(tmp_path)).profile}


def test_unknown_model_fails_plugin_setup_with_the_supported_values(tmp_path, monkeypatch):
    monkeypatch.setenv("POWERCONTEXT_KB_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("POWERCONTEXT_KB_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
    # Setup stops before it opens storage, so this context has none.
    with pytest.raises(ValueError, match="POWERCONTEXT_KB_MODEL") as error:
        asyncio.run(setup(SimpleNamespace()))
    message = str(error.value)
    assert "sentence-transformers/all-MiniLM-L6-v2" in message
    assert all(model in message for model in PINNED_MODELS)


def test_a_cached_model_file_with_another_digest_is_never_loaded(tmp_path, monkeypatch):
    pytest.importorskip("fastembed")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    pin = PINNED_MODELS[ENGLISH_MODEL]
    snapshot = tmp_path / ("models--" + pin.repository.replace("/", "--")) / "snapshots" / pin.revision
    snapshot.mkdir(parents=True)
    for name in pin.files:
        (snapshot / name).write_text("{}")
    embedding = Embedding(ENGLISH_MODEL, str(tmp_path))
    with pytest.raises(RuntimeError, match="does not match its pinned SHA-256"):
        asyncio.run(embedding.embed(["restart procedure"], query=True))
    assert all((snapshot / name).read_text() == "{}" for name in pin.files)


@pytest.mark.skipif(not os.environ.get("POWERCONTEXT_TEST_KB_MODELS"), reason="requires downloaded local models")
@pytest.mark.parametrize("model", list(PINNED_MODELS))
def test_real_model_input_rules_dimension_and_token_limit(model):
    pytest.importorskip("fastembed")
    embedding = Embedding(model, str(Path(os.environ["POWERCONTEXT_TEST_KB_MODELS"]) / "models"))

    async def scenario():
        text_value = "Rotate TLS certificates before the expiry window closes."
        (passage,) = await embedding.embed([text_value])
        (query_vector,) = await embedding.embed([text_value], query=True)
        assert len(passage) == len(query_vector) == embedding.dimension
        # Documents and queries share one unprefixed input rule.
        assert passage == pytest.approx(query_vector, abs=1e-5)
        assert sum(value * value for value in passage) == pytest.approx(1.0, abs=1e-3)
        long_text = " ".join(["certificate"] * 600)
        with pytest.raises(ContentError, match="token limit"):
            await embedding.embed([long_text], query=True)
        with pytest.raises(ContentError, match="token limit"):
            await embedding.embed_passages([long_text], [long_text])
        # Only the synthetic heading prefix may shrink; the chunk body is always embedded in full.
        body = "The archive command copies each WAL segment."
        clipped = await embedding.embed_passages([" ".join(["manual"] * 600) + "\n" + body], [body])
        assert len(clipped[0]) == embedding.dimension

    asyncio.run(scenario())


class FixtureEmbedding:
    """Simulated vectors that follow a pinned model's profile and dimension contract."""

    def __init__(self, profile, dimension):
        self.profile, self.dimension = profile, dimension
        self.description = f"{profile} ({dimension} dimensions)"
        self.calls = 0

    async def embed(self, values, query=False):
        self.calls += len(values)
        vectors = []
        for value in values:
            vector = [0.1] * self.dimension
            vector[0 if "backup" in value.lower() else 1] = 1.0
            vectors.append(vector)
        return vectors


ZH = ("zh-profile", 2)
EN = ("en-profile", 3)
SAME_DIMENSION = ("other-profile", 2)


class _Artifact:
    def __init__(self, document, revision, content):
        self.ref = SimpleNamespace(
            artifact_id=document,
            revision=revision,
            model_dump=lambda mode="json": {"artifact_id": document, "revision": revision},
        )
        self.content, self.lifecycle_state = content, "active"


class _Host:
    """The plugin host surface these operations use; Artifact heads live in memory across restarts."""

    caller = SimpleNamespace(principal_id="user:admin")

    def __init__(self):
        self.heads: dict[str, dict[str, _Artifact]] = {}
        self.scopes = SimpleNamespace(create=self._create_scope)

    async def require(self, permission, scope=None, **kwargs):
        return None

    async def allowed(self, permission, scope=None, **kwargs):
        return True

    async def _create_scope(self, *, title, summary, idempotency_key):
        return SimpleNamespace(scope_id="scope-" + idempotency_key[:12])

    def reads(self, scope):
        heads = self.heads.setdefault(scope, {})

        class Reads:
            async def get(self, document, revision=None):
                return heads.get(document)

        return Reads()


@asynccontextmanager
async def plugin(path, host, configured):
    """Start the plugin on one storage file with one configured embedding."""
    storage = SQLitePluginStorage(path)
    embedding = FixtureEmbedding(*configured)
    store = Store(storage, embedding.dimension)
    try:
        await store.initialize()
        yield KnowledgeBase(host, store, None, embedding), store, embedding
    finally:
        await storage.aclose()


async def create(kb, key):
    space = (await kb.default())["space_scope_id"]
    body = KBCreate(title=key, space_scope_id=space, idempotency_key=key)
    return (await kb.kb_create(SimpleNamespace(body=body)))["scope_id"]


async def index(kb, host, scope, document, path, body):
    manifest = await kb.prepare(
        scope,
        document,
        {"relative_path": path, "collection_id": "manuals", "original_source": {"source_id": path}},
        parse(body.encode(), path, {"max_chars": 360, "overlap": 40}),
    )
    host.heads.setdefault(scope, {})[document] = _Artifact(document, 1, manifest)


async def search(kb, scope, query, mode):
    result = await kb.retrieve(SimpleNamespace(scope_id=scope, body=Retrieve(query=query, mode=mode)))
    return [(hit["document"]["artifact_id"], hit["relative_path"]) for hit in result["hits"]]


async def dump(store):
    async with store.engine.connect() as connection:
        return [
            sorted((dict(row) for row in (await connection.execute(select(table))).mappings()), key=repr)
            for table in (chunks, doc_index, resources)
        ]


async def rejected(call):
    with pytest.raises(ApiError) as error:
        await call
    assert error.value.status == 409
    return error.value.message


@pytest.mark.parametrize("mismatch", [SAME_DIMENSION, EN], ids=["same-dimension", "dimension-mismatch"])
def test_a_different_profile_is_rejected_and_restoring_the_original_reuses_the_index(tmp_path, mismatch):
    database, host = tmp_path / "kb.db", _Host()

    async def scenario():
        async with plugin(database, host, ZH) as (kb, store, _):
            scope = await create(kb, "operations")
            await index(kb, host, scope, "backup", "backup.md", "# Backup\n\nVerify the backup timestamp.")
            await index(kb, host, scope, "failover", "failover.md", "# Failover\n\nPromote the standby replica.")
            populated = await dump(store)

        # Matching profile after a restart: every mode works without rebuilding, and full-text search embeds nothing.
        async with plugin(database, host, ZH) as (kb, store, embedding):
            assert await search(kb, scope, "backup timestamp", "fts") == [("backup", "backup.md")]
            assert embedding.calls == 0
            for mode in ("vector", "hybrid"):
                assert (await search(kb, scope, "backup", mode))[0] == ("backup", "backup.md")
            assert await dump(store) == populated

        async with plugin(database, host, mismatch) as (kb, store, embedding):
            for mode in ("fts", "vector", "hybrid"):
                message = await rejected(search(kb, scope, "backup", mode))
                assert "Embedding profile changed" in message and "POWERCONTEXT_KB_MODEL" in message
            all_spaces = SimpleNamespace(scope_id=None, body=Retrieve(query="backup", mode="vector"))
            await rejected(kb.retrieve(all_spaces))
            # Uploads, reprocessing and Worker publication all pass the same settings check first.
            await rejected(kb.settings_get(SimpleNamespace(scope_id=scope)))
            await rejected(kb.generate(SimpleNamespace(scope_id=scope, sources=[]), writer=None))
            # A separate knowledge base would still share the chunk and vector tables.
            message = await rejected(create(kb, "english-manuals"))
            assert "zh-profile (2 dimensions)" in message
            assert embedding.calls == 0
            assert await dump(store) == populated

        async with plugin(database, host, ZH) as (kb, store, _):
            assert await search(kb, scope, "failover replica", "fts") == [("failover", "failover.md")]
            assert (await search(kb, scope, "failover", "vector"))[0] == ("failover", "failover.md")
            assert await dump(store) == populated

    asyncio.run(scenario())


def test_fresh_storage_with_another_model_serves_its_own_profile(tmp_path):
    host = _Host()

    async def scenario():
        async with plugin(tmp_path / "fresh.db", host, EN) as (kb, _, _):
            scope = await create(kb, "english")
            await index(kb, host, scope, "backup", "manuals/backup.md", "# Backup\n\nCheck the backup timestamp.")
            await index(kb, host, scope, "failover", "manuals/failover.md", "# Failover\n\nPromote the replica.")
        async with plugin(tmp_path / "fresh.db", host, EN) as (kb, _, embedding):
            assert await search(kb, scope, "replica", "fts") == [("failover", "manuals/failover.md")]
            assert embedding.calls == 0
            assert (await search(kb, scope, "backup", "hybrid"))[0] == ("backup", "manuals/backup.md")
            assert await create(kb, "more-english") != scope
        async with plugin(tmp_path / "fresh.db", host, ZH) as (kb, _, _):
            assert "en-profile (3 dimensions)" in await rejected(create(kb, "chinese"))

    asyncio.run(scenario())


@pytest.mark.parametrize("stored", [ZH, SAME_DIMENSION], ids=["same-profile", "other-profile"])
def test_storage_from_an_earlier_release_is_pinned_by_its_knowledge_bases(tmp_path, stored):
    host = _Host()

    async def scenario():
        async with plugin(tmp_path / "kb.db", host, ZH) as (kb, store, _):
            # Earlier releases recorded the profile only in each knowledge base's settings.
            space = (await kb.default())["space_scope_id"]
            await store.add_resource("legacy", "scope", "settings", {"embedding_profile": stored[0]}, space)
            if stored == ZH:
                assert await create(kb, "second") != "legacy"
                assert "zh-profile" in await rejected(_reopened_create(tmp_path, host, SAME_DIMENSION))
            else:
                assert "Existing knowledge bases" in await rejected(create(kb, "second"))
                assert await store.resource("deployment", "deployment", "embedding") is None

    asyncio.run(scenario())


async def _reopened_create(tmp_path, host, configured):
    async with plugin(tmp_path / "kb.db", host, configured) as (kb, _, _):
        await create(kb, "third")


@pytest.mark.skipif(not os.environ.get("POWERCONTEXT_TEST_KB_SQL"), reason="requires dedicated native SQL backend")
def test_native_vector_column_is_never_changed_for_another_dimension(tmp_path):
    from powercontext.builtin.persistence.oceanbase.profile import OceanBaseConfig
    from powercontext.builtin.persistence.seekdb.profile import SeekDBConfig, SeekDBProfile
    from powercontext.builtin.plugins.storage import open_plugin_resources

    config = json.loads(os.environ["POWERCONTEXT_TEST_KB_SQL"])
    database = (
        OceanBaseConfig.model_validate(config) if config["kind"] == "oceanbase" else SeekDBConfig.model_validate(config)
    )
    column_type = text(
        "SELECT COLUMN_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = 'kb_search' AND COLUMN_NAME = 'embedding'"
    )

    async def scenario():
        async with AsyncExitStack() as stack:
            options = None
            if isinstance(database, SeekDBConfig):
                options = (await stack.enter_async_context(SeekDBProfile.open(database, tables=()))).connection_options
            storage, _ = await open_plugin_resources(
                database,
                str(tmp_path),
                "kb-model-" + identity(str(tmp_path))[:12],
                None,
                stack,
                connection_options=options,
            )
            host = _Host()

            async def started(configured):
                embedding = FixtureEmbedding(*configured)
                store = Store(storage, embedding.dimension)
                await store.initialize()
                return KnowledgeBase(host, store, None, embedding), store

            # Storage initialized by one model but never given a knowledge base.
            _, store = await started(ZH)
            async with store.engine.connect() as connection:
                assert (await connection.scalar(column_type)).upper() == "VECTOR(2)"
            kb, store = await started(EN)
            assert store.vector_column_dimension == 2
            assert "holds 2-dimensional vectors" in await rejected(create(kb, "english"))
            async with store.engine.connect() as connection:
                assert (await connection.scalar(column_type)).upper() == "VECTOR(2)"
            kb, _ = await started(ZH)
            scope = await create(kb, "chinese")
            await index(kb, host, scope, "backup", "backup.md", "# Backup\n\nVerify the backup timestamp.")
            assert (await search(kb, scope, "backup", "hybrid"))[0] == ("backup", "backup.md")

    asyncio.run(scenario())
