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

"""Opt-in splitting and pooling for document embeddings."""

import re
from bisect import bisect_left
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

from powercontext.builtin.artifacts.memory.canonical import normalize_embedding
from powercontext.builtin.inference.budget import EmbeddingBudget, plan_embedding_batches
from powercontext.builtin.inference.errors import InferenceError, InvalidInferenceOutputError
from powercontext.builtin.inference.models import EmbeddingVector
from powercontext.builtin.inference.tokens import TokenEstimator, resolve_token_estimator
from powercontext.builtin.processing_diagnostics import is_context_overflow

_EmbedBatch = Callable[[tuple[str, ...]], Awaitable[tuple[EmbeddingVector, ...]]]
_Part = tuple[int, str]
_BOUNDARIES = (
    re.compile(r"\r?\n(?:[ \t]*\r?\n)+"),
    re.compile(r"\r?\n"),
    re.compile(r"[。！？!?]+|\.(?=\s)"),  # noqa: RUF001
)


def _split(text: str, estimator: TokenEstimator) -> tuple[str, ...]:
    """Prefer paragraphs, then lines, then sentences. Keep punctuation with its sentence."""
    text = text.strip()

    def balance(cut: int) -> int:
        return estimator.estimate(text[:cut].rstrip()) - estimator.estimate(text[cut:].lstrip())

    middle = len(text) // 2
    for boundary in _BOUNDARIES:
        cuts = [match.end() for match in boundary.finditer(text) if match.end() < len(text)]
        if cuts:
            # The token balance increases with the cut position. Only the two cuts around zero can be closest.
            index = bisect_left(cuts, 0, key=balance)
            middle = min(cuts[max(0, index - 1) : index + 1], key=lambda cut: abs(balance(cut)))
            break
    return tuple(part for part in (text[:middle].rstrip(), text[middle:].lstrip()) if part)


def _fit(text: str, estimator: TokenEstimator, limit: int | None) -> Iterator[str]:
    if limit is None or estimator.estimate(text) <= limit or len(text) <= 1:
        yield text
        return
    for part in _split(text, estimator):
        yield from _fit(part, estimator, limit)


async def _embed_batch(
    parts: tuple[_Part, ...], request: _EmbedBatch, estimator: TokenEstimator
) -> AsyncIterator[tuple[int, str, EmbeddingVector]]:
    pending = [parts]
    while pending:
        batch = pending.pop()
        try:
            vectors = await request(tuple(text for _, text in batch))
        except InferenceError as error:
            if not is_context_overflow(error):
                raise
            # A batch limit can reject perfectly valid documents. Isolate the input before splitting it.
            if len(batch) > 1:
                middle = len(batch) // 2
                pending.extend((batch[middle:], batch[:middle]))
            else:
                index, text = batch[0]
                if len(text) <= 1:
                    raise
                for part in reversed(_split(text, estimator)):
                    pending.append(((index, part),))
            continue
        for (index, text), vector in zip(batch, vectors, strict=True):
            yield index, text, vector


async def embed_long_documents(
    texts: tuple[str, ...], *, budget: EmbeddingBudget, batch_size: int, request: _EmbedBatch
) -> tuple[EmbeddingVector, ...]:
    """Return one vector per document. The caller meters each request and returns validated vectors."""
    estimator = resolve_token_estimator(budget.estimator)
    limits = (budget.max_input_tokens_per_text, budget.max_input_tokens_per_batch)
    limit = min((value for value in limits if value is not None), default=None)
    parts = tuple((index, part) for index, text in enumerate(texts) for part in _fit(text, estimator, limit))
    batches = plan_embedding_batches(budget, tuple(part for _, part in parts), batch_size)
    output: list[EmbeddingVector] = [()] * len(texts)
    sums: dict[int, list[float]] = {}
    offset = 0
    for batch in batches:
        async for index, part, vector in _embed_batch(parts[offset : offset + len(batch)], request, estimator):
            if part == texts[index]:
                output[index] = vector
                continue
            # Weight the final pieces, including provider retries. Normalizing intermediate
            # results would change the relative contribution of unevenly split pieces.
            weight = estimator.estimate(part)
            if index not in sums:
                sums[index] = [0.0] * len(vector)
            total = sums[index]
            for axis, value in enumerate(vector):
                total[axis] += weight * value
        offset += len(batch)
    for index, total in sums.items():
        # Dividing by the total weight has no effect after L2 normalization.
        try:
            output[index] = normalize_embedding(total, dimension=len(total))
        except ValueError:
            raise InvalidInferenceOutputError("embed", "cannot normalize the pooled document vector") from None
    return tuple(output)
