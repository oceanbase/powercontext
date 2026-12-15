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

from __future__ import annotations

import asyncio
import json

import httpx2
import pytest
from openai import AsyncOpenAI
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr, ValidationError
from pydantic_ai import Embedder
from pydantic_ai.embeddings import TestEmbeddingModel
from pydantic_ai.embeddings.instrumented import InstrumentedEmbeddingModel
from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel
from pydantic_ai.models.instrumented import InstrumentationSettings
from pydantic_ai.providers import Provider
from pydantic_ai.providers.openai import OpenAIProvider

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.inference.errors import InferencePrivacyError, InferenceUnavailableError
from powercontext.builtin.inference.privacy import InferenceProtectionConfig, UpstreamProfile
from powercontext.builtin.inference.protected_transport import ProtectedAsyncTransport
from powercontext.builtin.inference.pydantic_ai import PydanticAIEmbeddingModel
from powercontext.builtin.inference.usage import UsageReportingEmbeddingModel, bind_usage_reporter
from powercontext.builtin.runtime.composition import _backfill_embedding_model
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.vector_backfill_config import resolve_vector_backfill_config
from powercontext.builtin.statistics import ModelUsagePurpose
from powercontext.server.settings import ServerSettings


@pytest.mark.parametrize(
    ("kind", "commit_max_vectors", "write_pause_ms"),
    [
        ("sqlite", 5, 30),
        ("seekdb", 20, 10),
        ("oceanbase", 20, 10),
    ],
)
def test_automatic_backfill_limits_are_independent_of_online_batching(kind, commit_max_vectors, write_pause_ms):
    runtime = RuntimeConfig()
    assert all(value is None for key, value in runtime.model_dump().items() if key.startswith("vector_backfill_"))
    small_online = resolve_vector_backfill_config(kind, runtime, InferenceConfig(embedding_batch_size=1))
    large_online = resolve_vector_backfill_config(kind, runtime, InferenceConfig(embedding_batch_size=100))
    assert small_online == large_online
    assert small_online.model_dump() == {
        "concurrency": 1,
        "requests_per_second": 1.0,
        "batch_size": 20,
        "request_max_items": 10,
        "request_max_tokens": 8192,
        "commit_max_vectors": commit_max_vectors,
        "write_pause_ms": write_pause_ms,
    }


def test_explicit_settings_override_backend_defaults_independently():
    runtime = RuntimeConfig(
        vector_backfill_concurrency=4,
        vector_backfill_requests_per_second=2.5,
        vector_backfill_batch_size=17,
        vector_backfill_request_max_items=7,
        vector_backfill_request_max_tokens=1000,
        vector_backfill_commit_max_vectors=3,
        vector_backfill_write_pause_ms=0,
    )
    config = BuiltinConfig(runtime=runtime, inference=InferenceConfig(embedding_batch_size=1))
    resolved = resolve_vector_backfill_config("sqlite", config.runtime, config.inference)
    assert resolved.model_dump() == {
        "concurrency": 4,
        "requests_per_second": 2.5,
        "batch_size": 17,
        "request_max_items": 7,
        "request_max_tokens": 1000,
        "commit_max_vectors": 3,
        "write_pause_ms": 0,
    }
    automatic = resolve_vector_backfill_config("sqlite", RuntimeConfig(), InferenceConfig())
    assert automatic.write_pause_ms > 0
    assert automatic.concurrency == 1


@pytest.mark.parametrize("kind", ["sqlite", "seekdb", "oceanbase"])
def test_model_token_budget_caps_automatic_tokens_without_changing_item_count(kind):
    inference = InferenceConfig(embedding_batch_size=3, embedding_input_tokens_per_batch_limit=200)
    resolved = resolve_vector_backfill_config(kind, RuntimeConfig(vector_backfill_batch_size=41), inference)
    assert resolved.request_max_items == 10
    assert resolved.request_max_tokens == 200
    assert resolved.batch_size == 41
    explicit = resolve_vector_backfill_config(
        kind,
        RuntimeConfig(vector_backfill_request_max_items=2, vector_backfill_request_max_tokens=100),
        inference,
    )
    assert explicit.request_max_items == 2
    assert explicit.request_max_tokens == 100


def test_explicit_token_limit_over_model_capacity_rejects_configuration():
    with pytest.raises(
        ValidationError, match="vector_backfill_request_max_tokens exceeds embedding_input_tokens_per_batch_limit"
    ):
        BuiltinConfig(
            runtime=RuntimeConfig(vector_backfill_request_max_tokens=201),
            inference=InferenceConfig(embedding_input_tokens_per_batch_limit=200),
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("vector_backfill_concurrency", 0),
        ("vector_backfill_concurrency", 33),
        ("vector_backfill_requests_per_second", 0),
        ("vector_backfill_requests_per_second", float("inf")),
        ("vector_backfill_requests_per_second", float("nan")),
        ("vector_backfill_batch_size", 0),
        ("vector_backfill_batch_size", 1001),
        ("vector_backfill_request_max_items", 0),
        ("vector_backfill_request_max_items", 1025),
        ("vector_backfill_request_max_tokens", 0),
        ("vector_backfill_commit_max_vectors", 0),
        ("vector_backfill_commit_max_vectors", 1001),
        ("vector_backfill_write_pause_ms", -1),
        ("vector_backfill_write_pause_ms", 10001),
        ("vector_backfill_concurrency", True),
        ("vector_backfill_write_pause_ms", False),
        ("vector_backfill_requests_per_second", True),
    ],
)
def test_invalid_backfill_controls_are_rejected(field, value):
    with pytest.raises(ValidationError):
        RuntimeConfig.model_validate({field: value})


def test_server_env_overrides_preserve_automatic_controls(monkeypatch):
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_COMMIT_MAX_VECTORS", "7")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_WRITE_PAUSE_MS", "0")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_CONCURRENCY", "2")
    settings = ServerSettings()
    resolved = resolve_vector_backfill_config(settings.database.kind, settings.runtime, settings.inference)
    assert resolved.commit_max_vectors == 7
    assert resolved.write_pause_ms == 0
    assert resolved.concurrency == 2
    assert settings.runtime.vector_backfill_request_max_items is None


def _embedding_transport(requests):
    def handler(request):
        inputs = json.loads(request.content)["input"]
        requests.append(inputs)
        return httpx2.Response(
            200,
            json={
                "data": [
                    {"index": index, "embedding": [1.0, 0.0], "object": "embedding"} for index in range(len(inputs))
                ],
                "object": "list",
                "model": "test-model",
                "usage": {"prompt_tokens": len(inputs), "total_tokens": len(inputs)},
            },
        )

    return httpx2.MockTransport(handler)


@pytest.mark.parametrize("instrumentation_mode", ["none", "embedder", "wrapped_model"])
def test_backfill_adapter_does_not_split_requests_or_change_online_batching(instrumentation_mode):
    requests = []
    reports = []
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider(shutdown_on_exit=False)
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrumentation = InstrumentationSettings(
        tracer_provider=tracer_provider,
        include_content=False,
        include_binary_content=False,
        include_model_request_parameters=False,
    )

    async def report(purpose, operation, usage):
        reports.append((purpose, usage.requests))

    async def scenario():
        async with httpx2.AsyncClient(transport=_embedding_transport(requests)) as http_client:
            sdk = AsyncOpenAI(api_key="test-key", http_client=http_client, max_retries=2)
            model = OpenAIEmbeddingModel("test-model", provider=OpenAIProvider(openai_client=sdk))
            embedder = (
                Embedder(InstrumentedEmbeddingModel(model, instrumentation), instrument=False)
                if instrumentation_mode == "wrapped_model"
                else Embedder(model, instrument=instrumentation if instrumentation_mode == "embedder" else False)
            )
            online = UsageReportingEmbeddingModel(
                PydanticAIEmbeddingModel(
                    embedder=embedder,
                    profile=EmbeddingProfile(profile_id="test-profile", model="test-model", dimension=2),
                    batch_size=2,
                )
            )
            backfill = _backfill_embedding_model(online, 5)
            texts = tuple(f"item {number}" for number in range(5))
            with bind_usage_reporter(report, embedding_purpose=ModelUsagePurpose.MEMORY_INDEXING):
                assert len((await backfill.embed(texts)).vectors) == 5
                assert requests == [list(texts)]
                spans = exporter.get_finished_spans()
                if instrumentation_mode != "none":
                    assert any(span.name.startswith("embeddings ") for span in spans)
                    assert all(text not in str(span.attributes) for span in spans for text in texts)
                requests.clear()
                assert len((await online.embed(texts)).vectors) == 5
                assert requests == [list(texts[:2]), list(texts[2:4]), list(texts[4:])]
            assert sdk.max_retries == 2

    try:
        asyncio.run(scenario())
    finally:
        tracer_provider.shutdown()
    assert reports == [(ModelUsagePurpose.MEMORY_INDEXING, 1), (ModelUsagePurpose.MEMORY_INDEXING, 3)]


def test_backfill_adapter_leaves_transient_retries_to_the_manager():
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx2.Response(503, json={"error": {"message": "unavailable", "type": "server_error"}})

    async def scenario():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
            sdk = AsyncOpenAI(api_key="test-key", http_client=http_client, max_retries=2)
            online = PydanticAIEmbeddingModel(
                embedder=Embedder(OpenAIEmbeddingModel("test-model", provider=OpenAIProvider(openai_client=sdk))),
                profile=EmbeddingProfile(profile_id="test-profile", model="test-model", dimension=2),
            )
            backfill = _backfill_embedding_model(online, 5)
            with pytest.raises(InferenceUnavailableError):
                await backfill.embed(("item",))
            assert calls == 1
            assert sdk.max_retries == 2

    asyncio.run(scenario())


def test_backfill_adapter_preserves_transport_privacy_checks():
    requests = []
    endpoint = "https://embedding.invalid/v1/embeddings"
    forbidden = "synthetic-private-value"
    protection = InferenceProtectionConfig(
        mode="enforcing",
        forbidden_values=(SecretStr(forbidden),),
        targets={"embedding": UpstreamProfile(endpoint=endpoint, model="test-model", protocol="openai-embeddings")},
    )

    async def scenario():
        transport = ProtectedAsyncTransport(protection, transport=_embedding_transport(requests))
        async with httpx2.AsyncClient(transport=transport) as http_client:
            sdk = AsyncOpenAI(
                api_key="test-key", base_url="https://embedding.invalid/v1", http_client=http_client, max_retries=0
            )
            online = PydanticAIEmbeddingModel(
                embedder=Embedder(OpenAIEmbeddingModel("test-model", provider=OpenAIProvider(openai_client=sdk))),
                profile=EmbeddingProfile(profile_id="test-profile", model="test-model", dimension=2),
            )
            backfill = _backfill_embedding_model(online, 5)
            with pytest.raises(InferencePrivacyError):
                await backfill.embed((forbidden,))
            assert requests == []
            assert len((await backfill.embed(("permitted text",))).vectors) == 1
            assert requests == [["permitted text"]]

    asyncio.run(scenario())


class _NonOpenAIProvider(Provider[object]):
    @property
    def name(self):
        return "test"

    @property
    def base_url(self):
        return "https://embedding.invalid"

    @property
    def client(self):
        return self


def _install_non_openai_embedding(monkeypatch, captured):
    class RecordingEmbeddingModel(TestEmbeddingModel):
        async def embed(self, inputs, *, input_type, settings=None):
            captured.append([inputs] if isinstance(inputs, str) else list(inputs))
            return await super().embed(inputs, input_type=input_type, settings=settings)

    def infer_model(name, *, provider_factory=None):
        if isinstance(name, RecordingEmbeddingModel):
            return name
        assert provider_factory is not None
        provider_factory("test")
        return RecordingEmbeddingModel(model_name="test-model", dimensions=2)

    monkeypatch.setattr("pydantic_ai.embeddings.infer_embedding_model", infer_model)


@pytest.mark.parametrize("provider_name", ["openai", "test"])
def test_configured_server_backfill_uses_independent_batching(tmp_path, monkeypatch, provider_name):
    from fastapi.testclient import TestClient

    import powercontext.builtin.runtime.composition as composition
    from powercontext.server.factory import create_server_app
    from tests.builtin.runtime.test_vector_online_backfill import migrate, seed_history, settings, wait_ready

    path = tmp_path / "backfill-batches.db"
    seed_history(path)
    with TestClient(create_server_app(settings=settings(path))) as client:
        for number in range(4):
            response = client.post(
                "/v1/memory/remember",
                json={"scope_id": "scope", "kind": "fact", "text": f"Historical entry {number}."},
            )
            assert response.status_code == 200
    profile = EmbeddingProfile(profile_id="test-profile", model=f"{provider_name}:test-model", dimension=2)
    migrate(path, profile)
    captured = []

    def provider_factory(base_url, headers, *, workload, resources):
        def provider(name):
            if name == "test":
                return _NonOpenAIProvider()
            sdk = AsyncOpenAI(
                api_key="test-key", http_client=httpx2.AsyncClient(transport=_embedding_transport(captured))
            )
            resources.push_async_callback(sdk.close)
            return OpenAIProvider(openai_client=sdk)

        return provider

    monkeypatch.setattr(composition, "_unbounded_provider_factory", provider_factory)
    if provider_name == "test":
        _install_non_openai_embedding(monkeypatch, captured)
    config = settings(path).model_copy(
        update={
            "inference": InferenceConfig(
                embedding_model=profile.model,
                embedding_profile_id=profile.profile_id,
                embedding_dimension=2,
                embedding_batch_size=2,
            ),
            "runtime": RuntimeConfig(vector_backfill_request_max_items=5),
        }
    )
    with TestClient(create_server_app(settings=config)) as client:
        wait_ready(client)
        assert [len(values) for values in captured if any("Historical" in value for value in values)] == [5]
        response = client.post(
            "/v1/memory/remember", json={"scope_id": "scope", "kind": "fact", "text": "Online write still works."}
        )
        assert response.status_code == 200
    assert config.inference.embedding_batch_size == 2


def test_complete_store_accepts_online_provider_with_fixed_client(tmp_path):
    from fastapi.testclient import TestClient

    from powercontext.server.factory import create_server_app
    from tests.builtin.runtime.test_vector_online_backfill import migrate, settings

    path = tmp_path / "online-only.db"
    profile = EmbeddingProfile(profile_id="test-profile", model="test-model", dimension=2)
    migrate(path, profile)
    captured = []
    sdk = AsyncOpenAI(api_key="test-key", http_client=httpx2.AsyncClient(transport=_embedding_transport(captured)))

    class FixedClientProvider(OpenAIProvider):
        @property
        def client(self) -> AsyncOpenAI:
            return sdk

    model = OpenAIEmbeddingModel("test-model", provider=FixedClientProvider(openai_client=sdk))
    online = PydanticAIEmbeddingModel(embedder=Embedder(model, instrument=False), profile=profile, batch_size=2)
    try:
        # First boot initializes empty families. Restart reuses their completed state.
        with TestClient(create_server_app(settings=settings(path), embedding_model=online)) as client:
            scope = client.post("/v1/scopes", json={"title": "work", "summary": "work", "idempotency_key": "work"})
            response = client.post(
                "/v1/memory/remember",
                json={"scope_id": scope.json()["scope_id"], "kind": "fact", "text": "Online write still works."},
            )
            assert response.status_code == 200 and captured
        with TestClient(create_server_app(settings=settings(path), embedding_model=online)) as client:
            statuses = client.get("/v1/capabilities").json()["vector_backfill"]
            assert all(value["status"] == "ready" for value in statuses.values())
    finally:
        asyncio.run(sdk.close())
