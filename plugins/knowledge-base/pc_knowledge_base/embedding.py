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

"""An independently configured local model, with explicit input/dimension checks."""

from __future__ import annotations

import asyncio
import importlib.metadata
import math
import threading
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from pc_knowledge_base.content import ContentError
from pc_knowledge_base.models import identity

if TYPE_CHECKING:
    from collections.abc import Mapping

_ONNX_FILES = (
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "model_optimized.onnx",
)
_INPUT_RULES = "passage_embed/query_embed;reject-overlong"


@dataclass(frozen=True, slots=True)
class PinnedModel:
    model_name: str
    repo: str
    revision: str
    dimension: int
    files: tuple[str, ...]
    input_rules: str
    max_tokens: int = 512

    def snapshot_dir(self, cache: str | Path) -> Path:
        return Path(cache) / f"models--{self.repo.replace('/', '--')}" / "snapshots" / self.revision


DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"

SUPPORTED_MODELS: Mapping[str, PinnedModel] = MappingProxyType({
    "BAAI/bge-small-zh-v1.5": PinnedModel(
        model_name="BAAI/bge-small-zh-v1.5",
        repo="Qdrant/bge-small-zh-v1.5",
        revision="46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
        dimension=512,
        files=_ONNX_FILES,
        input_rules=_INPUT_RULES,
    ),
    "BAAI/bge-small-en-v1.5": PinnedModel(
        model_name="BAAI/bge-small-en-v1.5",
        repo="Qdrant/bge-small-en-v1.5-onnx-Q",
        revision="aa8f8b060edb00e03bfdd08813a2949946c8ba55",
        dimension=384,
        files=_ONNX_FILES,
        input_rules=_INPUT_RULES,
    ),
})


def resolve_model(model: str | None = None) -> PinnedModel:
    name = DEFAULT_MODEL if model is None else model
    spec = SUPPORTED_MODELS.get(name)
    if spec is None:
        supported = ", ".join(SUPPORTED_MODELS)
        raise ValueError(f"Unsupported POWERCONTEXT_KB_MODEL {name!r}; supported models: {supported}")  # noqa: TRY003
    return spec


class Embedding:
    def __init__(self, model: str | None, cache: str | Path):
        spec = resolve_model(model)
        from fastembed import TextEmbedding

        matches = [m for m in TextEmbedding.list_supported_models() if m["model"] == spec.model_name]
        if len(matches) != 1:
            raise RuntimeError(  # noqa: TRY003
                f"Pinned embedding model {spec.model_name!r} is not supported by installed FastEmbed"
            )
        info = matches[0]
        if info["dim"] != spec.dimension:
            raise RuntimeError(  # noqa: TRY003
                f"FastEmbed dimension {info['dim']} for {spec.model_name!r} "
                f"does not match pinned dimension {spec.dimension}"
            )
        hf_repo = (info.get("sources") or {}).get("hf")
        if hf_repo is not None and hf_repo != spec.repo:
            raise RuntimeError(  # noqa: TRY003
                f"FastEmbed repository {hf_repo!r} for {spec.model_name!r} "
                f"does not match pinned repository {spec.repo!r}"
            )
        model_file = info.get("model_file")
        if model_file is not None and model_file not in spec.files:
            raise RuntimeError(  # noqa: TRY003
                f"FastEmbed model file {model_file!r} for {spec.model_name!r} is missing from pinned files"
            )

        self.spec = spec
        self.model_name = spec.model_name
        self.repo = spec.repo
        self.revision = spec.revision
        self.dimension = spec.dimension
        self.cache = cache
        self.profile = identity(
            "fastembed-v1",
            spec.model_name,
            spec.dimension,
            spec.revision,
            importlib.metadata.version("fastembed"),
            spec.input_rules,
        )
        self._model = None
        self._tokenizer = None
        self._max_tokens = spec.max_tokens
        self._lock = threading.Lock()

    def _resolve_model_path(self) -> str:
        cached = self.spec.snapshot_dir(self.cache)
        files = list(self.spec.files)
        if all((cached / name).is_file() for name in files):
            model_path = str(cached)
        else:
            from huggingface_hub import snapshot_download

            model_path = snapshot_download(
                self.spec.repo, revision=self.revision, cache_dir=self.cache, allow_patterns=files
            )
        missing = [name for name in files if not (Path(model_path) / name).is_file()]
        if missing:
            raise RuntimeError(  # noqa: TRY003
                f"Missing required files for {self.model_name} at revision {self.revision}: {', '.join(missing)}"
            )
        return model_path

    def _embed(self, values, query, bodies=None):
        with self._lock:
            if self._model is None:
                # Pinned BGE v1.5 models use unprefixed inputs for queries and passages. Validate
                # with a separate, non-truncating tokenizer before invoking inference.
                import tokenizers
                from fastembed import TextEmbedding
                from fastembed.text.onnx_embedding import OnnxTextEmbedding

                model_path = self._resolve_model_path()
                loaded = TextEmbedding(model_name=self.model_name, specific_model_path=model_path, threads=2)
                inner = loaded.model
                if not isinstance(inner, OnnxTextEmbedding) or inner.tokenizer is None:
                    raise RuntimeError("Expected a loaded ONNX tokenizer")  # noqa: TRY003
                tokenizer = tokenizers.Tokenizer.from_str(inner.tokenizer.to_str())
                tokenizer.no_truncation()
                truncation = inner.tokenizer.truncation
                self._max_tokens = (
                    self.spec.max_tokens if truncation is None else min(self.spec.max_tokens, truncation["max_length"])
                )
                self._tokenizer = tokenizer
                self._model = loaded
            fitted = [
                _fit_input(self._tokenizer, self._max_tokens, value, bodies[i] if bodies is not None else None)
                for i, value in enumerate(values)
            ]
            method = self._model.query_embed if query else self._model.passage_embed
            vectors = [vector.tolist() for vector in method(fitted)]
            if len(vectors) != len(fitted):
                raise RuntimeError(  # noqa: TRY003
                    f"Embedding count mismatch for {self.model_name}: expected {len(fitted)}, got {len(vectors)}"
                )
            for vector in vectors:
                if len(vector) != self.dimension:
                    raise RuntimeError(  # noqa: TRY003
                        f"Embedding dimension mismatch for {self.model_name}: "
                        f"expected {self.dimension}, got {len(vector)}"
                    )
                if not all(math.isfinite(v) for v in vector):
                    raise RuntimeError(  # noqa: TRY003
                        f"Embedding vector contains non-finite values for {self.model_name}"
                    )
            return vectors

    async def embed(self, values, query=False):
        if not values:
            return []
        return await asyncio.to_thread(self._embed, values, query)

    async def embed_passages(self, values, bodies):
        if len(values) != len(bodies):
            raise ValueError("values and bodies must have the same length")  # noqa: TRY003
        if not values:
            return []
        return await asyncio.to_thread(self._embed, values, False, bodies)


def _fit_input(tokenizer, maximum, value, body):
    if len(tokenizer.encode(value).ids) <= maximum:
        return value
    if body is None or not value.endswith("\n" + body) or len(tokenizer.encode(body).ids) > maximum:
        raise ContentError("Embedding input exceeds the model token limit; reduce chunk size or query length")  # noqa: TRY003
    prefix = value.removesuffix("\n" + body).rstrip("\n")
    low, high = 0, len(prefix)
    while low < high:
        mid = (low + high + 1) // 2
        if len(tokenizer.encode(prefix[:mid] + "\n" + body).ids) <= maximum:
            low = mid
        else:
            high = mid - 1
    return prefix[:low] + "\n" + body if low else body
