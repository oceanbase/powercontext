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


"""Profile-specific decisions inside the existing Candidate transaction."""

from datetime import UTC, datetime

from powercontext.builtin.artifacts.profile.edits import correct
from powercontext.builtin.artifacts.profile.models import (
    PROFILE_ARTIFACT_ID,
    PROFILE_SOURCE_WINDOW_BINDING,
    ProfileCandidateProposal,
    ProfileDraft,
    ProfileDreamPolicy,
    ProfileGeneration,
    ProfileWriteContent,
)
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.errors import RepositoryNotFoundError
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.profile import ProfilePolicyRepository
from powercontext.builtin.records import BaseValueConflictError
from powercontext.builtin.review.errors import InvalidCandidateError
from powercontext.builtin.sources import SourceCursor


class StaleProfileCandidate(BaseValueConflictError):
    """Report a conflict after committing only the outdated proposal's invalidation."""


async def lock_policy(connection, scope_id):
    intents = ArtifactProcessingIntentRepository()
    await intents.ensure(connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING)
    await intents.load(connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING, for_update=True)
    return await ProfilePolicyRepository().get(connection, scope_id, for_update=True)


async def require_applicable(service, connection, candidate, policy):
    if service.profiles is None or service.profiles.applicable(policy, candidate.proposal):
        return
    await service._candidates.reject(
        connection,
        service._scope_id,
        candidate.candidate_id,
        candidate.version,
        "Effective Profile field definitions changed",
    )
    if policy is not None and policy.pending_candidate_id == candidate.candidate_id:
        await ProfilePolicyRepository().update(connection, policy, pending_candidate_id=None)
        await ArtifactProcessingIntentRepository().mark_dirty(
            connection, service._scope_id, PROFILE_SOURCE_WINDOW_BINDING
        )
    raise StaleProfileCandidate("profile_policy", (service._scope_id,))


async def decide_profile(service, connection, candidate_id, expected_version, *, reason=None):
    policy = await lock_policy(connection, service._scope_id)
    policies = ProfilePolicyRepository()
    intents = ArtifactProcessingIntentRepository()
    candidate = await service._candidates.lock_pending(connection, service._scope_id, candidate_id, expected_version)
    await service._authorize_decision("approve" if reason is None else "reject", candidate)
    proposal = candidate.proposal
    if not isinstance(proposal, ProfileCandidateProposal):
        raise InvalidCandidateError("family", "profile required")
    await require_applicable(service, connection, candidate, policy)
    if proposal.dream_run_id is not None:
        return await _decide_dream_profile(service, connection, candidate, policy, reason=reason)
    if policy is None or policy.pending_candidate_id != candidate_id:
        raise BaseValueConflictError("profile_candidate", (service._scope_id,))
    cursors = SourceCursorRepository()
    cursor = await cursors.load(connection, service._scope_id, PROFILE_SOURCE_WINDOW_BINDING, for_update=True)
    if (
        proposal.source_window is not None
        and (0 if cursor is None else cursor.cursor.sequence) != proposal.source_window.after
    ):
        raise BaseValueConflictError("profile_cursor", (service._scope_id,))
    if reason is None and proposal.attributes is not None:
        await service.profiles.invalidate_pending(connection, policy, except_id=candidate_id)
    else:
        await policies.update(connection, policy, pending_candidate_id=None)
    if reason is None:
        await service._validate_evidence(connection, candidate.sources, candidate.artifacts)
        try:
            current = await service._artifacts.latest(connection, service._scope_id, "profile", PROFILE_ARTIFACT_ID)
        except RepositoryNotFoundError:
            current = None
        if (None if current is None else current.as_ref()) != candidate.target:
            raise BaseValueConflictError("profile_head", (service._scope_id,))
        draft = ProfileDraft(
            content=proposal.publish(
                ProfileGeneration(
                    mode="review_approved",
                    created_at=datetime.now(UTC),
                    generator_id=proposal.generator_id,
                    generator_version=proposal.generator_version,
                    source_window=proposal.source_window,
                    initial_sources=proposal.initial_sources,
                ),
            ),
            sources=candidate.sources,
            artifacts=candidate.artifacts,
        )
        artifact = (
            await service._artifacts.create(connection, service._scope_id, PROFILE_ARTIFACT_ID, draft)
            if current is None
            else await service._artifacts.revise(connection, service._scope_id, current, draft)
        )
        result = await service._candidates.mark_approved(
            connection,
            service._scope_id,
            candidate_id,
            expected_version,
            artifact.as_ref(),
        )
    else:
        # Reject deliberately ignores the current Artifact head and consumes this window.
        result = await service._candidates.reject(connection, service._scope_id, candidate_id, expected_version, reason)
    if proposal.source_window is not None:
        await cursors.save(
            connection,
            service._scope_id,
            PROFILE_SOURCE_WINDOW_BINDING,
            SourceCursor(sequence=proposal.source_window.through),
            expected_generation=None if cursor is None else cursor.generation,
        )
    await intents.mark_dirty(connection, service._scope_id, PROFILE_SOURCE_WINDOW_BINDING)
    return result


async def _decide_dream_profile(service, connection, candidate, policy, *, reason=None):
    proposal = candidate.proposal
    if reason is not None:
        return await service._candidates.reject(
            connection, service._scope_id, candidate.candidate_id, candidate.version, reason
        )
    await service._validate_candidate_audit(connection, candidate)
    if policy is None or proposal.policy_digest != ProfileDreamPolicy.from_policy(policy, service.profiles).digest:
        raise BaseValueConflictError("profile_policy", (service._scope_id,))
    await service._validate_evidence(connection, candidate.sources, candidate.artifacts, target=candidate.target)
    current = await service._artifacts.latest(connection, service._scope_id, "profile", PROFILE_ARTIFACT_ID)
    if current.as_ref() != candidate.target:
        raise BaseValueConflictError("profile_head", (service._scope_id,))
    if proposal.attributes is not None:
        await service.profiles.invalidate_pending(connection, policy, except_id=candidate.candidate_id)
    draft = ProfileDraft(
        content=proposal.publish(
            ProfileGeneration(
                mode="dream_review_approved",
                created_at=datetime.now(UTC),
                generator_id=proposal.generator_id,
                generator_version=proposal.generator_version,
                dream_run_id=proposal.dream_run_id,
            ),
        ),
        sources=candidate.sources,
        artifacts=candidate.artifacts,
    )
    artifact = await service._artifacts.revise(connection, service._scope_id, current, draft)
    return await service._candidates.mark_approved(
        connection, service._scope_id, candidate.candidate_id, candidate.version, artifact.as_ref()
    )


async def revise_profile(service, connection, policy, current, proposal, sources, artifacts, target):
    if not isinstance(proposal, ProfileWriteContent) or proposal.restored_from_revision is not None:
        raise InvalidCandidateError("proposal", "expected a Profile correction")
    if sources != current.sources or artifacts != current.artifacts or target != current.target:
        raise InvalidCandidateError("evidence", "Profile processing evidence and target are immutable")
    await service._authorize_decision("revise", current)
    await require_applicable(service, connection, current, policy)
    snapshot = await correct(service.profiles, connection, policy, current.proposal, proposal, sources)
    return current.proposal.model_copy(update={name: getattr(snapshot, name) for name in type(snapshot).model_fields})
