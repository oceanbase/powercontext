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

"""Scope-owned operational Prompt content and immutable runtime selections."""

from __future__ import annotations

import json
import unicodedata
from typing import Annotated, ClassVar, Literal

import rfc8785
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from powercontext.artifacts import Artifact, ArtifactRef

MAX_PROMPT_INSTRUCTIONS = 32_768
MAX_PROMPT_DEMONSTRATIONS = 50
MAX_DEMONSTRATION_BYTES = 64 * 1024
MAX_PROMPT_BYTES = 256 * 1024
MAX_SYSTEM_PROMPT_BYTES = MAX_PROMPT_BYTES
SYSTEM_PROMPT_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"

PromptKey = Literal[
    "atomic_memory.extract",
    "atomic_memory.reconcile",
    "memory.extract",
    "memory.rerank",
    "experience.incubate",
    "experience.generate",
    "skill.generate",
    "handoff.generate",
    "topic_memory.probe",
    "topic_memory.global",
    "topic_memory.planner",
    "topic_memory.evolve",
    "topic_memory.temporary",
    "topic_memory.reduce",
    "topic_memory.reconcile",
    "profile.generate",
]
PROMPT_KEYS: tuple[PromptKey, ...] = (
    "atomic_memory.extract",
    "atomic_memory.reconcile",
    "memory.extract",
    "memory.rerank",
    "experience.incubate",
    "experience.generate",
    "skill.generate",
    "handoff.generate",
    "topic_memory.probe",
    "topic_memory.global",
    "topic_memory.planner",
    "topic_memory.evolve",
    "topic_memory.temporary",
    "topic_memory.reduce",
    "topic_memory.reconcile",
    "profile.generate",
)


class _PromptValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class PromptDemonstration(_PromptValue):
    """One complete operation input and its desired, schema-valid output."""

    input: JsonValue
    expected_output: JsonValue

    @model_validator(mode="after")
    def require_bounded_json(self) -> PromptDemonstration:
        if len(rfc8785.dumps(self.model_dump(mode="json"))) > MAX_DEMONSTRATION_BYTES:
            raise ValueError("demonstration exceeds the canonical JSON size limit")  # noqa: TRY003
        return self


class SystemPromptEntry(_PromptValue):
    """Deployment-owned default guidance, addressable by a stable identifier."""

    # Prompt compilation includes the version in RFC 8785 canonical JSON.
    version: Annotated[int, Field(ge=1, le=2**53 - 1)]
    keys: dict[PromptKey, str] = Field(repr=False)

    @field_validator("keys")
    @classmethod
    def normalize_keys(cls, value: dict[PromptKey, str]) -> dict[PromptKey, str]:
        if not value or any(not key.startswith(("atomic_memory.", "topic_memory.", "profile.")) for key in value):
            raise ValueError("deployment guidance requires at least one supported Prompt key")  # noqa: TRY003
        normalized = {key: unicodedata.normalize("NFC", text).strip() for key, text in value.items()}
        if any(not text for text in normalized.values()):
            raise ValueError("system prompt text must not be blank")  # noqa: TRY003
        if len(rfc8785.dumps({str(key): text for key, text in normalized.items()})) > MAX_SYSTEM_PROMPT_BYTES:
            raise ValueError("system prompt exceeds the canonical JSON size limit")  # noqa: TRY003
        return normalized


class PromptContent(_PromptValue):
    """Canonical content; typed demonstration compatibility belongs to its Definition."""

    schema_version: Literal["powercontext.prompt.v1"]
    mode: Literal["auto", "custom"]
    instructions: Annotated[str, Field(max_length=MAX_PROMPT_INSTRUCTIONS)]
    demonstrations: Annotated[tuple[PromptDemonstration, ...], Field(max_length=MAX_PROMPT_DEMONSTRATIONS)]

    @field_validator("instructions")
    @classmethod
    def normalize_instructions(cls, value: str) -> str:
        return unicodedata.normalize("NFC", value).strip()

    @model_validator(mode="after")
    def require_valid_mode_and_size(self) -> PromptContent:
        if self.mode == "auto" and (self.instructions or self.demonstrations):
            raise ValueError("Auto requires empty instructions and demonstrations")  # noqa: TRY003
        if self.mode == "custom" and not self.instructions:
            raise ValueError("Custom requires non-blank instructions")  # noqa: TRY003
        if len(rfc8785.dumps(self.model_dump(mode="json"))) > MAX_PROMPT_BYTES:
            raise ValueError("Prompt exceeds the canonical JSON size limit")  # noqa: TRY003
        return self


class Prompt(Artifact[PromptContent]):
    """One immutable operational Prompt revision in an existing Scope."""

    family: ClassVar[str] = "prompt"
    model_config = ConfigDict(frozen=True)


class PromptAssignmentContent(_PromptValue):
    schema_version: Literal["powercontext.prompt-assignment.v1"] = "powercontext.prompt-assignment.v1"
    entry_id: Annotated[str | None, Field(pattern=SYSTEM_PROMPT_ID_PATTERN)]


class PromptAssignment(Artifact[PromptAssignmentContent]):
    """Deployment-owned Scope assignment stored separately from operational Prompts."""

    family: ClassVar[str] = "powercontext.prompt-assignment"
    model_config = ConfigDict(frozen=True)


class LegacyPromptAssignment(PromptAssignment):
    """Read assignments saved by the preview implementation."""

    family: ClassVar[str] = "prompt-assignment"


PROMPT_ASSIGNMENT_ID = "deployment"


def assignment_storage_family(family: str, artifact_id: str, content: bytes) -> str | None:
    """Identify deployment assignment records while leaving historical plugin payloads opaque."""
    if artifact_id != PROMPT_ASSIGNMENT_ID:
        return None
    if family == PromptAssignment.family:
        return family
    if family == LegacyPromptAssignment.family:
        payload = json.loads(content)
        if isinstance(payload, dict) and payload.get("schema_version") == "powercontext.prompt-assignment.v1":
            return family
    return None


class PromptCapability(_PromptValue):
    """Deployment metadata, independent of any Scope's persisted selection."""

    status: Literal["supported", "disabled", "unsupported"]
    reason: Literal["operation_disabled", "provider_not_configured", "injected_component"] | None
    definition_version: str
    builtin_version: str
    builtin_profile: Literal["coding", "conversation"] | None


class PromptInstructions(_PromptValue):
    """Readable guidance, independent of the persisted Auto representation."""

    instructions: str = Field(repr=False)
    demonstrations: tuple[PromptDemonstration, ...] = Field(repr=False)


class BuiltinPromptInstructions(_PromptValue):
    version: str
    profile: Literal["coding", "conversation"] | None
    instructions: str = Field(repr=False)


class PromptConfiguration(_PromptValue):
    """A scoped read view; reading it never validates or executes model output."""

    scope_id: str
    prompt_key: PromptKey
    status: Literal["supported", "disabled", "unsupported"]
    reason: Literal["operation_disabled", "provider_not_configured", "injected_component"] | None
    mode: Literal["auto", "custom"]
    system_prompt_id: str | None = None
    system_prompt_version: int | None = None
    deployment_entry_missing: bool = False
    artifact: ArtifactRef | None
    effective: PromptInstructions | None
    builtin: BuiltinPromptInstructions | None


class GeneratePromptDemonstrations(_PromptValue):
    """Generate suggestions without changing a Prompt head."""

    instructions: Annotated[str, Field(min_length=1, max_length=MAX_PROMPT_INSTRUCTIONS)]
    demonstration_count: Annotated[int, Field(ge=1, le=20)]

    @field_validator("instructions")
    @classmethod
    def normalize_instructions(cls, value: str) -> str:
        normalized = unicodedata.normalize("NFC", value).strip()
        if not normalized:
            raise ValueError("instructions must not be blank")  # noqa: TRY003
        return normalized


class PromptDemonstrationResult(_PromptValue):
    prompt_key: PromptKey
    demonstrations: tuple[PromptDemonstration, ...]


class ResolvedPrompt(_PromptValue):
    """One selection frozen before inference, including every model retry."""

    scope_id: str
    key: PromptKey
    definition_version: str
    builtin_version: str
    selection: Literal["built_in", "artifact"]
    artifact: ArtifactRef | None
    selected_version: str
    system_prompt_id: str | None = None
    system_prompt_version: int | None = None
    system_prompt_instructions: str | None = Field(default=None, repr=False)
    compiled_digest: str
    instructions: str = Field(repr=False)
    demonstrations: tuple[PromptDemonstration, ...] = Field(repr=False)
    compiled_instructions: str = Field(repr=False)

    def trace_attributes(self) -> dict[str, str | int]:
        """Return bounded inference metadata without Scope identities or editable bodies."""
        attributes: dict[str, str | int] = {
            "powercontext.prompt.key": self.key,
            "powercontext.prompt.selection": self.selection,
            "powercontext.prompt.builtin_version": self.builtin_version,
            "powercontext.prompt.definition_version": self.definition_version,
            "powercontext.prompt.compiled_digest": self.compiled_digest,
            "powercontext.prompt.demonstration_count": len(self.demonstrations),
        }
        if self.system_prompt_id is not None:
            attributes["powercontext.prompt.system_prompt_id"] = self.system_prompt_id
        if self.system_prompt_version is not None:
            attributes["powercontext.prompt.system_prompt_version"] = self.system_prompt_version
        if self.artifact is not None:
            attributes.update({
                "powercontext.prompt.artifact.family": self.artifact.family,
                "powercontext.prompt.artifact.id": self.artifact.artifact_id,
                "powercontext.prompt.artifact.revision": self.artifact.revision,
            })
        return attributes
