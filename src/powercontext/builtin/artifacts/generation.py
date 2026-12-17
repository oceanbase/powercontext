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

"""Shared bounded input contract for reviewed Artifact generation."""

from __future__ import annotations

import json
from enum import StrEnum
from functools import lru_cache

from pydantic import BaseModel, Field

MAX_GENERATION_EVIDENCE = 32
MAX_GENERATION_EVIDENCE_CHARS = 64_000


@lru_cache(maxsize=64)
def generation_schemas_json(input_type: type[BaseModel], output_type: type[BaseModel], /) -> str:
    """Share immutable contract schemas between prompt digests and stage accounting.

    The typed contracts are fixed for the process. Keep instructions, examples
    and Scope selections out of the cache, including for reusable workers.
    """
    schemas = {"input_schema": input_type.model_json_schema(), "output_schema": output_type.model_json_schema()}
    return json.dumps(schemas, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class GenerationEvidenceKind(StrEnum):
    """Exact evidence kind exposed to a generation model."""

    SOURCE = "source"
    ARTIFACT = "artifact"


class GenerationEvidence(BaseModel):
    """One exact evidence projection.

    Evidence that does not fit the contract bound is rejected before generation
    instead of being shortened, so a Candidate never reflects partial evidence.
    """

    evidence_id: str
    kind: GenerationEvidenceKind
    content: str = Field(min_length=1, max_length=MAX_GENERATION_EVIDENCE_CHARS)


class ArtifactGenerationInput(BaseModel):
    """A bounded, caller-selected evidence set with an optional exact target."""

    evidence: tuple[GenerationEvidence, ...] = Field(min_length=1, max_length=MAX_GENERATION_EVIDENCE)
    target_evidence_id: str | None = None


__all__ = [
    "MAX_GENERATION_EVIDENCE",
    "MAX_GENERATION_EVIDENCE_CHARS",
    "ArtifactGenerationInput",
    "GenerationEvidence",
    "GenerationEvidenceKind",
]
