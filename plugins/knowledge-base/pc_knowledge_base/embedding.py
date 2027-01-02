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
import threading
from dataclasses import dataclass
from pathlib import Path

from pc_knowledge_base.content import ContentError
from pc_knowledge_base.models import identity

DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"
_FILES = ("config.json", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json", "model_optimized.onnx")


@dataclass(frozen=True)
class _Model:
    repository: str
    revision: str
    dimension: int


_MODELS = {
    DEFAULT_MODEL: _Model("Qdrant/bge-small-zh-v1.5", "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59", 512),
    "BAAI/bge-small-en-v1.5": _Model(
        "Qdrant/bge-small-en-v1.5-onnx-Q", "aa8f8b060edb00e03bfdd08813a2949946c8ba55", 384
    ),
}


class Embedding:
    def __init__(self, model, cache):
        if model not in _MODELS:
            raise ValueError(f"Set POWERCONTEXT_KB_MODEL to one of {', '.join(_MODELS)}")  # noqa: TRY003
        from fastembed import TextEmbedding

        spec = _MODELS[model]
        matches = [m for m in TextEmbedding.list_supported_models() if m["model"] == model]
        if (
            len(matches) != 1
            or matches[0]["dim"] != spec.dimension
            or matches[0]["model_file"] != "model_optimized.onnx"
        ):
            raise ValueError("Installed FastEmbed does not support the pinned model profile")  # noqa: TRY003
        self.repository = spec.repository
        self.revision = spec.revision
        self.model_name = model
        self.dimension = spec.dimension
        self.cache = cache
        self.profile = identity(
            "fastembed-v1",
            model,
            self.dimension,
            self.revision,
            importlib.metadata.version("fastembed"),
            "passage_embed/query_embed;reject-overlong",
        )
        self._model = None
        self._lock = threading.Lock()

    def _embed(self, values, query, bodies=None):
        from fastembed import TextEmbedding

        with self._lock:
            if self._model is None:
                from huggingface_hub import snapshot_download

                repo = "models--" + self.repository.replace("/", "--")
                cached = Path(self.cache) / repo / "snapshots" / self.revision
                if not all((cached / name).is_file() for name in _FILES):
                    cached = Path(
                        snapshot_download(
                            self.repository, revision=self.revision, cache_dir=self.cache, allow_patterns=list(_FILES)
                        )
                    )
                if not all((cached / name).is_file() for name in _FILES):
                    raise RuntimeError("Pinned FastEmbed snapshot is incomplete")  # noqa: TRY003
                self._model = TextEmbedding(model_name=self.model_name, specific_model_path=str(cached), threads=2)
            # Both pinned models use unprefixed queries and passages. Validate
            # with a separate, non-truncating tokenizer before invoking inference.
            import tokenizers
            from fastembed.text.onnx_embedding import OnnxTextEmbedding

            model = self._model.model
            if not isinstance(model, OnnxTextEmbedding) or model.tokenizer is None:
                raise RuntimeError("Expected a loaded ONNX tokenizer")  # noqa: TRY003
            tokenizer = tokenizers.Tokenizer.from_str(model.tokenizer.to_str())
            tokenizer.no_truncation()
            maximum = model.tokenizer.truncation
            maximum = 512 if maximum is None else min(512, maximum["max_length"])
            values = [
                _fit_input(tokenizer, maximum, value, bodies[i] if bodies is not None else None)
                for i, value in enumerate(values)
            ]
            method = self._model.query_embed if query else self._model.passage_embed
            vectors = [vector.tolist() for vector in method(values)]
            if len(vectors) != len(values) or any(len(v) != self.dimension for v in vectors):
                raise RuntimeError("Embedding dimension does not match the pinned profile")  # noqa: TRY003
            return vectors

    async def embed(self, values, query=False):
        if not values:
            return []
        return await asyncio.to_thread(self._embed, values, query)

    async def embed_passages(self, values, bodies):
        return await asyncio.to_thread(self._embed, values, False, bodies)


def _fit_input(tokenizer, maximum, value, body):
    if len(tokenizer.encode(value).ids) <= maximum:
        return value
    if body is None or len(tokenizer.encode(body).ids) > maximum:
        raise ContentError("Embedding input exceeds the model token limit; reduce chunk size or query length")  # noqa: TRY003
    if not value.endswith(body):
        raise ContentError("Embedding input must include the full document body")  # noqa: TRY003
    prefix = value.removesuffix(body).rstrip("\n")
    low, high = 0, len(prefix)
    while low < high:
        mid = (low + high + 1) // 2
        if len(tokenizer.encode(prefix[:mid] + "\n" + body).ids) <= maximum:
            low = mid
        else:
            high = mid - 1
    return prefix[:low] + "\n" + body if low else body
