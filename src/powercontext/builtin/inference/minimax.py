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

"""MiniMax embedding backend adapter.

MiniMax publishes embeddings under the OpenAI path prefix but does not implement
the OpenAI embeddings contract. Its ``/v1/embeddings`` endpoint requires the
native request shape ``{"model", "texts": [...], "type"}`` instead of OpenAI's
``{"input": [...]}``, and returns ``{"vectors": [...], "base_resp": {"status_code"}}``
instead of ``{"data": [{"embedding": [...]}]}``. It also answers HTTP 200 with a
non-zero ``base_resp.status_code`` on error rather than a 4xx/5xx. This adapter
speaks the MiniMax-native shape directly so PowerContext can use MiniMax as an
embedding provider without a custom Pydantic AI provider shim.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import httpx2

from powercontext.builtin.artifacts.memory.canonical import canonical_embedding
from powercontext.builtin.artifacts.memory.models import EmbeddingProfile
from powercontext.builtin.inference.budget import EmbeddingBudget, plan_embedding_batches
from powercontext.builtin.inference.errors import (
    InferenceConfigurationError,
    InferenceError,
    InferenceTimeoutError,
    InferenceUnavailableError,
    InvalidInferenceOutputError,
)
from powercontext.builtin.inference.models import EmbeddingResult, InferenceUsage, combine_inference_usage
from powercontext.builtin.inference.observability import (
    ProviderObservationSource,
    current_provider_observer,
    observe_business_error,
    observe_http_client,
)
from powercontext.builtin.inference.privacy import InferenceProtectionConfig
from powercontext.builtin.inference.processing_calls import (
    CallResult,
    embedding_contract,
    processing_model_call,
    transient_failure,
)
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    attach_diagnostics,
)

_MINIMAX_DOCUMENT_TYPE = "db"
_MINIMAX_QUERY_TYPE = "query"


class MiniMaxEmbeddingModel:
    """Embed an ordered text batch with MiniMax ``embo`` via ``/v1/embeddings``."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        headers: Mapping[str, str] | None = None,
        profile: EmbeddingProfile,
        batch_size: int = 10,
        timeout_seconds: float = 30.0,
        http_client: httpx2.AsyncClient | None = None,
        protection: InferenceProtectionConfig | None = None,
        budget: EmbeddingBudget | None = None,
    ) -> None:
        if not model or not model.strip():
            raise InferenceConfigurationError("embedding-model-empty")
        if profile.dimension < 1:
            raise InferenceConfigurationError("embedding-dimension-positive")
        if batch_size < 1:
            raise InferenceConfigurationError("embedding-batch-size-positive")
        if not profile.profile_id.strip() or not profile.model.strip() or not profile.normalization.strip():
            raise InferenceConfigurationError("embedding-profile-identifiers")
        self.profile = profile
        self._model = model
        self._batch_size = batch_size
        self._timeout = timeout_seconds
        self._budget = budget
        self._endpoint = f"{base_url.rstrip('/')}/embeddings"
        request_headers: dict[str, str] = {"Content-Type": "application/json"}
        if headers:
            request_headers.update(headers)
        self._headers = request_headers
        if protection is not None and protection.mode != "disabled":
            from powercontext.builtin.inference.protected_transport import ProtectedAsyncTransport

            if http_client is not None:
                raise InferenceConfigurationError("protected MiniMax embedding requires an owned HTTP transport")  # noqa: TRY003
            self._client = httpx2.AsyncClient(
                timeout=timeout_seconds,
                transport=ProtectedAsyncTransport(protection),
                follow_redirects=False,
                headers={"Accept-Encoding": "identity"},
            )
        else:
            self._client = http_client or httpx2.AsyncClient(timeout=timeout_seconds)
        self._provider_observations = ProviderObservationSource("minimax", "embedding", current_provider_observer())
        if self._provider_observations.observer is not None:
            supported = False
            if http_client is None:
                with suppress(Exception):
                    observe_http_client(self._client)
                    supported = True
            self._provider_observations.emit("coverage", outcome="available" if supported else "unavailable")

    async def aclose(self) -> None:
        """Close the underlying HTTP client (registered with the runtime stack)."""

        await self._client.aclose()

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        """Embed documents, validating order, count, dimension, and finite values."""

        return await self._embed(texts, embedding_type=_MINIMAX_DOCUMENT_TYPE)

    async def embed_query(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        """Embed retrieval queries, validating order, count, dimension, and finite values."""

        return await self._embed(texts, embedding_type=_MINIMAX_QUERY_TYPE)

    async def _embed(self, texts: tuple[str, ...], *, embedding_type: str) -> EmbeddingResult:
        """Embed one MiniMax document or query batch."""

        if not texts:
            return EmbeddingResult(vectors=())

        batches = plan_embedding_batches(self._budget, texts, self._batch_size)
        input_type = "query" if embedding_type == _MINIMAX_QUERY_TYPE else "document"
        with (
            processing_model_call(
                "embedding", lambda: embedding_contract(self.profile, input_type), _processing_failure
            ),
            self._provider_observations.operation(),
        ):
            try:
                result = await self._embed_batches(batches, embedding_type=embedding_type)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                mapped = _map_embedding_error(error, self._timeout)
                if mapped is None or mapped is error:
                    raise
                raise mapped from error
            return result

    async def _embed_batches(self, batches: tuple[tuple[str, ...], ...], *, embedding_type: str) -> EmbeddingResult:
        vectors: list[tuple[float, ...]] = []
        requests = 0
        input_tokens: int | None = 0
        for batch in batches:
            try:
                rows, tokens = await asyncio.wait_for(
                    self._embed_one(batch, embedding_type=embedding_type), timeout=self._timeout
                )
                requests += 1
                input_tokens = input_tokens + tokens if input_tokens is not None and tokens is not None else None
                vectors.extend(self._validated_vectors(batch, rows))
            except Exception as error:
                mapped = _map_embedding_error(error, self._timeout)
                if mapped is not None and requests:
                    prior = InferenceUsage(requests=requests, input_tokens=input_tokens)
                    mapped.usage = prior if mapped.usage is None else combine_inference_usage(prior, mapped.usage)
                if mapped is not None and mapped is not error:
                    raise mapped from error
                raise
        return EmbeddingResult(
            vectors=tuple(vectors),
            usage=InferenceUsage(
                requests=requests,
                input_tokens=input_tokens,
                output_tokens=None,
                target_model=self._model,
                incomplete=input_tokens is None,
            ),
        )

    async def _embed_one(self, batch: Sequence[str], *, embedding_type: str) -> tuple[list[list[float]], int | None]:
        payload = {"model": self._model, "texts": list(batch), "type": embedding_type}
        response = await self._client.post(self._endpoint, json=payload, headers=self._headers)
        # MiniMax returns HTTP 200 with a non-zero base_resp.status_code on error;
        # only a real transport/HTTP failure reaches raise_for_status first.
        response.raise_for_status()
        try:
            data = response.json()
        except ValueError as error:
            raise InvalidInferenceOutputError("embed", "provider response was not valid JSON") from error
        if not isinstance(data, Mapping):
            raise InvalidInferenceOutputError("embed", "provider response was not a JSON object")
        base_resp = data.get("base_resp")
        if isinstance(base_resp, Mapping):
            status_code = base_resp.get("status_code")
            if status_code is not None and status_code != 0:
                observe_business_error(status_code)
                status_msg = base_resp.get("status_msg")
                detail = f"provider returned MiniMax status_code {status_code}"
                if isinstance(status_msg, str) and status_msg.strip():
                    detail = f"{detail}: {status_msg}"
                raise InferenceUnavailableError("embed", detail)
        vectors = data.get("vectors")
        if not isinstance(vectors, list) or len(vectors) != len(batch):
            raise InvalidInferenceOutputError("embed", "provider returned no vectors or the wrong vector count")
        total_tokens = data.get("total_tokens")
        tokens = (
            total_tokens
            if isinstance(total_tokens, int) and not isinstance(total_tokens, bool) and total_tokens >= 0
            else None
        )
        return vectors, tokens

    def _validated_vectors(
        self, texts: Sequence[str], rows: Sequence[Sequence[float]]
    ) -> tuple[tuple[float, ...], ...]:
        out: list[tuple[float, ...]] = []
        for row in rows:
            try:
                out.append(
                    canonical_embedding(
                        tuple(row),
                        dimension=self.profile.dimension,
                        normalization=self.profile.normalization,
                    )
                )
            except (TypeError, ValueError) as error:
                raise InvalidInferenceOutputError("embed", str(error)) from error
        return tuple(out)


def _embedding_model_name(model: str | None) -> str:
    """Strip a provider prefix such as ``openai:embo-01`` or ``minimax:embo-01``."""

    if model is None:
        return ""
    return model.partition(":")[2] or model


def is_minimax_embedding(base_url: str | None, model: str | None) -> bool:
    """Detect a MiniMax embedding endpoint by host or explicit model prefix."""

    host = (urlparse(base_url or "").hostname or "").lower()
    if any(host == domain or host.endswith(f".{domain}") for domain in ("minimaxi.com", "minimax.io")):
        return True
    provider_prefix, separator, _model_name = (model or "").partition(":")
    return bool(separator) and provider_prefix.lower() == "minimax"


__all__ = ["MiniMaxEmbeddingModel", "is_minimax_embedding"]


def _processing_failure(error: Exception) -> tuple[CallResult, float | None] | None:
    """Ignore ambiguous native business errors and post-send connection failures."""
    if isinstance(error, InvalidInferenceOutputError):
        return "invalid_output", None
    cause = error.__cause__
    if isinstance(cause, httpx2.ConnectError):
        return "unavailable", None
    if not isinstance(cause, httpx2.HTTPStatusError):
        return None
    delay = None
    header = cause.response.headers.get("Retry-After")
    if header:
        try:
            delay = float(header)
        except ValueError:
            with suppress(ValueError, TypeError, OverflowError):
                delay = (parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds()
    return transient_failure(cause.response.status_code, delay)


def _map_embedding_error(error: Exception, timeout: float) -> InferenceError | None:
    """Normalize MiniMax errors before attaching completed-batch usage."""

    if isinstance(error, InferenceError):
        return error
    if isinstance(error, (TimeoutError, httpx2.TimeoutException)):
        mapped = InferenceTimeoutError("embed", timeout)
        reason = ProcessingFailureReason.TIMEOUT
    elif isinstance(error, httpx2.HTTPStatusError):
        status = error.response.status_code
        mapped = InferenceUnavailableError("embed")
        if status == 429:
            reason = ProcessingFailureReason.RATE_LIMIT
        elif status in {408, 504}:
            reason = ProcessingFailureReason.TIMEOUT
        elif status in {401, 403}:
            reason = ProcessingFailureReason.CONFIGURATION
        elif status in {409, 425} or status >= 500:
            reason = ProcessingFailureReason.PROVIDER_UNAVAILABLE
        else:
            reason = None
    elif isinstance(error, httpx2.HTTPError):
        mapped = InferenceUnavailableError("embed")
        reason = ProcessingFailureReason.PROVIDER_UNAVAILABLE
    else:
        return None
    return attach_diagnostics(
        mapped,
        ProcessingDiagnostics(
            stage=ProcessingStage.EMBEDDING,
            reason=reason,
            cause_exception_type=type(error).__name__,
        ),
    )
