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

import time

import httpx
import pytest
from fastapi.testclient import TestClient

from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
    AtomicMemoryGenerationPipeline,
)
from powercontext.builtin.artifacts.atomic_memory.reconciliation import (
    AtomicMemoryReconciliationInput,
    AtomicMemoryReconciliationOutput,
)
from powercontext.builtin.authz.errors import AccessDeniedError
from powercontext.builtin.inference import GenerationResult, character_token_estimator
from powercontext.builtin.inference.errors import (
    InferenceConfigurationError,
    InferenceTimeoutError,
    InferenceUnavailableError,
)
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.artifact_processing import SpawnArtifactProcessingWorkerLauncher
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkerCompletion
from powercontext.client import PowerContextClient
from powercontext.server.factory import create_server_app
from powercontext.server.settings import HttpConfig, McpConfig, ServerSettings


class _RecoveringExtractor:
    def __init__(self, failure: Exception) -> None:
        self.failure: Exception | None = failure

    async def generate(self, request: AtomicMemoryExtractionInput, /) -> GenerationResult[AtomicMemoryExtractionOutput]:
        if self.failure is not None:
            raise self.failure
        return GenerationResult(output=AtomicMemoryExtractionOutput(candidates=()))


class _UnusedReconciler:
    async def generate(
        self, request: AtomicMemoryReconciliationInput, /
    ) -> GenerationResult[AtomicMemoryReconciliationOutput]:
        raise AssertionError


def test_capabilities_reports_unconfigured_extraction_without_claiming_health(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'diagnostics.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        response = client.get("/v1/capabilities")
        assert response.status_code == 200
        assert "vector_backfill" not in response.json()
        assert response.json()["memory_extraction"] is False
        extraction = response.json()["extraction"]
        assert extraction["configuration"] == "unconfigured"
        assert extraction["background"]["location"] == "none"
        assert extraction["background"]["role"] is None
        assert extraction["background"]["state"] == "stopped"
        assert extraction["background"]["automatic_processing_enabled"] is False
        assert extraction["observation"]["status"] == "unverified"
        assert extraction["observation"]["last_failure"] is None
        assert extraction["observation"]["last_success_at"] is None

        async def read_with_sdk() -> None:
            async with httpx.AsyncClient(
                base_url="http://testserver", transport=httpx.ASGITransport(app=app)
            ) as transport:
                sdk = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
                capabilities = await sdk.get_capabilities()
                assert capabilities.extraction is not None
                assert capabilities.extraction.model_dump(mode="json") == extraction
                extended = await sdk.get_capabilities(include_vector_backfill=True)
                assert extended.vector_backfill is not None
                assert extended.vector_backfill["atomic-memory"].status == "absent"

        assert client.portal is not None
        client.portal.call(read_with_sdk)


def test_capabilities_only_advertise_the_http_check_limit_to_opted_in_callers(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'check-limit.db'}"),
            http=HttpConfig(max_request_body_bytes=321_000),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        for backfill, check_limits in [(False, False), (False, True), (True, True), (True, False), (False, False)]:
            response = client.get(
                "/v1/capabilities",
                params={"include_vector_backfill": "true"} if backfill else {},
                headers={"X-PowerContext-Check-Limits": "1"} if check_limits else {},
            )
            assert response.status_code == 200
            assert "x-powercontext-check-limits" in response.headers["vary"].lower()
            body = response.json()
            assert ("vector_backfill" in body) == backfill
            limits = body["context_protection"]["limits"]
            assert limits["payload_bytes"] == 1_048_576
            if check_limits:
                assert limits["check_request_bytes"] == 321_000
            else:
                assert "check_request_bytes" not in limits


@pytest.mark.parametrize("configured", [None, 24_000])
def test_capabilities_report_the_effective_atomic_memory_input_limit(tmp_path, configured: int | None) -> None:
    runtime = RuntimeConfig() if configured is None else RuntimeConfig(atomic_memory_input_tokens_limit=configured)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'limit.db'}"),
            mcp=McpConfig(enabled=False),
            runtime=runtime,
        )
    )
    with TestClient(app) as client:
        limits = client.get("/v1/capabilities").json()["context_protection"]["limits"]
        assert limits["atomic_memory_input_tokens"] == (configured or 64_000)


@pytest.mark.parametrize(
    ("failure", "category", "stage"),
    [
        (InferenceConfigurationError("secret-provider-rejection"), "model_configuration_error", "inference"),
        (InferenceTimeoutError("memory.extract", 0.01), "model_timeout", "inference"),
        (InferenceUnavailableError("memory.extract", "secret-provider-response"), "model_unavailable", "inference"),
        (TimeoutError("secret-provider-local-timeout"), "processing_failed", "flush"),
    ],
)
def test_capabilities_keeps_independent_scope_outcomes_until_restart(tmp_path, failure, category, stage) -> None:
    extractor = _RecoveringExtractor(failure)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'diagnostics.db'}"),
            runtime=RuntimeConfig(artifact_processing_families=()),
            mcp=McpConfig(enabled=False),
        ),
        candidate_pipeline=AtomicMemoryGenerationPipeline(
            extractor=extractor, reconciler=_UnusedReconciler(), estimator=character_token_estimator()
        ),
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        initial = client.get("/v1/capabilities").json()["extraction"]
        assert initial["configuration"] == "configured"
        assert initial["observation"]["status"] == "unverified"
        assert initial["observation"]["last_failure"] is None
        assert initial["observation"]["last_success_at"] is None
        scope_id = client.get("/v1/scopes/default").json()["scope_id"]
        captured = client.post(
            "/v1/sources/content",
            json={"scope_id": scope_id, "source_id": "one", "content": "Keep this decision.", "metadata": {}},
        )
        assert captured.status_code == 202
        assert client.get("/v1/capabilities").json()["extraction"] == initial
        assert client.post("/v1/memory/flush", json={"scope_id": scope_id}).is_error
        response = client.get("/v1/capabilities")
        failed = response.json()["extraction"]["observation"]
        assert failed["status"] == "observed"
        assert failed["since"] == initial["observation"]["since"]
        assert failed["last_failure"]["code"] == category
        assert failed["last_failure"]["stage"] == stage
        assert failed["last_failure"]["occurred_at"] >= failed["since"]
        assert failed["last_success_at"] is None
        assert "secret-provider" not in response.text

        extractor.failure = None
        other_scope = client.post(
            "/v1/scopes",
            json={"title": "Healthy Scope", "summary": "Independent extraction", "idempotency_key": "healthy"},
        )
        assert other_scope.status_code == 201
        other_scope_id = other_scope.json()["scope_id"]
        assert (
            client.post(
                "/v1/sources/content",
                json={
                    "scope_id": other_scope_id,
                    "source_id": "two",
                    "content": "Keep this other decision.",
                    "metadata": {},
                },
            ).status_code
            == 202
        )
        assert client.post("/v1/memory/flush", json={"scope_id": other_scope_id}).status_code == 200
        mixed = client.get("/v1/capabilities").json()["extraction"]["observation"]
        assert mixed["status"] == "observed"
        assert mixed["last_failure"] == failed["last_failure"]
        assert mixed["last_success_at"] > failed["last_failure"]["occurred_at"]

        assert client.post("/v1/memory/flush", json={"scope_id": scope_id}).status_code == 200
        recovered = client.get("/v1/capabilities").json()["extraction"]["observation"]
        assert recovered["status"] == "observed"
        assert recovered["last_failure"] == failed["last_failure"]
        assert recovered["last_success_at"] > mixed["last_success_at"]
        assert client.post("/v1/memory/flush", json={"scope_id": scope_id}).status_code == 200
        assert client.get("/v1/capabilities").json()["extraction"]["observation"] == recovered

    with TestClient(app) as client:
        restarted = client.get("/v1/capabilities").json()["extraction"]["observation"]
        assert restarted["status"] == "unverified"
        assert restarted["since"] > recovered["since"]
        assert restarted["last_failure"] is None
        assert restarted["last_success_at"] is None


class _FailedWorker:
    def __init__(self, failure: Exception | None) -> None:
        self.failure = failure

    async def wait(self) -> ArtifactProcessingWorkerCompletion:
        if self.failure is not None:
            raise self.failure
        # Report success without acknowledging the durable processing intent.
        return ArtifactProcessingWorkerCompletion()

    async def terminate(self) -> None:
        return None


@pytest.mark.parametrize(
    ("failure", "category"),
    [(None, "missing_durable_acknowledgement"), (AccessDeniedError(), "access_denied")],
)
def test_capabilities_reports_background_worker_failures_within_the_public_stages(
    tmp_path, monkeypatch, failure, category
) -> None:
    async def start(_launcher, _assignment):
        return _FailedWorker(failure)

    monkeypatch.setattr(SpawnArtifactProcessingWorkerLauncher, "start", start)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker-failure.db'}"),
            runtime=RuntimeConfig(artifact_processing_families=("memory",), memory_schedule_seconds=0.05),
            inference=InferenceConfig(generation_model="test"),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        scope_id = client.get("/v1/scopes/default").json()["scope_id"]
        captured = client.post(
            "/v1/sources/content",
            json={"scope_id": scope_id, "source_id": "one", "content": "Keep this decision.", "metadata": {}},
        )
        assert captured.status_code == 202
        deadline = time.monotonic() + 30
        while True:
            response = client.get("/v1/capabilities")
            assert response.status_code == 200, response.text
            extraction = response.json()["extraction"]
            if extraction["observation"]["last_failure"] is not None or time.monotonic() > deadline:
                break
            time.sleep(0.02)
        assert extraction["background"]["location"] == "local"
        assert extraction["observation"]["status"] == "observed"
        assert extraction["observation"]["last_failure"]["code"] == category
        assert extraction["observation"]["last_failure"]["stage"] == "worker"
        assert extraction["observation"]["last_success_at"] is None


def test_blank_content_source_is_rejected_before_it_can_wedge_a_flush(tmp_path) -> None:
    extractor = _RecoveringExtractor(failure=InferenceTimeoutError("memory.extract", 0.01))
    extractor.failure = None
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'blank-content.db'}"),
            runtime=RuntimeConfig(artifact_processing_families=()),
            mcp=McpConfig(enabled=False),
        ),
        candidate_pipeline=AtomicMemoryGenerationPipeline(
            extractor=extractor,
            reconciler=_UnusedReconciler(),
            estimator=character_token_estimator(),
        ),
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        scope_id = client.get("/v1/scopes/default").json()["scope_id"]
        for blank in ("", "   "):
            rejected = client.post(f"/v1/scopes/{scope_id}/sources", json={"content": blank})
            assert rejected.status_code == 422, rejected.text
            assert rejected.json()["error"]["code"] == "invalid_request"
            assert rejected.json()["error"]["details"] == {
                "field": "content",
                "reason": "content text must not be blank",
            }

        accepted = client.post(
            f"/v1/scopes/{scope_id}/sources", json={"content": "A normal note that should be flushed."}
        )
        assert accepted.status_code == 201, accepted.text
        flushed = client.post("/v1/memory/flush", json={"scope_id": scope_id})
        assert flushed.status_code == 200, flushed.text
        assert flushed.json()["processed_source_count"] == 1
