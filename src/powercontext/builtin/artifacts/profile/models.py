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


"""Scope Profile snapshots and server-owned processing metadata."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from datetime import UTC, datetime
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

from powercontext.artifacts import Artifact, ArtifactDraft, ArtifactRef
from powercontext.builtin.profile_config import (
    AttributeKey,
    AttributeSelection,
    AttributeValue,
    NonBlank,
    field_fingerprints,
)
from powercontext.sources import SourceRef

MAX_PROFILE_CONTENT_BYTES = 262_144
PROFILE_FAMILY = "profile"
PROFILE_ARTIFACT_ID = "profile"
PROFILE_SOURCE_WINDOW_BINDING = "profile-source-window"
ProfileActivationMode = Literal["automatic", "review_required"]
ProfileGenerationMode = Literal[
    "automatic",
    "manual_create",
    "manual_replace",
    "external_input",
    "review_approved",
    "dream_review_approved",
    "rollback",
]


class _ProfileValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


def normalize_profile_markdown(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value.removeprefix("\ufeff")).replace("\r\n", "\n").replace("\r", "\n")
    normalized = normalized.rstrip("\n") + "\n"
    if not normalized.strip():
        raise ValueError("profile Markdown must not be blank")  # noqa: TRY003
    if len(normalized.encode("utf-8")) > MAX_PROFILE_CONTENT_BYTES:
        raise ValueError("profile Markdown exceeds 256 KiB")  # noqa: TRY003
    return normalized


class ProfileSourceKey(_ProfileValue):
    source_type: NonBlank
    source_id: NonBlank

    def as_ref(self) -> SourceRef:
        return SourceRef(source_type=self.source_type, source_id=self.source_id)


class ProfileEvidence(SourceRef):
    content_digest: str


class ProfileAttributeDetail(_ProfileValue):
    origin: Literal["model", "manual", "external"] | None = Field(default=None, exclude_if=lambda v: v is None)
    locked: bool = False
    updated_at: datetime | None = Field(default=None, exclude_if=lambda v: v is None)
    sources: tuple[ProfileEvidence, ...] = Field(default=(), exclude_if=lambda v: not v)
    reason: Literal["conflict", "withdrawn"] | None = Field(default=None, exclude_if=lambda v: v is None)
    evidence_after: int = Field(default=0, ge=0, exclude_if=lambda v: not v)
    last_receipt: SourceRef | None = Field(default=None, exclude_if=lambda v: v is None)
    analysis_fingerprint: str | None = Field(default=None, exclude_if=lambda v: v is None)


class ProfileAttributePatch(_ProfileValue):
    assignments: dict[AttributeKey, AttributeValue] = Field(default_factory=dict, alias="set")
    remove: tuple[AttributeKey, ...] = ()
    lock: tuple[AttributeKey, ...] = ()
    unlock: tuple[AttributeKey, ...] = ()
    idempotency_key: NonBlank | None = None

    @model_validator(mode="after")
    def check_operations(self):
        keys = (*self.remove, *self.lock, *self.unlock)
        if not keys and not self.assignments:
            raise ValueError("expected at least one attribute operation")  # noqa: TRY003
        if len(set(keys)) != len(keys) or self.assignments.keys() & set(self.remove):
            raise ValueError("duplicate or conflicting attribute operations")  # noqa: TRY003
        return self


class ProfileWriteContent(_ProfileValue):
    schema_: Literal["powercontext.profile.v2"] | None = Field(
        default=None, alias="schema", exclude_if=lambda v: v is None
    )
    content: str | None = None
    restored_from_revision: int | None = Field(default=None, ge=1)
    attribute_updates: dict[AttributeKey, AttributeValue | None] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    remove: tuple[AttributeKey, ...] = Field(default=(), exclude_if=lambda v: not v)
    evidence: dict[AttributeKey, tuple[ProfileSourceKey, ...]] = Field(default_factory=dict, exclude_if=lambda v: not v)

    @property
    def structured(self) -> bool:
        return self.schema_ is not None or self.attribute_updates is not None or bool(self.remove)

    @model_validator(mode="after")
    def validate_edits(self):
        keys = (*self.remove, *(self.attribute_updates or {}))
        if self.content is None and not keys:
            raise ValueError("provide content or attribute edits")  # noqa: TRY003
        if self.restored_from_revision is not None and keys:
            raise ValueError("cannot combine edits with restoration")  # noqa: TRY003
        if len(keys) != len(set(keys)) or set(keys) != self.evidence.keys() or not all(self.evidence.values()):
            raise ValueError("each attribute edit requires its own evidence")  # noqa: TRY003
        if self.content is not None and (self.content or not self.structured):
            object.__setattr__(self, "content", normalize_profile_markdown(self.content))
        return self


class ProfileSnapshot(_ProfileValue):
    content: str
    attributes: dict[AttributeKey, AttributeValue | None] | None = Field(default=None, exclude_if=lambda v: v is None)
    attribute_details: dict[AttributeKey, ProfileAttributeDetail] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    field_fingerprints: dict[AttributeKey, str] = Field(default_factory=dict, exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def validate_snapshot(self):
        if not isinstance(self, (ProfileContent, ProfileCandidateProposal)):
            return self
        structured = self.attributes is not None
        if self.schema_.endswith(".v2") != structured or (
            not structured and (self.attribute_details or self.field_fingerprints)
        ):
            raise ValueError("profile schema does not match its attributes")  # noqa: TRY003
        if self.content or not structured:
            object.__setattr__(self, "content", normalize_profile_markdown(self.content))
        return self

    @model_serializer(mode="wrap")
    def preserve_evidence_encoding(self, handler):
        result = handler(self)
        if self.attributes is not None:
            if "attributes" in result:
                result.setdefault("attribute_details", {})
            return result
        # Historical evidence digests cover the ordered v1 JSON bytes.
        header = {key: result[key] for key in ("schema", "schema_", "media_type") if key in result}
        return {**header, **result}

    def snapshot(self) -> ProfileSnapshot:
        return ProfileSnapshot(
            content=self.content,
            attributes=self.attributes,
            attribute_details=self.attribute_details,
            field_fingerprints=self.field_fingerprints,
        )

    def publish(self, generation: ProfileGeneration) -> ProfileContent:
        return ProfileContent(
            schema="powercontext.profile.v1" if self.attributes is None else "powercontext.profile.v2",
            generation=generation,
            **self.snapshot().model_dump(),
        )

    def propose(self, **metadata) -> ProfileCandidateProposal:
        return ProfileCandidateProposal(
            schema="powercontext.profile-candidate.v1"
            if self.attributes is None
            else "powercontext.profile-candidate.v2",
            **self.snapshot().model_dump(),
            **metadata,
        )


class SourceWindow(_ProfileValue):
    after: int = Field(ge=0)
    through: int = Field(ge=0)

    @model_validator(mode="after")
    def ordered(self):
        if self.through < self.after:
            raise ValueError("through must be >= after")  # noqa: TRY003
        return self


class ProfileGeneration(_ProfileValue):
    mode: ProfileGenerationMode
    created_at: datetime
    generator_id: str | None = None
    generator_version: str | None = None
    source_window: SourceWindow | None = None
    initial_sources: tuple[SourceRef, ...] | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    dream_run_id: str | None = None
    restored_from_revision: int | None = Field(default=None, ge=1)

    @field_validator("created_at")
    @classmethod
    def utc_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("created_at must include a timezone")  # noqa: TRY003
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def valid_generation(self):
        windowed = self.mode in {"automatic", "review_approved"}
        if int(windowed) != sum(v is not None for v in (self.source_window, self.initial_sources)):
            raise ValueError("only Source-window profiles require a Source window")  # noqa: TRY003
        if (self.mode == "dream_review_approved") != (self.dream_run_id is not None):
            raise ValueError("only Dream-approved profiles name a Dream run")  # noqa: TRY003
        generated = windowed or self.mode == "dream_review_approved"
        if generated and (not self.generator_id or not self.generator_version):
            raise ValueError("generated profiles require generator identity")  # noqa: TRY003
        if not generated and (self.generator_id is not None or self.generator_version is not None):
            raise ValueError("manual writes cannot set generator identity")  # noqa: TRY003
        if (self.mode == "rollback") != (self.restored_from_revision is not None):
            raise ValueError("only rollback names a restored revision")  # noqa: TRY003
        return self


class ProfileContent(ProfileSnapshot):
    schema_: Literal["powercontext.profile.v1", "powercontext.profile.v2"] = Field(
        default="powercontext.profile.v1", alias="schema"
    )
    media_type: Literal["text/markdown"] = "text/markdown"
    generation: ProfileGeneration


class ProfileDreamPolicy(_ProfileValue):
    """Generation settings only; Source processing state cannot invalidate Dream."""

    format_version: Literal[1] = 1
    field_fingerprints: dict[str, str] = Field(default_factory=dict, exclude_if=lambda value: not value)
    generation_enabled: bool

    @classmethod
    def from_policy(cls, policy: ProfilePolicy, profiles=None) -> ProfileDreamPolicy:
        fields = {} if profiles is None else profiles.default_policy.fields_for(policy.attributes)
        return cls(generation_enabled=policy.generation_enabled, field_fingerprints=field_fingerprints(fields))

    @property
    def digest(self) -> str:
        payload = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


class ProfileCandidateProposal(ProfileSnapshot):
    schema_: Literal["powercontext.profile-candidate.v1", "powercontext.profile-candidate.v2"] = Field(
        default="powercontext.profile-candidate.v1", alias="schema"
    )
    source_window: SourceWindow | None = None
    initial_sources: tuple[SourceRef, ...] | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    dream_run_id: str | None = None
    policy_snapshot: ProfileDreamPolicy | None = None
    policy_digest: str | None = None
    generator_id: str = Field(min_length=1)
    generator_version: str = Field(min_length=1)
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def utc_timestamp(cls, value: datetime) -> datetime:
        return ProfileGeneration.utc_timestamp(value)

    @model_validator(mode="after")
    def valid_origin(self):
        if sum(v is not None for v in (self.source_window, self.dream_run_id, self.initial_sources)) != 1:
            raise ValueError("Profile Candidate requires exactly one generation origin")  # noqa: TRY003
        if self.dream_run_id is None:
            if self.policy_snapshot is not None or self.policy_digest is not None:
                raise ValueError("Source-window Candidate cannot contain Dream policy settings")  # noqa: TRY003
        elif self.policy_snapshot is None or self.policy_digest != self.policy_snapshot.digest:
            raise ValueError("Dream Profile Candidate requires matching policy settings and digest")  # noqa: TRY003
        return self


class Profile(Artifact[ProfileContent]):
    family: ClassVar[str] = PROFILE_FAMILY


class ProfileDraft(ArtifactDraft[ProfileContent]):
    family: ClassVar[str] = PROFILE_FAMILY


class ProfilePolicy(_ProfileValue):
    scope_id: str
    generation_enabled: bool
    activation_mode: ProfileActivationMode = "automatic"
    pending_candidate_id: str | None = None
    attributes: AttributeSelection = False
    subject_key: str | None = Field(default=None, exclude=True)
    version: int = Field(ge=1)
    updated_at: datetime


class ProfileFlushResult(_ProfileValue):
    status: Literal["updated", "noop", "review_pending", "disabled", "conflict"]
    previous_cursor: int = Field(ge=0)
    current_cursor: int = Field(ge=0)
    high_watermark: int = Field(ge=0)
    processed_source_count: int = Field(default=0, ge=0)
    artifact: ArtifactRef | None = None
    candidate_id: str | None = None
