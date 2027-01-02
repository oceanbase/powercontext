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

"""Pinned local FastEmbed model catalog, input/vector checks, and profile mismatch invariants."""

from __future__ import annotations

import asyncio
import importlib.metadata
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import ContentError, parse
from pc_knowledge_base.embedding import DEFAULT_MODEL, SUPPORTED_MODELS, Embedding, _fit_input, resolve_model
from pc_knowledge_base.models import ImportFiles, KBCreate, Reprocess, Retrieve, RetryImport, identity
from pc_knowledge_base.service import KnowledgeBase, setup
from pc_knowledge_base.store import Store, chunks, doc_index, resources

from powercontext.builtin.plugins.storage import SQLitePluginStorage
from powercontext.plugins import ApiError, SearchRequest


def _tiny_tokenizer(max_length: int = 8):
    import tokenizers
    from tokenizers import models, pre_tokenizers

    vocab = {
        "[UNK]": 0,
        "alpha": 1,
        "beta": 2,
        "gamma": 3,
        "delta": 4,
        "doc": 5,
        "title": 6,
        "heading": 7,
        "body": 8,
    }
    tok = tokenizers.Tokenizer(models.WordLevel(vocab=vocab, unk_token="[UNK]"))  # noqa: S106
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.enable_truncation(max_length=max_length)
    return tok


def test_default_model_preserves_exact_existing_profile_identity(tmp_path, monkeypatch):
    pytest.importorskip("fastembed")
    expected_default_profile = identity(
        "fastembed-v1",
        "BAAI/bge-small-zh-v1.5",
        512,
        "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
        importlib.metadata.version("fastembed"),
        "passage_embed/query_embed;reject-overlong",
    )

    emb_unset = Embedding(None, tmp_path)
    emb_explicit = Embedding("BAAI/bge-small-zh-v1.5", tmp_path)
    assert emb_unset.model_name == DEFAULT_MODEL == "BAAI/bge-small-zh-v1.5"
    assert emb_unset.dimension == emb_explicit.dimension == 512
    assert emb_unset.repo == emb_explicit.repo == "Qdrant/bge-small-zh-v1.5"
    assert emb_unset.revision == emb_explicit.revision == "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59"
    assert emb_unset.profile == emb_explicit.profile == expected_default_profile

    emb_en = Embedding("BAAI/bge-small-en-v1.5", tmp_path)
    assert emb_en.model_name == "BAAI/bge-small-en-v1.5"
    assert emb_en.repo == "Qdrant/bge-small-en-v1.5-onnx-Q"
    assert emb_en.revision == "aa8f8b060edb00e03bfdd08813a2949946c8ba55"
    assert emb_en.dimension == 384
    assert emb_en.profile != emb_unset.profile

    async def check_setup():
        for env_val, expected_model, expected_dim, expected_profile in (
            (None, "BAAI/bge-small-zh-v1.5", 512, expected_default_profile),
            ("BAAI/bge-small-zh-v1.5", "BAAI/bge-small-zh-v1.5", 512, expected_default_profile),
            ("BAAI/bge-small-en-v1.5", "BAAI/bge-small-en-v1.5", 384, emb_en.profile),
        ):
            storage = SQLitePluginStorage(tmp_path / f"setup-{expected_dim}-{env_val or 'unset'}.db")
            try:
                monkeypatch.setenv("POWERCONTEXT_KB_DATA_DIR", str(tmp_path / "data"))
                if env_val is None:
                    monkeypatch.delenv("POWERCONTEXT_KB_MODEL", raising=False)
                else:
                    monkeypatch.setenv("POWERCONTEXT_KB_MODEL", env_val)
                kb = await setup(SimpleNamespace(storage=storage))
                assert kb.embedding.model_name == expected_model
                assert kb.embedding.dimension == expected_dim
                assert kb.store.dimension == expected_dim
                assert kb.embedding.profile == expected_profile
            finally:
                await storage.aclose()

    asyncio.run(check_setup())


@pytest.mark.parametrize(
    "bad_model",
    ["", "unknown/model", "BAAI/bge-large-en-v1.5", " BAAI/bge-small-en-v1.5 "],
)
def test_unknown_models_rejected_with_supported_list(tmp_path, monkeypatch, bad_model):
    with pytest.raises(ValueError) as exc_info:
        resolve_model(bad_model)
    message = str(exc_info.value)
    assert "BAAI/bge-small-zh-v1.5" in message
    assert "BAAI/bge-small-en-v1.5" in message

    with pytest.raises(ValueError, match=re.escape("BAAI/bge-small-en-v1.5")):
        Embedding(bad_model, tmp_path)

    async def check_setup_rejects():
        storage = SQLitePluginStorage(tmp_path / "bad.db")
        try:
            monkeypatch.setenv("POWERCONTEXT_KB_DATA_DIR", str(tmp_path / "data"))
            monkeypatch.setenv("POWERCONTEXT_KB_MODEL", bad_model)
            with pytest.raises(ValueError) as setup_err:
                await setup(SimpleNamespace(storage=storage))
            assert "BAAI/bge-small-zh-v1.5" in str(setup_err.value)
            assert "BAAI/bge-small-en-v1.5" in str(setup_err.value)
        finally:
            await storage.aclose()

    asyncio.run(check_setup_rejects())


def test_embedding_resolves_pinned_repo_files_and_validates_output_vectors(tmp_path, monkeypatch):
    pytest.importorskip("fastembed")
    import fastembed
    import huggingface_hub
    from fastembed.text.onnx_embedding import OnnxTextEmbedding

    class FakeOnnxModel(OnnxTextEmbedding):
        def __init__(self, tokenizer):
            self.tokenizer = tokenizer

    downloads: list[tuple[str, str, tuple[str, ...]]] = []
    calls: list[tuple[str, list[str]]] = []
    next_dim = [384]
    next_count_delta = [0]
    next_value = [1.0]

    def fake_snapshot_download(repo_id, *, revision, cache_dir, allow_patterns):
        downloads.append((repo_id, revision, tuple(allow_patterns)))
        target = Path(cache_dir) / f"models--{repo_id.replace('/', '--')}" / "snapshots" / revision
        target.mkdir(parents=True, exist_ok=True)
        for name in allow_patterns:
            (target / name).write_bytes(b"ok")
        return str(target)

    orig_text_embedding = fastembed.TextEmbedding

    class FakeTextEmbedding:
        def __init__(self, *, model_name, specific_model_path, threads):
            self.model_name = model_name
            self.specific_model_path = specific_model_path
            self.threads = threads
            self.model = FakeOnnxModel(_tiny_tokenizer(max_length=8))

        def query_embed(self, values):
            calls.append(("query", list(values)))
            count = len(values) + next_count_delta[0]
            return [np.full(next_dim[0], next_value[0], dtype=np.float32) for _ in range(count)]

        def passage_embed(self, values):
            calls.append(("passage", list(values)))
            count = len(values) + next_count_delta[0]
            return [np.full(next_dim[0], next_value[0], dtype=np.float32) for _ in range(count)]

        @staticmethod
        def list_supported_models():
            return orig_text_embedding.list_supported_models()

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)

    emb = Embedding("BAAI/bge-small-en-v1.5", tmp_path)
    # Empty calls must not trigger model download or inference; mismatched lengths fail fast.
    assert asyncio.run(emb.embed([], query=True)) == []
    assert asyncio.run(emb.embed_passages([], [])) == []
    with pytest.raises(ValueError, match="same length"):
        asyncio.run(emb.embed_passages([], ["extra"]))
    assert downloads == []

    monkeypatch.setattr(fastembed, "TextEmbedding", FakeTextEmbedding)
    try:
        q_vecs = asyncio.run(emb.embed(["alpha beta"], query=True))
        assert len(q_vecs) == 1 and len(q_vecs[0]) == 384
        p_vecs = asyncio.run(emb.embed_passages(["doc title\nalpha beta"], ["alpha beta"]))
        assert len(p_vecs) == 1 and len(p_vecs[0]) == 384
        assert downloads == [
            (
                "Qdrant/bge-small-en-v1.5-onnx-Q",
                "aa8f8b060edb00e03bfdd08813a2949946c8ba55",
                SUPPORTED_MODELS["BAAI/bge-small-en-v1.5"].files,
            )
        ]
        assert calls == [("query", ["alpha beta"]), ("passage", ["doc title\nalpha beta"])]

        # A second instance reuses the cached snapshot without downloading again.
        emb_cached = Embedding("BAAI/bge-small-en-v1.5", tmp_path)
        assert len(asyncio.run(emb_cached.embed(["gamma"], query=True))[0]) == 384
        assert len(downloads) == 1

        # Missing required file in snapshot fails cleanly.
        incomplete_dir = tmp_path / "incomplete"
        incomplete_dir.mkdir()

        def incomplete_download(repo_id, *, revision, cache_dir, allow_patterns):
            return str(incomplete_dir)

        monkeypatch.setattr(huggingface_hub, "snapshot_download", incomplete_download)
        emb_missing = Embedding("BAAI/bge-small-zh-v1.5", tmp_path / "other-cache")
        with pytest.raises(RuntimeError, match="Missing required files"):
            asyncio.run(emb_missing.embed(["alpha"], query=True))
        monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)

        # Actual vector dimension mismatch raises an actionable error.
        next_dim[0] = 512
        with pytest.raises(RuntimeError, match="expected 384, got 512"):
            asyncio.run(emb.embed(["alpha"], query=True))

        # Vector count mismatch raises an actionable error.
        next_dim[0] = 384
        next_count_delta[0] = -1
        with pytest.raises(RuntimeError, match="Embedding count mismatch"):
            asyncio.run(emb.embed(["alpha", "beta"], query=False))

        # Non-finite values (NaN / Inf) raise an actionable error.
        next_count_delta[0] = 0
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            next_value[0] = bad_val
            with pytest.raises(RuntimeError, match="non-finite"):
                asyncio.run(emb.embed(["alpha"], query=True))
    finally:
        monkeypatch.setattr(fastembed, "TextEmbedding", orig_text_embedding)


def test_fit_input_respects_token_limits_without_dropping_body_or_query():
    pytest.importorskip("tokenizers")
    tokenizer = _tiny_tokenizer(max_length=8)
    tokenizer.no_truncation()

    # Short query passes verbatim.
    assert _fit_input(tokenizer, 6, "alpha beta gamma", None) == "alpha beta gamma"

    # Overlong query raises rather than silently truncating.
    with pytest.raises(ContentError, match="token limit"):
        _fit_input(tokenizer, 4, "alpha beta gamma delta alpha", None)

    # Passage with long prefix + fitting body trims only the metadata prefix and keeps full body intact.
    body = "body alpha beta"
    value = "doc title heading doc title\n" + body
    fitted = _fit_input(tokenizer, 5, value, body)
    assert fitted.endswith(body)
    assert len(tokenizer.encode(fitted).ids) <= 5

    # Passage whose body alone exceeds the limit raises rather than silently dropping body text.
    with pytest.raises(ContentError, match="token limit"):
        _fit_input(tokenizer, 3, "doc\nalpha beta gamma delta", "alpha beta gamma delta")

    # Non-suffix or undelimited body cannot trick prefix trimming into altering body text.
    with pytest.raises(ContentError, match="token limit"):
        _fit_input(tokenizer, 3, "alpha beta gamma delta", "body")
    with pytest.raises(ContentError, match="token limit"):
        _fit_input(tokenizer, 3, "alpha beta gamma body", "body")


def test_store_rejects_wrong_dimension_vectors_on_write_and_query(tmp_path):
    async def scenario():
        storage = SQLitePluginStorage(tmp_path / "dims.db")
        store = Store(storage, 4)
        await store.initialize()
        try:
            block = {
                "chunk_id": "c1",
                "text": "backup verification checklist",
                "heading_path": [],
                "locator": {},
                "manually_modified": False,
            }
            with pytest.raises(ValueError, match="expected 4, got 2"):
                await store.prepare("s1", "d1", "r1", [block], [[1.0, 0.0]])
            for bad_val in (float("nan"), float("inf"), float("-inf")):
                with pytest.raises(ValueError, match="non-finite"):
                    await store.prepare("s1", "d1", "r1", [block], [[1.0, bad_val, 0.0, 0.0]])

            await store.prepare("s1", "d1", "r1", [block], [[1.0, 0.0, 0.0, 0.0]])
            with pytest.raises(ValueError, match="expected 4, got 2"):
                await store.candidates(["s1"], "backup", [1.0, 0.0], "vector", 5)
            with pytest.raises(ValueError, match="expected 4, got 2"):
                await store.candidates(["s1"], "backup", [1.0, 0.0], "hybrid", 5)
            for bad_val in (float("nan"), float("inf"), float("-inf")):
                with pytest.raises(ValueError, match="non-finite"):
                    await store.candidates(["s1"], "backup", [1.0, bad_val, 0.0, 0.0], "vector", 5)
                with pytest.raises(ValueError, match="non-finite"):
                    await store.candidates(["s1"], "backup", [1.0, bad_val, 0.0, 0.0], "hybrid", 5)
            fts_rows = await store.candidates(["s1"], "backup", [], "fts", 5)
            assert [r["document_id"] for r in fts_rows] == ["d1"]
        finally:
            await storage.aclose()

    asyncio.run(scenario())


def test_profile_matching_mismatch_and_restore_lifecycle(tmp_path):  # noqa: C901
    """Cover AC 3, AC 4, AC 5: matching profile, same-dim mismatch, diff-dim mismatch, and restore."""

    class FakeArtifact:
        def __init__(self, doc_id, rev, state, content):
            self.ref = SimpleNamespace(
                artifact_id=doc_id,
                revision=rev,
                model_dump=lambda mode="json": {"artifact_id": doc_id, "revision": rev},
            )
            self.lifecycle_state = state
            self.content = content
            self.lineage = SimpleNamespace(sources=[])

    class FakeReads:
        def __init__(self, store_map):
            self._map = store_map

        async def get(self, doc_id, revision=None):
            entry = self._map.get(doc_id)
            if entry is None:
                return None
            return entry.get(revision) if revision is not None else entry[max(entry)]

        async def list(self, *, states, cursor, limit):
            docs = [versions[max(versions)] for versions in self._map.values()]
            return SimpleNamespace(items=docs, next_cursor=None)

    class FakeCtx:
        def __init__(self, artifacts):
            self._artifacts = artifacts
            self.caller = SimpleNamespace(principal_id="service:admin")
            self.created_scopes: list[str] = []
            self.scopes = SimpleNamespace(create=self._create_scope)
            self.sources = SimpleNamespace(submit=AsyncMock())

        async def _create_scope(self, *, title, summary, idempotency_key):
            scope_id = f"scope-{len(self.created_scopes) + 1}"
            self.created_scopes.append(scope_id)
            return SimpleNamespace(scope_id=scope_id)

        async def allowed(self, *_args, **_kwargs):
            return True

        async def require(self, *_args, **_kwargs):
            return None

        def reads(self, scope):
            return FakeReads(self._artifacts.get(scope, {}))

    class ControlledEmbedding:
        def __init__(self, profile: str, dimension: int, *, fail_if_called: bool = False):
            self.profile = profile
            self.dimension = dimension
            self.fail_if_called = fail_if_called
            self.calls: list[tuple[bool, list[str]]] = []

        def _vec(self, text: str) -> list[float]:
            lower = text.lower()
            v = [0.0] * self.dimension
            v[0] = 1.0 if ("backup" in lower or "snapshot" in lower) else 0.1
            v[1] = 1.0 if ("tls" in lower or "certificate" in lower) else 0.1
            return v

        async def embed(self, values, query=False):
            if self.fail_if_called:
                pytest.fail("Embedding must not be called")
            self.calls.append((query, list(values)))
            return [self._vec(val) for val in values]

        async def embed_passages(self, values, bodies):
            return await self.embed(values, query=False)

    async def snapshot_db(store: Store):
        async with store.engine.connect() as c:
            return (
                [dict(r) for r in (await c.execute(select(chunks).order_by(chunks.c.row_id))).mappings()],
                [dict(r) for r in (await c.execute(select(doc_index).order_by(doc_index.c.result_id))).mappings()],
                [dict(r) for r in (await c.execute(select(resources).order_by(resources.c.resource_key))).mappings()],
            )

    async def scenario():
        db_path = tmp_path / "plugin.db"
        artifacts: dict[str, dict[str, dict[int, FakeArtifact]]] = {}
        ctx = FakeCtx(artifacts)

        # 1. Fresh storage with original profile (dim=4, profile="profile-a").
        storage = SQLitePluginStorage(db_path)
        store = Store(storage, 4)
        await store.initialize()
        emb_a = ControlledEmbedding("profile-a", 4)
        kb = KnowledgeBase(ctx, store, None, emb_a)
        default_space = (await kb.default())["space_scope_id"]
        created = await kb.kb_create(
            SimpleNamespace(body=KBCreate(space_scope_id=default_space, title="Primary", idempotency_key="kb-1"))
        )
        scope = created["scope_id"]

        for doc_id, rel_path, body in (
            ("doc-backup", "runbooks/backup.md", "# Backup Runbook\n\nVerify snapshot checksum before restart."),
            ("doc-tls", "security/tls.md", "# TLS Rotation\n\nRenew the server certificate before expiry."),
        ):
            blocks = parse(body.encode(), rel_path, {"max_chars": 360, "overlap": 40})
            manifest = await kb.prepare(
                scope,
                doc_id,
                {
                    "relative_path": rel_path,
                    "collection_id": "col-1",
                    "original_source": {"source_type": "knowledge-base-file", "source_id": f"src-{doc_id}"},
                },
                blocks,
            )
            artifacts.setdefault(scope, {}).setdefault(doc_id, {})[1] = FakeArtifact(doc_id, 1, "active", manifest)

        baseline_state = await snapshot_db(store)
        await storage.aclose()

        # 2. Restart with MATCHING profile: vector & hybrid work; FTS makes 0 embedding calls.
        storage = SQLitePluginStorage(db_path)
        store = Store(storage, 4)
        await store.initialize()
        emb_no_call = ControlledEmbedding("profile-a", 4, fail_if_called=True)
        kb_fts = KnowledgeBase(ctx, store, None, emb_no_call)
        fts_resp = await kb_fts.retrieve(
            SimpleNamespace(scope_id=scope, body=Retrieve(query="certificate expiry", mode="fts", limit=5))
        )
        assert fts_resp["hits"][0]["document"]["artifact_id"] == "doc-tls"
        assert fts_resp["hits"][0]["source"]["source_id"] == "src-doc-tls"
        assert emb_no_call.calls == []

        emb_match = ControlledEmbedding("profile-a", 4)
        kb_match = KnowledgeBase(ctx, store, None, emb_match)
        for mode in ("vector", "hybrid"):
            resp = await kb_match.retrieve(
                SimpleNamespace(scope_id=scope, body=Retrieve(query="snapshot backup", mode=mode, limit=5))
            )
            assert resp["hits"][0]["document"]["artifact_id"] == "doc-backup"
            assert resp["hits"][0]["source"]["source_id"] == "src-doc-backup"
        await storage.aclose()

        # 3 & 4. Controlled fixtures: (a) SAME dimension, different profile; (b) DIFFERENT dimension, different profile.
        for mismatched_profile, mismatched_dim in (("profile-b-same-dim", 4), ("profile-c-diff-dim", 6)):
            storage = SQLitePluginStorage(db_path)
            store = Store(storage, mismatched_dim)
            await store.initialize()
            emb_bad = ControlledEmbedding(mismatched_profile, mismatched_dim, fail_if_called=True)
            kb_bad = KnowledgeBase(ctx, store, None, emb_bad)

            # All retrieval modes (vector, hybrid, AND fts) fail closed before calling the embedder.
            for mode in ("vector", "hybrid", "fts"):
                with pytest.raises(ApiError) as err:
                    await kb_bad.retrieve(
                        SimpleNamespace(scope_id=scope, body=Retrieve(query="backup", mode=mode, limit=5))
                    )
                assert err.value.status == 409
                assert "Embedding profile changed" in err.value.message
                with pytest.raises(ApiError) as err_space:
                    await kb_bad.retrieve(
                        SimpleNamespace(
                            scope_id=None,
                            body=Retrieve(space_scope_id=default_space, query="backup", mode=mode, limit=5),
                        )
                    )
                assert err_space.value.status == 409

            # Generic search_artifacts fails closed.
            with pytest.raises(ApiError) as search_err:
                await kb_bad.search_artifacts(SearchRequest(scope_id=scope, search={"query": "backup", "mode": "fts"}))
            assert search_err.value.status == 409

            # New uploads/accept, directory imports, reprocess (including replay), and retry_import fail closed.
            with pytest.raises(ApiError) as accept_err:
                await kb_bad.accept(scope, "k-new", b"# New", "new.md", "col-1", "browser_upload")
            assert accept_err.value.status == 409

            with pytest.raises(ApiError) as imports_err:
                await kb_bad.imports(
                    SimpleNamespace(
                        scope_id=scope,
                        body=ImportFiles(
                            root=str(tmp_path / "missing-root"),
                            paths=["missing.md"],
                            idempotency_key="import-mismatch",
                        ),
                    )
                )
            assert imports_err.value.status == 409

            with pytest.raises(ApiError) as reprocess_err:
                await kb_bad.reprocess(
                    SimpleNamespace(
                        scope_id=scope,
                        path_params={"document_id": "doc-backup"},
                        body=Reprocess(idempotency_key="reprocess-mismatch"),
                    )
                )
            assert reprocess_err.value.status == 409

            with pytest.raises(ApiError) as retry_err:
                await kb_bad.retry_import(
                    SimpleNamespace(
                        scope_id=scope,
                        path_params={"request_id": "req-1"},
                        body=RetryImport(idempotency_key="retry-mismatch"),
                    )
                )
            assert retry_err.value.status == 409

            # Creating another KB in the same deployment fails closed without creating a core Scope.
            scopes_before = len(ctx.created_scopes)
            with pytest.raises(ApiError) as create_err:
                await kb_bad.kb_create(
                    SimpleNamespace(
                        body=KBCreate(space_scope_id=default_space, title="Second", idempotency_key=mismatched_profile)
                    )
                )
            assert create_err.value.status == 409
            assert len(ctx.created_scopes) == scopes_before

            # Background generate & synchronous update_artifact fail closed without publishing.
            class GuardWriter:
                async def get(self, doc_id, *, revision=None):
                    return await ctx.reads(scope).get(doc_id, revision=revision)

                @asynccontextmanager
                async def transaction(self):
                    pytest.fail("transaction must not be entered on mismatched profile")
                    yield self  # pragma: no cover

            with pytest.raises(ApiError) as gen_err:
                await kb_bad.generate(SimpleNamespace(scope_id=scope, sources=[]), GuardWriter())
            assert gen_err.value.status == 409

            with pytest.raises(ApiError) as upd_err:
                await kb_bad.update_artifact(
                    SimpleNamespace(scope_id=scope, artifact_id="doc-backup", expected_revision=1, content={}),
                    GuardWriter(),
                )
            assert upd_err.value.status == 409

            # Embedding reuse is blocked even when dimensions match.
            prior_result = artifacts[scope]["doc-backup"][1].content["result_id"]
            assert (
                await store.cached_vectors(scope, "doc-backup", prior_result, embedding_profile=mismatched_profile)
                == {}
            )
            assert emb_bad.calls == []
            # Stored data and schema rows remain completely unaltered.
            assert await snapshot_db(store) == baseline_state
            await storage.aclose()

        # 5. Restoring original configuration makes the original populated index usable again unaltered.
        storage = SQLitePluginStorage(db_path)
        store = Store(storage, 4)
        await store.initialize()
        assert await snapshot_db(store) == baseline_state
        emb_restored = ControlledEmbedding("profile-a", 4)
        kb_restored = KnowledgeBase(ctx, store, None, emb_restored)
        for mode in ("vector", "hybrid", "fts"):
            resp = await kb_restored.retrieve(
                SimpleNamespace(scope_id=scope, body=Retrieve(query="certificate renewal", mode=mode, limit=5))
            )
            assert resp["hits"][0]["document"]["artifact_id"] == "doc-tls"
            assert resp["hits"][0]["source"]["source_id"] == "src-doc-tls"
        # Creating a second KB with the restored matching profile succeeds.
        second_kb = await kb_restored.kb_create(
            SimpleNamespace(body=KBCreate(space_scope_id=default_space, title="Secondary", idempotency_key="kb-2"))
        )
        assert second_kb["scope_id"] != scope
        await storage.aclose()

    asyncio.run(scenario())


def test_embedding_fastembed_catalog_mismatch_fails_fast(tmp_path, monkeypatch):
    pytest.importorskip("fastembed")
    import fastembed

    orig = fastembed.TextEmbedding.list_supported_models
    bad_models = [{**m, "dim": 999} if m["model"] == "BAAI/bge-small-en-v1.5" else m for m in orig()]
    monkeypatch.setattr(fastembed.TextEmbedding, "list_supported_models", staticmethod(lambda: bad_models))
    with pytest.raises(RuntimeError, match="does not match pinned dimension 384"):
        Embedding("BAAI/bge-small-en-v1.5", tmp_path)
