# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Dialect-neutral persistence for terminal Access relationships."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from functools import cache
from hashlib import sha256
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    bindparam,
    cast,
    delete,
    func,
    insert,
    literal,
    or_,
    select,
    tuple_,
    union_all,
    update,
)
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.authz.errors import AccessConflictError, AccessInvalidRequestError, AccessUnavailableError
from powercontext.builtin.authz.models import (
    ROLE_CARDINALITIES,
    AccessAction,
    AccessAuditEvent,
    AccessBinding,
    AccessBindingState,
    AccessResourceType,
    AccessRole,
    AccessRoleCardinality,
    AccessSubjectRef,
    ArtifactOwnerRelation,
    CandidateOwnerAttestation,
    GroupRef,
    HandoffReceiptIdentity,
    MemoryEntrySelector,
    PrincipalRef,
    ResourceRef,
)
from powercontext.builtin.authz.service import (
    BindingReplacement,
    BindingSearchRequest,
    DecisionState,
    ReplaceBinding,
)
from powercontext.builtin.persistence.database import SELECTION_BATCH_SIZE, AsyncDatabase
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.tables import identity_string
from powercontext.limits import (
    MAX_ARTIFACT_FAMILY_LENGTH,
    MAX_ARTIFACT_ID_LENGTH,
    MAX_POLICY_REVISION_LENGTH,
    MAX_SCOPE_ID_LENGTH,
)

ACCESS_METADATA = MetaData()

ACCESS_POLICY_HEADS_TABLE = Table(
    "pc_access_relationship_heads",
    ACCESS_METADATA,
    Column("name", identity_string(32), primary_key=True),
    Column("revision", Integer, nullable=False),
    CheckConstraint("revision >= 0", name="ck_pc_access_relationship_heads_revision_nonnegative"),
)

ACCESS_BINDINGS_TABLE = Table(
    "pc_access_relationships",
    ACCESS_METADATA,
    Column("binding_id", identity_string(64), primary_key=True),
    Column("subject_type", identity_string(16), nullable=False),
    Column("subject_id", identity_string(255), nullable=False),
    Column("subject_description", Text),
    Column("resource_key_hash", identity_string(64), nullable=False),
    Column("resource_type", identity_string(16), nullable=False),
    Column("deployment_id", identity_string(128)),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH)),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH)),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("selector_type", identity_string(32)),
    Column("selector_entry_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("role", identity_string(32), nullable=False),
    Column("singleton_key", identity_string(64), unique=True),
    Column("granted_by_type", identity_string(16), nullable=False),
    Column("granted_by_id", identity_string(255), nullable=False),
    Column("granted_by_description", Text),
    Column("reason", Text),
    Column("created_at", identity_string(32), nullable=False),
    Column("expires_at", identity_string(32)),
    Column("state", identity_string(16), nullable=False),
    Column("version", Integer, nullable=False),
    Column("policy_revision", identity_string(MAX_POLICY_REVISION_LENGTH), nullable=False),
    Column("idempotency_key", identity_string(255), nullable=False),
    Column("revoked_at", identity_string(32)),
    Column("revoked_by_type", identity_string(16)),
    Column("revoked_by_id", identity_string(255)),
    Column("revoked_by_description", Text),
    CheckConstraint("version > 0", name="ck_pc_access_relationships_version_positive"),
    Index(
        "ix_pc_access_relationships_subject_resource",
        "subject_type",
        "subject_id",
        "state",
        "resource_type",
        "resource_key_hash",
    ),
    Index("ix_pc_access_relationships_scope_binding", "scope_id", "binding_id"),
)

ACCESS_OWNERS_TABLE = Table(
    "pc_access_owners",
    ACCESS_METADATA,
    Column("owner_kind", identity_string(16), primary_key=True),
    Column("object_key_hash", identity_string(64), primary_key=True),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), nullable=False),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), nullable=False),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("candidate_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("target_artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("selector_type", identity_string(32)),
    Column("selector_entry_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("owner_type", identity_string(16), nullable=False),
    Column("owner_id", identity_string(255), nullable=False),
    Column("owner_description", Text),
    Column("established_at", identity_string(32)),
    Column("policy_revision", identity_string(MAX_POLICY_REVISION_LENGTH)),
    Column("idempotency_key", identity_string(255), nullable=False),
    CheckConstraint(
        "(owner_kind = 'artifact' AND artifact_id IS NOT NULL AND candidate_id IS NULL "
        "AND target_artifact_id IS NULL AND established_at IS NOT NULL AND policy_revision IS NOT NULL) "
        "OR (owner_kind = 'candidate' AND candidate_id IS NOT NULL AND artifact_id IS NULL "
        "AND selector_type IS NULL AND selector_entry_id IS NULL "
        "AND established_at IS NULL AND policy_revision IS NULL)",
        name="ck_pc_access_owners_kind",
    ),
)

ACCESS_IDEMPOTENCY_TABLE = Table(
    "pc_access_idempotency",
    ACCESS_METADATA,
    Column("actor_id", identity_string(255), primary_key=True),
    Column("idempotency_key_hash", identity_string(64), primary_key=True),
    Column("operation", identity_string(64), nullable=False),
    Column("payload_hash", identity_string(64), nullable=False),
    Column("result_binding_id", identity_string(64)),
    Column("secondary_binding_id", identity_string(64)),
    UniqueConstraint("actor_id", "idempotency_key_hash", name="uq_pc_access_idempotency_actor_key"),
)

ACCESS_AUDIT_EVENTS_TABLE = Table(
    "pc_access_audit",
    ACCESS_METADATA,
    Column("cursor", Integer, primary_key=True, autoincrement=True),
    Column("event_id", identity_string(64), nullable=False, unique=True),
    Column("occurred_at", identity_string(32), nullable=False),
    Column("request_id", identity_string(128)),
    Column("transport", identity_string(16), nullable=False),
    Column("operation", identity_string(128), nullable=False),
    Column("principal_type", identity_string(16), nullable=False),
    Column("principal_id", identity_string(255), nullable=False),
    Column("principal_description", Text),
    Column("actor_type", identity_string(16)),
    Column("actor_id", identity_string(255)),
    Column("actor_description", Text),
    Column("action", identity_string(64), nullable=False),
    Column("resource_type", identity_string(16), nullable=False),
    Column("deployment_id", identity_string(128)),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH)),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH)),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("selector_type", identity_string(32)),
    Column("selector_entry_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("allowed", Boolean, nullable=False),
    Column("reason_code", identity_string(64), nullable=False),
    Column("policy_revision", identity_string(MAX_POLICY_REVISION_LENGTH)),
    Column("matched_subject_type", identity_string(16)),
    Column("matched_subject_id", identity_string(255)),
    Column("matched_subject_description", Text),
    Column("binding_id", identity_string(64)),
    Column("target_type", identity_string(16)),
    Column("target_id", identity_string(255)),
    Column("target_description", Text),
    Column("role", identity_string(32)),
    Column("expected_version", Integer),
    Column("result_version", Integer),
)

ACCESS_TABLES = (
    ACCESS_POLICY_HEADS_TABLE,
    ACCESS_BINDINGS_TABLE,
    ACCESS_OWNERS_TABLE,
    ACCESS_IDEMPOTENCY_TABLE,
    ACCESS_AUDIT_EVENTS_TABLE,
)
# Reuse the pre-split counter as the Server epoch. The sum for a fixed set of
# dependencies changes on every committed mutation. Never reset or delete a head.
_POLICY_HEAD = "authorization"
_RECEIPT_IDENTITY_OPERATION = "handoff.receipt.identity"
_RECEIPT_COMMITTED_OPERATION = "handoff.receipt.committed"
_RECEIVER_IDENTITY_MATCHES = "receiver_identity_matches"
_RECEIVER_IDENTITY_MISMATCH = "receiver_identity_mismatch"


def _scope_head(scope_id: str) -> str:
    # name is VARCHAR(32). A shared key would only cause conservative invalidation.
    return "s:" + _digest(scope_id)[:30]


def policy_revision_expression(scope_ids: frozenset[str] | None):
    """Read the Server and relevant Scope counters in the caller's statement snapshot.

    None covers the full relationship ledger. An empty set covers just the Server.
    An absent Scope counter contributes zero, including for pre-split databases.
    """
    return _revision_for_heads(None if scope_ids is None else _revision_heads(scope_ids))


def _revision_heads(scope_ids: frozenset[str]) -> list[str]:
    return [_POLICY_HEAD, *sorted(map(_scope_head, scope_ids))]


def _revision_for_heads(names):
    heads = ACCESS_POLICY_HEADS_TABLE
    statement = select(func.coalesce(func.sum(heads.c.revision), 0))
    if names is not None:
        statement = statement.where(heads.c.name.in_(names))
    return statement.scalar_subquery()


class RelationalAccessRepository:
    """Persist logical bindings, direct ownership and minimized audit events."""

    def __init__(self, database: AsyncDatabase, *, connection: AsyncConnection | None = None) -> None:
        self._database = database
        self._bound_connection = connection

    async def get_receipt_identity(self, scope_id: str, source_id: str, /) -> HandoffReceiptIdentity | None:
        return await self._get_receipt_identity_event(
            scope_id,
            source_id,
            operation=_RECEIPT_IDENTITY_OPERATION,
        )

    async def get_committed_receipt_identity(self, scope_id: str, source_id: str, /) -> HandoffReceiptIdentity | None:
        identity = await self.get_receipt_identity(scope_id, source_id)
        if identity is None:
            return None
        committed = await self._get_receipt_identity_event(
            scope_id,
            source_id,
            operation=_RECEIPT_COMMITTED_OPERATION,
        )
        if committed is not None and committed != identity:
            raise AccessUnavailableError("receipt_identity_pending")
        return committed

    async def _get_receipt_identity_event(
        self,
        scope_id: str,
        source_id: str,
        *,
        operation: str,
    ) -> HandoffReceiptIdentity | None:
        async with self._database.connection(self._bound_connection) as connection:
            row = (
                (
                    await connection.execute(
                        select(ACCESS_AUDIT_EVENTS_TABLE).where(
                            ACCESS_AUDIT_EVENTS_TABLE.c.event_id
                            == _receipt_identity_event_id(scope_id, source_id, operation=operation),
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        if (
            row["operation"] != operation
            or row["scope_id"] != scope_id
            or row["action"] != AccessAction.HANDOFF_ACKNOWLEDGE.value
            or not row["allowed"]
            or row["reason_code"] not in {_RECEIVER_IDENTITY_MATCHES, _RECEIVER_IDENTITY_MISMATCH}
        ):
            raise AccessUnavailableError("receipt_identity_pending")
        return HandoffReceiptIdentity(
            scope_id,
            source_id,
            _principal(row, "principal"),
            row["reason_code"] == _RECEIVER_IDENTITY_MATCHES,
        )

    async def record_receipt_identity(self, identity: HandoffReceiptIdentity, /) -> HandoffReceiptIdentity:
        existing = await self.get_receipt_identity(identity.scope_id, identity.source_id)
        if existing is not None:
            if existing != identity:
                raise AccessConflictError("receipt-identity")
            return existing
        # The unique event ID reserves this Source's attribution across retries
        # and concurrent Principals. Retain this audit event with the Receipt.
        event = AccessAuditEvent(
            cursor=None,
            event_id=_receipt_identity_event_id(
                identity.scope_id,
                identity.source_id,
                operation=_RECEIPT_IDENTITY_OPERATION,
            ),
            occurred_at=datetime.now(UTC),
            request_id=None,
            transport="server",
            operation=_RECEIPT_IDENTITY_OPERATION,
            principal=identity.principal,
            actor=None,
            action=AccessAction.HANDOFF_ACKNOWLEDGE,
            resource=ResourceRef.artifact(identity.scope_id, family="handoff", artifact_id="handoff"),
            allowed=True,
            reason_code=_RECEIVER_IDENTITY_MATCHES
            if identity.receiver_identity_matches
            else _RECEIVER_IDENTITY_MISMATCH,
            policy_revision=None,
        )
        try:
            await self.append_audit(event)
        except IntegrityError:
            existing = await self.get_receipt_identity(identity.scope_id, identity.source_id)
            if existing is None or existing != identity:
                raise AccessConflictError("receipt-identity") from None
            return existing
        return identity

    async def commit_receipt_identity(self, identity: HandoffReceiptIdentity, /) -> HandoffReceiptIdentity:
        reserved = await self.get_receipt_identity(identity.scope_id, identity.source_id)
        if reserved is None or reserved != identity:
            raise AccessConflictError("receipt-identity")
        existing = await self.get_committed_receipt_identity(identity.scope_id, identity.source_id)
        if existing is not None:
            if existing != identity:
                raise AccessConflictError("receipt-identity")
            return existing
        event = AccessAuditEvent(
            cursor=None,
            event_id=_receipt_identity_event_id(
                identity.scope_id,
                identity.source_id,
                operation=_RECEIPT_COMMITTED_OPERATION,
            ),
            occurred_at=datetime.now(UTC),
            request_id=None,
            transport="server",
            operation=_RECEIPT_COMMITTED_OPERATION,
            principal=identity.principal,
            actor=None,
            action=AccessAction.HANDOFF_ACKNOWLEDGE,
            resource=ResourceRef.artifact(identity.scope_id, family="handoff", artifact_id="handoff"),
            allowed=True,
            reason_code=_RECEIVER_IDENTITY_MATCHES
            if identity.receiver_identity_matches
            else _RECEIVER_IDENTITY_MISMATCH,
            policy_revision=None,
        )
        try:
            await self.append_audit(event)
        except IntegrityError:
            existing = await self.get_committed_receipt_identity(identity.scope_id, identity.source_id)
            if existing is None or existing != identity:
                raise AccessConflictError("receipt-identity") from None
            return existing
        return identity

    async def policy_revision(self) -> str:
        return await self.revision_for_scopes(None)

    async def revision_for_scopes(self, scope_ids: frozenset[str] | None, /) -> str:
        async with self._database.connection(self._bound_connection) as connection:
            revision = await connection.scalar(select(policy_revision_expression(scope_ids)))
        return str(revision)

    async def active_bindings(
        self,
        subjects: Sequence[AccessSubjectRef],
        *,
        now: datetime,
    ) -> tuple[AccessBinding, ...]:
        if not subjects:
            return ()
        statement = select(ACCESS_BINDINGS_TABLE).where(
            or_(
                *(
                    (ACCESS_BINDINGS_TABLE.c.subject_type == subject.type)
                    & (ACCESS_BINDINGS_TABLE.c.subject_id == subject.id)
                    for subject in subjects
                )
            ),
            ACCESS_BINDINGS_TABLE.c.state == AccessBindingState.ACTIVE.value,
        )
        async with self._database.connection(self._bound_connection) as connection:
            rows = (await connection.execute(statement)).mappings().all()
        return tuple(binding for row in rows if (binding := _decode_binding(row)).active_at(now))

    async def get_binding(self, binding_id: str, /) -> AccessBinding | None:
        async with self._database.connection(self._bound_connection) as connection:
            row = await _binding_by_id(connection, binding_id)
        return None if row is None else _decode_binding(row)

    async def binding_with_revision(
        self, binding_id: str, resource: ResourceRef, /
    ) -> tuple[AccessBinding, str] | None:
        """Re-read a possible grant and both levels of policy in one SQL snapshot."""
        bindings = ACCESS_BINDINGS_TABLE
        scopes = frozenset((resource.scope_id,)) if resource.scope_id is not None else frozenset()
        statement = select(bindings, policy_revision_expression(scopes).label("revision")).where(
            bindings.c.binding_id == binding_id,
            bindings.c.resource_type == resource.type.value,
            bindings.c.resource_key_hash == _digest(resource.key),
        )
        async with self._database.connection(self._bound_connection) as connection:
            row = (await connection.execute(statement)).mappings().one_or_none()
        return None if row is None else (_decode_binding(row), str(row["revision"]))

    async def list_bindings(self, request: BindingSearchRequest, /) -> tuple[AccessBinding, ...]:
        statement = select(ACCESS_BINDINGS_TABLE).where(*_boundary_predicates(request.management_resource))
        if request.subject is not None:
            statement = statement.where(
                ACCESS_BINDINGS_TABLE.c.subject_type == request.subject.type,
                ACCESS_BINDINGS_TABLE.c.subject_id == request.subject.id,
            )
        if request.role is not None:
            statement = statement.where(ACCESS_BINDINGS_TABLE.c.role == request.role.value)
        if request.state is not None:
            statement = statement.where(ACCESS_BINDINGS_TABLE.c.state == request.state.value)
        if request.visible_roles:
            statement = statement.where(
                ACCESS_BINDINGS_TABLE.c.role.in_(tuple(role.value for role in request.visible_roles))
            )
        if request.cursor is not None:
            statement = statement.where(ACCESS_BINDINGS_TABLE.c.binding_id > request.cursor)
        statement = statement.order_by(ACCESS_BINDINGS_TABLE.c.binding_id).limit(request.limit)
        async with self._database.connection(self._bound_connection) as connection:
            rows = (await connection.execute(statement)).mappings().all()
        return tuple(_decode_binding(row) for row in rows)

    async def establish_artifact_owner(
        self,
        relation: ArtifactOwnerRelation,
        /,
    ) -> ArtifactOwnerRelation:
        return (await self.establish_artifact_owners((relation,)))[0]

    async def establish_artifact_owners(
        self, relations: Sequence[ArtifactOwnerRelation], /
    ) -> tuple[ArtifactOwnerRelation, ...]:
        """Establish independent owners with ordered revisions in one policy write."""
        if not relations:
            return ()
        keys = tuple(_digest(relation.resource.key) for relation in relations)
        if any(relation.resource.type is not AccessResourceType.ARTIFACT for relation in relations):
            raise AccessInvalidRequestError("artifact-identity")
        if len(set(keys)) != len(keys):
            raise AccessConflictError("artifact-owner")
        async with self._database.connection(self._bound_connection) as connection:
            existing = {}
            for offset in range(0, len(keys), SELECTION_BATCH_SIZE):
                rows = (
                    await connection.execute(
                        select(ACCESS_OWNERS_TABLE).where(
                            ACCESS_OWNERS_TABLE.c.owner_kind == "artifact",
                            ACCESS_OWNERS_TABLE.c.object_key_hash.in_(keys[offset : offset + SELECTION_BATCH_SIZE]),
                        )
                    )
                ).mappings()
                existing.update({str(row["object_key_hash"]): _decode_owner(row) for row in rows})
            missing = []
            results: list[ArtifactOwnerRelation | None] = []
            for key, relation in zip(keys, relations, strict=True):
                owner = existing.get(key)
                if owner is None:
                    missing.append(relation)
                    results.append(None)
                elif owner.owner == relation.owner and owner.idempotency_key == relation.idempotency_key:
                    results.append(owner)
                else:
                    raise AccessConflictError("artifact-owner")
            if missing:
                established = await self._version_owners(connection, missing)
                try:
                    await connection.execute(
                        insert(ACCESS_OWNERS_TABLE), [_owner_row(relation) for relation in established]
                    )
                except IntegrityError as error:
                    raise AccessConflictError("artifact-owner") from error
                created = iter(established)
                results = [next(created) if result is None else result for result in results]
        return tuple(result for result in results if result is not None)

    async def get_artifact_owner(self, resource: ResourceRef, /) -> ArtifactOwnerRelation | None:
        if resource.type is not AccessResourceType.ARTIFACT:
            return None
        async with self._database.connection(self._bound_connection) as connection:
            row = (
                (
                    await connection.execute(
                        select(ACCESS_OWNERS_TABLE).where(
                            ACCESS_OWNERS_TABLE.c.owner_kind == "artifact",
                            ACCESS_OWNERS_TABLE.c.object_key_hash == _digest(resource.key),
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
        return None if row is None else _decode_owner(row)

    async def attest_candidate_owner(
        self,
        attestation: CandidateOwnerAttestation,
        /,
    ) -> CandidateOwnerAttestation:
        return (await self.attest_candidate_owners((attestation,)))[0]

    async def attest_candidate_owners(
        self, attestations: Sequence[CandidateOwnerAttestation], /
    ) -> tuple[CandidateOwnerAttestation, ...]:
        """Classify a candidate window once and insert its missing attestations together."""
        if not attestations:
            return ()
        unique = {}
        for item in attestations:
            key = _candidate_owner_key(item.scope_id, item.candidate_id)
            previous = unique.setdefault(key, item)
            if previous != item:
                raise AccessConflictError("candidate-owner")
        keys = tuple(unique)
        async with self._database.connection(self._bound_connection) as connection:
            existing = {}
            for offset in range(0, len(keys), SELECTION_BATCH_SIZE):
                rows = (
                    await connection.execute(
                        select(ACCESS_OWNERS_TABLE).where(
                            ACCESS_OWNERS_TABLE.c.owner_kind == "candidate",
                            ACCESS_OWNERS_TABLE.c.object_key_hash.in_(keys[offset : offset + SELECTION_BATCH_SIZE]),
                        )
                    )
                ).mappings()
                existing.update({str(row["object_key_hash"]): _decode_candidate_owner(row) for row in rows})
            missing = []
            for key, attestation in unique.items():
                previous = existing.get(key)
                if previous is None:
                    missing.append(attestation)
                elif previous != attestation:
                    raise AccessConflictError("candidate-owner")
            if missing:
                try:
                    await connection.execute(
                        insert(ACCESS_OWNERS_TABLE), [_candidate_owner_row(item) for item in missing]
                    )
                except IntegrityError as error:
                    raise AccessConflictError("candidate-owner") from error
        return tuple(attestations)

    async def get_candidate_owner(
        self,
        scope_id: str,
        candidate_id: str,
        /,
    ) -> CandidateOwnerAttestation | None:
        async with self._database.connection(self._bound_connection) as connection:
            row = (
                (
                    await connection.execute(
                        select(ACCESS_OWNERS_TABLE).where(
                            ACCESS_OWNERS_TABLE.c.owner_kind == "candidate",
                            ACCESS_OWNERS_TABLE.c.object_key_hash == _candidate_owner_key(scope_id, candidate_id),
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
        return None if row is None else _decode_candidate_owner(row)

    async def get_candidate_owners(self, scope_id, candidate_ids):
        if not candidate_ids:
            return {}
        async with self._database.connection(self._bound_connection) as connection:
            rows = (
                await connection.execute(
                    select(ACCESS_OWNERS_TABLE).where(
                        ACCESS_OWNERS_TABLE.c.owner_kind == "candidate",
                        ACCESS_OWNERS_TABLE.c.object_key_hash.in_(
                            tuple(_candidate_owner_key(scope_id, identity) for identity in candidate_ids)
                        ),
                    )
                )
            ).mappings()
            return {str(row["candidate_id"]): _decode_candidate_owner(row) for row in rows}

    async def delete_legacy_topic_memory_owners(self) -> int:
        """Drop Artifact owner rows retained for the Scope-owned Topic Memory family.

        The pre-#1794 Worker established an owner for every newly created Topic.
        Such a row is not inert: ``list_owned_resources`` reads it into the
        decision snapshot, which feeds the owner-derived authorized resource
        filter. Removing one therefore changes derived authorization and must
        move the policy revision like every other relationship mutation, taking
        the same policy-head lock first. Candidate attestations belong to other
        families and are never matched.
        """
        stale = (
            ACCESS_OWNERS_TABLE.c.owner_kind == "artifact",
            ACCESS_OWNERS_TABLE.c.family == "topic-memory",
        )
        async with self._database.connection(self._bound_connection) as connection:
            present = await connection.scalar(select(ACCESS_OWNERS_TABLE.c.object_key_hash).where(*stale).limit(1))
            if present is None:
                # Nothing to remove, so an ordinary restart must not churn the
                # revision and stale every outstanding signed cursor.
                return 0
            # This recovery operation spans every Scope and invalidates every view.
            await self._increment_policy_revision(connection, None)
            result = await connection.execute(delete(ACCESS_OWNERS_TABLE).where(*stale))
        return result.rowcount

    async def list_owned_resources(self, owner: PrincipalRef, /) -> tuple[ResourceRef, ...]:
        async with self._database.connection(self._bound_connection) as connection:
            rows = (
                (
                    await connection.execute(
                        select(ACCESS_OWNERS_TABLE).where(
                            ACCESS_OWNERS_TABLE.c.owner_kind == "artifact",
                            ACCESS_OWNERS_TABLE.c.owner_type == owner.type,
                            ACCESS_OWNERS_TABLE.c.owner_id == owner.id,
                        )
                    )
                )
                .mappings()
                .all()
            )
        return tuple(_decode_resource(row, artifact_only=True) for row in rows)

    def with_connection(self, connection: AsyncConnection) -> RelationalAccessRepository:
        if connection.engine.url != self._database.engine.url or (
            connection.dialect.name == "sqlite"
            and connection.engine.url.database in {None, "", ":memory:"}
            and connection.engine is not self._database.engine
        ):
            raise AccessUnavailableError("transactional_relationships_unavailable")
        return RelationalAccessRepository(self._database, connection=connection)

    async def decision_snapshot(
        self,
        subjects: Sequence[AccessSubjectRef],
        *,
        now: datetime,
        artifact_resources: Sequence[ResourceRef] = (),
        owned_by: PrincipalRef | None = None,
    ) -> DecisionState:
        return await self._decision_snapshot(
            subjects, now=now, artifact_resources=artifact_resources, owned_by=owned_by
        )

    async def _decision_snapshot(
        self,
        subjects: Sequence[AccessSubjectRef],
        *,
        now: datetime,
        artifact_resources: Sequence[ResourceRef] = (),
        owned_by: PrincipalRef | None = None,
        binding_resources: Sequence[ResourceRef] | None = None,
        discovery: bool = False,
    ) -> DecisionState:
        """Read policy and its inputs in one SQL statement snapshot, including READ COMMITTED.

        Point decisions read only exact resources and their policy parents. Discovery
        leaves binding_resources unset so its complete resource filter stays complete.
        """
        scopes = None
        if discovery:
            scopes = frozenset()
        elif binding_resources is not None and owned_by is None:
            scopes = frozenset(r.scope_id for r in (*binding_resources, *artifact_resources) if r.scope_id is not None)
        statement = _decision_statement(
            scoped=scopes is not None,
            has_subjects=bool(subjects),
            point=binding_resources is not None,
            include_owners=bool(artifact_resources),
            include_owned=owned_by is not None,
        )
        params = _decision_parameters(subjects, scopes, binding_resources, artifact_resources, owned_by)
        async with self._database.connection(self._bound_connection) as connection:
            rows = (await connection.execute(statement, params)).mappings().all()
        stamp = next(str(row["policy_revision"]) for row in rows if row["decision_kind"] == "revision")
        active = tuple(
            binding
            for row in rows
            if row["decision_kind"] == "binding" and (binding := _decode_binding(row)).active_at(now)
        )
        owned = tuple(_decode_resource(row, artifact_only=True) for row in rows if row["decision_kind"] == "owned")
        if discovery:
            # Rebuild the cursor stamp from this statement's Server revision and
            # actual grants. A previously unseen Scope can appear on any page.
            grants = sorted((binding.binding_id, binding.version) for binding in active)
            keys = sorted(resource.key for resource in owned)
            stamp = "d:" + _digest(json.dumps([stamp, grants, keys], separators=(",", ":")))[:32]
        elif scopes and (len(scopes) > 1 or any(r.scope_id is None for r in binding_resources or ())):
            # A mixed decision and a later single-resource decision may have
            # equal sums despite a revocation. Distinguish their audit stamps.
            stamp = "m:" + _digest(json.dumps([sorted(scopes), stamp], separators=(",", ":")))[:32]
        return DecisionState(
            policy_revision=stamp,
            bindings=active,
            artifact_owners={
                relation.resource.key: relation
                for row in rows
                if row["decision_kind"] == "owner"
                for relation in (_decode_owner(row),)
            },
            owned_resources=owned,
        )

    async def static_scope_initialized(self, actor: PrincipalRef, keys: Sequence[str]) -> bool:
        receipts, bindings = ACCESS_IDEMPOTENCY_TABLE, ACCESS_BINDINGS_TABLE
        async with self._database.connection(self._bound_connection) as connection:
            count = await connection.scalar(
                select(func.count())
                .select_from(receipts.join(bindings, bindings.c.binding_id == receipts.c.result_binding_id))
                .where(
                    receipts.c.actor_id == actor.id,
                    receipts.c.idempotency_key_hash.in_([_digest(key) for key in keys]),
                    receipts.c.operation == "binding.create",
                )
            )
        return count == len(keys)

    async def create_binding(self, binding: AccessBinding, /) -> AccessBinding:
        payload_hash = _creation_hash(binding)
        async with self._database.connection(self._bound_connection) as connection:
            replay = await self._replayed_bindings(
                connection,
                actor=binding.granted_by,
                key=binding.idempotency_key,
                operation="binding.create",
                payload_hash=payload_hash,
            )
            if replay is not None:
                return replay[0]
            await self._lock_policy_revision(connection, binding.resource.scope_id)
            replay = await self._replayed_bindings(
                connection,
                actor=binding.granted_by,
                key=binding.idempotency_key,
                operation="binding.create",
                payload_hash=payload_hash,
                locked=True,
            )
            if replay is not None:
                return replay[0]
            revision = await self._increment_policy_revision(connection, binding.resource.scope_id)
            created = replace(binding, policy_revision=str(revision))
            await _insert_binding(connection, created)
            try:
                await _record_idempotency(
                    connection,
                    actor=binding.granted_by,
                    key=binding.idempotency_key,
                    operation="binding.create",
                    payload_hash=payload_hash,
                    result_binding_id=binding.binding_id,
                )
            except IntegrityError as error:
                raise AccessConflictError("idempotency-key") from error
        return created

    async def revoke_binding(
        self,
        binding_id: str,
        /,
        *,
        expected_version: int,
        idempotency_key: str,
        revoked_at: datetime,
        revoked_by: PrincipalRef,
    ) -> AccessBinding:
        payload_hash = _digest(f"{binding_id}\0{expected_version}")
        async with self._database.connection(self._bound_connection) as connection:
            replay = await self._replayed_bindings(
                connection,
                actor=revoked_by,
                key=idempotency_key,
                operation="binding.revoke",
                payload_hash=payload_hash,
            )
            if replay is not None:
                return replay[0]
            scope_id = await self._lock_binding_scope(connection, binding_id)
            replay = await self._replayed_bindings(
                connection,
                actor=revoked_by,
                key=idempotency_key,
                operation="binding.revoke",
                payload_hash=payload_hash,
                locked=True,
            )
            if replay is not None:
                return replay[0]
            current_row, revision = await self._complete_locked_binding_mutation(connection, binding_id, scope_id)
            current = _decode_binding(current_row)
            if current.version != expected_version or current.state is not AccessBindingState.ACTIVE:
                raise AccessConflictError("binding-version")
            revoked = replace(
                current,
                state=AccessBindingState.REVOKED,
                version=expected_version + 1,
                policy_revision=str(revision),
                revoked_at=revoked_at,
                revoked_by=revoked_by,
            )
            result = await connection.execute(
                update(ACCESS_BINDINGS_TABLE)
                .where(
                    ACCESS_BINDINGS_TABLE.c.binding_id == binding_id,
                    ACCESS_BINDINGS_TABLE.c.version == expected_version,
                    ACCESS_BINDINGS_TABLE.c.state == AccessBindingState.ACTIVE.value,
                )
                .values(_binding_mutation_row(revoked))
            )
            if result.rowcount != 1:
                raise AccessConflictError("binding-version")
            await _record_idempotency(
                connection,
                actor=revoked_by,
                key=idempotency_key,
                operation="binding.revoke",
                payload_hash=payload_hash,
                result_binding_id=binding_id,
            )
        return revoked

    async def replace_binding(
        self,
        request: ReplaceBinding,
        /,
        *,
        actor: PrincipalRef,
        changed_at: datetime,
    ) -> BindingReplacement:
        payload_hash = _digest(
            "\0".join((
                request.binding_id,
                str(request.expected_version),
                request.subject.type,
                request.subject.id,
                request.reason or "",
                "" if request.expires_at is None else _timestamp(request.expires_at),
            ))
        )
        async with self._database.connection(self._bound_connection) as connection:
            replay = await self._replayed_bindings(
                connection,
                actor=actor,
                key=request.idempotency_key,
                operation="binding.replace",
                payload_hash=payload_hash,
            )
            if replay is not None:
                return BindingReplacement(replay[0], replay[1])
            scope_id = await self._lock_binding_scope(connection, request.binding_id)
            replay = await self._replayed_bindings(
                connection,
                actor=actor,
                key=request.idempotency_key,
                operation="binding.replace",
                payload_hash=payload_hash,
                locked=True,
            )
            if replay is not None:
                return BindingReplacement(replay[0], replay[1])
            old_row, revision = await self._complete_locked_binding_mutation(connection, request.binding_id, scope_id)
            old = _decode_binding(old_row)
            if old.version != request.expected_version or old.state is not AccessBindingState.ACTIVE:
                raise AccessConflictError("binding-version")
            if _singleton_key(old) != old_row["singleton_key"]:
                raise AccessConflictError("binding_cardinality_conflict")
            revoked = replace(
                old,
                state=AccessBindingState.REVOKED,
                version=old.version + 1,
                policy_revision=str(revision),
                revoked_at=changed_at,
                revoked_by=actor,
            )
            created = AccessBinding(
                binding_id=f"bind_{sha256(f'{request.idempotency_key}:{old.binding_id}'.encode()).hexdigest()[:32]}",
                subject=request.subject,
                resource=old.resource,
                role=old.role,
                granted_by=actor,
                reason=request.reason,
                created_at=changed_at,
                expires_at=request.expires_at,
                state=AccessBindingState.ACTIVE,
                version=1,
                policy_revision=str(revision),
                idempotency_key=request.idempotency_key,
            )
            result = await connection.execute(
                update(ACCESS_BINDINGS_TABLE)
                .where(
                    ACCESS_BINDINGS_TABLE.c.binding_id == old.binding_id,
                    ACCESS_BINDINGS_TABLE.c.version == request.expected_version,
                    ACCESS_BINDINGS_TABLE.c.state == AccessBindingState.ACTIVE.value,
                )
                .values(_binding_mutation_row(revoked))
            )
            if result.rowcount != 1:
                raise AccessConflictError("binding-version")
            await _insert_binding(connection, created)
            try:
                await _record_idempotency(
                    connection,
                    actor=actor,
                    key=request.idempotency_key,
                    operation="binding.replace",
                    payload_hash=payload_hash,
                    result_binding_id=old.binding_id,
                    secondary_binding_id=created.binding_id,
                )
            except IntegrityError as error:
                raise AccessConflictError("idempotency-key") from error
        return BindingReplacement(revoked, created)

    async def append_audit(self, event: AccessAuditEvent, /) -> AccessAuditEvent:
        async with self._database.connection(self._bound_connection) as connection:
            result = await connection.execute(insert(ACCESS_AUDIT_EVENTS_TABLE).values(_audit_row(event)))
            key = result.inserted_primary_key
            if key is None or key[0] is None:
                raise RuntimeError("Access audit insert did not return a cursor")  # noqa: TRY003
        return replace(event, cursor=int(key[0]))

    async def append_audits(self, events: Sequence[AccessAuditEvent]) -> None:
        if events:
            async with self._database.connection(self._bound_connection) as connection:
                await connection.execute(insert(ACCESS_AUDIT_EVENTS_TABLE), [_audit_row(event) for event in events])

    async def append_audit_once(self, event: AccessAuditEvent, /) -> AccessAuditEvent:
        """Keep a recovery event idempotent across a lost acknowledgement."""
        async with self._database.connection(self._bound_connection) as connection:
            if connection.dialect.name == "sqlite":
                # A released first SAVEPOINT must not commit a caller's transaction.
                await connection.execute(
                    update(ACCESS_AUDIT_EVENTS_TABLE)
                    .where(ACCESS_AUDIT_EVENTS_TABLE.c.event_id == event.event_id)
                    .values(event_id=ACCESS_AUDIT_EVENTS_TABLE.c.event_id)
                )
            try:
                async with connection.begin_nested():
                    result = await connection.execute(insert(ACCESS_AUDIT_EVENTS_TABLE).values(_audit_row(event)))
                    key = result.inserted_primary_key
                    if key is None or key[0] is None:
                        raise RuntimeError("Access audit insert did not return a cursor")  # noqa: TRY003
                    return replace(event, cursor=int(key[0]))
            except IntegrityError:
                row = (
                    (
                        await connection.execute(
                            select(ACCESS_AUDIT_EVENTS_TABLE)
                            .where(ACCESS_AUDIT_EVENTS_TABLE.c.event_id == event.event_id)
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if row is None:
                    raise
                existing = _decode_audit(row)
                if replace(existing, cursor=None) != replace(event, cursor=None):
                    raise AccessConflictError("owner-recovery-audit") from None
                return existing

    async def list_audit(
        self,
        *,
        resource: ResourceRef,
        after: int | None = None,
        limit: int = 100,
        action: AccessAction | None = None,
        subject: AccessSubjectRef | None = None,
        allowed: bool | None = None,
        occurred_after: datetime | None = None,
        occurred_before: datetime | None = None,
    ) -> tuple[AccessAuditEvent, ...]:
        statement = select(ACCESS_AUDIT_EVENTS_TABLE).where(*_boundary_predicates(resource, audit=True))
        if action is not None:
            statement = statement.where(ACCESS_AUDIT_EVENTS_TABLE.c.action == action.value)
        if subject is not None:
            statement = statement.where(
                ACCESS_AUDIT_EVENTS_TABLE.c.principal_type == subject.type,
                ACCESS_AUDIT_EVENTS_TABLE.c.principal_id == subject.id,
            )
        if allowed is not None:
            statement = statement.where(ACCESS_AUDIT_EVENTS_TABLE.c.allowed == allowed)
        if occurred_after is not None:
            statement = statement.where(ACCESS_AUDIT_EVENTS_TABLE.c.occurred_at >= _timestamp(occurred_after))
        if occurred_before is not None:
            statement = statement.where(ACCESS_AUDIT_EVENTS_TABLE.c.occurred_at < _timestamp(occurred_before))
        if after is not None:
            statement = statement.where(ACCESS_AUDIT_EVENTS_TABLE.c.cursor > after)
        statement = statement.order_by(ACCESS_AUDIT_EVENTS_TABLE.c.cursor).limit(limit)
        async with self._database.connection(self._bound_connection) as connection:
            rows = (await connection.execute(statement)).mappings().all()
        return tuple(_decode_audit(row) for row in rows)

    async def _version_owners(
        self, connection: AsyncConnection, missing: Sequence[ArtifactOwnerRelation]
    ) -> tuple[ArtifactOwnerRelation, ...]:
        # Acquire heads in a deterministic order across mixed-Scope batches.
        # Preserve both caller order and consecutive revisions within each Scope.
        scopes: list[str] = []
        for relation in missing:
            scope = relation.resource.scope_id
            if scope is None:
                raise AccessInvalidRequestError("artifact-identity")
            scopes.append(scope)
        counts = Counter(scopes)
        revisions = {}
        for scope in sorted(counts, key=_scope_head):
            amount = counts[scope]
            last = await self._increment_policy_revision(connection, scope, amount=amount)
            revisions[scope] = iter(range(last - amount + 1, last + 1))
        return tuple(
            replace(relation, policy_revision=str(next(revisions[scope])))
            for relation, scope in zip(missing, scopes, strict=True)
        )

    async def _replayed_bindings(
        self,
        connection: AsyncConnection,
        *,
        actor: PrincipalRef,
        key: str,
        operation: str,
        payload_hash: str,
        locked: bool = False,
    ) -> tuple[AccessBinding, ...] | None:
        """Return the Bindings that an earlier request with the same key stored."""
        result = await _idempotent_result(
            connection, actor=actor, key=key, operation=operation, payload_hash=payload_hash, for_update=locked
        )
        if result is None:
            return None
        binding_ids = result if operation == "binding.replace" else result[:1]
        rows = [
            None if binding_id is None else await _binding_by_id(connection, binding_id, for_update=locked)
            for binding_id in binding_ids
        ]
        if any(row is None for row in rows):
            raise AccessConflictError("idempotency-key")
        return tuple(_decode_binding(row) for row in rows if row is not None)

    async def _lock_binding_scope(self, connection: AsyncConnection, binding_id: str) -> str | None:
        # The resource is immutable. Locate and lock its head before locking any
        # Binding or idempotency row so replays neither deadlock nor bump policy.
        binding = await _binding_by_id(connection, binding_id)
        if binding is None:
            raise AccessConflictError("binding-version")
        scope_id = binding["scope_id"]
        await self._lock_policy_revision(connection, scope_id)
        return scope_id

    async def _complete_locked_binding_mutation(
        self, connection: AsyncConnection, binding_id: str, scope_id: str | None
    ) -> tuple[Mapping[Any, Any], int]:
        revision = await self._increment_policy_revision(connection, scope_id)
        locked = await _binding_by_id(connection, binding_id, for_update=True)
        if locked is None or locked["scope_id"] != scope_id:
            raise AccessConflictError("binding-version")
        return locked, revision

    @staticmethod
    async def _lock_policy_revision(connection: AsyncConnection, scope_id: str | None) -> None:
        await _require_read_committed(connection)
        heads = ACCESS_POLICY_HEADS_TABLE
        name = _POLICY_HEAD if scope_id is None else _scope_head(scope_id)
        # Ensure a lazy Scope head exists with zero delta and hold its write lock
        # while checking whether a parallel request already committed this key.
        if connection.dialect.name == "sqlite":
            await connection.execute(
                sqlite_insert(heads)
                .values(name=name, revision=0)
                .on_conflict_do_update(index_elements=[heads.c.name], set_={"revision": heads.c.revision})
            )
            return
        await connection.execute(
            mysql_insert(heads).values(name=name, revision=0).on_duplicate_key_update(revision=heads.c.revision)
        )
        await connection.scalar(select(heads.c.revision).where(heads.c.name == name).with_for_update())

    @staticmethod
    async def _increment_policy_revision(connection: AsyncConnection, scope_id: str | None, *, amount: int = 1) -> int:
        await _require_read_committed(connection)
        heads = ACCESS_POLICY_HEADS_TABLE
        name = _POLICY_HEAD if scope_id is None else _scope_head(scope_id)
        # The upsert also handles two writers creating a Scope's first counter.
        # It serializes just that head, through the ownership/binding commit.
        if connection.dialect.name == "sqlite":
            statement = (
                sqlite_insert(heads)
                .values(name=name, revision=amount)
                .on_conflict_do_update(index_elements=[heads.c.name], set_={"revision": heads.c.revision + amount})
            )
        else:
            statement = (
                mysql_insert(heads)
                .values(name=name, revision=amount)
                .on_duplicate_key_update(revision=heads.c.revision + amount)
            )
        await connection.execute(statement)
        scopes = frozenset() if scope_id is None else frozenset((scope_id,))
        return int((await connection.execute(select(policy_revision_expression(scopes)))).scalar_one())


async def _require_read_committed(connection: AsyncConnection) -> None:
    if connection.dialect.name != "mysql":
        return
    raw = await connection.get_raw_connection()
    cache = raw.info if hasattr(raw, "info") else connection.info
    if cache.get("_powercontext_read_committed"):
        return
    if await connection.get_isolation_level() != "READ COMMITTED":
        raise PersistenceError(  # noqa: TRY003
            "OceanBase and SeekDB policy writes require READ COMMITTED transaction isolation"
        )
    cache["_powercontext_read_committed"] = True


def _receipt_identity_event_id(scope_id: str, source_id: str, *, operation: str) -> str:
    return _digest(json.dumps((operation, scope_id, source_id), ensure_ascii=False, separators=(",", ":")))


def _decision_parameters(
    subjects: Sequence[AccessSubjectRef],
    scopes: frozenset[str] | None,
    binding_resources: Sequence[ResourceRef] | None,
    artifact_resources: Sequence[ResourceRef],
    owned_by: PrincipalRef | None,
) -> dict[str, object]:
    params: dict[str, object] = {}
    if scopes is not None:
        params["revision_heads"] = _revision_heads(scopes)
    if subjects:
        params["subjects"] = [(subject.type, subject.id) for subject in subjects]
        if binding_resources is not None:
            resources = set(binding_resources)
            resources.update(r.parent_scope for r in binding_resources if r.parent_scope is not None)
            for kind in (AccessResourceType.SCOPE, AccessResourceType.ARTIFACT):
                params[f"{kind.value}_keys"] = [_digest(r.key) for r in resources if r.type is kind]
    if artifact_resources:
        params["owner_keys"] = [_digest(resource.key) for resource in artifact_resources]
    if owned_by is not None:
        params["principal_type"] = owned_by.type
        params["principal_id"] = owned_by.id
    return params


@cache
def _decision_statement(*, scoped: bool, has_subjects: bool, point: bool, include_owners: bool, include_owned: bool):
    """Reuse only the SQL structure. All request-specific values are bound at execution."""
    bindings, owners = ACCESS_BINDINGS_TABLE, ACCESS_OWNERS_TABLE
    columns = {column.name: column for table in (bindings, owners) for column in table.c}

    def projection(table, kind):
        return select(
            literal(kind).label("decision_kind"),
            *(
                table.c[name] if name in table.c else literal(None, type_=column.type).label(name)
                for name, column in columns.items()
            ),
        )

    revision = _revision_for_heads(bindparam("revision_heads", expanding=True) if scoped else None)
    statements = [
        select(
            literal("revision").label("decision_kind"),
            *(
                cast(revision, String(MAX_POLICY_REVISION_LENGTH)).label(name)
                if name == "policy_revision"
                else literal(None, type_=column.type).label(name)
                for name, column in columns.items()
            ),
        )
    ]
    if has_subjects:
        predicate = tuple_(bindings.c.subject_type, bindings.c.subject_id).in_(
            bindparam("subjects", expanding=True)
        ) & (bindings.c.state == AccessBindingState.ACTIVE.value)
        if point:
            predicate &= or_(
                bindings.c.resource_type == AccessResourceType.SERVER.value,
                *(
                    (bindings.c.resource_type == kind.value)
                    & bindings.c.resource_key_hash.in_(bindparam(f"{kind.value}_keys", expanding=True))
                    for kind in (AccessResourceType.SCOPE, AccessResourceType.ARTIFACT)
                ),
            )
        statements.append(projection(bindings, "binding").where(predicate))
    if include_owners:
        statements.append(
            projection(owners, "owner").where(
                owners.c.owner_kind == "artifact",
                owners.c.object_key_hash.in_(bindparam("owner_keys", expanding=True)),
            )
        )
    if include_owned:
        statements.append(
            projection(owners, "owned").where(
                owners.c.owner_kind == "artifact",
                owners.c.owner_type == bindparam("principal_type"),
                owners.c.owner_id == bindparam("principal_id"),
            )
        )
    return union_all(*statements)


async def _binding_by_id(connection: Any, binding_id: str, *, for_update: bool = False) -> Mapping[Any, Any] | None:
    statement = select(ACCESS_BINDINGS_TABLE).where(ACCESS_BINDINGS_TABLE.c.binding_id == binding_id)
    if for_update:
        statement = statement.with_for_update()
    return (await connection.execute(statement)).mappings().one_or_none()


async def _idempotent_result(
    connection: Any,
    *,
    actor: PrincipalRef,
    key: str,
    operation: str,
    payload_hash: str,
    for_update: bool = False,
) -> tuple[str, str | None] | None:
    statement = select(ACCESS_IDEMPOTENCY_TABLE).where(
        ACCESS_IDEMPOTENCY_TABLE.c.actor_id == actor.id,
        ACCESS_IDEMPOTENCY_TABLE.c.idempotency_key_hash == _digest(key),
    )
    if for_update:
        statement = statement.with_for_update()
    row = (await connection.execute(statement)).mappings().one_or_none()
    if row is None:
        return None
    if row["operation"] != operation or row["payload_hash"] != payload_hash:
        raise AccessConflictError("idempotency-key")
    result = row["result_binding_id"]
    if result is None:
        raise AccessConflictError("idempotency-key")
    secondary = row["secondary_binding_id"]
    return str(result), None if secondary is None else str(secondary)


async def _record_idempotency(
    connection: Any,
    *,
    actor: PrincipalRef,
    key: str,
    operation: str,
    payload_hash: str,
    result_binding_id: str,
    secondary_binding_id: str | None = None,
) -> None:
    await connection.execute(
        insert(ACCESS_IDEMPOTENCY_TABLE).values(
            actor_id=actor.id,
            idempotency_key_hash=_digest(key),
            operation=operation,
            payload_hash=payload_hash,
            result_binding_id=result_binding_id,
            secondary_binding_id=secondary_binding_id,
        )
    )


def _singleton_key(binding: AccessBinding) -> str | None:
    if (
        ROLE_CARDINALITIES[binding.role] is AccessRoleCardinality.ONE_PER_RESOURCE
        and binding.state is AccessBindingState.ACTIVE
    ):
        return _digest(json.dumps((binding.resource.key, binding.role.value), separators=(",", ":")))
    return None


async def _insert_binding(connection: Any, binding: AccessBinding) -> None:
    singleton_key = _singleton_key(binding)
    if singleton_key is not None:
        # Expiration releases only the slot; retain the historical Binding for
        # lookup and idempotent replay. The unique key arbitrates concurrent claims.
        await connection.execute(
            update(ACCESS_BINDINGS_TABLE)
            .where(
                ACCESS_BINDINGS_TABLE.c.singleton_key == singleton_key,
                ACCESS_BINDINGS_TABLE.c.expires_at <= _timestamp(binding.created_at),
            )
            .values(singleton_key=None)
        )
    try:
        await connection.execute(insert(ACCESS_BINDINGS_TABLE).values(_binding_row(binding)))
    except IntegrityError as error:
        reason = "binding_cardinality_conflict" if singleton_key is not None else "idempotency-key"
        raise AccessConflictError(reason) from error


def _boundary_predicates(resource: ResourceRef, *, audit: bool = False) -> tuple[Any, ...]:
    table = ACCESS_AUDIT_EVENTS_TABLE if audit else ACCESS_BINDINGS_TABLE
    if resource.type is AccessResourceType.SERVER:
        return ()
    if resource.type is AccessResourceType.SCOPE:
        return (table.c.scope_id == resource.scope_id,)
    return _resource_predicates(table, resource)


def _resource_predicates(table: Table, resource: ResourceRef) -> tuple[Any, ...]:
    selector = resource.selector
    return (
        table.c.resource_type == resource.type.value,
        table.c.deployment_id == resource.deployment_id,
        table.c.scope_id == resource.scope_id,
        table.c.family == resource.family,
        table.c.artifact_id == resource.artifact_id,
        table.c.selector_type == (None if selector is None else selector.type),
        table.c.selector_entry_id == (None if selector is None else selector.entry_id),
    )


def _resource_row(resource: ResourceRef) -> dict[str, object | None]:
    selector = resource.selector
    return {
        "resource_type": resource.type.value,
        "deployment_id": resource.deployment_id,
        "scope_id": resource.scope_id,
        "family": resource.family,
        "artifact_id": resource.artifact_id,
        "selector_type": None if selector is None else selector.type,
        "selector_entry_id": None if selector is None else selector.entry_id,
    }


def _binding_row(binding: AccessBinding) -> dict[str, object | None]:
    return {
        "binding_id": binding.binding_id,
        **_subject_row("subject", binding.subject),
        "resource_key_hash": _digest(binding.resource.key),
        **_resource_row(binding.resource),
        "role": binding.role.value,
        "singleton_key": _singleton_key(binding),
        **_subject_row("granted_by", binding.granted_by),
        "reason": binding.reason,
        "created_at": _timestamp(binding.created_at),
        "expires_at": None if binding.expires_at is None else _timestamp(binding.expires_at),
        "state": binding.state.value,
        "version": binding.version,
        "policy_revision": binding.policy_revision,
        "idempotency_key": binding.idempotency_key,
        "revoked_at": None if binding.revoked_at is None else _timestamp(binding.revoked_at),
        **_optional_subject_row("revoked_by", binding.revoked_by),
    }


def _binding_mutation_row(binding: AccessBinding) -> dict[str, object | None]:
    return {
        "state": binding.state.value,
        "singleton_key": _singleton_key(binding),
        "version": binding.version,
        "policy_revision": binding.policy_revision,
        "revoked_at": None if binding.revoked_at is None else _timestamp(binding.revoked_at),
        **_optional_subject_row("revoked_by", binding.revoked_by),
    }


def _decode_binding(row: Mapping[Any, Any]) -> AccessBinding:
    return AccessBinding(
        binding_id=str(row["binding_id"]),
        subject=_subject(row, "subject"),
        resource=_decode_resource(row),
        role=AccessRole(str(row["role"])),
        granted_by=_principal(row, "granted_by"),
        reason=None if row["reason"] is None else str(row["reason"]),
        created_at=_parse_timestamp(row["created_at"]),
        expires_at=None if row["expires_at"] is None else _parse_timestamp(row["expires_at"]),
        state=AccessBindingState(str(row["state"])),
        version=int(row["version"]),
        policy_revision=str(row["policy_revision"]),
        idempotency_key=str(row["idempotency_key"]),
        revoked_at=None if row["revoked_at"] is None else _parse_timestamp(row["revoked_at"]),
        revoked_by=_optional_principal(row, "revoked_by"),
    )


def _owner_row(relation: ArtifactOwnerRelation) -> dict[str, object | None]:
    resource = relation.resource
    selector = resource.selector
    return {
        "owner_kind": "artifact",
        "object_key_hash": _digest(resource.key),
        "scope_id": resource.scope_id,
        "family": resource.family,
        "artifact_id": resource.artifact_id,
        "selector_type": None if selector is None else selector.type,
        "selector_entry_id": None if selector is None else selector.entry_id,
        **_subject_row("owner", relation.owner),
        "established_at": _timestamp(relation.established_at),
        "policy_revision": relation.policy_revision,
        "idempotency_key": relation.idempotency_key,
    }


def _decode_owner(row: Mapping[Any, Any]) -> ArtifactOwnerRelation:
    return ArtifactOwnerRelation(
        resource=_decode_resource(row, artifact_only=True),
        owner=_principal(row, "owner"),
        established_at=_parse_timestamp(row["established_at"]),
        policy_revision=str(row["policy_revision"]),
        idempotency_key=str(row["idempotency_key"]),
    )


def _candidate_owner_key(scope_id: str, candidate_id: str) -> str:
    return _digest(json.dumps((scope_id, candidate_id), ensure_ascii=False, separators=(",", ":")))


def _candidate_owner_row(attestation: CandidateOwnerAttestation) -> dict[str, object | None]:
    return {
        "scope_id": attestation.scope_id,
        "candidate_id": attestation.candidate_id,
        "owner_kind": "candidate",
        "object_key_hash": _candidate_owner_key(attestation.scope_id, attestation.candidate_id),
        "family": attestation.family,
        **_subject_row("owner", attestation.proposed_owner),
        "target_artifact_id": None if attestation.target is None else attestation.target.artifact_id,
        "idempotency_key": attestation.idempotency_key,
    }


def _decode_candidate_owner(row: Mapping[Any, Any]) -> CandidateOwnerAttestation:
    scope_id = str(row["scope_id"])
    family = str(row["family"])
    target_id = row["target_artifact_id"]
    return CandidateOwnerAttestation(
        scope_id=scope_id,
        candidate_id=str(row["candidate_id"]),
        family=family,
        proposed_owner=_principal(row, "owner"),
        target=(
            None if target_id is None else ResourceRef.artifact(scope_id, family=family, artifact_id=str(target_id))
        ),
        idempotency_key=str(row["idempotency_key"]),
    )


def _audit_row(event: AccessAuditEvent) -> dict[str, object | None]:
    return {
        "event_id": event.event_id,
        "occurred_at": _timestamp(event.occurred_at),
        "request_id": event.request_id,
        "transport": event.transport,
        "operation": event.operation,
        **_subject_row("principal", event.principal),
        **_optional_subject_row("actor", event.actor),
        "action": event.action.value,
        **_resource_row(event.resource),
        "allowed": event.allowed,
        "reason_code": event.reason_code,
        "policy_revision": event.policy_revision,
        **_optional_subject_row("matched_subject", event.matched_subject),
        "binding_id": event.binding_id,
        **_optional_subject_row("target", event.target),
        "role": None if event.role is None else event.role.value,
        "expected_version": event.expected_version,
        "result_version": event.result_version,
    }


def _decode_audit(row: Mapping[Any, Any]) -> AccessAuditEvent:
    return AccessAuditEvent(
        cursor=int(row["cursor"]),
        event_id=str(row["event_id"]),
        occurred_at=_parse_timestamp(row["occurred_at"]),
        request_id=None if row["request_id"] is None else str(row["request_id"]),
        transport=str(row["transport"]),
        operation=str(row["operation"]),
        principal=_principal(row, "principal"),
        actor=_optional_principal(row, "actor"),
        action=AccessAction(str(row["action"])),
        resource=_decode_resource(row),
        allowed=bool(row["allowed"]),
        reason_code=str(row["reason_code"]),
        policy_revision=None if row["policy_revision"] is None else str(row["policy_revision"]),
        matched_subject=_optional_subject(row, "matched_subject"),
        binding_id=None if row["binding_id"] is None else str(row["binding_id"]),
        target=_optional_subject(row, "target"),
        role=None if row["role"] is None else AccessRole(str(row["role"])),
        expected_version=None if row["expected_version"] is None else int(row["expected_version"]),
        result_version=None if row["result_version"] is None else int(row["result_version"]),
    )


def _decode_resource(row: Mapping[Any, Any], *, artifact_only: bool = False) -> ResourceRef:
    resource_type = AccessResourceType.ARTIFACT if artifact_only else AccessResourceType(str(row["resource_type"]))
    if resource_type is AccessResourceType.SERVER:
        return ResourceRef.server(str(row["deployment_id"]))
    if resource_type is AccessResourceType.SCOPE:
        return ResourceRef.scope(str(row["scope_id"]))
    selector_type = row["selector_type"]
    selector = (
        None
        if selector_type is None
        else MemoryEntrySelector(type=str(selector_type), entry_id=str(row["selector_entry_id"]))
    )
    return ResourceRef.artifact(
        str(row["scope_id"]),
        family=str(row["family"]),
        artifact_id=str(row["artifact_id"]),
        selector=selector,
    )


def _subject_row(prefix: str, subject: AccessSubjectRef) -> dict[str, object | None]:
    return {
        f"{prefix}_type": subject.type,
        f"{prefix}_id": subject.id,
        f"{prefix}_description": subject.description,
    }


def _optional_subject_row(prefix: str, subject: AccessSubjectRef | None) -> dict[str, object | None]:
    return (
        {f"{prefix}_type": None, f"{prefix}_id": None, f"{prefix}_description": None}
        if subject is None
        else _subject_row(prefix, subject)
    )


def _subject(row: Mapping[Any, Any], prefix: str) -> AccessSubjectRef:
    subject_type = str(row[f"{prefix}_type"])
    values = {
        "type": subject_type,
        "id": str(row[f"{prefix}_id"]),
        "description": None if row[f"{prefix}_description"] is None else str(row[f"{prefix}_description"]),
    }
    return GroupRef(**values) if subject_type == "group" else PrincipalRef(**values)


def _optional_subject(row: Mapping[Any, Any], prefix: str) -> AccessSubjectRef | None:
    return None if row[f"{prefix}_type"] is None else _subject(row, prefix)


def _principal(row: Mapping[Any, Any], prefix: str) -> PrincipalRef:
    value = _subject(row, prefix)
    if not isinstance(value, PrincipalRef):
        raise AccessInvalidRequestError("principal")
    return value


def _optional_principal(row: Mapping[Any, Any], prefix: str) -> PrincipalRef | None:
    value = _optional_subject(row, prefix)
    if value is not None and not isinstance(value, PrincipalRef):
        raise AccessInvalidRequestError("principal")
    return value


def _creation_hash(binding: AccessBinding) -> str:
    return _digest(
        "\0".join((
            binding.subject.type,
            binding.subject.id,
            binding.resource.key,
            binding.role.value,
            binding.reason or "",
            "" if binding.expires_at is None else _timestamp(binding.expires_at),
        ))
    )


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise AccessInvalidRequestError("timestamp")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _parse_timestamp(value: object) -> datetime:
    return datetime.fromisoformat(str(value))


def _digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


__all__ = ("ACCESS_TABLES", "RelationalAccessRepository")
