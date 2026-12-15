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

"""Bounded in-process reuse of identical embedding inputs."""

from __future__ import annotations

import asyncio
import hashlib
import weakref
from collections import OrderedDict
from typing import Literal

from powercontext.builtin.inference.errors import InvalidInferenceOutputError
from powercontext.builtin.inference.models import EmbeddingResult, EmbeddingVector, InferenceUsage
from powercontext.builtin.inference.protocols import EmbeddingModel, embed_query

_CACHE_VERSION = b"powercontext.embedding-cache.v1"


class CachingEmbeddingModel:
    """Reuse deterministic vectors within one process, with bounded memory.

    The cache is deliberately in-memory and per instance. It never stores input
    text, only a key digest and the vector, so a process restart or another node
    cannot share results. Provider failures are never cached.
    """

    def __init__(
        self,
        delegate: EmbeddingModel,
        *,
        max_entries: int,
        max_bytes: int,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be positive")  # noqa: TRY003
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")  # noqa: TRY003
        self._delegate = delegate
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._entries: OrderedDict[str, EmbeddingVector] = OrderedDict()
        self._bytes = 0
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self.profile = delegate.profile

    @property
    def cache_entries(self) -> int:
        return len(self._entries)

    @property
    def cache_bytes(self) -> int:
        return self._bytes

    def _key(self, text: str, kind: Literal["document", "query"]) -> str:
        digest = hashlib.sha256(_CACHE_VERSION)
        for value in (
            self.profile.profile_id,
            self.profile.model,
            str(self.profile.dimension),
            self.profile.distance,
            self.profile.normalization,
            kind,
            text,
        ):
            encoded = value.encode("utf-8")
            digest.update(len(encoded).to_bytes(4, "big"))
            digest.update(encoded)
        return digest.hexdigest()

    def _entry_bytes(self, vector: EmbeddingVector) -> int:
        return 16 + len(vector) * 8

    def _get(self, key: str) -> EmbeddingVector | None:
        vector = self._entries.get(key)
        if vector is not None:
            self._entries.move_to_end(key)
        return vector

    def _put(self, key: str, vector: EmbeddingVector) -> None:
        size = self._entry_bytes(vector)
        if size > self._max_bytes:
            return
        previous = self._entries.pop(key, None)
        if previous is not None:
            self._bytes -= self._entry_bytes(previous)
        self._entries[key] = vector
        self._bytes += size
        while len(self._entries) > self._max_entries or self._bytes > self._max_bytes:
            _, evicted = self._entries.popitem(last=False)
            self._bytes -= self._entry_bytes(evicted)

    async def _call(self, texts: tuple[str, ...], kind: Literal["document", "query"]) -> EmbeddingResult:
        result = await (embed_query(self._delegate, texts) if kind == "query" else self._delegate.embed(texts))
        if len(result.vectors) != len(texts):
            raise InvalidInferenceOutputError("embed", "embedding model did not return one vector per input")
        return result

    async def _single(
        self,
        key: str,
        text: str,
        kind: Literal["document", "query"],
    ) -> tuple[EmbeddingVector, InferenceUsage]:
        vector = self._get(key)
        if vector is not None:
            return vector, InferenceUsage(requests=0)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        async with lock:
            vector = self._get(key)
            if vector is not None:
                return vector, InferenceUsage(requests=0)
            result = await self._call((text,), kind)
            vector = result.vectors[0]
            self._put(key, vector)
            return vector, result.usage

    async def _batch(
        self,
        texts: tuple[str, ...],
        kind: Literal["document", "query"],
    ) -> EmbeddingResult:
        if not texts:
            return EmbeddingResult(vectors=())
        if len(texts) == 1:
            vector, usage = await self._single(self._key(texts[0], kind), texts[0], kind)
            return EmbeddingResult(vectors=(vector,), usage=usage)
        keys = [self._key(text, kind) for text in texts]
        vectors: dict[str, EmbeddingVector] = {}
        unique: dict[str, str] = {}
        for key, text in zip(keys, texts, strict=True):
            if (vector := self._get(key)) is not None:
                vectors[key] = vector
            else:
                unique.setdefault(key, text)
        usage = InferenceUsage(requests=0)
        if unique:
            ids = tuple(unique)
            result = await self._call(tuple(unique[key] for key in ids), kind)
            usage = result.usage
            for key, vector in zip(ids, result.vectors, strict=True):
                vectors[key] = vector
                self._put(key, vector)
        return EmbeddingResult(
            vectors=tuple(vectors[key] for key in keys),
            usage=usage,
        )

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        return await self._batch(texts, "document")

    async def embed_query(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        return await self._batch(texts, "query")


def caching_embedding_model(
    model: EmbeddingModel | None,
    *,
    entries: int,
    max_bytes: int,
) -> EmbeddingModel | None:
    """Wrap an operational model only when the deployment enables the cache."""

    if model is None or entries < 1:
        return model
    return CachingEmbeddingModel(model, max_entries=entries, max_bytes=max_bytes)


__all__ = ["CachingEmbeddingModel", "caching_embedding_model"]
