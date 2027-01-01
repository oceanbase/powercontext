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

from powercontext.builtin.artifacts.profile.models import (
    PROFILE_ARTIFACT_ID,
    PROFILE_SOURCE_WINDOW_BINDING,
    ProfileCandidateProposal,
    ProfileContent,
    ProfileDraft,
    ProfileDreamPolicy,
    ProfileGeneration,
    ProfileWriteContent,
)
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.errors import RepositoryNotFoundError
from powercontext.builtin.persistence.generation_sources import require_processing_enabled
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.profile import ProfilePolicyRepository
from powercontext.builtin.records import BaseValueConflictError
from powercontext.builtin.review.errors import CandidateConflictError, InvalidCandidateError
from powercontext.builtin.sources import SourceCursor
from powercontext.builtin.sources.origin_cursor import OriginWindow


async def _lock_profile_inputs(service, connection, preview, expected_version, reason):
    candidate_id = preview.candidate_id
    if preview.version != expected_version:
        raise CandidateConflictError(candidate_id, expected_version, preview.version)
    if not isinstance(preview.proposal, ProfileCandidateProposal):
        raise InvalidCandidateError("family", "profile required")
    intents = ArtifactProcessingIntentRepository()
    intent = await intents.load(connection, service._scope_id, PROFILE_SOURCE_WINDOW_BINDING)
    # Match publication lock order: originals, Intent, Scope, Policy, Candidate.
    inputs_available = True
    if reason is None or preview.proposal.dream_run_id is None:
        inputs_available = await service._candidates.inputs_available(
            connection, service._scope_id, preview, service._sources.repository
        )
    if intent is None:
        # Portable restore omits intents. Registration takes a sequence lock, so defer it too.
        await intents.ensure(connection, service._scope_id, PROFILE_SOURCE_WINDOW_BINDING)
    await intents.load(connection, service._scope_id, PROFILE_SOURCE_WINDOW_BINDING, for_update=True)
    if preview.proposal.dream_run_id is None:
        await require_processing_enabled(connection, service._scope_id, for_update=True)
    return intents, inputs_available


def _reviewed_cursor(scope_id, state, proposal):
    window = proposal.source_window
    progress = state.progress
    if proposal.generator_version == "2" and progress is not None:
        # A retry of an earlier origin may have become due while this review was pending.
        # Locate the frozen prefix by its bounds, without running the scheduler again.
        for key, row in progress.pending.items():
            if row.first == window.after + 1 and window.through in row.positions:
                selection = OriginWindow(state, key, row.positions)
                return selection.consume(row.positions.index(window.through) + 1)
    elif proposal.generator_version == "1" and progress is None and state.sequence == window.after:
        return SourceCursor(sequence=window.through)
    raise BaseValueConflictError("profile_cursor", (scope_id,))


async def decide_profile(service, connection, preview, expected_version, *, reason=None):
    candidate_id = preview.candidate_id
    intents, inputs_available = await _lock_profile_inputs(service, connection, preview, expected_version, reason)
    policies = ProfilePolicyRepository()
    policy = await policies.get(connection, service._scope_id, for_update=True)
    candidate = await service._candidates.lock_pending(connection, service._scope_id, candidate_id, expected_version)
    await service._authorize_decision("approve" if reason is None else "reject", candidate)
    proposal = candidate.proposal
    if proposal.dream_run_id is not None:
        return await _decide_dream_profile(
            service, connection, candidate, policy, reason=reason if inputs_available else "source_input_unavailable"
        )
    if policy is None or policy.pending_candidate_id != candidate_id:
        raise BaseValueConflictError("profile_candidate", (service._scope_id,))
    cursors = SourceCursorRepository()
    cursor = await cursors.load(connection, service._scope_id, PROFILE_SOURCE_WINDOW_BINDING, for_update=True)
    next_state = _reviewed_cursor(service._scope_id, SourceCursor() if cursor is None else cursor.cursor, proposal)
    await policies.update(connection, policy, pending_candidate_id=None)
    if not inputs_available:
        # A rejected decision consumes its window. Loss of an input instead
        # requires fresh evidence from this same cursor, even after a restart.
        await intents.mark_dirty(connection, service._scope_id, PROFILE_SOURCE_WINDOW_BINDING)
        return await service._candidates.reject(
            connection, service._scope_id, candidate_id, expected_version, "source_input_unavailable"
        )
    if reason is None:
        # The current Profile is the update target. Its historical inputs may have
        # been purged since publication. Actual comparison inputs were checked above.
        await service._validate_evidence(connection, candidate.sources, candidate.artifacts, target=candidate.target)
        try:
            current = await service._artifacts.latest(connection, service._scope_id, "profile", PROFILE_ARTIFACT_ID)
        except RepositoryNotFoundError:
            current = None
        if (None if current is None else current.as_ref()) != candidate.target:
            raise BaseValueConflictError("profile_head", (service._scope_id,))
        draft = ProfileDraft(
            content=ProfileContent(
                content=proposal.content,
                generation=ProfileGeneration(
                    mode="review_approved",
                    created_at=datetime.now(UTC),
                    generator_id=proposal.generator_id,
                    generator_version=proposal.generator_version,
                    source_window=proposal.source_window,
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
    await cursors.save(
        connection,
        service._scope_id,
        PROFILE_SOURCE_WINDOW_BINDING,
        next_state,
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
    if policy is None or proposal.policy_digest != ProfileDreamPolicy.from_policy(policy).digest:
        raise BaseValueConflictError("profile_policy", (service._scope_id,))
    await service._validate_evidence(connection, candidate.sources, candidate.artifacts, target=candidate.target)
    current = await service._artifacts.latest(connection, service._scope_id, "profile", PROFILE_ARTIFACT_ID)
    if current.as_ref() != candidate.target:
        raise BaseValueConflictError("profile_head", (service._scope_id,))
    draft = ProfileDraft(
        content=ProfileContent(
            content=proposal.content,
            generation=ProfileGeneration(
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


def revise_profile(current, proposal, sources, artifacts, target):
    if not isinstance(proposal, ProfileWriteContent) or proposal.restored_from_revision is not None:
        raise InvalidCandidateError("proposal", "only Markdown content is writable")
    if sources != current.sources or artifacts != current.artifacts or target != current.target:
        raise InvalidCandidateError("evidence", "Profile processing evidence and target are immutable")
    return current.proposal.model_copy(update={"content": proposal.content})
