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
import hashlib
import importlib.metadata
import threading
from dataclasses import dataclass
from pathlib import Path

from pc_knowledge_base.content import ContentError
from pc_knowledge_base.models import identity

DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"


@dataclass(frozen=True)
class ModelSpec:
    repository: str
    revision: str
    dimension: int
    files: dict[str, str]

    def snapshot(self, cache):
        from huggingface_hub import snapshot_download

        root = Path(cache) / ("models--" + self.repository.replace("/", "--")) / "snapshots" / self.revision
        if not all((root / name).is_file() for name in self.files):
            root = Path(
                snapshot_download(
                    self.repository, revision=self.revision, cache_dir=cache, allow_patterns=list(self.files)
                )
            )
        # 缓存目录名称并不能证明其中的权重和分词器属于同一版本。
        for name, expected in self.files.items():
            with (root / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise RuntimeError(f"Invalid pinned model file {name}. Restore the selected model snapshot.")  # noqa: TRY003
        return root


MODELS = {
    DEFAULT_MODEL: ModelSpec(
        "Qdrant/bge-small-zh-v1.5",
        "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
        512,
        {
            "config.json": "9088751d39abbf86ec3d19ffca92ad62ad19075f7e59712e6c71217fa125d1d3",
            "special_tokens_map.json": "b6d346be366a7d1d48332dbc9fdf3bf8960b5d879522b7799ddba59e76237ee3",
            "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
            "tokenizer_config.json": "e6f3b96db926a37d4039995fbf5ad17de158dfb8f6343d607e4dbaad18d75f5a",
            "model_optimized.onnx": "1294ea4b6331115a353d81f96b85e8c8d7fdcc284453d5b2fab5b016230aad38",
        },
    ),
    "BAAI/bge-small-en-v1.5": ModelSpec(
        "Qdrant/bge-small-en-v1.5-onnx-Q",
        "aa8f8b060edb00e03bfdd08813a2949946c8ba55",
        384,
        {
            "config.json": "13582bcf2effc85b7bf3d3f5532e686bc1c9ce86bb009d10f0ec33cbe92299dd",
            "special_tokens_map.json": "5d5b662e421ea9fac075174bb0688ee0d9431699900b90662acd44b2a350503a",
            "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
            "tokenizer_config.json": "0b29c7bfc889e53b36d9dd3e686dd4300f6525110eaa98c76a5dafceb2029f53",
            "model_optimized.onnx": "51f1bd0addd6e859e42c2c8021a5e5461385bb676a649f4b269aa445449f2431",
        },
    ),
}


class Embedding:
    def __init__(self, model, cache):
        from fastembed import TextEmbedding

        if model not in MODELS:
            raise ValueError("Set POWERCONTEXT_KB_MODEL to one of " + ", ".join(MODELS))
        self.spec = MODELS[model]
        matches = [m for m in TextEmbedding.list_supported_models() if m["model"] == model]
        if (
            len(matches) != 1
            or matches[0]["dim"] != self.spec.dimension
            or matches[0]["sources"]["hf"] != self.spec.repository
            or matches[0]["model_file"] not in self.spec.files
        ):
            raise ValueError("Installed FastEmbed metadata differs from the pinned model")  # noqa: TRY003
        self.revision = self.spec.revision
        self.model_name = model
        self.dimension = self.spec.dimension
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
                model_path = str(self.spec.snapshot(self.cache))
                self._model = TextEmbedding(model_name=self.model_name, specific_model_path=model_path, threads=2)
            # 两个模型均不添加前缀。推理前用禁用截断的独立分词器验证完整输入。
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
    prefix = value.removesuffix(body).rstrip("\n")
    low, high = 0, len(prefix)
    while low < high:
        mid = (low + high + 1) // 2
        if len(tokenizer.encode(prefix[:mid] + "\n" + body).ids) <= maximum:
            low = mid
        else:
            high = mid - 1
    return prefix[:low] + "\n" + body if low else body
