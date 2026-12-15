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

"""Bounded embedding input cache and in-flight coalescing."""

from __future__ import annotations

import asyncio

import pytest

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.inference import EmbeddingResult, InferenceUsage
from powercontext.builtin.inference.caching import CachingEmbeddingModel, caching_embedding_model
from powercontext.builtin.runtime.config import InferenceConfig


class _Embedding:
    def __init__(self, *, profile_id: str = "test", fail_once: bool = False) -> None:
        self.profile = EmbeddingProfile(
            profile_id=profile_id,
            model="test-model",
            dimension=2,
            normalization="unit",
        )
        self.calls: list[tuple[str, ...]] = []
        self.query_calls: list[tuple[str, ...]] = []
        self.fail_once = fail_once
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    def _vectors(self, texts: tuple[str, ...]):
        return tuple((float(len(text)), 1.0) for text in texts)

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        self.calls.append(texts)
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("temporary provider failure")  # noqa: TRY003
        if not self.release.is_set():
            self.started.set()
            await self.release.wait()
        return EmbeddingResult(
            vectors=self._vectors(texts),
            usage=InferenceUsage(requests=1, input_tokens=len(texts)),
        )

    async def embed_query(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        self.query_calls.append(texts)
        return EmbeddingResult(vectors=self._vectors(texts), usage=InferenceUsage(requests=1))


def _wrapper(delegate: _Embedding, *, entries: int = 8, max_bytes: int = 1_000_000):
    return CachingEmbeddingModel(delegate, max_entries=entries, max_bytes=max_bytes)


def test_repeated_inputs_hit_the_cache_and_report_no_extra_provider_usage() -> None:
    async def scenario() -> None:
        delegate = _Embedding()
        cached = _wrapper(delegate)
        first = await cached.embed(("alpha",))
        second = await cached.embed(("alpha",))
        assert delegate.calls == [("alpha",)]
        assert first.vectors == second.vectors == ((5.0, 1.0),)
        assert first.usage.requests == 1
        assert second.usage.requests == 0
        assert cached.cache_entries == 1

    asyncio.run(scenario())


def test_query_and_document_embeddings_use_separate_cache_entries() -> None:
    async def scenario() -> None:
        delegate = _Embedding()
        cached = _wrapper(delegate)
        await cached.embed(("same",))
        await cached.embed_query(("same",))
        assert delegate.calls == [("same",)]
        assert delegate.query_calls == [("same",)]
        assert cached.cache_entries == 2

    asyncio.run(scenario())


def test_batch_deduplicates_misses_and_restores_order() -> None:
    async def scenario() -> None:
        delegate = _Embedding()
        cached = _wrapper(delegate)
        result = await cached.embed(("alpha", "beta", "alpha", "gamma", "beta"))
        assert delegate.calls == [("alpha", "beta", "gamma")]
        assert result.vectors == ((5.0, 1.0), (4.0, 1.0), (5.0, 1.0), (5.0, 1.0), (4.0, 1.0))

        await cached.embed(("alpha", "delta"))
        assert delegate.calls[-1] == ("delta",)

    asyncio.run(scenario())


def test_single_input_singleflight_coalesces_concurrent_callers() -> None:
    async def scenario() -> None:
        delegate = _Embedding()
        delegate.release.clear()
        cached = _wrapper(delegate)

        first = asyncio.create_task(cached.embed(("same",)))
        await delegate.started.wait()
        second = asyncio.create_task(cached.embed(("same",)))
        await asyncio.sleep(0)
        delegate.release.set()
        results = await asyncio.gather(first, second)
        assert [result.vectors for result in results] == [((4.0, 1.0),), ((4.0, 1.0),)]
        assert sum(result.usage.requests for result in results) == 1
        assert delegate.calls == [("same",)]

    asyncio.run(scenario())


def test_provider_failure_is_not_cached_and_a_later_call_retries() -> None:
    async def scenario() -> None:
        delegate = _Embedding(fail_once=True)
        cached = _wrapper(delegate)
        with pytest.raises(RuntimeError, match="temporary provider failure"):
            await cached.embed(("alpha",))
        assert cached.cache_entries == 0
        result = await cached.embed(("alpha",))
        assert result.vectors == ((5.0, 1.0),)
        assert delegate.calls == [("alpha",), ("alpha",)]
        assert cached.cache_entries == 1

    asyncio.run(scenario())


def test_cache_evicts_by_entry_and_byte_limits() -> None:
    async def scenario() -> None:
        delegate = _Embedding()
        by_entries = _wrapper(delegate, entries=2)
        for text in ("a", "bb", "ccc"):
            await by_entries.embed((text,))
        assert by_entries.cache_entries == 2

        by_bytes = _wrapper(delegate, entries=10, max_bytes=32)
        await by_bytes.embed(("a",))
        await by_bytes.embed(("bb",))
        assert by_bytes.cache_entries == 1
        assert by_bytes.cache_bytes <= 32

        oversized = _wrapper(delegate, entries=10, max_bytes=16)
        await oversized.embed(("abc",))
        assert oversized.cache_entries == 0

    asyncio.run(scenario())


def test_cache_must_be_enabled_explicitly_and_rejects_an_empty_byte_bound() -> None:
    assert InferenceConfig().embedding_cache_entries == 0
    with pytest.raises(ValueError, match="embedding_cache_max_bytes"):
        InferenceConfig(embedding_cache_entries=2, embedding_cache_max_bytes=0)


def test_factory_only_wraps_when_the_cache_is_enabled() -> None:
    delegate = _Embedding()
    assert caching_embedding_model(delegate, entries=0, max_bytes=1024) is delegate
    wrapped = caching_embedding_model(delegate, entries=2, max_bytes=1024)
    assert isinstance(wrapped, CachingEmbeddingModel)
