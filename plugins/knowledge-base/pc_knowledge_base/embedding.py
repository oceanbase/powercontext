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
_STANDARD_ONNX_FILES = (
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "model_optimized.onnx",
)


@dataclass(frozen=True, slots=True)
class PinnedModel:
    model: str
    repo_id: str
    revision: str
    dimension: int
    files: tuple[str, ...]
    query_prefix: str = ""
    passage_prefix: str = ""
    profile_rules: str = "passage_embed/query_embed;reject-overlong"

    @property
    def cache_dir_name(self) -> str:
        return "models--" + self.repo_id.replace("/", "--")


PINNED_MODELS: dict[str, PinnedModel] = {
    DEFAULT_MODEL: PinnedModel(
        model=DEFAULT_MODEL,
        repo_id="Qdrant/bge-small-zh-v1.5",
        revision="46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
        dimension=512,
        files=_STANDARD_ONNX_FILES,
    ),
    "BAAI/bge-small-en-v1.5": PinnedModel(
        model="BAAI/bge-small-en-v1.5",
        repo_id="Qdrant/bge-small-en-v1.5-onnx-Q",
        revision="aa8f8b060edb00e03bfdd08813a2949946c8ba55",
        dimension=384,
        files=_STANDARD_ONNX_FILES,
    ),
}
SUPPORTED_MODELS: tuple[str, ...] = tuple(PINNED_MODELS)


class Embedding:
    def __init__(self, model: str, cache: str):
        spec = PINNED_MODELS.get(model)
        if spec is None:
            supported = ", ".join(SUPPORTED_MODELS)
            message = f"Unsupported embedding model {model!r}. Supported POWERCONTEXT_KB_MODEL values: {supported}"
            raise ValueError(message)

        from fastembed import TextEmbedding

        matches = [m for m in TextEmbedding.list_supported_models() if m["model"] == model]
        if len(matches) != 1:
            message = f"Pinned embedding model {model!r} is not supported by the installed FastEmbed release"
            raise ValueError(message)
        meta = matches[0]
        if meta["dim"] != spec.dimension:
            message = f"Pinned dimension {spec.dimension} for {model} does not match FastEmbed metadata {meta['dim']}"
            raise RuntimeError(message)
        sources = meta.get("sources")
        hf_repo = sources.get("hf") if isinstance(sources, dict) else None
        if hf_repo != spec.repo_id:
            message = f"Pinned repository {spec.repo_id!r} for {model} does not match FastEmbed metadata {hf_repo!r}"
            raise RuntimeError(message)
        model_file = meta.get("model_file")
        if isinstance(model_file, str) and model_file not in spec.files:
            message = f"Pinned file allowlist for {model} does not include FastEmbed model file {model_file!r}"
            raise RuntimeError(message)

        self._spec = spec
        self.repo_id = spec.repo_id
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
            spec.profile_rules,
        )
        self._model = None
        self._lock = threading.Lock()

    def _embed(self, values, query, bodies=None):
        from fastembed import TextEmbedding

        with self._lock:
            if self._model is None:
                from huggingface_hub import snapshot_download

                cached = Path(self.cache) / self._spec.cache_dir_name / "snapshots" / self.revision
                files = list(self._spec.files)
                model_path = (
                    str(cached)
                    if all((cached / name).is_file() for name in files)
                    else snapshot_download(
                        self._spec.repo_id, revision=self.revision, cache_dir=self.cache, allow_patterns=files
                    )
                )
                self._model = TextEmbedding(model_name=self.model_name, specific_model_path=model_path, threads=2)
            # Validate with a separate, non-truncating tokenizer before invoking inference,
            # accounting for any model-specific query/passage prefix so text is never dropped.
            import tokenizers
            from fastembed.text.onnx_embedding import OnnxTextEmbedding

            model = self._model.model
            if not isinstance(model, OnnxTextEmbedding) or model.tokenizer is None:
                raise RuntimeError("Expected a loaded ONNX tokenizer")  # noqa: TRY003
            tokenizer = tokenizers.Tokenizer.from_str(model.tokenizer.to_str())
            tokenizer.no_truncation()
            maximum = model.tokenizer.truncation
            maximum = 512 if maximum is None else maximum["max_length"]
            input_prefix = self._spec.query_prefix if query else self._spec.passage_prefix
            values = [
                _fit_input(
                    tokenizer,
                    maximum,
                    value,
                    bodies[i] if bodies is not None else None,
                    input_prefix=input_prefix,
                )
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


def _fit_input(tokenizer, maximum, value, body, *, input_prefix=""):
    if len(tokenizer.encode(input_prefix + value).ids) <= maximum:
        return value
    if body is None or len(tokenizer.encode(input_prefix + body).ids) > maximum:
        raise ContentError("Embedding input exceeds the model token limit; reduce chunk size or query length")  # noqa: TRY003
    prefix = value.removesuffix(body).rstrip("\n")
    low, high = 0, len(prefix)
    while low < high:
        mid = (low + high + 1) // 2
        if len(tokenizer.encode(input_prefix + prefix[:mid] + "\n" + body).ids) <= maximum:
            low = mid
        else:
            high = mid - 1
    return prefix[:low] + "\n" + body if low else body
