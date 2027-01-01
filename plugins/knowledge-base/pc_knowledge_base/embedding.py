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

"""Independently configured local FastEmbed models, with pinned revisions and input/dimension checks."""

from __future__ import annotations

import asyncio
import importlib.metadata
import threading
from dataclasses import dataclass
from pathlib import Path

from pc_knowledge_base.content import ContentError
from pc_knowledge_base.models import identity

DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"
_INPUT_RULE = "passage_embed/query_embed;reject-overlong"
_REQUIRED_FILES = (
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "model_optimized.onnx",
)


@dataclass(frozen=True)
class PinnedEmbeddingModel:
    """Immutable pinning contract for one supported local FastEmbed model."""

    model_name: str
    repo_id: str
    revision: str
    dimension: int
    files: tuple[str, ...] = _REQUIRED_FILES
    input_rule: str = _INPUT_RULE
    max_tokens: int = 512

    @property
    def cache_dir_name(self) -> str:
        return "models--" + self.repo_id.replace("/", "--")


PINNED_MODELS: dict[str, PinnedEmbeddingModel] = {
    "BAAI/bge-small-zh-v1.5": PinnedEmbeddingModel(
        model_name="BAAI/bge-small-zh-v1.5",
        repo_id="Qdrant/bge-small-zh-v1.5",
        revision="46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
        dimension=512,
    ),
    "BAAI/bge-small-en-v1.5": PinnedEmbeddingModel(
        model_name="BAAI/bge-small-en-v1.5",
        repo_id="Qdrant/bge-small-en-v1.5-onnx-Q",
        revision="aa8f8b060edb00e03bfdd08813a2949946c8ba55",
        dimension=384,
    ),
}


def resolve_pinned_model(model: str) -> PinnedEmbeddingModel:
    """Resolve one supported POWERCONTEXT_KB_MODEL value or fail with an actionable message."""
    spec = PINNED_MODELS.get(model)
    if spec is None:
        supported = ", ".join(sorted(PINNED_MODELS))
        raise ValueError(  # noqa: TRY003
            f"Unsupported POWERCONTEXT_KB_MODEL {model!r}; supported pinned models: {supported}"
        )
    return spec


class Embedding:
    def __init__(self, model: str, cache: str | Path) -> None:
        from fastembed import TextEmbedding

        spec = resolve_pinned_model(model)
        matches = [m for m in TextEmbedding.list_supported_models() if m["model"] == model]
        if len(matches) != 1:
            raise ValueError(  # noqa: TRY003
                f"Pinned embedding model {model!r} is not available in the installed FastEmbed catalog"
            )
        entry = matches[0]
        actual_dim = entry["dim"]
        if actual_dim != spec.dimension:
            raise ValueError(  # noqa: TRY003
                f"Pinned embedding dimension mismatch for {model!r}: expected {spec.dimension}, got {actual_dim}"
            )
        actual_repo = (entry.get("sources") or {}).get("hf")
        if actual_repo != spec.repo_id:
            raise ValueError(  # noqa: TRY003
                f"Pinned embedding repository mismatch for {model!r}: expected {spec.repo_id!r}, got {actual_repo!r}"
            )
        self.spec = spec
        self.repo_id = spec.repo_id
        self.revision = spec.revision
        self.files = spec.files
        self.max_tokens = spec.max_tokens
        self.model_name = spec.model_name
        self.dimension = spec.dimension
        self.cache = cache
        self.profile = identity(
            "fastembed-v1",
            spec.model_name,
            self.dimension,
            self.revision,
            importlib.metadata.version("fastembed"),
            spec.input_rule,
        )
        self._model = None
        self._resolved_model_path: str | None = None
        self._lock = threading.Lock()

    def _model_path(self) -> str:
        from huggingface_hub import snapshot_download

        cached = Path(self.cache) / self.spec.cache_dir_name / "snapshots" / self.revision
        if all((cached / name).is_file() for name in self.files):
            return str(cached)
        return snapshot_download(
            self.repo_id,
            revision=self.revision,
            cache_dir=self.cache,
            allow_patterns=list(self.files),
        )

    def _embed(self, values, query, bodies=None):
        from fastembed import TextEmbedding

        with self._lock:
            if self._model is None:
                model_path = self._model_path()
                self._resolved_model_path = model_path
                self._model = TextEmbedding(model_name=self.model_name, specific_model_path=model_path, threads=2)
            # Validate with a separate, non-truncating tokenizer before invoking inference so
            # neither document bodies nor queries are silently truncated past the pinned limit.
            import tokenizers
            from fastembed.text.onnx_embedding import OnnxTextEmbedding

            model = self._model.model
            if not isinstance(model, OnnxTextEmbedding) or model.tokenizer is None:
                raise RuntimeError("Expected a loaded ONNX tokenizer")  # noqa: TRY003
            if hasattr(model.tokenizer, "to_str"):
                tokenizer = tokenizers.Tokenizer.from_str(model.tokenizer.to_str())
            elif self._resolved_model_path is not None:
                tokenizer = tokenizers.Tokenizer.from_file(str(Path(self._resolved_model_path) / "tokenizer.json"))
            else:
                raise RuntimeError("Expected a resolved model path for tokenizer validation")  # noqa: TRY003
            if hasattr(tokenizer, "no_truncation"):
                tokenizer.no_truncation()
            else:
                tokenizer.truncation = None
            truncation = getattr(model.tokenizer, "truncation", None)
            if isinstance(truncation, dict):
                maximum = min(self.max_tokens, int(truncation["max_length"]))
            elif truncation is not None and hasattr(truncation, "max_length"):
                maximum = min(self.max_tokens, int(truncation.max_length))
            else:
                maximum = self.max_tokens
            encoder = tokenizer if hasattr(tokenizer, "encode") else tokenizer.compile()
            values = [
                _fit_input(encoder, maximum, value, bodies[i] if bodies is not None else None)
                for i, value in enumerate(values)
            ]
            method = self._model.query_embed if query else self._model.passage_embed
            vectors = [vector.tolist() for vector in method(values)]
            if any(len(v) != self.dimension for v in vectors):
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
