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

"""Bounded full-content signatures and deterministic related proposal groups."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from math import sqrt

from powercontext.builtin.artifacts.search import analyze_text, fts_query_requirements, lexical_query_words
from powercontext.builtin.artifacts.topic_memory.fusion import admits_topic_memory_vector_distance
from powercontext.builtin.artifacts.topic_memory.generation import MAX_TOPIC_MEMORY_STAGE_ITEMS, TopicMemoryProposal
from powercontext.builtin.artifacts.topic_memory.models import (
    MAX_TOPIC_MEMORY_QUERY_LENGTH,
    MAX_TOPIC_MEMORY_QUERY_TERMS,
    TopicMemoryContent,
)
from powercontext.builtin.inference import EmbeddingVector


@dataclass(frozen=True, slots=True)
class TopicMemorySignature:
    """One bounded query derived by scanning every content field."""

    lexical: str
    vector: EmbeddingVector | None = None


def topic_memory_lexical_signature(content: TopicMemoryContent, /) -> str:
    """Select weighted terms after scanning the full title, summary, and detail."""

    weighted: Counter[str] = Counter()
    first: dict[str, tuple[int, int]] = {}
    for field_order, (weight, value) in enumerate(((8, content.title), (4, content.summary), (1, content.detail))):
        for position, term in enumerate(lexical_query_words(value)):
            weighted[term] += weight
            first.setdefault(term, (field_order, position))
    ordered = sorted(weighted, key=lambda term: (-weighted[term], first[term], term.encode()))
    selected: list[str] = []
    characters = 0
    for word in ordered[:MAX_TOPIC_MEMORY_QUERY_TERMS]:
        term = f'"{word}"'
        additional = len(term) + int(bool(selected))
        if characters + additional > MAX_TOPIC_MEMORY_QUERY_LENGTH:
            continue
        selected.append(term)
        characters += additional
    return " ".join(selected)


def topic_memory_vector_centroid(
    topic_vector: EmbeddingVector,
    chunks: tuple[tuple[int, EmbeddingVector], ...],
    /,
    *,
    topic_length: int,
) -> EmbeddingVector:
    """Return a normalized length-weighted centroid in fixed memory."""

    dimension = len(topic_vector)
    if dimension < 1 or any(len(vector) != dimension for _, vector in chunks):
        raise ValueError("Topic Memory centroid vectors must share a positive dimension")  # noqa: TRY003
    normalized_topic_length = max(1, topic_length)
    total_weight = normalized_topic_length + sum(max(1, length) for length, _ in chunks)
    values = [component * normalized_topic_length / total_weight for component in topic_vector]
    for length, vector in chunks:
        weight = max(1, length) / total_weight
        for index, component in enumerate(vector):
            values[index] += component * weight
    norm = sqrt(sum(component * component for component in values))
    if norm == 0:
        raise ValueError("Topic Memory centroid must not be zero")  # noqa: TRY003
    return tuple(component / norm for component in values)


def topic_memory_related_components(  # noqa: C901
    proposals: tuple[TopicMemoryProposal, ...],
    /,
    *,
    secondary_candidates: tuple[frozenset[str], ...],
    vectors: tuple[EmbeddingVector | None, ...] = (),
    signatures: tuple[str, ...] | None = None,
) -> tuple[tuple[int, ...], ...]:
    """Build bounded connected components from shared targets and bidirectional similarity."""

    if len(proposals) > MAX_TOPIC_MEMORY_STAGE_ITEMS or len(secondary_candidates) != len(proposals):
        raise ValueError("Topic Memory relatedness input exceeds its bounded contract")  # noqa: TRY003
    if vectors and len(vectors) != len(proposals):
        raise ValueError("Topic Memory relatedness vectors must cover every proposal")  # noqa: TRY003
    if signatures is not None and len(signatures) != len(proposals):
        raise ValueError("Topic Memory relatedness signatures must cover every proposal")  # noqa: TRY003
    parents = list(range(len(proposals)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parents[max(left_root, right_root)] = min(left_root, right_root)

    if signatures is None:
        signatures = tuple(topic_memory_lexical_signature(proposal.content) for proposal in proposals)
    lexical_reqs: list[tuple[frozenset[str], int] | None] = [None] * len(proposals)
    content_tokens: list[frozenset[str] | None] = [None] * len(proposals)

    def _proposal_req(index: int) -> tuple[frozenset[str], int]:
        cached = lexical_reqs[index]
        if cached is None:
            terms, required = fts_query_requirements(signatures[index])
            cached = (frozenset(terms), required)
            lexical_reqs[index] = cached
        return cached

    def _proposal_tokens(index: int) -> frozenset[str]:
        cached = content_tokens[index]
        if cached is None:
            cached = frozenset(analyze_text(_content_text(proposals[index].content)).split())
            content_tokens[index] = cached
        return cached

    for left in range(len(proposals)):
        for right in range(left + 1, len(proposals)):
            if find(left) == find(right):
                continue
            if (
                proposals[left].candidate_id is not None
                and proposals[left].candidate_id == proposals[right].candidate_id
            ):
                union(left, right)
                continue
            if secondary_candidates[left] & secondary_candidates[right]:
                union(left, right)
                continue
            lexical = False
            if signatures[left] and signatures[right]:
                left_terms, left_required = _proposal_req(left)
                right_terms, right_required = _proposal_req(right)
                if left_terms and right_terms:
                    lexical = (
                        len(left_terms.intersection(_proposal_tokens(right))) >= left_required
                        and len(right_terms.intersection(_proposal_tokens(left))) >= right_required
                    )
            semantic = False
            left_vector = None if not vectors else vectors[left]
            right_vector = None if not vectors else vectors[right]
            if left_vector is not None and right_vector is not None:
                distance = sqrt(sum((a - b) ** 2 for a, b in zip(left_vector, right_vector, strict=True)))
                semantic = admits_topic_memory_vector_distance(distance)
            if lexical or semantic:
                union(left, right)

    groups: dict[int, list[int]] = {}
    for index in range(len(proposals)):
        groups.setdefault(find(index), []).append(index)
    components = tuple(tuple(indices) for _, indices in sorted(groups.items()))
    if any(len(component) > MAX_TOPIC_MEMORY_STAGE_ITEMS for component in components):
        raise ValueError("Topic Memory related component exceeds its bounded contract")  # noqa: TRY003
    return components


def _content_text(content: TopicMemoryContent) -> str:
    return f"{content.title}\n{content.summary}\n{content.detail}"


__all__ = [
    "TopicMemorySignature",
    "topic_memory_lexical_signature",
    "topic_memory_related_components",
    "topic_memory_vector_centroid",
]
