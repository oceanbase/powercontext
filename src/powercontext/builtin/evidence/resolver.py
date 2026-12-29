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

"""Resolve exact entry and Artifact lineage without broadening input authority."""

from __future__ import annotations

import hashlib
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.atomic_memory.models import AtomicMemory, AtomicMemoryStateValue
from powercontext.builtin.artifacts.experience import Experience
from powercontext.builtin.artifacts.handoff.models import (
    Handoff,
    HandoffArtifactCitation,
    HandoffSourceCitation,
)
from powercontext.builtin.artifacts.profile.models import Profile
from powercontext.builtin.artifacts.prompt.models import Prompt
from powercontext.builtin.artifacts.skill import Skill
from powercontext.builtin.artifacts.topic_memory.models import TopicMemory
from powercontext.builtin.evidence.models import (
    EVIDENCE_TRANSFORM_VERSION,
    EvidenceEdge,
    EvidenceLimits,
    EvidenceManifest,
    EvidenceNode,
    EvidenceProjection,
    EvidenceResolutionError,
    ProjectedEvidence,
    ResolvedEvidence,
    RootEvidenceGroup,
    content_digest,
    reference_key,
)
from powercontext.builtin.persistence.artifacts import ArtifactRepository
from powercontext.builtin.persistence.atomic_memory import AtomicMemoryStateRepository
from powercontext.builtin.persistence.codec import dump_model
from powercontext.builtin.persistence.errors import RepositoryNotFoundError
from powercontext.builtin.persistence.generation_sources import GenerationSourceAccess
from powercontext.builtin.persistence.sharing import delivery
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.source_eligibility import SourceNotEligibleError
from powercontext.errors import InvalidSourceProjectionError, SourceProjectionNotFoundError
from powercontext.sources import Source, SourceRef

EvidenceReference = ArtifactRef | SourceRef
EvidenceChild = tuple[EvidenceReference, str | None]
EvidenceAuthorizer = Callable[[EvidenceReference], Awaitable[None]]
AuthorizationContext = Callable[[], AbstractAsyncContextManager[None]]
ScopedEvidenceAuthorizer = Callable[[str, EvidenceReference], Awaitable[None]]
ScopedEvidenceBatchAuthorizer = Callable[[str, tuple[EvidenceReference, ...], AsyncConnection], Awaitable[None]]
RootIdentityResolver = Callable[[SourceRef, Source], str | None]


@dataclass
class _Traversal:
    skill_inputs: frozenset[str] = frozenset()
    project: bool = True
    target_ref: ArtifactRef | None = None
    prompt_target: ArtifactRef | None = None
    catalog_target: ArtifactRef | None = None
    nodes: dict[str, EvidenceNode] = field(default_factory=dict)
    bodies: dict[str, str] = field(default_factory=dict)
    edges: set[tuple[str, str]] = field(default_factory=set)
    groups: dict[str, tuple[str, bool]] = field(default_factory=dict)


class EvidenceResolver:
    def __init__(
        self,
        *,
        scope_id: str,
        sources: SourceRepository,
        artifacts: ArtifactRepository,
        authorize: EvidenceAuthorizer | None = None,
        root_identity: RootIdentityResolver | None = None,
        source_projector: Callable[[Source], str] | None = None,
        limits: EvidenceLimits | None = None,
    ) -> None:
        self.scope_id = scope_id
        self.sources = sources
        self.generation_sources = GenerationSourceAccess(sources)
        self.artifacts = artifacts
        self.authorize = authorize
        self.root_identity = root_identity
        self.source_projector = source_projector
        self.limits = EvidenceLimits() if limits is None else limits

    async def validate(
        self,
        connection: AsyncConnection,
        *,
        sources: tuple[SourceRef, ...] = (),
        artifacts: tuple[ArtifactRef, ...] = (),
    ) -> tuple[SourceRef, ...]:
        """Validate lineage and return eligible Source roots of directly selected Memory evidence."""

        refs: tuple[EvidenceReference, ...] = (*sources, *artifacts)
        state = await self._validate_lineage(connection, refs)
        atomic_refs = tuple(
            node.artifact
            for node in state.nodes.values()
            if node.artifact is not None and node.artifact.family == "atomic-memory"
        )
        if atomic_refs:
            # Immutable lineage discovers the owners; current reads under ordered
            # head locks serialize approval against entry deactivation.
            await self.artifacts.lock_heads(connection, self.scope_id, atomic_refs)
            state = await self._validate_lineage(connection, refs, locked=True)
        roots: set[str] = set()
        for origin in (ref for ref in artifacts if ref.family == "atomic-memory"):
            roots.update(root_ids(evidence_id(origin), state.nodes, state.edges))
        return tuple(source for key in sorted(roots) if (source := state.nodes[key].source) is not None)

    async def _validate_lineage(
        self,
        connection: AsyncConnection,
        refs: tuple[EvidenceReference, ...],
        *,
        locked: bool = False,
    ) -> _Traversal:
        state = _Traversal(project=False)
        pending: deque[tuple[EvidenceReference, bool, str | None]] = deque((ref, True, None) for ref in refs)
        visited: set[tuple[str, str | None]] = set()
        while pending:
            ref, direct, history_owner = pending.popleft()
            key = (reference_key(ref), history_owner)
            if key in visited:
                continue
            visited.add(key)
            await self._authorize_reference(connection, ref)
            try:
                if isinstance(ref, ArtifactRef):
                    node, children = await self._read_review_artifact(
                        connection, ref, direct=direct, locked=locked, history_owner=history_owner
                    )
                else:
                    node, _, children = await self._read(
                        connection, ref, state, direct=direct, locked=locked, history_owner=history_owner
                    )
            except RepositoryNotFoundError as error:
                raise EvidenceResolutionError("reference_not_found" if direct else "evidence_unavailable") from error
            state.nodes.setdefault(node.evidence_id, node)
            state.edges.update((node.evidence_id, evidence_id(child)) for child, _ in children)
            pending.extend((child, False, owner) for child, owner in children)
        return state

    async def _read_review_artifact(
        self,
        connection: AsyncConnection,
        ref: ArtifactRef,
        *,
        direct: bool = True,
        locked: bool = False,
        history_owner: str | None = None,
    ) -> tuple[EvidenceNode, tuple[EvidenceChild, ...]]:
        """Follow local Review lineage independently of Dream's supported input Families."""

        artifact = await self.artifacts.get(connection, self.scope_id, ref)
        if isinstance(artifact, AtomicMemory):
            node, _, children = await self._read_atomic(
                connection, ref, artifact, locked=locked, history_owner=history_owner
            )
            return node, children
        children: tuple[EvidenceChild, ...] = ()
        if ref.family != "prompt" and artifact.lineage.publication_source is None:
            children = _artifact_children(artifact, ref, _Traversal(project=False))
        return (
            EvidenceNode(
                evidence_id=evidence_id(ref),
                kind="unresolved",
                artifact=ref,
                digest=content_digest(artifact.model_dump_json().encode()),
                role="lineage_only",
            ),
            children,
        )

    async def resolve(
        self,
        connection: AsyncConnection,
        *,
        sources: tuple[SourceRef, ...] = (),
        artifacts: tuple[ArtifactRef, ...] = (),
        target: ArtifactRef | None = None,
        include_memory_text: bool = True,
        lock_memory: bool = False,
        pinned: EvidenceManifest | None = None,
        project: bool = True,
        expose_prompt_target: bool = False,
        expose_catalog_target: bool = False,
        derive_skill: bool = False,
    ) -> ResolvedEvidence:
        traversal = _Traversal(
            # A selected copy may also be reached through another input's lineage first.
            skill_inputs=frozenset(evidence_id(ref) for ref in artifacts) if derive_skill else frozenset(),
            project=project,
            target_ref=target,
            prompt_target=target if expose_prompt_target and isinstance(target, ArtifactRef) else None,
            catalog_target=target if expose_catalog_target and isinstance(target, ArtifactRef) else None,
        )
        refs: tuple[EvidenceReference, ...] = (*sources, *artifacts)
        if lock_memory:
            # Discover immutable entry paths first; lock every owner in one order, then
            # use current reads to observe deactivations committed before these locks.
            observed = await self.resolve(
                connection,
                sources=sources,
                artifacts=artifacts,
                target=target,
                project=False,
                expose_prompt_target=expose_prompt_target,
                expose_catalog_target=expose_catalog_target,
                derive_skill=derive_skill,
            )
            atomic_refs = tuple(
                node.artifact
                for node in observed.manifest.nodes
                if node.artifact is not None and node.artifact.family == "atomic-memory"
            )
            await self.artifacts.lock_heads(connection, self.scope_id, atomic_refs)
        for ref in refs:
            await self._visit(connection, ref, traversal, depth=0, direct=True, lock_memory=lock_memory)
        if target is not None and (target_id := evidence_id(target)) in traversal.nodes:
            traversal.nodes[target_id] = traversal.nodes[target_id].model_copy(update={"role": "target"})
        if pinned is not None:
            self._restore_snapshot(traversal, pinned)
        groups = self._groups(traversal)
        grouped_ids = {source_id: group_id for source_id, (group_id, _) in traversal.groups.items()}
        projected: list[ProjectedEvidence] = []
        for node_id, node in sorted(traversal.nodes.items()):
            if node.kind == "unresolved" or node.role in {"unresolved", "lineage_only"}:
                continue
            if node.kind == "memory" and not include_memory_text:
                continue
            roots = root_ids(node_id, traversal.nodes, traversal.edges)
            projected.append(
                ProjectedEvidence(
                    evidence_id=node_id,
                    kind=node.kind,
                    text=traversal.bodies[node_id] if project else "",
                    historical=node.historical,
                    root_group_ids=tuple(sorted({grouped_ids[root] for root in roots})),
                )
            )
        incomplete = any(node.role == "unresolved" for node in traversal.nodes.values())
        projection = EvidenceProjection(evidence=tuple(projected), root_groups=groups, incomplete=incomplete)
        payload = projection.model_dump_json().encode("utf-8")
        if project and (len(projected) > self.limits.max_items or len(payload) > self.limits.max_bytes):
            raise EvidenceResolutionError("evidence_limit_exceeded")
        manifest = EvidenceManifest(
            artifacts=artifacts,
            sources=sources,
            nodes=tuple(traversal.nodes[key] for key in sorted(traversal.nodes)),
            edges=tuple(EvidenceEdge(derived_id=left, upstream_id=right) for left, right in sorted(traversal.edges)),
            root_groups=groups,
            projection_digest=content_digest(payload),
            projection_bytes=len(payload),
            incomplete=incomplete,
        )
        if pinned is not None and project and manifest.projection_digest != pinned.projection_digest:
            raise EvidenceResolutionError("evidence_unavailable")
        return ResolvedEvidence(manifest=manifest, projection=projection)

    async def _visit(
        self,
        connection: AsyncConnection,
        ref: EvidenceReference,
        state: _Traversal,
        *,
        depth: int,
        direct: bool = False,
        lock_memory: bool = False,
        history_owner: str | None = None,
    ) -> str:
        if depth > self.limits.max_depth:
            raise EvidenceResolutionError("evidence_limit_exceeded")
        await self._authorize_reference(connection, ref)
        identity = evidence_id(ref)
        try:
            node, body, children = await self._read(
                connection, ref, state, direct=direct, locked=lock_memory, history_owner=history_owner
            )
        except RepositoryNotFoundError as error:
            raise EvidenceResolutionError("reference_not_found" if direct else "evidence_unavailable") from error
        if identity in state.nodes:
            return identity
        state.nodes[identity] = node
        state.bodies[identity] = body
        if len(state.nodes) > self.limits.max_nodes:
            raise EvidenceResolutionError("evidence_limit_exceeded")
        for child, owner in children:
            child_id = await self._visit(
                connection, child, state, depth=depth + 1, lock_memory=lock_memory, history_owner=owner
            )
            state.edges.add((identity, child_id))
            if len(state.edges) > self.limits.max_edges:
                raise EvidenceResolutionError("evidence_limit_exceeded")
        return identity

    async def _authorize_reference(self, connection, ref):
        if self.authorize is not None:
            await self.authorize(ref)

    async def _read(  # noqa: C901 - explicit projection contracts for each Family
        self,
        connection: AsyncConnection,
        ref: EvidenceReference,
        state: _Traversal,
        *,
        direct: bool,
        locked: bool,
        history_owner: str | None = None,
    ) -> tuple[EvidenceNode, str, tuple[EvidenceChild, ...]]:
        if isinstance(ref, SourceRef):
            return await self._read_source(connection, ref, state, direct=direct)
        artifact = await self.artifacts.get(connection, self.scope_id, ref)
        digest = content_digest(artifact.model_dump_json().encode())
        if isinstance(artifact, AtomicMemory):
            node, body, children = await self._read_atomic(
                connection, ref, artifact, locked=locked, history_owner=history_owner
            )
            if ref == state.target_ref:
                return node.model_copy(update={"role": "target"}), body, ()
            return node, body, children
        if ref == state.catalog_target:
            return (
                EvidenceNode(
                    evidence_id=evidence_id(ref), kind="catalog_target", artifact=ref, digest=digest, role="target"
                ),
                artifact.content.model_dump_json(),
                (),
            )
        if isinstance(artifact, Skill):
            return (
                EvidenceNode(evidence_id=evidence_id(ref), kind="skill", artifact=ref, digest=digest, role="derived"),
                artifact.content.model_dump_json(),
                _artifact_children(artifact, ref, state),
            )
        if isinstance(artifact, Profile):
            return (
                EvidenceNode(evidence_id=evidence_id(ref), kind="profile", artifact=ref, digest=digest, role="derived"),
                artifact.content.content,
                _artifact_children(artifact, ref, state),
            )
        if isinstance(artifact, TopicMemory):
            return (
                EvidenceNode(
                    evidence_id=evidence_id(ref), kind="topic_memory", artifact=ref, digest=digest, role="derived"
                ),
                artifact.content.model_dump_json(),
                _artifact_children(artifact, ref, state),
            )
        if isinstance(artifact, Handoff):
            return (
                EvidenceNode(evidence_id=evidence_id(ref), kind="handoff", artifact=ref, digest=digest, role="derived"),
                artifact.content.model_dump_json(),
                _artifact_children(artifact, ref, state),
            )
        if ref.family == "prompt":
            if isinstance(artifact, Prompt) and ref == state.prompt_target:
                return (
                    EvidenceNode(
                        evidence_id=evidence_id(ref), kind="prompt", artifact=ref, digest=digest, role="target"
                    ),
                    artifact.content.model_dump_json(),
                    (),
                )
            return (
                EvidenceNode(
                    evidence_id=evidence_id(ref),
                    kind="unresolved",
                    artifact=ref,
                    digest=digest,
                    role="lineage_only",
                ),
                "",
                _artifact_children(artifact, ref, state),
            )
        published = artifact.lineage.publication_source is not None
        if not isinstance(artifact, Experience) or (
            published
            and not (
                evidence_id(ref) in state.skill_inputs and await permits_derivation(connection, self.scope_id, artifact)
            )
        ):
            return (
                EvidenceNode(
                    evidence_id=evidence_id(ref),
                    kind="unresolved",
                    artifact=ref,
                    digest=digest,
                    role="unresolved",
                ),
                "",
                (),
            )
        current = await self.artifacts.latest(connection, self.scope_id, ref.family, ref.artifact_id)
        return (
            EvidenceNode(
                evidence_id=evidence_id(ref),
                kind="experience",
                artifact=ref,
                digest=digest,
                role="derived",
                historical=current.as_ref() != ref,
            ),
            artifact.content.model_dump_json(),
            () if published else _artifact_children(artifact, ref, state),
        )

    async def _read_atomic(self, connection, ref, artifact, *, locked, history_owner):
        current = await self.artifacts.latest(
            connection,
            self.scope_id,
            "atomic-memory",
            ref.artifact_id,
            for_update=locked,
            known=None if locked else artifact,
        )
        state = await AtomicMemoryStateRepository().get(connection, self.scope_id, ref.artifact_id, for_update=locked)
        if state.state is not AtomicMemoryStateValue.ACTIVE:
            same_identity_history = history_owner == ref.artifact_id
            frozen_merge_input = (
                state.state is AtomicMemoryStateValue.MERGED
                and state.merged_into_id == history_owner
                and current.as_ref() == ref
            )
            if not same_identity_history and not frozen_merge_input:
                raise EvidenceResolutionError("memory_entry_inactive")
        digest = content_digest(
            (artifact.model_dump_json() + current.as_ref().model_dump_json() + state.model_dump_json()).encode()
        )
        return (
            EvidenceNode(
                evidence_id=evidence_id(ref),
                kind="memory",
                artifact=ref,
                digest=digest,
                role="derived",
                historical=current.as_ref() != ref or state.state is not AtomicMemoryStateValue.ACTIVE,
            ),
            artifact.content.model_dump_json(),
            _lineage_children(artifact),
        )

    async def _read_source(
        self,
        connection: AsyncConnection,
        ref: SourceRef,
        state: _Traversal,
        *,
        direct: bool,
    ) -> tuple[EvidenceNode, str, tuple[EvidenceChild, ...]]:
        try:
            stored = await self.generation_sources.require_for_generation(connection, self.scope_id, (ref,))
            source = stored[0].value
            eligible = True
        except SourceNotEligibleError as error:
            if direct:
                raise EvidenceResolutionError("source_not_eligible") from error
            # Internal Sources remain provenance without entering the model projection.
            source = (await self.sources.get(connection, self.scope_id, ref)).value
            eligible = False
        body = source.model_dump_json()
        digest = content_digest(body.encode())
        if eligible and state.project and self.source_projector is not None:
            try:
                body = self.source_projector(source)
            except (InvalidSourceProjectionError, SourceProjectionNotFoundError) as error:
                raise EvidenceResolutionError("evidence_unavailable") from error
        identity = evidence_id(ref)
        if eligible:
            attested = None if self.root_identity is None else self.root_identity(ref, source)
            group_key = ref.model_dump_json(exclude={"locator"}) if attested is None else attested
            state.groups[identity] = ("root_" + content_digest(group_key.encode())[7:31], attested is not None)
        return (
            EvidenceNode(
                evidence_id=identity,
                kind="source",
                source=ref,
                digest=digest,
                role="root" if eligible else "lineage_only",
            ),
            body,
            (),
        )

    @staticmethod
    def _groups(state: _Traversal) -> tuple[RootEvidenceGroup, ...]:
        groups: dict[str, list[SourceRef]] = {}
        attested: dict[str, bool] = {}
        for node_id, (group_id, verified) in state.groups.items():
            ref = state.nodes[node_id].source
            if ref is not None:
                groups.setdefault(group_id, []).append(ref)
                attested[group_id] = verified
        return tuple(
            RootEvidenceGroup(
                group_id=key,
                sources=tuple(sorted(groups[key], key=reference_key)),
                independence="attested" if attested[key] else "unknown",
            )
            for key in sorted(groups)
        )

    @staticmethod
    def _restore_snapshot(state: _Traversal, pinned: EvidenceManifest) -> None:
        if pinned.transform_version != EVIDENCE_TRANSFORM_VERSION:
            raise EvidenceResolutionError("evidence_unavailable")
        before = {node.evidence_id: node for node in pinned.nodes}
        edges = {(edge.derived_id, edge.upstream_id) for edge in pinned.edges}
        if before.keys() != state.nodes.keys() or edges != state.edges:
            raise EvidenceResolutionError("evidence_unavailable")
        for key, node in state.nodes.items():
            old = before[key]
            if node.digest != old.digest or (old.kind == "experience" and node.kind == "unresolved"):
                raise EvidenceResolutionError("evidence_unavailable")
            state.nodes[key] = old


async def permits_derivation(connection: AsyncConnection, scope_id: str, artifact: Experience) -> bool:
    """Only a retained, exact local delivery can stand alone as derived evidence."""
    receipt = await delivery(connection, scope_id, artifact.as_ref())
    if receipt is None:
        return False
    source = artifact.lineage.publication_source
    digest = hashlib.sha256(dump_model(artifact.content, kind="artifact", name=artifact.family)).hexdigest()
    if (
        not receipt["derive_skill"]
        or not receipt["retain"]
        or source is None
        or source.scope_id != receipt["source_scope_id"]
        or source.artifact.family != receipt["family"]
        or source.artifact.artifact_id != receipt["artifact_id"]
        or source.artifact.revision != receipt["revision"]
        or digest != receipt["content_digest"]
        or digest != artifact.lineage.publication_digest
    ):
        raise EvidenceResolutionError("evidence_unavailable")
    return True


def _lineage_children(artifact) -> tuple[EvidenceChild, ...]:
    lineage = artifact.lineage
    refs = (*lineage.sources, *lineage.artifacts)
    selected = ()
    if isinstance(artifact, AtomicMemory) and artifact.content.creation is not None:
        selected = artifact.content.creation.input_artifact_ids
    return tuple(
        (
            child,
            artifact.artifact_id
            if isinstance(artifact, AtomicMemory)
            and isinstance(child, ArtifactRef)
            and child.family == "atomic-memory"
            and (child.artifact_id == artifact.artifact_id or child.artifact_id in selected)
            else None,
        )
        for child in refs
    )


def evidence_id(ref: EvidenceReference) -> str:
    return "e_" + content_digest(reference_key(ref).encode())[7:39]


def root_ids(node_id: str, nodes: dict[str, EvidenceNode], edges: set[tuple[str, str]]) -> set[str]:
    roots: set[str] = set()
    visited: set[str] = set()
    pending = [node_id]
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        if nodes[current].role == "root":
            roots.add(current)
        pending.extend(upstream for derived, upstream in edges if derived == current)
    return roots


def _artifact_children(artifact: object, ref: ArtifactRef, state: _Traversal) -> tuple[EvidenceChild, ...]:
    """Return support dependencies while exempting the exact Dream target."""

    if ref == state.target_ref and ref.family != "experience":
        return ()
    lineage = getattr(artifact, "lineage", None)
    children: list[EvidenceReference] = []
    if lineage is not None:
        children.extend(lineage.sources)
        children.extend(lineage.artifacts)
    if isinstance(artifact, Handoff):
        statements = (
            *artifact.content.state,
            *((artifact.content.next_action,) if artifact.content.next_action else ()),
        )
        citations = [citation for statement in statements for citation in statement.citations]
        citations.extend(omission.citation for omission in artifact.content.omissions if omission.citation is not None)
        for citation in citations:
            if isinstance(citation, HandoffSourceCitation):
                children.append(citation.source_ref)
            elif isinstance(citation, HandoffArtifactCitation):
                children.append(citation.artifact_ref)
    return tuple(
        {
            (reference_key(child), owner): (child, owner)
            for child, owner in (*_lineage_children(artifact), *((child, None) for child in children))
        }.values()
    )
