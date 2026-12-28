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

"""Authorization Provider SPI and Access Control use cases."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
from base64 import b64decode, urlsafe_b64encode
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, cast
from uuid import uuid4

from anyio import CancelScope
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from powercontext.builtin.authz._pat import current_pat, require_non_pat, require_pat_scope
from powercontext.builtin.authz.errors import (
    AccessBindingNotFoundError,
    AccessConflictError,
    AccessControlError,
    AccessDeniedError,
    AccessIdentityRequiredError,
    AccessInvalidRequestError,
    AccessUnavailableError,
)
from powercontext.builtin.authz.models import (
    DEFAULT_DEPLOYMENT_ID,
    ROLE_ACTIONS,
    ROLE_CHILD_ACTIONS,
    ROLE_RESOURCE_TYPES,
    AccessAction,
    AccessAuditEvent,
    AccessBinding,
    AccessBindingState,
    AccessDecision,
    AccessResourceType,
    AccessRole,
    AccessSubjectRef,
    ArtifactOwnerRelation,
    CandidateOwnerAttestation,
    GroupRef,
    HandoffReceiptIdentity,
    PrincipalRef,
    ResourceRef,
)
from powercontext.builtin.authz.profiles import (
    ARTIFACT_FAMILY_PROFILES,
    artifact_family_profile,
    validate_action_resource,
    validate_binding_role,
    validate_binding_subject,
)
from powercontext.limits import MAX_POLICY_REVISION_LENGTH

if TYPE_CHECKING:
    from sqlalchemy import Select

    from powercontext.builtin.authz.casbin import CasbinAuthorizationProvider


_T = TypeVar("_T")
_MAX_AUTHORIZED_FILTER_IDENTITIES = 10_000
_STATIC_SCOPE_ROLES = (
    AccessRole.SCOPE_VIEWER,
    AccessRole.SCOPE_CONTRIBUTOR,
    AccessRole.SCOPE_REVIEWER,
    AccessRole.SCOPE_DELEGATOR,
)


def _static_scope_receipt_keys(
    deployment_id: str, principal_id: str, scope_id: str, role: AccessRole
) -> tuple[str, str]:
    legacy = f"static-preset:{deployment_id}:{principal_id}:{scope_id}:{role.value}"
    # The relationship schema stores keys in VARCHAR(255), including internal presets.
    key = legacy if len(legacy) <= 255 else f"static-preset:sha256:{hashlib.sha256(legacy.encode()).hexdigest()}"
    return key, legacy


@dataclass(frozen=True, slots=True)
class AuthorizedResourceFilter:
    """Complete bounded identities and parent constraints produced before data access."""

    exact_resources: tuple[ResourceRef, ...]
    parent_constraints: tuple[ResourceRef, ...]
    complete: bool
    policy_revision: str | None
    max_direct_resource_keys: int
    ownership_only: frozenset[ResourceRef] = frozenset()


@dataclass(frozen=True, slots=True)
class AuthorizedResourcePage:
    """One stable, non-discovering page of resources visible to a Principal."""

    items: tuple[ResourceRef, ...]
    total: int
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class AccessBindingPage:
    """One authorized page of canonical Binding metadata."""

    items: tuple[AccessBinding, ...]
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class AccessAuditPage:
    """One authorized page from the append-only audit boundary."""

    items: tuple[AccessAuditEvent, ...]
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class AccessProviderCapabilities:
    """Enforcement features that one configured Provider can safely supply."""

    safe_resource_filtering: bool
    multi_requirement_check: bool
    relationship_management: bool
    group_subjects: bool = False
    multi_principal: bool = False
    max_direct_resource_keys: int = _MAX_AUTHORIZED_FILTER_IDENTITIES


@dataclass(frozen=True, slots=True)
class AccessAuditContext:
    """Trusted request facts attached to one decision."""

    transport: str
    operation: str
    request_id: str | None = None
    actor: PrincipalRef | None = None
    subject_groups: tuple[GroupRef, ...] = ()


@dataclass(frozen=True, slots=True)
class AccessRequest:
    """Normalized AuthZEN-shaped point decision request."""

    subject: PrincipalRef
    action: AccessAction
    resource: ResourceRef
    context: AccessAuditContext


@dataclass(slots=True)
class _PointDecisionBatch:
    principal: PrincipalRef
    groups: tuple[GroupRef, ...]
    provider_type: type
    task: asyncio.Task[Any] | None
    revision: str | None
    evaluations: dict[str, _PreparedPointDecisions]
    connection: AsyncConnection | None = None
    resource_keys: frozenset[str] = frozenset()
    has_expiring_bindings: bool = False


@dataclass(frozen=True, slots=True)
class _PreparedPointDecisions:
    evaluate: Callable[[AccessRequest], AccessDecision]
    has_expiring_bindings: bool

    def __call__(self, request: AccessRequest) -> AccessDecision:
        return self.evaluate(request)


@dataclass(frozen=True, slots=True)
class ResourceSearchRequest:
    """Normalized request for a safe Provider-owned resource filter."""

    subject: PrincipalRef
    action: AccessAction
    resource_type: AccessResourceType
    family: str | None
    context: AccessAuditContext


@dataclass(frozen=True, slots=True)
class BindingSearchRequest:
    """Bounded relationship query after its management boundary is authorized."""

    management_resource: ResourceRef
    subject: AccessSubjectRef | None = None
    role: AccessRole | None = None
    state: AccessBindingState | None = None
    cursor: str | None = None
    limit: int = 100
    visible_roles: tuple[AccessRole, ...] = ()
    scope_services_only: bool = False


@dataclass(frozen=True, slots=True)
class AuditSearchRequest:
    """Bounded audit query under one required administration boundary."""

    resource: ResourceRef
    action: AccessAction | None = None
    subject: AccessSubjectRef | None = None
    allowed: bool | None = None
    occurred_after: datetime | None = None
    occurred_before: datetime | None = None
    cursor: str | None = None
    limit: int = 100


@dataclass(frozen=True, slots=True)
class CreateBinding:
    """Validated intent to create one immutable Access Binding."""

    subject: AccessSubjectRef
    resource: ResourceRef
    role: AccessRole
    idempotency_key: str
    reason: str | None = None
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        _validate_idempotency_key(self.idempotency_key)
        if self.reason is not None and len(self.reason) > 1_024:
            raise AccessInvalidRequestError("reason")


@dataclass(frozen=True, slots=True)
class ReplaceBinding:
    """Atomic compare-and-swap replacement of one immutable Binding."""

    binding_id: str
    expected_version: int
    subject: AccessSubjectRef
    idempotency_key: str
    reason: str | None = None
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        _validate_idempotency_key(self.idempotency_key)
        if self.expected_version < 1:
            raise AccessInvalidRequestError("binding-version")
        if self.reason is not None and len(self.reason) > 1_024:
            raise AccessInvalidRequestError("reason")


@dataclass(frozen=True, slots=True)
class BindingReplacement:
    """The revoked Binding and its active replacement."""

    previous: AccessBinding
    current: AccessBinding


class AuthorizationProvider(Protocol):
    """Replaceable decision interface suitable for embedded or remote PDPs."""

    async def check(self, request: AccessRequest, /) -> AccessDecision: ...

    async def check_batch(
        self,
        requests: Sequence[AccessRequest],
        /,
    ) -> Sequence[AccessDecision]: ...

    async def resolve_resource_filter(
        self,
        request: ResourceSearchRequest,
        /,
    ) -> AuthorizedResourceFilter: ...


class RelationshipReader(Protocol):
    """Read canonical relationship metadata without reading business content."""

    async def get_receipt_identity(self, scope_id: str, source_id: str, /) -> HandoffReceiptIdentity | None: ...

    async def get_committed_receipt_identity(
        self, scope_id: str, source_id: str, /
    ) -> HandoffReceiptIdentity | None: ...

    async def get_binding(self, binding_id: str, /) -> AccessBinding | None: ...

    async def list_bindings(self, request: BindingSearchRequest, /) -> tuple[AccessBinding, ...]: ...

    async def get_artifact_owner(self, resource: ResourceRef, /) -> ArtifactOwnerRelation | None: ...

    async def get_candidate_owner(self, scope_id: str, candidate_id: str, /) -> CandidateOwnerAttestation | None: ...


class RelationshipWriter(Protocol):
    """Idempotent relationship mutations paired with a decision Provider."""

    async def record_receipt_identity(self, identity: HandoffReceiptIdentity, /) -> HandoffReceiptIdentity: ...

    async def commit_receipt_identity(self, identity: HandoffReceiptIdentity, /) -> HandoffReceiptIdentity: ...

    async def establish_artifact_owner(self, relation: ArtifactOwnerRelation, /) -> ArtifactOwnerRelation: ...

    async def attest_candidate_owner(
        self,
        attestation: CandidateOwnerAttestation,
        /,
    ) -> CandidateOwnerAttestation: ...

    async def create_binding(self, binding: AccessBinding, /) -> AccessBinding: ...

    async def revoke_binding(
        self,
        binding_id: str,
        /,
        *,
        expected_version: int,
        idempotency_key: str,
        revoked_at: datetime,
        revoked_by: PrincipalRef,
    ) -> AccessBinding: ...

    async def replace_binding(
        self,
        request: ReplaceBinding,
        /,
        *,
        actor: PrincipalRef,
        changed_at: datetime,
    ) -> BindingReplacement: ...


class RelationshipStore(RelationshipReader, RelationshipWriter, Protocol):
    """Complete relationship management capability used by public Access APIs."""


class AccessAuditStore(Protocol):
    """Append-only audit boundary that can use a dedicated compliance backend."""

    async def append_audit(self, event: AccessAuditEvent, /) -> AccessAuditEvent: ...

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
    ) -> tuple[AccessAuditEvent, ...]: ...


class IdempotentAccessAuditStore(AccessAuditStore, Protocol):
    """Optional recovery capability: one immutable event per stable event_id."""

    async def append_audit_once(self, event: AccessAuditEvent, /) -> AccessAuditEvent:
        """Return an identical replay, rejecting a reused ID with different fields."""
        ...


class AccessRepository(RelationshipReader, RelationshipWriter, AccessAuditStore, Protocol):
    """Read requirements used by the built-in Provider."""

    async def policy_revision(self) -> str: ...

    async def active_bindings(
        self,
        subjects: Sequence[AccessSubjectRef],
        *,
        now: datetime,
    ) -> tuple[AccessBinding, ...]: ...

    async def list_owned_resources(self, owner: PrincipalRef, /) -> tuple[ResourceRef, ...]: ...


@dataclass(frozen=True, slots=True)
class DecisionState:
    """One consistent read of the canonical state a decision derives from.

    ``policy_revision``, ``bindings``, ``artifact_owners`` and
    ``owned_resources`` are captured from the same committed snapshot, so a
    decision can never pair a policy revision with bindings from a different
    policy state.
    """

    policy_revision: str
    bindings: tuple[AccessBinding, ...]
    artifact_owners: Mapping[str, ArtifactOwnerRelation]
    owned_resources: tuple[ResourceRef, ...]


class SnapshotDecisionRepository(Protocol):
    """Optional repository capability: one consistent read for decision inputs.

    Implementations read the revision, active bindings, artifact owners and
    owned resources inside a single snapshot, and must either pin that
    snapshot themselves or verify it held for the whole read. A repository
    that cannot offer the capability at all falls back to the bounded
    revision-check-and-retry in :func:`read_decision_state`; one that offers it
    but reports an unstable read is retried within the same budget.
    """

    async def decision_snapshot(
        self,
        subjects: Sequence[AccessSubjectRef],
        *,
        now: datetime,
        artifact_resources: Sequence[ResourceRef] = (),
        owned_by: PrincipalRef | None = None,
    ) -> DecisionState: ...


_SNAPSHOT_RETRY_LIMIT = 3


async def read_decision_state(
    repository: AccessRepository,
    subjects: Sequence[AccessSubjectRef],
    *,
    now: datetime,
    artifact_resources: Sequence[ResourceRef] = (),
    owned_by: PrincipalRef | None = None,
    binding_resources: Sequence[ResourceRef] | None = None,
) -> DecisionState:
    """Read decision inputs from one snapshot when the repository offers one.

    Falls back to bounded revision-check-and-retry across the separate read
    methods, and fails closed when no stable read can be obtained. The
    evaluation time is captured once by the caller and used for every expiry
    comparison in the decision.
    """

    from powercontext.builtin.authz.repository import RelationalAccessRepository

    native = type(repository) is RelationalAccessRepository
    options = {"binding_resources": binding_resources} if native else {}
    snapshot_reader = repository._decision_snapshot if native else getattr(repository, "decision_snapshot", None)
    if callable(snapshot_reader):
        # A snapshot read reports an unstable revision rather than a mixture of
        # states; retry it within the same budget the separate-read fallback
        # uses, so a profile that cannot pin its isolation degrades in latency
        # instead of failing the decision outright.
        last_error: AccessUnavailableError | None = None
        for _ in range(_SNAPSHOT_RETRY_LIMIT):
            try:
                return await snapshot_reader(
                    subjects, now=now, artifact_resources=artifact_resources, owned_by=owned_by, **options
                )
            except AccessUnavailableError as error:
                if error.code != "policy-snapshot-unstable":
                    raise
                last_error = error
        raise AccessUnavailableError("policy-snapshot-unstable") from last_error
    for _ in range(_SNAPSHOT_RETRY_LIMIT):
        revision = await repository.policy_revision()
        bindings = await repository.active_bindings(subjects, now=now)
        artifact_owners: dict[str, ArtifactOwnerRelation] = {}
        for resource in artifact_resources:
            owner = await repository.get_artifact_owner(resource)
            if owner is not None:
                artifact_owners[resource.key] = owner
        owned_resources = await repository.list_owned_resources(owned_by) if owned_by is not None else ()
        if await repository.policy_revision() == revision:
            return DecisionState(revision, bindings, artifact_owners, owned_resources)
    raise AccessUnavailableError("policy-snapshot-unstable")


def _derive_authorized_resource_filter(
    *,
    bindings: Sequence[AccessBinding],
    owned_resources: Sequence[ResourceRef],
    request: ResourceSearchRequest,
    policy_revision: str,
) -> AuthorizedResourceFilter:
    """Derive the authorized resource filter shared by both providers.

    Single derivation for exact grants, inherited parent constraints and
    formal artifact ownership so the built-in and Casbin providers cannot
    drift. Callers fetch ``bindings`` and ``owned_resources`` through their
    own read boundary.
    """

    exact: dict[str, ResourceRef] = {}
    parents: dict[str, ResourceRef] = {}
    for binding in bindings:
        resource = binding.resource
        if (
            resource.type is request.resource_type
            and request.action in ROLE_ACTIONS[binding.role]
            and (request.family is None or resource.family == request.family)
        ):
            exact[resource.key] = resource
        elif _resource_is_parent(resource, request.resource_type) and _parent_binding_grants(
            binding, request.action, request.resource_type
        ):
            parents[resource.key] = resource
    ownership_only: set[ResourceRef] = set()
    if (
        request.resource_type is AccessResourceType.ARTIFACT
        and request.action in ROLE_ACTIONS[AccessRole.ARTIFACT_OWNER]
    ):
        # Match point decisions: an explicit share or inherited grant takes precedence over ownership.
        granted_scopes = {parent.scope_id for parent in parents.values()}
        server_grant = None in granted_scopes
        for resource in owned_resources:
            if request.family is None or resource.family == request.family:
                key = resource.key
                if key not in exact and not server_grant and resource.scope_id not in granted_scopes:
                    ownership_only.add(resource)
                exact[key] = resource
    return AuthorizedResourceFilter(
        exact_resources=tuple(exact[key] for key in sorted(exact)),
        parent_constraints=tuple(parents[key] for key in sorted(parents)),
        complete=True,
        policy_revision=policy_revision,
        max_direct_resource_keys=_MAX_AUTHORIZED_FILTER_IDENTITIES,
        ownership_only=frozenset(ownership_only),
    )


class BuiltinAuthorizationProvider:
    """Hierarchical RBAC profile backed by canonical immutable relationships."""

    def __init__(
        self,
        repository: AccessRepository,
        *,
        deployment_id: str = DEFAULT_DEPLOYMENT_ID,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._repository = repository
        self._deployment_id = deployment_id
        self._clock = clock or (lambda: datetime.now(UTC))

    def with_repository(self, repository: AccessRepository) -> BuiltinAuthorizationProvider:
        """Use transaction-local relationships without changing policy semantics."""
        return BuiltinAuthorizationProvider(repository, deployment_id=self._deployment_id, clock=self._clock)

    async def check(self, request: AccessRequest, /) -> AccessDecision:
        decisions = await self.check_batch((request,))
        return decisions[0]

    async def prepare_point_decisions(
        self,
        principal: PrincipalRef,
        groups: tuple[GroupRef, ...],
        resources: Sequence[ResourceRef],
        *,
        at: datetime | None = None,
    ) -> _PreparedPointDecisions:
        """Read immutable policy inputs once; apply expiry at each actual point check."""
        observed_at = self._clock() if at is None else at
        state = await read_decision_state(
            self._repository,
            (principal, *groups),
            now=observed_at,
            binding_resources=resources,
            artifact_resources=tuple(
                resource for resource in resources if resource.type is AccessResourceType.ARTIFACT
            ),
        )
        revision = contextual_policy_revision(state.policy_revision, groups)

        def decide(request: AccessRequest) -> AccessDecision:
            if request.action is AccessAction.ACCESS_SELF:
                return AccessDecision(True, "authenticated", revision)
            now = self._clock() if at is None else at
            bindings = tuple(binding for binding in state.bindings if binding.active_at(now))
            decision = _binding_decision(bindings, request.action, request.resource, policy_revision=revision)
            if decision.allowed:
                return decision
            owner = (
                state.artifact_owners.get(request.resource.key)
                if request.resource.type is AccessResourceType.ARTIFACT
                else None
            )
            if (
                owner is not None
                and owner.owner == principal
                and request.action in ROLE_ACTIONS[AccessRole.ARTIFACT_OWNER]
            ):
                return AccessDecision(True, "artifact-owner", revision, matched_subject=principal)
            return decision

        return _PreparedPointDecisions(decide, any(binding.expires_at is not None for binding in state.bindings))

    async def check_batch(
        self,
        requests: Sequence[AccessRequest],
        /,
    ) -> tuple[AccessDecision, ...]:
        if not requests:
            return ()
        principal = requests[0].subject
        if any(request.subject != principal for request in requests):
            raise AccessInvalidRequestError("batch-subject")
        decide = await self.prepare_point_decisions(
            principal,
            requests[0].context.subject_groups,
            tuple(request.resource for request in requests),
            at=self._clock(),
        )
        return tuple(decide(request) for request in requests)

    async def resolve_resource_filter(
        self,
        request: ResourceSearchRequest,
        /,
    ) -> AuthorizedResourceFilter:
        owned_by = (
            request.subject
            if request.resource_type is AccessResourceType.ARTIFACT
            and request.action in ROLE_ACTIONS[AccessRole.ARTIFACT_OWNER]
            else None
        )
        state = await read_decision_state(
            self._repository,
            (request.subject, *request.context.subject_groups),
            now=self._clock(),
            owned_by=owned_by,
        )
        revision = contextual_policy_revision(state.policy_revision, request.context.subject_groups)
        return _derive_authorized_resource_filter(
            bindings=state.bindings,
            owned_resources=state.owned_resources,
            request=request,
            policy_revision=revision,
        )


def _uses_ownership(resource: ResourceRef, decision: AccessDecision) -> bool:
    # Both built-in and Casbin decisions prefer a matching binding over the immutable owner relation.
    return resource.type is AccessResourceType.ARTIFACT and decision.allowed and decision.matched_binding_id is None


def _require_allowed(decision: AccessDecision) -> None:
    if not decision.allowed and decision.reason_code == "artifact-owner-pending":
        raise AccessUnavailableError("artifact_owner_pending")
    if not decision.allowed:
        raise AccessDeniedError


class ScopeEligibility(Protocol):
    """Additional eligibility for externally managed Scopes."""

    background_principal_id: str | None

    @property
    def is_bound(self) -> bool: ...

    def with_connection(self, connection: AsyncConnection) -> ScopeEligibility: ...

    def mutation(self) -> AbstractAsyncContextManager[AsyncConnection]: ...

    async def manages(self, scope_id: str | None) -> bool: ...

    async def managed_scope_ids(self, scope_ids: Sequence[str]) -> Sequence[str]: ...

    async def check(
        self,
        subject: PrincipalRef,
        checks: Sequence[tuple[AccessAction, ResourceRef, bool]],
        *,
        background: bool = False,
    ) -> tuple[bool, ...]: ...

    async def organization_binding_search(
        self, actor: PrincipalRef, request: BindingSearchRequest
    ) -> BindingSearchRequest | None: ...

    async def organization_binding_roles(
        self,
        actor: PrincipalRef,
        subject: AccessSubjectRef | None,
        resource: ResourceRef,
        *,
        operation: Literal["host", "grant", "revoke"],
    ) -> tuple[AccessRole, ...]: ...

    async def validate_grant(
        self,
        actor: PrincipalRef,
        recipient: AccessSubjectRef,
        resource: ResourceRef,
        *,
        role: AccessRole | None = None,
    ) -> None: ...


class AccessControlService:
    """Fail-closed Access orchestration shared by HTTP and MCP transports."""

    def __init__(
        self,
        provider: AuthorizationProvider,
        *,
        relationships: RelationshipStore | None,
        audit: AccessAuditStore,
        deployment_id: str = DEFAULT_DEPLOYMENT_ID,
        provider_capabilities: AccessProviderCapabilities | None = None,
        clock: Callable[[], datetime] | None = None,
        cursor_secret: bytes | None = None,
        static_scope_principal: PrincipalRef | None = None,
    ) -> None:
        self.provider = provider
        self.relationships = relationships
        self.audit = audit
        self.deployment_id = deployment_id
        self.mode = "enforced"
        self.provider_capabilities = provider_capabilities or AccessProviderCapabilities(
            safe_resource_filtering=True,
            multi_requirement_check=True,
            relationship_management=relationships is not None,
        )
        self._clock = clock or (lambda: datetime.now(UTC))
        self._cursor_secret = cursor_secret or secrets.token_bytes(32)
        self._static_scope_principal = static_scope_principal
        self.scope_eligibility: ScopeEligibility | None = None
        self._background_principal: PrincipalRef | None = None
        self._deferred_decisions: ContextVar[list[AccessAuditEvent] | None] = ContextVar(
            "powercontext_deferred_access_decisions",
            default=None,
        )
        self._point_batch: ContextVar[_PointDecisionBatch | None] = ContextVar(
            "powercontext_point_decision_batch", default=None
        )

    def for_background(self, principal: PrincipalRef) -> AccessControlService:
        """Bind organization eligibility to a trusted scheduler's service identity."""
        if principal.type != "service":
            return self
        access = copy(self)
        access._background_principal = principal
        return access

    @asynccontextmanager
    async def point_decision_batch(
        self, principal: PrincipalRef | None, *, context: AccessAuditContext
    ) -> AsyncIterator[None]:
        """Reuse canonical local policy inputs while a single generation attempt prepares work."""
        from powercontext.builtin.authz.casbin import CasbinAuthorizationProvider

        actor = _required_principal(principal)
        provider = self.provider
        if type(provider) not in {BuiltinAuthorizationProvider, CasbinAuthorizationProvider}:
            yield
            return
        batch = _PointDecisionBatch(actor, context.subject_groups, type(provider), asyncio.current_task(), None, {})
        token = self._point_batch.set(batch)
        try:
            yield
        finally:
            self._point_batch.reset(token)

    @asynccontextmanager
    async def prefetch_point_decisions(
        self,
        connection: AsyncConnection,
        principal: PrincipalRef | None,
        resources: Sequence[ResourceRef],
        *,
        context: AccessAuditContext,
        observed_revision: str | None = None,
    ) -> AsyncIterator[bool]:
        """Reuse local policy inputs, optionally fenced by a caller's single-statement observation.

        An observed revision can reuse only a complete matching batch. False asks
        the caller to retry under a pinned snapshot, without admitting any inputs.
        """
        from powercontext.builtin.authz.casbin import CasbinAuthorizationProvider
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        provider = self.provider
        repository = getattr(provider, "_repository", None)
        if (
            type(provider) not in {BuiltinAuthorizationProvider, CasbinAuthorizationProvider}
            or type(repository) is not RelationalAccessRepository
            or repository._bound_connection is not connection
            or connection.dialect.name not in {"sqlite", "mysql"}
            or not resources
        ):
            yield False
            return
        if observed_revision is None and connection.dialect.name == "sqlite":
            driver = (await connection.get_raw_connection()).driver_connection
            if not getattr(driver, "in_transaction", False):
                # SQLAlchemy's logical transaction alone does not pin SQLite SELECTs.
                yield False
                return
        actor = _required_principal(principal)
        selected = tuple({resource.key: resource for resource in resources}.values())
        batch = self._point_batch.get()
        if batch is not None and (
            batch.principal != actor
            or batch.groups != context.subject_groups
            or batch.provider_type is not type(provider)
            or batch.task is not asyncio.current_task()
        ):
            batch = None
        if observed_revision is not None:
            if (
                batch is None
                or batch.revision != observed_revision
                or any(resource.key not in batch.evaluations for resource in selected)
            ):
                yield False
                return
        elif batch is None:
            batch = _PointDecisionBatch(actor, context.subject_groups, type(provider), asyncio.current_task(), None, {})
        else:
            revision = await repository.policy_revision()
            if batch.revision != revision:
                batch.revision = revision
                batch.evaluations.clear()
                batch.has_expiring_bindings = False
        missing = tuple(resource for resource in selected if resource.key not in batch.evaluations)
        if missing:
            evaluate = await cast(
                "BuiltinAuthorizationProvider | CasbinAuthorizationProvider", provider
            ).prepare_point_decisions(actor, context.subject_groups, missing)
            batch.evaluations.update({resource.key: evaluate for resource in missing})
            batch.has_expiring_bindings |= evaluate.has_expiring_bindings
        previous_connection, previous_keys = batch.connection, batch.resource_keys
        batch.connection = connection
        batch.resource_keys = frozenset(resource.key for resource in selected)
        token = self._point_batch.set(batch)
        try:
            yield True
        finally:
            batch.connection, batch.resource_keys = previous_connection, previous_keys
            self._point_batch.reset(token)

    def point_decision_reuse_revision(self, connection: AsyncConnection) -> str | None:
        """Identify a prefetched local policy whose decisions cannot expire mid-batch.

        Requires an active ``point_decision_batch`` bound to the same connection and task;
        returns ``None`` outside that batch or when any prefetched binding can expire.
        """
        batch = self._point_batch.get()
        if (
            batch is not None
            and batch.connection is connection
            and batch.task is asyncio.current_task()
            and not batch.has_expiring_bindings
        ):
            return batch.revision
        return None

    def with_connection(self, connection):
        """Bind relationships, builtin authorization reads, and audit to a transaction."""
        from powercontext.builtin.authz.casbin import CasbinAuthorizationProvider
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        if not isinstance(self.relationships, RelationalAccessRepository) or self.audit is not self.relationships:
            raise AccessUnavailableError("transactional_relationships_unavailable")
        repository = self.relationships.with_connection(connection)
        provider = self.provider
        # Binding a Provider or Repository subclass could discard its custom rules; keep it unchanged.
        if (
            type(provider) is BuiltinAuthorizationProvider and type(provider._repository) is RelationalAccessRepository
        ) or (
            type(provider) is CasbinAuthorizationProvider
            and type(provider._repository) is RelationalAccessRepository
            and self.supports_read_snapshot(connection.engine)
        ):
            provider = provider.with_repository(repository)
        bound = copy(self)
        bound.provider = provider
        bound.relationships = bound.audit = repository
        if self.scope_eligibility is not None:
            bound.scope_eligibility = self.scope_eligibility.with_connection(connection)
        return bound

    def supports_read_snapshot(self, engine: AsyncEngine) -> bool:
        """Whether binding local policy to this engine preserves the Provider's rules."""
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        provider = self.provider
        canonical = type(provider) is BuiltinAuthorizationProvider
        if not canonical and type(provider).__module__ == "powercontext.builtin.authz.casbin":
            from powercontext.builtin.authz.casbin import CasbinAuthorizationProvider

            canonical = type(provider) is CasbinAuthorizationProvider
        if not canonical:
            return False
        repository = cast("BuiltinAuthorizationProvider | CasbinAuthorizationProvider", provider)._repository
        if type(repository) is not RelationalAccessRepository:
            return False
        policy_engine = repository._database.engine
        return policy_engine.url == engine.url and not (
            engine.dialect.name == "sqlite"
            and engine.url.database in {None, "", ":memory:"}
            and policy_engine is not engine
        )

    def supports_write_transaction(self, engine: AsyncEngine) -> bool:
        """Whether owner relations and audit can join this business database."""
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        if type(self.relationships) is not RelationalAccessRepository or self.audit is not self.relationships:
            return False
        relationship_engine = self.relationships._database.engine
        return relationship_engine.url == engine.url and not (
            engine.dialect.name == "sqlite"
            and engine.url.database in {None, "", ":memory:"}
            and relationship_engine is not engine
        )

    def for_read(self, connection: AsyncConnection) -> AccessControlService:
        """Use a local policy snapshot when available, preserving external point decisions."""
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        if not self.supports_read_snapshot(connection.engine):
            return self
        access = copy(self)
        provider = cast("BuiltinAuthorizationProvider | CasbinAuthorizationProvider", self.provider)
        repository = cast(RelationalAccessRepository, provider._repository).with_connection(connection)
        access.provider = provider.with_repository(repository)
        if self.relationships is provider._repository:
            access.relationships = repository
        if self.scope_eligibility is not None:
            access.scope_eligibility = self.scope_eligibility.with_connection(connection)
        return access

    def direct_scope_read_selection(
        self,
        connection: AsyncConnection,
        principal: PrincipalRef,
        *,
        context: AccessAuditContext,
    ) -> Select[tuple[str]] | None:
        """Project the canonical direct read grants into a caller's relational snapshot."""
        from powercontext.builtin.authz.repository import select_direct_scope_grants
        from powercontext.builtin.authz.scope_eligibility import RelationalScopeEligibility

        eligibility = self.scope_eligibility
        if (
            type(self) is not AccessControlService
            or current_pat.get() is not None
            or context.subject_groups
            or type(eligibility) is not RelationalScopeEligibility
            or eligibility.database.engine.url != connection.engine.url
            or eligibility._deployment_id not in {None, self.deployment_id}
            or not self.provider_capabilities.safe_resource_filtering
            or not self.supports_read_snapshot(connection.engine)
            or any(AccessAction.SCOPE_READ in actions for actions in ROLE_CHILD_ACTIONS.values())
        ):
            return None
        provider = cast("BuiltinAuthorizationProvider | CasbinAuthorizationProvider", self.provider)
        roles = tuple(
            role
            for role, actions in ROLE_ACTIONS.items()
            if ROLE_RESOURCE_TYPES[role] is AccessResourceType.SCOPE and AccessAction.SCOPE_READ in actions
        )
        # Project eligibility also requires a currently active direct grant.
        return select_direct_scope_grants(principal, roles, at=max(provider._clock(), datetime.now(UTC)))

    async def require_scope_read(self, principal, scope_id: str, *, connection, context: AccessAuditContext):
        return await self.for_read(connection).require(
            principal, AccessAction.SCOPE_READ, ResourceRef.scope(scope_id), context=context
        )

    async def bootstrap_subject_scope(self, connection, principal, scope_id, *, context):
        """Grant only a newly created ordinary Scope, in the Source transaction."""
        await self.grant_new_scope(
            connection,
            principal,
            scope_id,
            role=AccessRole.SCOPE_CONTRIBUTOR,
            context=context,
            operation="subject-scope",
            reason="Subject scope bootstrap",
        )

    async def grant_new_scope(
        self,
        connection: AsyncConnection,
        principal: PrincipalRef,
        scope_id: str,
        *,
        role: AccessRole,
        context: AccessAuditContext,
        operation: str,
        reason: str,
        granted_by: PrincipalRef | None = None,
    ) -> None:
        """Record a Scope allocator's initial role and audit in the creation transaction."""
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        require_non_pat()
        if not isinstance(self.relationships, RelationalAccessRepository):
            raise AccessUnavailableError("transactional_relationships_unavailable")
        subject = _required_principal(principal)
        granter = subject if granted_by is None else _required_principal(granted_by)
        repository = self.relationships.with_connection(connection)
        binding = AccessBinding(
            binding_id=str(uuid4()),
            subject=subject,
            resource=ResourceRef.scope(scope_id),
            role=role,
            granted_by=granter,
            reason=reason,
            created_at=self._clock(),
            expires_at=None,
            state=AccessBindingState.ACTIVE,
            version=1,
            policy_revision="pending",
            idempotency_key=f"{operation}:{scope_id}",
        )
        created = await repository.create_binding(binding)
        await self._record_relationship(created, principal=granter, context=context, audit=repository)

    async def revoke_scope_bindings(
        self,
        connection: AsyncConnection,
        actor: PrincipalRef,
        subject: PrincipalRef,
        scopes: Select[tuple[str]],
        *,
        idempotency_prefix: str,
        context: AccessAuditContext,
    ) -> None:
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        require_non_pat()
        if not isinstance(self.relationships, RelationalAccessRepository):
            raise AccessUnavailableError("transactional_relationships_unavailable")
        repository = self.relationships.with_connection(connection)
        for binding in await repository.active_scope_bindings(subject, scopes):
            revoked = await repository.revoke_binding(
                binding.binding_id,
                expected_version=binding.version,
                idempotency_key=f"{idempotency_prefix}:{binding.binding_id}",
                revoked_at=self._clock(),
                revoked_by=actor,
            )
            await self._record_relationship(
                revoked, principal=actor, context=context, expected_version=binding.version, audit=repository
            )

    async def readiness(self) -> bool:
        """Probe decisions and required stores without granting or caching authority."""

        subject = PrincipalRef(type="service", id="powercontext-readiness")
        server = ResourceRef.server(self.deployment_id)
        artifact = ResourceRef.artifact("powercontext-readiness", family="handoff", artifact_id="handoff")
        context = AccessAuditContext(transport="background", operation="access_readiness")
        try:
            async with asyncio.timeout(5):
                decisions = tuple(
                    await self.provider.check_batch((
                        AccessRequest(subject, AccessAction.SERVER_OBSERVE, server, context),
                        AccessRequest(subject, AccessAction.ARTIFACT_READ, artifact, context),
                    ))
                )
                if len(decisions) != 2:
                    return False
                for decision in decisions:
                    _validate_provider_decision(decision)
                await self.audit.list_audit(resource=server, limit=1)
                if self.relationships is not None:
                    await self.relationships.get_binding("powercontext-readiness")
                    await self.relationships.get_artifact_owner(artifact)
                    await self.relationships.get_receipt_identity("powercontext-readiness", "powercontext-readiness")
        except Exception:
            return False
        else:
            return True

    def uses_static_preset(self, principal: PrincipalRef | None) -> bool:
        return (
            current_pat.get() is None
            and self._static_scope_principal is not None
            and principal == self._static_scope_principal
        )

    def can_bootstrap_static_scope(
        self, principal: PrincipalRef | None, action: AccessAction, resource: ResourceRef
    ) -> bool:
        """Whether the fixed preset can supply a denied action on this Scope."""

        if not self.uses_static_preset(principal) or resource.scope_id is None:
            return False
        actions = ROLE_ACTIONS if resource.type is AccessResourceType.SCOPE else ROLE_CHILD_ACTIONS
        return any(action in actions[role] for role in _STATIC_SCOPE_ROLES)

    async def static_scope_bootstrap_would_grant(
        self, principal: PrincipalRef, action: AccessAction, resource: ResourceRef
    ) -> bool:
        """Inspect whether a denied check can gain a new local preset binding.

        An existing preset receipt is final, including after revocation. This
        preview must not treat that receipt as a grant or recreate its binding.
        """
        if not self.can_bootstrap_static_scope(principal, action, resource):
            return False
        if self.scope_eligibility is not None and await self.scope_eligibility.manages(resource.scope_id):
            return False
        from powercontext.builtin.authz.casbin import CasbinAuthorizationProvider
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        repository = self.relationships
        if type(repository) is not RelationalAccessRepository or type(self.provider) not in {
            BuiltinAuthorizationProvider,
            CasbinAuthorizationProvider,
        }:
            return False
        actions = ROLE_ACTIONS if resource.type is AccessResourceType.SCOPE else ROLE_CHILD_ACTIONS
        for role in _STATIC_SCOPE_ROLES:
            if action not in actions[role]:
                continue
            key, legacy = _static_scope_receipt_keys(self.deployment_id, principal.id, resource.scope_id, role)
            if await _access_call(repository.static_scope_initialized(principal, (key,))):
                continue
            if key != legacy and await _access_call(repository.static_scope_initialized(principal, (legacy,))):
                continue
            return True
        return False

    async def bootstrap_static_scope(
        self,
        principal: PrincipalRef | None,
        scope_id: str,
        *,
        context: AccessAuditContext,
    ) -> None:
        """Materialize the fixed preset for creation or a denied action's cold retry."""

        actor = _required_principal(principal)
        if not self.uses_static_preset(actor):
            return
        if self.scope_eligibility is not None and await self.scope_eligibility.manages(scope_id):
            return
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        resource = ResourceRef.scope(scope_id)
        keys = tuple(
            _static_scope_receipt_keys(self.deployment_id, actor.id, scope_id, role)[0] for role in _STATIC_SCOPE_ROLES
        )
        repository = self._relationship_writer()
        if type(repository) is RelationalAccessRepository and await repository.static_scope_initialized(actor, keys):
            return
        now = self._clock()
        for role in _STATIC_SCOPE_ROLES:
            key, legacy = _static_scope_receipt_keys(self.deployment_id, actor.id, scope_id, role)
            if (
                key != legacy
                and type(repository) is RelationalAccessRepository
                and await _access_call(repository.static_scope_initialized(actor, (legacy,)))
            ):
                continue
            binding = AccessBinding(
                binding_id=str(uuid4()),
                subject=actor,
                resource=resource,
                role=role,
                granted_by=actor,
                reason="static bearer preset",
                created_at=now,
                expires_at=None,
                state=AccessBindingState.ACTIVE,
                version=1,
                policy_revision="pending",
                idempotency_key=key,
            )
            created = await _access_call(self._relationship_writer().create_binding(binding))
            if created.binding_id == binding.binding_id:
                await _access_call(self._record_relationship(created, principal=actor, context=context))

    async def check(
        self,
        principal: PrincipalRef | None,
        action: AccessAction,
        resource: ResourceRef,
        *,
        context: AccessAuditContext,
    ) -> AccessDecision:
        actor = _required_principal(principal)
        validate_action_resource(action, resource, deployment_id=self.deployment_id)
        request = AccessRequest(subject=actor, action=action, resource=resource, context=context)
        batch = self._point_batch.get()
        repository = getattr(self.provider, "_repository", None)
        if (
            batch is not None
            and type(self.provider) is batch.provider_type
            and getattr(repository, "_bound_connection", None) is batch.connection
            and batch.principal == actor
            and batch.groups == context.subject_groups
            and batch.task is asyncio.current_task()
            and resource.key in batch.resource_keys
        ):
            try:
                decision = batch.evaluations[resource.key](request)
            except AccessControlError:
                raise
            except Exception as error:
                raise AccessUnavailableError() from error
        else:
            decision = await _access_call(self.provider.check(request))
        _validate_provider_decision(decision)
        if self.scope_eligibility is not None:
            (eligible,) = await _access_call(
                self.scope_eligibility.check(
                    actor,
                    ((action, resource, _uses_ownership(resource, decision)),),
                    background=actor == self._background_principal,
                )
            )
            if not eligible:
                decision = AccessDecision(False, "organization-membership-required", decision.policy_revision)
        if (pat := current_pat.get()) is not None:
            decision = pat.restrict(
                actor,
                action,
                resource,
                decision,
                context.operation,
                background=self._background_principal if context.transport == "background" else None,
            )
        if action is not AccessAction.ACCESS_SELF:
            await _access_call(self._record_decision(actor, action, resource, decision, context=context))
        return decision

    async def require(
        self,
        principal: PrincipalRef | None,
        action: AccessAction,
        resource: ResourceRef,
        *,
        context: AccessAuditContext,
    ) -> AccessDecision:
        decision = await self.check(principal, action, resource, context=context)
        _require_allowed(decision)
        return decision

    async def check_scope_batch(
        self,
        principal: PrincipalRef | None,
        action: AccessAction,
        scope_ids: Sequence[str],
        *,
        context: AccessAuditContext,
    ) -> tuple[tuple[str, AccessDecision], ...]:
        """Keep each decision paired with its Scope, including denials and their reasons."""
        checks = tuple((action, ResourceRef.scope(scope_id)) for scope_id in scope_ids)
        decisions = await self.check_batch(principal, checks, context=context)
        return tuple(zip(scope_ids, decisions, strict=True))

    async def check_batch(
        self,
        principal: PrincipalRef | None,
        checks: Sequence[tuple[AccessAction, ResourceRef]],
        *,
        context: AccessAuditContext,
    ) -> tuple[AccessDecision, ...]:
        if not self.provider_capabilities.multi_requirement_check:
            raise AccessUnavailableError("multi_requirement_check_unavailable")
        actor = _required_principal(principal)
        for action, resource in checks:
            validate_action_resource(action, resource, deployment_id=self.deployment_id)
        requests = tuple(
            AccessRequest(subject=actor, action=action, resource=resource, context=context)
            for action, resource in checks
        )
        decisions = tuple(await _access_call(self.provider.check_batch(requests)))
        if len(decisions) != len(checks):
            raise AccessUnavailableError()
        for decision in decisions:
            _validate_provider_decision(decision)
        if self.scope_eligibility is not None:
            eligible = await _access_call(
                self.scope_eligibility.check(
                    actor,
                    tuple(
                        (action, resource, _uses_ownership(resource, decision))
                        for (action, resource), decision in zip(checks, decisions, strict=True)
                    ),
                    background=actor == self._background_principal,
                )
            )
            decisions = tuple(
                decision
                if allowed or not decision.allowed
                else AccessDecision(False, "organization-membership-required", decision.policy_revision)
                for decision, allowed in zip(decisions, eligible, strict=True)
            )
        if (pat := current_pat.get()) is not None:
            decisions = tuple(
                pat.restrict(
                    actor,
                    action,
                    resource,
                    decision,
                    context.operation,
                    background=self._background_principal if context.transport == "background" else None,
                )
                for (action, resource), decision in zip(checks, decisions, strict=True)
            )
        await _access_call(
            self._record_decisions(
                self._decision_audit_event(actor, action, resource, decision, context=context)
                for (action, resource), decision in zip(checks, decisions, strict=True)
                if action is not AccessAction.ACCESS_SELF
            )
        )
        return decisions

    async def require_all(
        self,
        principal: PrincipalRef | None,
        checks: Sequence[tuple[AccessAction, ResourceRef]],
        *,
        context: AccessAuditContext,
    ) -> tuple[AccessDecision, ...]:
        decisions = await self.check_batch(principal, checks, context=context)
        if any(not decision.allowed and decision.reason_code != "artifact-owner-pending" for decision in decisions):
            raise AccessDeniedError
        if not all(decision.allowed for decision in decisions):
            raise AccessUnavailableError("artifact_owner_pending")
        return decisions

    async def require_any(
        self,
        principal: PrincipalRef | None,
        checks: Sequence[tuple[AccessAction, ResourceRef]],
        *,
        context: AccessAuditContext,
    ) -> tuple[AccessDecision, ...]:
        decisions = await self.check_batch(principal, checks, context=context)
        if not any(decision.allowed for decision in decisions):
            if any(decision.reason_code == "artifact-owner-pending" for decision in decisions):
                raise AccessUnavailableError("artifact_owner_pending")
            raise AccessDeniedError
        return decisions

    async def list_resources(
        self,
        principal: PrincipalRef | None,
        *,
        action: AccessAction,
        resource_type: AccessResourceType,
        family: str | None = None,
        cursor: str | None = None,
        limit: int = 100,
        context: AccessAuditContext,
        query_resources: Callable[[AuthorizedResourceFilter], Awaitable[Sequence[ResourceRef]]] | None = None,
    ) -> AuthorizedResourcePage:
        if limit < 1 or limit > 500:
            raise AccessInvalidRequestError("limit")
        actor = _required_principal(principal)
        resources, policy_revision = await self.discover_resources(
            actor,
            action=action,
            resource_type=resource_type,
            family=family,
            context=context,
            query_resources=query_resources,
        )
        ordered_by_key = {resource.key: resource for resource in resources}
        ordered = tuple(ordered_by_key[key] for key in sorted(ordered_by_key))
        after_key = self._decode_cursor(
            cursor,
            actor=actor,
            action=action,
            resource_type=resource_type,
            family=family,
            policy_revision=policy_revision,
        )
        visible = ordered if after_key is None else tuple(resource for resource in ordered if resource.key > after_key)
        items = visible[:limit]
        next_cursor = (
            self._encode_cursor(
                items[-1].key,
                actor=actor,
                action=action,
                resource_type=resource_type,
                family=family,
                policy_revision=policy_revision,
            )
            if len(visible) > len(items)
            else None
        )
        return AuthorizedResourcePage(items=items, total=len(ordered), next_cursor=next_cursor)

    async def discover_resources(
        self,
        principal: PrincipalRef,
        *,
        action: AccessAction,
        resource_type: AccessResourceType,
        family: str | None = None,
        context: AccessAuditContext,
        query_resources: Callable[[AuthorizedResourceFilter], Awaitable[Sequence[ResourceRef]]] | None = None,
    ) -> tuple[tuple[ResourceRef, ...], str | None]:
        """Resolve visible resources without making per-resource access attempts."""
        if not self.provider_capabilities.safe_resource_filtering:
            raise AccessUnavailableError("safe_resource_filtering_unavailable")
        _validate_resource_list_query(action=action, resource_type=resource_type, family=family)
        pat = current_pat.get()
        if pat is not None and (principal != pat.principal or action not in pat.actions):
            raise AccessDeniedError
        request = ResourceSearchRequest(
            subject=principal,
            action=action,
            resource_type=resource_type,
            family=family,
            context=context,
        )
        authorized_filter = await _access_call(self.provider.resolve_resource_filter(request))
        _validate_resource_filter(
            authorized_filter,
            action=action,
            resource_type=resource_type,
            family=family,
            deployment_id=self.deployment_id,
            provider_limit=self.provider_capabilities.max_direct_resource_keys,
        )
        if pat is not None:
            # A deployment-wide parent cannot be handed to a query that expands all its children.
            if any(parent.scope_id is None for parent in authorized_filter.parent_constraints):
                raise AccessDeniedError
            authorized_filter = replace(
                authorized_filter,
                exact_resources=tuple(r for r in authorized_filter.exact_resources if pat.contains(r.scope_id)),
                parent_constraints=tuple(r for r in authorized_filter.parent_constraints if pat.contains(r.scope_id)),
                ownership_only=frozenset(r for r in authorized_filter.ownership_only if pat.contains(r.scope_id)),
            )
        if authorized_filter.parent_constraints and query_resources is None:
            raise AccessUnavailableError("safe_resource_filtering_unavailable")
        resources = (
            authorized_filter.exact_resources
            if query_resources is None
            else tuple(await _access_call(query_resources(authorized_filter)))
        )
        unchecked = set(resources).difference(authorized_filter.exact_resources)
        if any(
            not any(_binding_covers(parent, resource) for parent in authorized_filter.parent_constraints)
            for resource in unchecked
        ):
            raise AccessUnavailableError("safe_resource_filtering_unavailable")
        if self.scope_eligibility is not None:
            eligible = await _access_call(
                self.scope_eligibility.check(
                    principal, tuple((action, item, item in authorized_filter.ownership_only) for item in resources)
                )
            )
            resources = tuple(item for item, allowed in zip(resources, eligible, strict=True) if allowed)
        return resources, authorized_filter.policy_revision

    async def list_bindings(
        self,
        principal: PrincipalRef | None,
        request: BindingSearchRequest,
        *,
        context: AccessAuditContext,
    ) -> AccessBindingPage:
        require_non_pat()
        if request.limit < 1 or request.limit > 500:
            raise AccessInvalidRequestError("limit")
        actor = _required_principal(principal)
        resource = request.management_resource
        policy = self.scope_eligibility
        scoped = await _access_call(policy.organization_binding_search(actor, request)) if policy else None
        if scoped is not None:
            request = scoped
            policy_revision = None
        else:
            checks = await self._scope_management_checks(
                resource, _binding_list_checks(resource, deployment_id=self.deployment_id)
            )
            decisions = await self.require_any(actor, checks, context=context)
            policy_revision = next(
                (decision.policy_revision for decision in decisions if decision.allowed),
                None,
            )
            delegate_only = (
                request.management_resource.type is AccessResourceType.SCOPE
                and decisions[0].allowed
                and not any(decision.allowed for decision in decisions[1:])
            )
            if delegate_only:
                request = replace(request, visible_roles=(AccessRole.HANDOFF_VIEWER, AccessRole.HANDOFF_RECEIVER))
        query = _binding_query_identity(request)
        after = self._decode_scoped_cursor(
            request.cursor,
            actor=actor,
            operation="access.bindings.list",
            query=query,
            policy_revision=policy_revision,
        )
        rows = await _access_call(
            self._relationship_reader().list_bindings(replace(request, cursor=after, limit=request.limit + 1))
        )
        items = rows[: request.limit]
        next_cursor = (
            self._encode_scoped_cursor(
                items[-1].binding_id,
                actor=actor,
                operation="access.bindings.list",
                query=query,
                policy_revision=policy_revision,
            )
            if len(rows) > len(items)
            else None
        )
        return AccessBindingPage(items=items, next_cursor=next_cursor)

    async def list_audit(
        self,
        principal: PrincipalRef | None,
        request: AuditSearchRequest,
        *,
        context: AccessAuditContext,
    ) -> AccessAuditPage:
        require_non_pat()
        if request.limit < 1 or request.limit > 500:
            raise AccessInvalidRequestError("limit")
        if (
            request.occurred_after is not None
            and request.occurred_before is not None
            and request.occurred_after >= request.occurred_before
        ):
            raise AccessInvalidRequestError("time-range")
        actor = _required_principal(principal)
        if request.resource.type is AccessResourceType.SERVER:
            checks = ((AccessAction.SERVER_ADMIN, request.resource),)
        elif request.resource.type is AccessResourceType.SCOPE:
            checks = await self._scope_management_checks(
                request.resource, _administrative_checks(request.resource, deployment_id=self.deployment_id)
            )
        else:
            raise AccessInvalidRequestError("action-resource")
        decisions = await self.require_any(actor, checks, context=context)
        policy_revision = next(
            (decision.policy_revision for decision in decisions if decision.allowed),
            None,
        )
        query = _audit_query_identity(request)
        decoded_after = self._decode_scoped_cursor(
            request.cursor,
            actor=actor,
            operation="access.audit.list",
            query=query,
            policy_revision=policy_revision,
        )
        try:
            after = None if decoded_after is None else int(decoded_after)
        except ValueError as error:
            raise AccessInvalidRequestError("cursor") from error
        rows = await _access_call(
            self.audit.list_audit(
                resource=request.resource,
                after=after,
                limit=request.limit + 1,
                action=request.action,
                subject=request.subject,
                allowed=request.allowed,
                occurred_after=request.occurred_after,
                occurred_before=request.occurred_before,
            )
        )
        items = rows[: request.limit]
        next_cursor = (
            self._encode_scoped_cursor(
                str(items[-1].cursor),
                actor=actor,
                operation="access.audit.list",
                query=query,
                policy_revision=policy_revision,
            )
            if len(rows) > len(items)
            else None
        )
        return AccessAuditPage(items=items, next_cursor=next_cursor)

    async def record_receipt_identity(self, identity: HandoffReceiptIdentity) -> HandoffReceiptIdentity:
        require_pat_scope(identity.scope_id)
        return await _access_call(self._relationship_writer().record_receipt_identity(identity))

    async def commit_receipt_identity(self, identity: HandoffReceiptIdentity) -> HandoffReceiptIdentity:
        require_pat_scope(identity.scope_id)
        return await _access_call(self._relationship_writer().commit_receipt_identity(identity))

    async def receipt_identity(self, scope_id: str, source_id: str) -> HandoffReceiptIdentity | None:
        require_pat_scope(scope_id)
        return await _access_call(self._relationship_reader().get_receipt_identity(scope_id, source_id))

    async def committed_receipt_identity(self, scope_id: str, source_id: str) -> HandoffReceiptIdentity | None:
        require_pat_scope(scope_id)
        return await _access_call(self._relationship_reader().get_committed_receipt_identity(scope_id, source_id))

    async def establish_artifact_owner(
        self,
        resource: ResourceRef,
        owner: PrincipalRef,
        *,
        idempotency_key: str,
        context: AccessAuditContext,
    ) -> ArtifactOwnerRelation:
        return (await self.establish_artifact_owners(((resource, idempotency_key),), owner, context=context))[0]

    async def establish_artifact_owners(
        self,
        resources: Sequence[tuple[ResourceRef, str]],
        owner: PrincipalRef,
        *,
        context: AccessAuditContext,
    ) -> tuple[ArtifactOwnerRelation, ...]:
        """Establish an independent local owner set, retaining each relation and audit."""
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        if not resources:
            return ()
        relations = []
        for resource, key in resources:
            if resource.type is not AccessResourceType.ARTIFACT:
                raise AccessInvalidRequestError("artifact-identity")
            require_pat_scope(resource.scope_id)
            _validate_idempotency_key(key)
            relations.append(
                ArtifactOwnerRelation(
                    resource=resource,
                    owner=owner,
                    established_at=self._clock(),
                    policy_revision="pending",
                    idempotency_key=key,
                )
            )
        writer = self._relationship_writer()
        if type(writer) is not RelationalAccessRepository or self.audit is not writer:
            established = []
            for relation in relations:
                item = await _access_call(writer.establish_artifact_owner(relation))
                await _access_call(self._record_owner(item, principal=owner, context=context))
                established.append(item)
            return tuple(established)
        if writer._bound_connection is None:
            async with writer._database.transaction() as connection:
                return await self.with_connection(connection).establish_artifact_owners(
                    resources, owner, context=context
                )
        established = await _access_call(writer.establish_artifact_owners(relations))
        await _access_call(
            writer.append_audits(
                tuple(self._owner_event(relation, principal=owner, context=context) for relation in established)
            )
        )
        return established

    async def attest_candidate_owner(
        self,
        *,
        scope_id: str,
        candidate_id: str,
        family: str,
        proposed_owner: PrincipalRef,
        target: ResourceRef | None,
        idempotency_key: str,
    ) -> CandidateOwnerAttestation:
        attestation = CandidateOwnerAttestation(
            scope_id=scope_id,
            candidate_id=candidate_id,
            family=family,
            proposed_owner=proposed_owner,
            target=target,
            idempotency_key=idempotency_key,
        )
        return (await self.attest_candidate_owners((attestation,)))[0]

    async def attest_candidate_owners(
        self, attestations: Sequence[CandidateOwnerAttestation]
    ) -> tuple[CandidateOwnerAttestation, ...]:
        """Persist one independent candidate window under the configured relationship store."""
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        if not attestations:
            return ()
        for attestation in attestations:
            require_pat_scope(attestation.scope_id)
            _validate_idempotency_key(attestation.idempotency_key)
        writer = self._relationship_writer()
        if type(writer) is not RelationalAccessRepository:
            return tuple([await _access_call(writer.attest_candidate_owner(item)) for item in attestations])
        return await _access_call(writer.attest_candidate_owners(attestations))

    async def candidate_owner(self, scope_id: str, candidate_id: str) -> CandidateOwnerAttestation | None:
        require_pat_scope(scope_id)
        return await _access_call(self._relationship_reader().get_candidate_owner(scope_id, candidate_id))

    async def candidate_owners(self, scope_id, candidate_ids):
        """Read persisted owner attestations without deriving ownership from grants."""
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        require_pat_scope(scope_id)
        repository = self._relationship_reader()
        if type(repository) is RelationalAccessRepository:
            return await _access_call(repository.get_candidate_owners(scope_id, candidate_ids))
        owners = {}
        for identity in candidate_ids:
            owner = await _access_call(repository.get_candidate_owner(scope_id, identity))
            if owner is not None:
                owners[identity] = owner
        return owners

    async def artifact_owner(self, resource: ResourceRef) -> ArtifactOwnerRelation | None:
        """Return owner metadata without reading the protected Artifact body."""

        if resource.type is not AccessResourceType.ARTIFACT:
            raise AccessInvalidRequestError("artifact-identity")
        require_pat_scope(resource.scope_id)
        return await _access_call(self._relationship_reader().get_artifact_owner(resource))

    async def _scope_management_checks(
        self,
        resource: ResourceRef,
        checks: tuple[tuple[AccessAction, ResourceRef], ...],
    ) -> tuple[tuple[AccessAction, ResourceRef], ...]:
        policy = self.scope_eligibility
        if policy is None or not await _access_call(policy.manages(resource.scope_id)):
            return checks
        # A target check composes Access policy (including inherited roles) with organization eligibility.
        return tuple(check for check in checks if check[0] is not AccessAction.SERVER_ADMIN)

    async def require_host_binding_read(
        self, actor: PrincipalRef, scope_id: str, *, context: AccessAuditContext
    ) -> None:
        """Keep legacy descriptor inspection separate from managed content access."""
        decision = await self.check(actor, AccessAction.SCOPE_READ, ResourceRef.scope(scope_id), context=context)
        if decision.allowed:
            return
        if self.scope_eligibility is not None and await _access_call(self.scope_eligibility.manages(scope_id)):
            _require_allowed(decision)
        await self.require(actor, AccessAction.SERVER_OBSERVE, ResourceRef.server(self.deployment_id), context=context)

    async def require_host_binding_management(
        self, actor: PrincipalRef, scope_id: str, *, clearing: bool, context: AccessAuditContext
    ) -> None:
        """Authorize one endpoint of a host mapping, including organization recovery authority."""
        require_non_pat()
        resource = ResourceRef.scope(scope_id)
        policy = self.scope_eligibility
        if policy is not None and AccessRole.SCOPE_ADMIN in await _access_call(
            policy.organization_binding_roles(actor, None, resource, operation="host")
        ):
            return
        decision = await self.check(actor, AccessAction.SCOPE_ADMIN, resource, context=context)
        if decision.allowed:
            return
        # A deployment administrator can remove a stale key after its personal owner leaves.
        if not clearing and policy is not None and await _access_call(policy.manages(scope_id)):
            _require_allowed(decision)
        await self.require(actor, AccessAction.SERVER_ADMIN, ResourceRef.server(self.deployment_id), context=context)

    async def _require_binding_management(
        self,
        actor: PrincipalRef,
        subject: AccessSubjectRef,
        resource: ResourceRef,
        role: AccessRole,
        context: AccessAuditContext,
        *,
        operation: Literal["grant", "revoke"] = "grant",
    ) -> None:
        policy = self.scope_eligibility
        if policy is not None and role in await _access_call(
            policy.organization_binding_roles(actor, subject, resource, operation=operation)
        ):
            return
        checks = await self._scope_management_checks(
            resource, _administrative_checks(resource, deployment_id=self.deployment_id)
        )
        await self.require_any(actor, checks, context=context)

    async def create_binding(
        self,
        principal: PrincipalRef | None,
        request: CreateBinding,
        *,
        context: AccessAuditContext,
        validate_resource: Callable[[ResourceRef], Awaitable[None]] | None = None,
    ) -> AccessBinding:
        require_non_pat()
        policy = self.scope_eligibility
        if policy is not None and not policy.is_bound and await policy.manages(request.resource.scope_id):
            async with policy.mutation() as connection:
                return await self.with_connection(connection).create_binding(
                    principal, request, context=context, validate_resource=validate_resource
                )
        validate_binding_role(request.resource, request.role, deployment_id=self.deployment_id)
        validate_binding_subject(request.resource, request.role, request.subject.type)
        if isinstance(request.subject, GroupRef) and not self.provider_capabilities.group_subjects:
            raise AccessInvalidRequestError("group-subjects-unavailable")
        now = self._clock()
        if request.expires_at is not None and request.expires_at <= now:
            raise AccessInvalidRequestError("binding-expired")
        actor = _required_principal(principal)
        if policy is not None:
            await policy.validate_grant(actor, request.subject, request.resource, role=request.role)
        await self._require_binding_management(actor, request.subject, request.resource, request.role, context)
        if validate_resource is not None:
            await validate_resource(request.resource)
        candidate = AccessBinding(
            binding_id=str(uuid4()),
            subject=request.subject,
            resource=request.resource,
            role=request.role,
            granted_by=actor,
            reason=request.reason,
            created_at=now,
            expires_at=request.expires_at,
            state=AccessBindingState.ACTIVE,
            version=1,
            policy_revision="pending",
            idempotency_key=request.idempotency_key,
        )
        created = await _access_call(self._relationship_writer().create_binding(candidate))
        await _access_call(self._record_relationship(created, principal=actor, context=context))
        return created

    async def revoke_binding(
        self,
        principal: PrincipalRef | None,
        binding_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
        context: AccessAuditContext,
    ) -> AccessBinding:
        require_non_pat()
        policy = self.scope_eligibility
        _validate_idempotency_key(idempotency_key)
        actor = _required_principal(principal)
        binding = await _access_call(self._relationship_reader().get_binding(binding_id))
        if (
            policy is not None
            and not policy.is_bound
            and binding is not None
            and await policy.manages(binding.resource.scope_id)
        ):
            async with policy.mutation() as connection:
                return await self.with_connection(connection).revoke_binding(
                    principal,
                    binding_id,
                    expected_version=expected_version,
                    idempotency_key=idempotency_key,
                    context=context,
                )
        if binding is None:
            server = ResourceRef.server(self.deployment_id)
            decision = await self.check(actor, AccessAction.SERVER_ADMIN, server, context=context)
            if decision.allowed:
                raise AccessBindingNotFoundError
            raise AccessDeniedError
        await self._require_binding_management(
            actor, binding.subject, binding.resource, binding.role, context, operation="revoke"
        )
        revoked = await _access_call(
            self._relationship_writer().revoke_binding(
                binding_id,
                expected_version=expected_version,
                idempotency_key=idempotency_key,
                revoked_at=self._clock(),
                revoked_by=actor,
            )
        )
        await _access_call(
            self._record_relationship(
                revoked,
                principal=actor,
                context=context,
                expected_version=expected_version,
            )
        )
        return revoked

    async def replace_binding(
        self,
        principal: PrincipalRef | None,
        request: ReplaceBinding,
        *,
        context: AccessAuditContext,
    ) -> BindingReplacement:
        require_non_pat()
        policy = self.scope_eligibility
        actor = _required_principal(principal)
        current = await _access_call(self._relationship_reader().get_binding(request.binding_id))
        if (
            policy is not None
            and not policy.is_bound
            and current is not None
            and await policy.manages(current.resource.scope_id)
        ):
            async with policy.mutation() as connection:
                return await self.with_connection(connection).replace_binding(principal, request, context=context)
        if current is None:
            decision = await self.check(
                actor,
                AccessAction.SERVER_ADMIN,
                ResourceRef.server(self.deployment_id),
                context=context,
            )
            if decision.allowed:
                raise AccessBindingNotFoundError
            raise AccessDeniedError
        validate_binding_subject(current.resource, current.role, request.subject.type)
        if policy is not None:
            await policy.validate_grant(actor, request.subject, current.resource, role=current.role)
        if isinstance(request.subject, GroupRef) and not self.provider_capabilities.group_subjects:
            raise AccessInvalidRequestError("group-subjects-unavailable")
        if request.expires_at is not None and request.expires_at <= self._clock():
            raise AccessInvalidRequestError("binding-expired")
        # Only managed Scopes distinguish who may lose a grant from who may receive it.
        if (
            policy is not None
            and current.subject != request.subject
            and await policy.manages(current.resource.scope_id)
        ):
            await self._require_binding_management(
                actor, current.subject, current.resource, current.role, context, operation="revoke"
            )
        await self._require_binding_management(actor, request.subject, current.resource, current.role, context)
        changed = await _access_call(
            self._relationship_writer().replace_binding(
                request,
                actor=actor,
                changed_at=self._clock(),
            )
        )
        await _access_call(
            self._record_relationship(
                changed.previous,
                principal=actor,
                context=context,
                expected_version=request.expected_version,
            )
        )
        await _access_call(self._record_relationship(changed.current, principal=actor, context=context))
        return changed

    def _relationship_reader(self) -> RelationshipReader:
        if self.relationships is None or not self.provider_capabilities.relationship_management:
            raise AccessUnavailableError("relationship_management_unavailable")
        return self.relationships

    def _relationship_writer(self) -> RelationshipWriter:
        if self.relationships is None or not self.provider_capabilities.relationship_management:
            raise AccessUnavailableError("relationship_management_unavailable")
        return self.relationships

    @asynccontextmanager
    async def defer_decision_audit(self) -> AsyncIterator[None]:
        """Check current authority inside a business transaction; flush audit after it closes.

        The Access store may use a separate connection to the same SQLite file.
        Deferring only audit writes avoids competing writers without caching decisions.
        """

        if self._deferred_decisions.get() is not None:
            yield
            return
        events: list[AccessAuditEvent] = []
        token = self._deferred_decisions.set(events)
        try:
            yield
        finally:
            self._deferred_decisions.reset(token)
            if events:
                await _drain_uninterruptible(_access_call(self._flush_decision_audits(events)))

    async def _flush_decision_audits(self, events: Iterable[AccessAuditEvent]) -> None:
        from powercontext.builtin.authz.repository import RelationalAccessRepository

        if type(self.audit) is RelationalAccessRepository:
            await self.audit.append_audits(tuple(events))
        else:
            for event in events:
                await self.audit.append_audit(event)

    async def _record_decisions(self, events: Iterable[AccessAuditEvent]) -> None:
        pending = self._deferred_decisions.get()
        if pending is None:
            await self._flush_decision_audits(events)
        else:
            pending.extend(tuple(events))

    async def _record_decision(
        self,
        principal: PrincipalRef,
        action: AccessAction,
        resource: ResourceRef,
        decision: AccessDecision,
        *,
        context: AccessAuditContext,
    ) -> None:
        event = self._decision_audit_event(principal, action, resource, decision, context=context)
        pending = self._deferred_decisions.get()
        if pending is None:
            await self.audit.append_audit(event)
        else:
            pending.append(event)

    def _decision_audit_event(
        self,
        principal: PrincipalRef,
        action: AccessAction,
        resource: ResourceRef,
        decision: AccessDecision,
        *,
        context: AccessAuditContext,
    ) -> AccessAuditEvent:
        return AccessAuditEvent(
            cursor=None,
            event_id=str(uuid4()),
            occurred_at=self._clock(),
            request_id=context.request_id,
            transport=context.transport,
            operation=context.operation,
            principal=principal,
            actor=context.actor,
            action=action,
            resource=resource,
            allowed=decision.allowed,
            reason_code=decision.reason_code,
            policy_revision=decision.policy_revision,
            matched_subject=decision.matched_subject,
            binding_id=decision.matched_binding_id,
        )

    async def _record_relationship(
        self,
        binding: AccessBinding,
        *,
        principal: PrincipalRef,
        context: AccessAuditContext,
        expected_version: int | None = None,
        audit: AccessAuditStore | None = None,
    ) -> None:
        await (self.audit if audit is None else audit).append_audit(
            AccessAuditEvent(
                cursor=None,
                event_id=str(uuid4()),
                occurred_at=self._clock(),
                request_id=context.request_id,
                transport=context.transport,
                operation=context.operation,
                principal=principal,
                actor=context.actor,
                action=_administrative_checks(binding.resource, deployment_id=self.deployment_id)[0][0],
                resource=binding.resource,
                allowed=True,
                reason_code="binding-created" if binding.state is AccessBindingState.ACTIVE else "binding-revoked",
                policy_revision=binding.policy_revision,
                binding_id=binding.binding_id,
                target=binding.subject,
                role=binding.role,
                expected_version=expected_version,
                result_version=binding.version,
            )
        )

    async def _record_owner(
        self,
        relation: ArtifactOwnerRelation,
        *,
        principal: PrincipalRef,
        context: AccessAuditContext,
    ) -> None:
        await self.audit.append_audit(self._owner_event(relation, principal=principal, context=context))

    def _owner_event(
        self, relation: ArtifactOwnerRelation, *, principal: PrincipalRef, context: AccessAuditContext
    ) -> AccessAuditEvent:
        return AccessAuditEvent(
            cursor=None,
            event_id=str(uuid4()),
            occurred_at=self._clock(),
            request_id=context.request_id,
            transport=context.transport,
            operation=context.operation,
            principal=principal,
            actor=context.actor,
            action=AccessAction.ARTIFACT_WRITE,
            resource=relation.resource,
            allowed=True,
            reason_code="artifact-owner-established",
            policy_revision=relation.policy_revision,
            target=relation.owner,
            role=AccessRole.ARTIFACT_OWNER,
        )

    def _encode_cursor(
        self,
        after_key: str,
        *,
        actor: PrincipalRef,
        action: AccessAction,
        resource_type: AccessResourceType,
        family: str | None,
        policy_revision: str | None,
    ) -> str:
        payload = json.dumps(
            {
                "action": action.value,
                **({"pat": pat.credential_id} if (pat := current_pat.get()) is not None else {}),
                "after": after_key,
                "family": family,
                "policy_revision": policy_revision,
                "resource_type": resource_type.value,
                "subject": actor.id,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        signature = hmac.digest(self._cursor_secret, payload, "sha256")
        return urlsafe_b64encode(payload + signature).decode("ascii").rstrip("=")

    def _decode_cursor(
        self,
        cursor: str | None,
        *,
        actor: PrincipalRef,
        action: AccessAction,
        resource_type: AccessResourceType,
        family: str | None,
        policy_revision: str | None,
    ) -> str | None:
        if cursor is None:
            return None
        decoded = _decode_signed_cursor(cursor, secret=self._cursor_secret)
        expected = {
            "action": action.value,
            "family": family,
            "resource_type": resource_type.value,
            "subject": actor.id,
        }
        if not isinstance(decoded, dict) or any(decoded.get(key) != value for key, value in expected.items()):
            raise AccessInvalidRequestError("cursor")
        pat = current_pat.get()
        if decoded.get("pat") != (pat.credential_id if pat is not None else None):
            raise AccessInvalidRequestError("cursor")
        if decoded.get("policy_revision") != policy_revision:
            raise AccessConflictError("access_cursor_stale")
        after = decoded.get("after")
        if not isinstance(after, str) or not after:
            raise AccessInvalidRequestError("cursor")
        return after

    def _encode_scoped_cursor(
        self,
        after: str,
        *,
        actor: PrincipalRef,
        operation: str,
        query: dict[str, object],
        policy_revision: str | None,
    ) -> str:
        payload = json.dumps(
            {
                "after": after,
                "operation": operation,
                "policy_revision": policy_revision,
                "query": query,
                "subject": actor.id,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        signature = hmac.digest(self._cursor_secret, payload, "sha256")
        return urlsafe_b64encode(payload + signature).decode("ascii").rstrip("=")

    def _decode_scoped_cursor(
        self,
        cursor: str | None,
        *,
        actor: PrincipalRef,
        operation: str,
        query: dict[str, object],
        policy_revision: str | None,
    ) -> str | None:
        if cursor is None:
            return None
        decoded = _decode_signed_cursor(cursor, secret=self._cursor_secret)
        if (
            not isinstance(decoded, dict)
            or decoded.get("operation") != operation
            or decoded.get("query") != query
            or decoded.get("subject") != actor.id
        ):
            raise AccessInvalidRequestError("cursor")
        if decoded.get("policy_revision") != policy_revision:
            raise AccessConflictError("access_cursor_stale")
        after = decoded.get("after")
        if not isinstance(after, str) or not after:
            raise AccessInvalidRequestError("cursor")
        return after


def _decode_signed_cursor(cursor: str, *, secret: bytes) -> object:
    try:
        padded = f"{cursor}{'=' * (-len(cursor) % 4)}"
        value = b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
    except (UnicodeDecodeError, ValueError, TypeError) as error:
        raise AccessInvalidRequestError("cursor") from error
    payload, signature = value[:-32], value[-32:]
    if len(signature) != 32 or not hmac.compare_digest(signature, hmac.digest(secret, payload, "sha256")):
        raise AccessInvalidRequestError("cursor")
    try:
        return json.loads(payload)
    except (UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError) as error:
        raise AccessInvalidRequestError("cursor") from error


def access_control_for_mode(access_control: AccessControlService | None, *, mode: str) -> AccessControlService | None:
    """Return the active PDP, failing closed when enforcement requires one."""

    if mode not in {"disabled", "enforced"}:
        raise AccessUnavailableError()
    if access_control is None and mode == "enforced":
        raise AccessUnavailableError()
    return access_control


def contextual_policy_revision(revision: str, groups: Sequence[GroupRef]) -> str:
    """Bind cursors and decisions to the trusted membership assertion."""

    if not groups:
        return revision
    identity = "\0".join(sorted(group.id for group in groups)).encode()
    membership = hashlib.sha256(identity).hexdigest()[:24]
    revision_prefix = revision[: MAX_POLICY_REVISION_LENGTH - len(membership) - 3]
    return f"{revision_prefix}:g:{membership}"


def _validate_resource_list_query(
    *,
    action: AccessAction,
    resource_type: AccessResourceType,
    family: str | None,
) -> None:
    if action is AccessAction.ACCESS_SELF or (family is not None and resource_type is not AccessResourceType.ARTIFACT):
        raise AccessInvalidRequestError("action-resource")
    allowed_actions = {
        AccessResourceType.SERVER: {AccessAction.SERVER_OBSERVE, AccessAction.SERVER_ADMIN},
        AccessResourceType.SCOPE: {
            AccessAction.SCOPE_READ,
            AccessAction.SCOPE_CONTRIBUTE,
            AccessAction.SCOPE_REVIEW,
            AccessAction.SCOPE_DELEGATE,
            AccessAction.SCOPE_ADMIN,
            AccessAction.GATEWAY_INVOKE,
        },
    }
    if resource_type is not AccessResourceType.ARTIFACT:
        if action not in allowed_actions[resource_type]:
            raise AccessInvalidRequestError("action-resource")
        return
    if family is None:
        if not any(
            profile.enabled and action in profile.actions | profile.mutation_semantics | {AccessAction.ARTIFACT_SHARE}
            for profile in ARTIFACT_FAMILY_PROFILES.values()
        ):
            raise AccessInvalidRequestError("action-resource")
        return
    profile = ARTIFACT_FAMILY_PROFILES.get(family)
    if profile is None:
        raise AccessInvalidRequestError("artifact-family")
    if not profile.enabled:
        raise AccessInvalidRequestError("artifact-family-disabled")
    if action not in profile.actions | profile.mutation_semantics | {AccessAction.ARTIFACT_SHARE}:
        raise AccessInvalidRequestError("action-resource")


def _binding_grants(binding: AccessBinding, action: AccessAction, requested: ResourceRef) -> bool:
    if binding.resource == requested:
        return action in ROLE_ACTIONS[binding.role]
    return _parent_binding_grants(binding, action, requested.type) and _binding_covers(binding.resource, requested)


def _parent_binding_grants(
    binding: AccessBinding,
    action: AccessAction,
    requested_type: AccessResourceType,
) -> bool:
    if action not in ROLE_CHILD_ACTIONS.get(binding.role, frozenset()):
        return False
    if binding.resource.type is AccessResourceType.SCOPE:
        return requested_type is AccessResourceType.ARTIFACT
    if binding.resource.type is AccessResourceType.SERVER:
        return requested_type in {AccessResourceType.SCOPE, AccessResourceType.ARTIFACT}
    return False


def _binding_covers(binding: ResourceRef, requested: ResourceRef) -> bool:
    if binding == requested:
        return True
    if binding.type is AccessResourceType.SERVER:
        return True
    return (
        binding.type is AccessResourceType.SCOPE
        and requested.type is AccessResourceType.ARTIFACT
        and binding.scope_id == requested.scope_id
    )


def _binding_decision(
    bindings: Sequence[AccessBinding],
    action: AccessAction,
    resource: ResourceRef,
    *,
    policy_revision: str,
) -> AccessDecision:
    for binding in bindings:
        if _binding_grants(binding, action, resource):
            return AccessDecision(
                True,
                "role-binding",
                policy_revision,
                matched_subject=binding.subject,
                matched_binding_id=binding.binding_id,
            )
    return AccessDecision(False, "no-matching-binding", policy_revision)


def _administrative_checks(
    resource: ResourceRef,
    *,
    deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    if resource.type is AccessResourceType.SERVER:
        return ((AccessAction.SERVER_ADMIN, resource),)
    if resource.type is AccessResourceType.SCOPE:
        return (
            (AccessAction.SCOPE_ADMIN, resource),
            (AccessAction.SERVER_ADMIN, ResourceRef.server(deployment_id)),
        )
    parent = resource.parent_scope
    if parent is None:
        raise AccessInvalidRequestError("artifact-identity")
    checks = [(AccessAction.ARTIFACT_SHARE, resource), (AccessAction.SCOPE_ADMIN, parent)]
    if artifact_family_profile(resource).family == "handoff":
        checks.append((AccessAction.SCOPE_DELEGATE, parent))
    checks.append((AccessAction.SERVER_ADMIN, ResourceRef.server(deployment_id)))
    return tuple(checks)


def _binding_list_checks(
    resource: ResourceRef,
    *,
    deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    if resource.type is AccessResourceType.SERVER:
        return ((AccessAction.SERVER_ADMIN, resource),)
    if resource.type is AccessResourceType.SCOPE:
        return (
            (AccessAction.SCOPE_DELEGATE, resource),
            (AccessAction.SCOPE_ADMIN, resource),
            (AccessAction.SERVER_ADMIN, ResourceRef.server(deployment_id)),
        )
    return _administrative_checks(resource, deployment_id=deployment_id)


def _binding_query_identity(request: BindingSearchRequest) -> dict[str, object]:
    query: dict[str, object] = {
        "management_resource": request.management_resource.key,
        "role": None if request.role is None else request.role.value,
        "state": None if request.state is None else request.state.value,
        "subject": None if request.subject is None else [request.subject.type, request.subject.id],
        "visible_roles": [role.value for role in request.visible_roles],
    }
    if request.scope_services_only:
        query["scope_services_only"] = True
    return query


def _audit_query_identity(request: AuditSearchRequest) -> dict[str, object]:
    return {
        "action": None if request.action is None else request.action.value,
        "allowed": request.allowed,
        "resource": request.resource.key,
        "subject": None if request.subject is None else [request.subject.type, request.subject.id],
        "time_range": [
            None if request.occurred_after is None else request.occurred_after.isoformat(),
            None if request.occurred_before is None else request.occurred_before.isoformat(),
        ],
    }


def _resource_is_parent(resource: ResourceRef, child_type: AccessResourceType) -> bool:
    if resource.type is AccessResourceType.SERVER:
        return child_type is not AccessResourceType.SERVER
    return resource.type is AccessResourceType.SCOPE and child_type is AccessResourceType.ARTIFACT


def _validate_resource_filter(
    value: AuthorizedResourceFilter,
    *,
    action: AccessAction,
    resource_type: AccessResourceType,
    family: str | None,
    deployment_id: str,
    provider_limit: int,
) -> None:
    if not isinstance(value, AuthorizedResourceFilter) or not value.complete:
        raise AccessUnavailableError("safe_resource_filtering_unavailable")
    limit = min(provider_limit, value.max_direct_resource_keys, _MAX_AUTHORIZED_FILTER_IDENTITIES)
    if limit < 1 or len(value.exact_resources) > limit:
        raise AccessUnavailableError("resource_filter_limit_exceeded")
    if len(value.parent_constraints) > _MAX_AUTHORIZED_FILTER_IDENTITIES:
        raise AccessUnavailableError("safe_resource_filtering_unavailable")
    if len({resource.key for resource in value.exact_resources}) != len(value.exact_resources):
        raise AccessUnavailableError("safe_resource_filtering_unavailable")
    for resource in value.exact_resources:
        if resource.type is not resource_type or (family is not None and resource.family != family):
            raise AccessUnavailableError("safe_resource_filtering_unavailable")
        validate_action_resource(action, resource, deployment_id=deployment_id)
    for resource in value.parent_constraints:
        if not _resource_is_parent(resource, resource_type) or (
            resource.type is AccessResourceType.SERVER and resource.deployment_id != deployment_id
        ):
            raise AccessUnavailableError("safe_resource_filtering_unavailable")


def _validate_provider_decision(value: object) -> None:
    if not isinstance(value, AccessDecision) or not isinstance(value.allowed, bool):
        raise AccessUnavailableError()
    reason = value.reason_code
    if (
        not reason
        or len(reason) > 64
        or not reason[0].isalnum()
        or any(not character.isascii() or not (character.isalnum() or character in "._-") for character in reason)
    ):
        raise AccessUnavailableError()
    if value.policy_revision is not None and (
        not value.policy_revision or len(value.policy_revision) > MAX_POLICY_REVISION_LENGTH
    ):
        raise AccessUnavailableError()
    if value.matched_subject is not None and not value.allowed:
        raise AccessUnavailableError()


def _required_principal(principal: PrincipalRef | None) -> PrincipalRef:
    if principal is None:
        raise AccessIdentityRequiredError
    return principal


def _validate_idempotency_key(value: str) -> None:
    if not value or len(value) > 255 or value != value.strip():
        raise AccessInvalidRequestError("idempotency-key")


async def _access_call(awaitable: Awaitable[_T]) -> _T:
    try:
        return await awaitable
    except AccessControlError:
        raise
    except Exception as error:
        raise AccessUnavailableError() from error


async def _drain_uninterruptible(operation: Awaitable[None]) -> None:
    """Finish flushing queued audit events even under direct or repeated cancellation.

    Fail closed: if the storage flush fails, its error intentionally supersedes any
    cancellation observed while draining.
    """
    drain = asyncio.ensure_future(operation)
    done = asyncio.Event()
    drain.add_done_callback(lambda _task: done.set())
    cancelled: asyncio.CancelledError | None = None
    with CancelScope(shield=True):
        while not drain.done():
            try:
                await done.wait()
            except asyncio.CancelledError as error:
                cancelled = error
    drain.result()
    if cancelled is not None:
        raise cancelled


__all__ = (
    "AccessAuditContext",
    "AccessAuditPage",
    "AccessAuditStore",
    "AccessBindingPage",
    "AccessControlService",
    "AccessProviderCapabilities",
    "AccessRepository",
    "AccessRequest",
    "AuditSearchRequest",
    "AuthorizationProvider",
    "AuthorizedResourceFilter",
    "AuthorizedResourcePage",
    "BindingReplacement",
    "BindingSearchRequest",
    "BuiltinAuthorizationProvider",
    "CreateBinding",
    "RelationshipReader",
    "RelationshipStore",
    "RelationshipWriter",
    "ReplaceBinding",
    "ResourceSearchRequest",
    "access_control_for_mode",
)
