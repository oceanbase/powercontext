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

"""Transport-neutral values for base Source and Artifact access."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from powercontext.artifacts import ArtifactRef, StableHandle
from powercontext.builtin.sources import ContentCapture
from powercontext.sources import SourceRef

if TYPE_CHECKING:
    from powercontext.builtin.authz import PrincipalRef
    from powercontext.builtin.persistence.atomic_memory_idempotency import MemoryIdempotencyReceipt
    from powercontext.builtin.persistence.cursor_codec import SignedCursorCodec
    from powercontext.builtin.tags import ArtifactTagSet, TagFilter, TagQuery, TagQueryPage, TagTarget

BaseArtifactFamily = Literal["atomic-memory", "experience", "skill", "handoff", "profile", "prompt", "topic-memory"]
ArtifactReadFamily = str


class _RecordModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SourceRecord(_RecordModel):
    """One durable Source and its journal position."""

    scope_id: str
    source_type: str
    source_id: str
    content: JsonValue
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    position: int
    content_digest: str
    handoff_receipt: bool = Field(default=False, exclude=True)


class SourceRecordPage(_RecordModel):
    """One stable page of public Sources."""

    items: tuple[SourceRecord, ...]
    next_cursor: str | None


class ArtifactRevisionActor(_RecordModel):
    """Principal that created a rollback revision. Ordinary revisions omit it."""

    type: Literal["user", "service"]
    id: str


class ArtifactWrite(_RecordModel):
    """Complete family-specific content for one Artifact write."""

    content: dict[str, JsonValue]
    prompt_key: str | None = None
    restored_from_revision: int | None = None
    reason: str | None = None


class ArtifactCreated(_RecordModel):
    """Identity and server-owned lineage returned by Artifact Create."""

    scope_id: str
    family: BaseArtifactFamily
    artifact_id: str
    revision: int
    sources: tuple[SourceRef, ...]
    artifacts: tuple[ArtifactRef, ...]


class ArtifactRecord(_RecordModel):
    """One immutable Artifact revision with direct lineage."""

    scope_id: str
    family: ArtifactReadFamily
    artifact_id: str
    revision: int
    content: dict[str, JsonValue]
    sources: tuple[SourceRef, ...]
    artifacts: tuple[ArtifactRef, ...]
    content_digest: str
    created_at: datetime | None = None
    created_by: ArtifactRevisionActor | None = None
    restored_from_revision: int | None = None
    reason: str | None = None


class ArtifactCollectionItem(_RecordModel):
    """One active Artifact head with content omitted from serialization."""

    scope_id: str
    family: ArtifactReadFamily
    artifact_id: str
    revision: int
    sources: tuple[SourceRef, ...]
    artifacts: tuple[ArtifactRef, ...]
    content_digest: str
    content: dict[str, JsonValue] | None = Field(default=None, exclude=True)
    title: str | None = None
    summary: str | None = None
    published_at: datetime | None = None
    source_count: int | None = None
    created_at: datetime | None = None
    created_by: ArtifactRevisionActor | None = None
    restored_from_revision: int | None = None
    reason: str | None = None


class LogicalArtifactRecord(_RecordModel):
    """A committed logical identity, without content or revision selection."""

    family: str
    artifact_id: str
    entry_id: str | None = None


class ArtifactRecordPage(_RecordModel):
    """One stable page of current Artifact heads."""

    items: tuple[ArtifactCollectionItem, ...]
    next_cursor: str | None


class ArtifactRevisionPage(_RecordModel):
    """One descending, snapshot-bounded page of immutable Artifact revisions."""

    items: tuple[ArtifactCollectionItem, ...]
    next_cursor: str | None


class ArtifactListReader(Protocol):
    """Topic Memory adapter for the standard Artifact list."""

    family: str

    async def query(
        self,
        scope_id: str,
        /,
        *,
        limit: int,
        cursor: str | None,
        tag_filter: TagFilter | None,
        cursor_codec: SignedCursorCodec,
    ) -> ArtifactRecordPage: ...


class ScopeSummary(_RecordModel):
    """Scope identity plus Source and Artifact activity summaries."""

    scope_id: str
    title: str | None = None
    summary: str | None = None
    parent_scope_id: str | None = None
    version: int | None = None
    source_types: tuple[str, ...] = ()
    artifact_families: tuple[str, ...] = ()
    source_count: int = 0
    artifact_count: int = 0


class ScopeSummaryPage(_RecordModel):
    """One stable page of observable Scopes."""

    items: tuple[ScopeSummary, ...]
    next_cursor: str | None


class BaseAccessError(Exception):
    """Base error for Source and Artifact access failures."""


class BaseValueNotFoundError(BaseAccessError):
    """Report an absent or non-visible Source or Artifact."""

    def __init__(self, kind: str, identity: object) -> None:
        self.kind = kind
        self.identity = identity
        super().__init__(f"{kind} was not found")


class BaseValueConflictError(BaseAccessError):
    """Report an identity that already names different durable state."""

    def __init__(self, kind: str, identity: object) -> None:
        self.kind = kind
        self.identity = identity
        super().__init__(f"{kind} identity conflicts with durable state")


class ArtifactAlreadyExistsError(BaseAccessError):
    """Report a singleton Artifact that must be updated through Replace."""

    def __init__(self, family: str, artifact_id: str, *, use_replace: bool = False) -> None:
        self.family = family
        self.artifact_id = artifact_id
        self.use_replace = use_replace
        super().__init__(f"{family} Artifact {artifact_id} already exists")


class BaseOperationNotSupportedError(BaseAccessError):
    """Report an operation disabled for one Source type or Artifact family."""

    def __init__(self, kind: Literal["source_type", "artifact_family"], name: str, operation: str) -> None:
        self.kind = kind
        self.name = name
        self.operation = operation
        super().__init__(f"{operation} is not supported for {kind} {name}")


class InvalidBaseAccessRequestError(BaseAccessError, ValueError):
    """Report a request combination that cannot be interpreted safely."""

    def __init__(self, field: str, reason: str) -> None:
        self.field = field
        self.reason = reason
        super().__init__(f"{field} {reason}")


class InvalidCursorError(InvalidBaseAccessRequestError):
    """Report a malformed, tampered, or context-mismatched pagination cursor."""

    def __init__(self, reason: str = "is invalid") -> None:
        super().__init__("cursor", reason)


class CursorExpiredError(BaseAccessError):
    """Report a valid pagination cursor whose bounded lifetime elapsed."""


class ArtifactRevisionPreconditionError(BaseAccessError):
    """Report an Artifact ETag that no longer identifies the current head."""

    def __init__(self, provided_etag: str, current_etag: str) -> None:
        self.provided_etag = provided_etag
        self.current_etag = current_etag
        super().__init__("Artifact revision precondition failed")


class RecordService(Protocol):
    """Persistence-backed base Source, Artifact, and Scope operations."""

    async def migrate_handoff_receipts(
        self,
        committed_identity_lookup: Callable[[str, str], Awaitable[object | None]],
        /,
    ) -> tuple[int, int]: ...

    async def create_source(
        self,
        scope_id: str,
        source_type: str,
        content: JsonValue,
        /,
    ) -> SourceRecord: ...

    async def capture_source(
        self,
        scope_id: str,
        source_type: str,
        source_id: str,
        content: JsonValue,
        metadata: Mapping[str, JsonValue],
        /,
        *,
        handoff_receipt: bool = False,
        working_note: bool = False,
    ) -> SourceRecord: ...

    async def capture_sources(
        self, scope_id: str, captures: Sequence[ContentCapture], /
    ) -> tuple[SourceRecord, ...]: ...

    async def get_source(self, scope_id: str, source_type: str, source_id: str, /) -> SourceRecord: ...

    async def list_sources(
        self,
        scope_id: str,
        /,
        *,
        limit: int,
        cursor: str | None,
        caller: str = "runtime",
    ) -> SourceRecordPage: ...

    async def create_artifact(
        self,
        scope_id: str,
        family: str,
        write: ArtifactWrite,
        /,
        *,
        execution_context: Any = None,
    ) -> ArtifactCreated: ...

    async def create_atomic_memories(
        self, scope_id: str, contents: tuple[dict[str, JsonValue], ...], *, execution_context: Any = None
    ) -> tuple[ArtifactCreated, ...]: ...

    async def create_keyed_atomic_memory(
        self,
        scope_id: str,
        content: dict[str, JsonValue],
        *,
        idempotency_key: str,
        principal: PrincipalRef | None,
        execution_context: Any = None,
    ) -> MemoryIdempotencyReceipt: ...

    async def bind_artifact_handle(
        self,
        scope_id: str,
        handle: StableHandle,
        target: ArtifactRef,
        /,
    ) -> ArtifactRef: ...

    async def resolve_artifact_handle(self, scope_id: str, handle: StableHandle, /) -> ArtifactRef: ...

    async def get_artifact(
        self, scope_id: str, family: str, artifact_id: str, /, *, execution_context: Any = None
    ) -> ArtifactRecord: ...

    async def get_artifact_revision(
        self,
        scope_id: str,
        family: str,
        artifact_id: str,
        revision: int,
        /,
        *,
        execution_context: Any = None,
    ) -> ArtifactRecord: ...

    async def list_artifact_revisions(
        self,
        scope_id: str,
        family: str,
        artifact_id: str,
        /,
        *,
        limit: int,
        cursor: str | None,
    ) -> ArtifactRevisionPage: ...

    async def logical_artifacts(self, scope_id: str, /) -> tuple[LogicalArtifactRecord, ...]: ...

    async def query_artifacts(
        self,
        scope_id: str,
        family: str,
        /,
        *,
        limit: int,
        cursor: str | None,
        tag_filter: TagFilter | None = None,
    ) -> ArtifactRecordPage: ...

    async def get_tags(self, scope_id: str, target: TagTarget) -> ArtifactTagSet: ...

    async def replace_tags(
        self,
        scope_id: str,
        target: TagTarget,
        tags: tuple[str, ...],
        *,
        expected_etag: str,
        execution_context: Any = None,
    ) -> ArtifactTagSet: ...

    async def query_tags(self, scope_id: str, query: TagQuery, *, caller: str = "runtime") -> TagQueryPage: ...

    async def replace_artifact(
        self,
        scope_id: str,
        family: str,
        artifact_id: str,
        expected_etag: str,
        write: ArtifactWrite,
        /,
        *,
        actor_type: str | None = None,
        actor_id: str | None = None,
        execution_context: Any = None,
    ) -> ArtifactRecord: ...

    async def list_scopes(self, *, limit: int, cursor: str | None) -> ScopeSummaryPage: ...
