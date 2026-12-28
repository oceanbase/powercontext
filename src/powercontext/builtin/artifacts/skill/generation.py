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

"""Typed generation owned by the managed Skill Artifact Family."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Protocol

from pydantic import BaseModel, Field, ValidationError, model_validator

from powercontext.builtin.artifacts.generation import ArtifactGenerationInput, GenerationEvidenceKind
from powercontext.builtin.artifacts.skill.models import Skill, SkillContent
from powercontext.builtin.artifacts.skill.package import (
    SKILL_NAME_PATTERN,
    build_instruction_skill_package,
    validate_allowed_tools,
)
from powercontext.builtin.inference import GenerationResult, InvalidInferenceOutputError, StructuredGenerator

# Only the exact target can supply an unchanged legacy declaration during model retries.
_TARGET_ALLOWED_TOOLS: ContextVar[str | None] = ContextVar("skill_target_allowed_tools", default=None)


class _GeneratedSkillContent(SkillContent):
    """Model-authored instruction content cannot claim an existing package snapshot."""

    package: None = None
    name: str = Field(min_length=1, max_length=64, pattern=SKILL_NAME_PATTERN)

    @model_validator(mode="after")
    def require_standard_package(self) -> _GeneratedSkillContent:
        # Reject invalid names/frontmatter while model retries are still available, before proposing a write.
        if self.allowed_tools != _TARGET_ALLOWED_TOOLS.get():
            validate_allowed_tools(self.allowed_tools)
        build_instruction_skill_package(self)
        return self


class SkillGenerationOutput(BaseModel):
    """A typed managed Skill proposal or an explicit no-op."""

    proposal: _GeneratedSkillContent | None = None


class SkillGenerator(Protocol):
    """Generate at most one complete managed Skill proposal."""

    async def generate(self, value: ArtifactGenerationInput, /) -> SkillContent | None: ...


class LLMSkillGenerator:
    """Validate schema-bound managed Skill model output."""

    def __init__(
        self,
        generator: StructuredGenerator[ArtifactGenerationInput, SkillGenerationOutput],
    ) -> None:
        self._generator = generator

    async def generate(self, value: ArtifactGenerationInput, /) -> SkillContent | None:
        inherited = None
        for item in value.evidence:
            if item.evidence_id == value.target_evidence_id and item.kind == GenerationEvidenceKind.ARTIFACT:
                inherited = Skill.model_validate_json(item.content).content.allowed_tools
                break
        token = _TARGET_ALLOWED_TOOLS.set(inherited)
        try:
            result = await self._generator.generate(value)
            return _validated_output(result).proposal
        finally:
            _TARGET_ALLOWED_TOOLS.reset(token)


def _validated_output(result: GenerationResult[SkillGenerationOutput]) -> SkillGenerationOutput:
    if not isinstance(result, GenerationResult):
        raise InvalidInferenceOutputError("skill-generate", "generator returned the wrong output type")
    try:
        return SkillGenerationOutput.model_validate(result.output)
    except ValidationError as error:
        raise InvalidInferenceOutputError("skill-generate", "generator returned invalid typed content") from error


__all__ = ["LLMSkillGenerator", "SkillGenerationOutput", "SkillGenerator"]
