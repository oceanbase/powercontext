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

"""Pinned local embedding models, with explicit file, input and dimension checks."""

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
# Every pinned model embeds passages and queries without an instruction prefix and rejects
# over-long input instead of truncating it. The string is part of each profile identity.
_INPUT_RULES = "passage_embed/query_embed;reject-overlong"


@dataclass(frozen=True)
class ModelPin:
    """One FastEmbed model resolved to exact Hugging Face files."""

    model: str
    repository: str
    revision: str
    dimension: int
    weights: str
    # Every file FastEmbed reads from the snapshot, with its SHA-256 at ``revision``.
    files: dict[str, str]


PINNED_MODELS = {
    pin.model: pin
    for pin in (
        ModelPin(
            model=DEFAULT_MODEL,
            repository="Qdrant/bge-small-zh-v1.5",
            revision="46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
            dimension=512,
            weights="model_optimized.onnx",
            files={
                "config.json": "9088751d39abbf86ec3d19ffca92ad62ad19075f7e59712e6c71217fa125d1d3",
                "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
                "tokenizer_config.json": "e6f3b96db926a37d4039995fbf5ad17de158dfb8f6343d607e4dbaad18d75f5a",
                "special_tokens_map.json": "b6d346be366a7d1d48332dbc9fdf3bf8960b5d879522b7799ddba59e76237ee3",
                "model_optimized.onnx": "1294ea4b6331115a353d81f96b85e8c8d7fdcc284453d5b2fab5b016230aad38",
            },
        ),
        ModelPin(
            model="BAAI/bge-small-en-v1.5",
            repository="Qdrant/bge-small-en-v1.5-onnx-Q",
            revision="aa8f8b060edb00e03bfdd08813a2949946c8ba55",
            dimension=384,
            weights="model_optimized.onnx",
            files={
                "config.json": "13582bcf2effc85b7bf3d3f5532e686bc1c9ce86bb009d10f0ec33cbe92299dd",
                "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
                "tokenizer_config.json": "0b29c7bfc889e53b36d9dd3e686dd4300f6525110eaa98c76a5dafceb2029f53",
                "special_tokens_map.json": "5d5b662e421ea9fac075174bb0688ee0d9431699900b90662acd44b2a350503a",
                "model_optimized.onnx": "51f1bd0addd6e859e42c2c8021a5e5461385bb676a649f4b269aa445449f2431",
            },
        ),
    )
}


def resolve_model(model: str | None) -> ModelPin:
    """Return the pin for a ``POWERCONTEXT_KB_MODEL`` value; unset or empty selects the default."""
    selected = model or DEFAULT_MODEL
    pin = PINNED_MODELS.get(selected)
    if pin is None:
        supported = ", ".join(PINNED_MODELS)
        raise ValueError(  # noqa: TRY003
            f"POWERCONTEXT_KB_MODEL={selected!r} is not a pinned knowledge-base embedding model. "
            f"Set it to one of: {supported}, or unset it to use {DEFAULT_MODEL}"
        )
    return pin


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class Embedding:
    def __init__(self, model, cache):
        pin = resolve_model(model)
        from fastembed import TextEmbedding

        fastembed = importlib.metadata.version("fastembed")
        matches = [m for m in TextEmbedding.list_supported_models() if m["model"] == pin.model]
        if len(matches) != 1:
            raise ValueError(f"FastEmbed {fastembed} does not provide the pinned model {pin.model}")  # noqa: TRY003
        described = (matches[0]["dim"], (matches[0].get("sources") or {}).get("hf"), matches[0].get("model_file"))
        if described != (pin.dimension, pin.repository, pin.weights):
            raise ValueError(  # noqa: TRY003
                f"FastEmbed {fastembed} describes {pin.model} as {described}, which differs from its pin "
                f"{(pin.dimension, pin.repository, pin.weights)}; install a FastEmbed release that matches the pin"
            )
        self.pin = pin
        self.revision = pin.revision
        self.model_name = pin.model
        self.dimension = pin.dimension
        self.cache = cache
        # Keep this formula: published documents and Scope settings store the resulting identity.
        self.profile = identity("fastembed-v1", pin.model, pin.dimension, pin.revision, fastembed, _INPUT_RULES)
        self.description = (
            f"{pin.model} ({pin.dimension} dimensions, revision {pin.revision[:12]}, FastEmbed {fastembed})"
        )
        self._model = None
        self._lock = threading.Lock()

    def _snapshot(self):
        """Locate the pinned snapshot, downloading only the listed files, and verify every file before use."""
        pin = self.pin
        snapshot = Path(self.cache) / ("models--" + pin.repository.replace("/", "--")) / "snapshots" / pin.revision
        if not all((snapshot / name).is_file() for name in pin.files):
            from huggingface_hub import snapshot_download

            snapshot = Path(
                snapshot_download(
                    pin.repository, revision=pin.revision, cache_dir=self.cache, allow_patterns=list(pin.files)
                )
            )
        for name, expected in pin.files.items():
            if _sha256(snapshot / name) != expected:
                raise RuntimeError(  # noqa: TRY003
                    f"Cached {name} for {pin.repository}@{pin.revision} does not match its pinned SHA-256; "
                    "remove that model snapshot from the knowledge-base model cache and retry"
                )
        return str(snapshot)

    def _embed(self, values, query, bodies=None):
        from fastembed import TextEmbedding

        with self._lock:
            if self._model is None:
                self._model = TextEmbedding(model_name=self.model_name, specific_model_path=self._snapshot(), threads=2)
            # Pinned models use the same unprefixed input for queries and passages. Validate
            # with a separate, non-truncating tokenizer before invoking inference.
            import tokenizers
            from fastembed.text.onnx_embedding import OnnxTextEmbedding

            model = self._model.model
            if not isinstance(model, OnnxTextEmbedding) or model.tokenizer is None:
                raise RuntimeError("Expected a loaded ONNX tokenizer")  # noqa: TRY003
            tokenizer = tokenizers.Tokenizer.from_str(model.tokenizer.to_str())
            tokenizer.no_truncation()
            maximum = model.tokenizer.truncation
            maximum = 512 if maximum is None else maximum["max_length"]
            values = [
                _fit_input(tokenizer, maximum, value, bodies[i] if bodies is not None else None)
                for i, value in enumerate(values)
            ]
            method = self._model.query_embed if query else self._model.passage_embed
            vectors = [vector.tolist() for vector in method(values)]
            if len(vectors) != len(values) or any(len(v) != self.dimension for v in vectors):
                raise RuntimeError("Embedding output does not match the pinned profile dimension")  # noqa: TRY003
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
