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

"""Map HTTP transport values to the runtime application boundary."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from powercontext._logging import log_safely
from powercontext.artifacts import ArtifactAddress, ArtifactRef
from powercontext.artifacts.search import ArtifactSearchOutcome
from powercontext.builtin.artifacts.atomic_memory.models import (
    AtomicMemoryContent as RuntimeAtomicMemoryContent,
)
from powercontext.builtin.artifacts.atomic_memory.models import AtomicMemoryMutationResult
from powercontext.builtin.artifacts.experience import (
    Experience,
    ExperienceContent,
    FailureRecord,
    FailureSignature,
    FailureVerification,
)
from powercontext.builtin.artifacts.handoff import HandoffCitation as RuntimeHandoffCitation
from powercontext.builtin.artifacts.handoff.generation_metadata import (
    HandoffGenerationEnvelope,
    HandoffGenerationMetadata,
)
from powercontext.builtin.artifacts.profile.models import ProfileCandidateProposal as RuntimeProfileCandidateProposal
from powercontext.builtin.artifacts.profile.models import ProfileWriteContent as RuntimeProfileWriteContent
from powercontext.builtin.artifacts.prompt.models import PromptContent as RuntimePromptContent
from powercontext.builtin.artifacts.skill import (
    ExternalSkillProviderScan,
    Skill,
    SkillContent,
    SkillPackageRef,
)
from powercontext.builtin.artifacts.skill import (
    ExternalSkillRegistration as RuntimeExternalSkillRegistration,
)
from powercontext.builtin.artifacts.skill import (
    ExternalSkillResolution as RuntimeExternalSkillResolution,
)
from powercontext.builtin.artifacts.topic_memory import PublishedTopicMemory, TopicMemorySearchResult
from powercontext.builtin.artifacts.topic_memory.models import TopicMemoryContent as RuntimeTopicMemoryContent
from powercontext.builtin.catalog_changes.models import (
    CatalogChangeCandidate as RuntimeTagCandidate,
)
from powercontext.builtin.catalog_changes.models import (
    CatalogChangeProposal as RuntimeTagProposal,
)
from powercontext.builtin.persistence.artifact_governance import ArtifactGovernance
from powercontext.builtin.review import Candidate as RuntimeCandidate
from powercontext.builtin.review import CandidatePage as RuntimeCandidatePage
from powercontext.builtin.review import CandidateStatus as RuntimeCandidateStatus
from powercontext.builtin.review.generation import (
    GeneratedCandidateResult as RuntimeGeneratedCandidateResult,
)
from powercontext.builtin.review.generation import SkillGenerationOrigin as RuntimeSkillGenerationOrigin
from powercontext.builtin.runtime import (
    ActivateHandoff,
    CaptureSource,
    CaptureWorkingNote,
    Handoff,
    HandoffActivation,
    HandoffArtifactCitation,
    HandoffContent,
    HandoffDraft,
    HandoffEvidenceCheck,
    HandoffOmission,
    HandoffResolution,
    HandoffSourceCitation,
    HandoffStatement,
    InvalidRuntimeRequestError,
    MemoryChange,
    MemoryFlushResult,
    PrepareContextRequest,
    PrepareContextResult,
    PreparedContext,
    PreparedContextWithReuse,
    PreparedHandoff,
    PrepareHandoff,
    SourceReceipt,
    TopicMemoryFlushResult,
)
from powercontext.builtin.runtime import (
    ApproveCandidateRequest as RuntimeApproveCandidateRequest,
)
from powercontext.builtin.runtime import BootstrapContext as RuntimeBootstrapContext
from powercontext.builtin.runtime import BootstrapContextRequest as RuntimeBootstrapContextRequest
from powercontext.builtin.runtime import BootstrapDeliveryReceipt as RuntimeBootstrapDeliveryReceipt
from powercontext.builtin.runtime import (
    CommitConnectorCheckpoint as RuntimeCommitConnectorCheckpoint,
)
from powercontext.builtin.runtime import (
    ConnectorCheckpointState as RuntimeConnectorCheckpointState,
)
from powercontext.builtin.runtime import (
    GenerateExperienceRequest as RuntimeGenerateExperienceRequest,
)
from powercontext.builtin.runtime import (
    GenerateSkillRequest as RuntimeGenerateSkillRequest,
)
from powercontext.builtin.runtime import (
    GetCandidateRequest as RuntimeGetCandidateRequest,
)
from powercontext.builtin.runtime import (
    GetExperienceRequest as RuntimeGetExperienceRequest,
)
from powercontext.builtin.runtime import GetSkillRequest as RuntimeGetSkillRequest
from powercontext.builtin.runtime import GetTopicMemoryRequest as RuntimeGetTopicMemoryRequest
from powercontext.builtin.runtime import (
    ImportExternalSkillRequest as RuntimeImportExternalSkillRequest,
)
from powercontext.builtin.runtime import (
    ListCandidatesRequest as RuntimeListCandidatesRequest,
)
from powercontext.builtin.runtime import ListExternalSkillsRequest as RuntimeListExternalSkillsRequest
from powercontext.builtin.runtime import (
    ProposeExperienceRequest as RuntimeProposeExperienceRequest,
)
from powercontext.builtin.runtime import ProposeSkillRequest as RuntimeProposeSkillRequest
from powercontext.builtin.runtime import RecordBootstrapDeliveryRequest as RuntimeRecordBootstrapDeliveryRequest
from powercontext.builtin.runtime import (
    RejectCandidateRequest as RuntimeRejectCandidateRequest,
)
from powercontext.builtin.runtime import ResolveExternalSkillRequest as RuntimeResolveExternalSkillRequest
from powercontext.builtin.runtime import (
    ReviseCandidateRequest as RuntimeReviseCandidateRequest,
)
from powercontext.builtin.runtime import SearchTopicMemoryRequest as RuntimeSearchTopicMemoryRequest
from powercontext.builtin.runtime import (
    Statistics as RuntimeStatistics,
)
from powercontext.builtin.runtime import (
    SubmitSourceObservation as RuntimeSubmitSourceObservation,
)
from powercontext.builtin.runtime import WorkingNoteKind as RuntimeWorkingNoteKind
from powercontext.builtin.runtime.atomic_memory import AtomicMemoryPage, AtomicMemorySearchPage
from powercontext.builtin.sources import ExternalSkillImportMode as RuntimeExternalSkillImportMode
from powercontext.builtin.work import (
    AcknowledgeHandoff as RuntimeAcknowledgeHandoff,
)
from powercontext.builtin.work import (
    CreateWorkContract as RuntimeCreateWorkContract,
)
from powercontext.builtin.work import (
    CurrentWorkHandoff as RuntimeCurrentWorkHandoff,
)
from powercontext.builtin.work import (
    HandoffAcknowledgement as RuntimeHandoffAcknowledgement,
)
from powercontext.builtin.work import (
    HandoffCurrentWork as RuntimeHandoffCurrentWork,
)
from powercontext.builtin.work import PreparedWorkHandoff as RuntimePreparedWorkHandoff
from powercontext.builtin.work import ReceiverChecks as RuntimeReceiverChecks
from powercontext.builtin.work import RecordTaskOutcome as RuntimeRecordTaskOutcome
from powercontext.builtin.work import TaskCheck as RuntimeTaskCheck
from powercontext.builtin.work import TaskOutcome as RuntimeTaskOutcome
from powercontext.builtin.work import TaskStopReason as RuntimeTaskStopReason
from powercontext.builtin.work import WorkClaim as RuntimeWorkClaim
from powercontext.builtin.work import WorkContract as RuntimeWorkContract
from powercontext.builtin.work import WorkSourceReceipt as RuntimeWorkSourceReceipt
from powercontext.http import (
    AcknowledgeHandoffRequest,
    ActivateHandoffRequest,
    ApproveCandidateRequest,
    ArtifactReference,
    AtomicMemoryReadContent,
    BootstrapDeliveryReceipt,
    Candidate,
    CandidateAudit,
    CandidateFamily,
    CandidateKind,
    CandidatePage,
    CandidateStatus,
    CaptureContentSourceRequest,
    CaptureContentSourceResponse,
    CaptureContentSourcesRequest,
    CaptureContentSourcesResponse,
    CapturedContentSource,
    CaptureStatus,
    CaptureWorkingNoteRequest,
    CatalogChangeProposal,
    CommitConnectorCheckpointRequest,
    CommittedHandoff,
    ConnectorCheckpointState,
    CreateWorkContractRequest,
    DreamSourceReference,
    EntryChange,
    EntryChangeOperation,
    ExperienceArtifact,
    ExperienceProposal,
    ExternalSkillRegistration,
    ExternalSkillResolution,
    ExternalSkillResolutionStatus,
    FlushMemoryResponse,
    FlushStatus,
    FlushTopicMemoryResponse,
    GeneratedCandidateResponse,
    GeneratedCandidateStatus,
    GenerateExperienceRequest,
    GenerateSkillRequest,
    GetCandidateRequest,
    GetConnectorCheckpointRequest,
    GetExperienceRequest,
    GetSkillRequest,
    GetTopicMemoryRequest,
    HandoffAcknowledgement,
    HandoffActivationStatus,
    HandoffClaim,
    HandoffCurrentWorkRequest,
    HandoffDisposition,
    HandoffEvidenceStatus,
    HandoffResolutionStatus,
    HandoffSchema,
    HandoffSelection,
    ImportExternalSkillRequest,
    ListCandidatesRequest,
    ListExternalSkillsRequest,
    ListExternalSkillsResponse,
    ListMemoryEntriesResponse,
    ManagedSkillLibraryEntry,
    MemoryMutationResponse,
    PreparedContextSchema,
    PreparedContextStatus,
    PreparedHandoffSchema,
    PreparedWorkHandoff,
    PrepareHandoffRequest,
    ProfileCandidateProposal,
    ProfileWriteContent,
    PromptContent,
    ProposeExperienceRequest,
    ProposeSkillRequest,
    RecordTaskOutcomeRequest,
    RejectCandidateRequest,
    ResolveExternalSkillRequest,
    ReviseCandidateRequest,
    ScanExternalSkillsResponse,
    ScopedStats,
    SearchArtifactsResponse,
    SearchMemoryResponse,
    SearchTopicMemoryHit,
    SearchTopicMemoryRequest,
    SearchTopicMemoryResponse,
    SkillArtifact,
    SkillGovernance,
    SkillLifecycleState,
    SkillPackageReference,
    SkillProposal,
    SkillValidationItem,
    SourceDefinitionManifest,
    SourceObservationReceipt,
    SourceReference,
    SourceTypeReference,
    SubmitSourceObservationRequest,
    TaskCheck,
    TopicMemoryArtifact,
    TopicMemoryDreamProposal,
    TopicMemoryFlushStatus,
    TopicMemoryMatchedBy,
    TopicMemoryPublicationSource,
    TopicMemoryUsedSearchMode,
    WorkClaim,
    WorkSourceKind,
    WorkSourceReceipt,
)
from powercontext.http import (
    AtomicMemoryWriteContent as AtomicMemoryContent,
)
from powercontext.http import BootstrapContext as TransportBootstrapContext
from powercontext.http import BootstrapContextRequest as TransportBootstrapContextRequest
from powercontext.http import ConnectorBinding as HttpConnectorBinding
from powercontext.http import (
    FailureRecord as TransportFailureRecord,
)
from powercontext.http import (
    FailureSignature as TransportFailureSignature,
)
from powercontext.http import (
    FailureVerification as TransportFailureVerification,
)
from powercontext.http import (
    HandoffActivation as TransportHandoffActivation,
)
from powercontext.http import (
    HandoffArtifactCitation as TransportHandoffArtifactCitation,
)
from powercontext.http import (
    HandoffCitation as TransportHandoffCitation,
)
from powercontext.http import (
    HandoffContent as TransportHandoffContent,
)
from powercontext.http import (
    HandoffDraft as TransportHandoffDraft,
)
from powercontext.http import (
    HandoffEvidenceCheck as TransportHandoffEvidenceCheck,
)
from powercontext.http import HandoffGenerationEnvelope as TransportHandoffGenerationEnvelope
from powercontext.http import HandoffGenerationMetadata as TransportHandoffGenerationMetadata
from powercontext.http import (
    HandoffOmission as TransportHandoffOmission,
)
from powercontext.http import (
    HandoffResolution as TransportHandoffResolution,
)
from powercontext.http import (
    HandoffSourceCitation as TransportHandoffSourceCitation,
)
from powercontext.http import (
    HandoffStatement as TransportHandoffStatement,
)
from powercontext.http import (
    PrepareContextRequest as TransportPrepareContextRequest,
)
from powercontext.http import (
    PrepareContextResult as TransportPrepareContextResult,
)
from powercontext.http import (
    PreparedContext as TransportPreparedContext,
)
from powercontext.http import (
    PreparedContextWithReuse as TransportPreparedContextWithReuse,
)
from powercontext.http import (
    PreparedHandoff as TransportPreparedHandoff,
)
from powercontext.http import RecordBootstrapDeliveryRequest as TransportRecordBootstrapDeliveryRequest
from powercontext.http import RepairSurface as TransportRepairSurface
from powercontext.server.atomic_memory import record_response
from powercontext.sources import (
    ConnectorBinding as RuntimeConnectorBinding,
)
from powercontext.sources import (
    SourceDefinitionManifest as RuntimeSourceDefinitionManifest,
)
from powercontext.sources import (
    SourceObservation as RuntimeSourceObservation,
)
from powercontext.sources import SourceRef


def artifact_search_response(outcome: ArtifactSearchOutcome, /, *, include_scores: bool) -> SearchArtifactsResponse:
    """Serialize actual Artifact content while retaining the Family's final match order."""

    results: list[dict[str, Any]] = []
    for match, artifact in zip(outcome.matches, outcome.artifacts, strict=True):
        item: dict[str, Any] = {
            "family": artifact.family,
            "artifact_id": artifact.artifact_id,
            "revision": artifact.revision,
            "content": artifact.content.model_dump(mode="json", by_alias=True, serialize_as_any=True),
            "lineage": artifact.lineage.model_dump(mode="json", by_alias=True, serialize_as_any=True),
        }
        if include_scores:
            if match.channel_scores is None:
                raise ValueError("requested Artifact channel scores were not collected")  # noqa: TRY003
            item["scores"] = {
                "retrieval": match.retrieval_score,
                "channels": {
                    name: {"raw": value.raw, "metric": value.metric, "higher_is_better": value.higher_is_better}
                    for name, value in match.channel_scores.items()
                },
            }
        results.append(item)
    return SearchArtifactsResponse.model_validate({"results": results})


def capture_request(value: CaptureContentSourceRequest) -> CaptureSource:
    return CaptureSource(
        source_id=value.source_id,
        content=value.content,
        metadata={} if value.metadata is None else value.metadata,
    )


# The most Sources one batch ContentSource capture accepts, as the contract states; capabilities report it.
MAX_CAPTURE_BATCH_SOURCES = 128


def capture_requests(value: CaptureContentSourcesRequest) -> tuple[CaptureSource, ...]:
    if len({item.source_id for item in value.sources}) != len(value.sources):
        raise InvalidRuntimeRequestError("capture-batch-duplicate-source")
    return tuple(
        CaptureSource(
            source_id=item.source_id,
            content=item.content,
            metadata={} if item.metadata is None else item.metadata,
        )
        for item in value.sources
    )


def working_note_capture_request(value: CaptureWorkingNoteRequest) -> CaptureWorkingNote:
    try:
        return CaptureWorkingNote(
            source_id=value.source_id,
            content=value.content,
            session_id=value.session_id,
            note_kind=RuntimeWorkingNoteKind(value.note_kind.value),
            expires_at=value.expires_at,
        )
    except (TypeError, ValueError, ValidationError) as error:
        raise InvalidRuntimeRequestError("working-note") from error


def create_work_contract_request(value: CreateWorkContractRequest) -> RuntimeCreateWorkContract:
    try:
        return RuntimeCreateWorkContract(
            source_id=value.source_id,
            contract=RuntimeWorkContract(
                objective=value.contract.objective,
                facts=tuple(_runtime_work_claim(claim) for claim in value.contract.facts),
                in_scope=tuple(item.root for item in value.contract.in_scope),
                exclusions=tuple(item.root for item in value.contract.exclusions),
                completion_criteria=tuple(item.root for item in value.contract.completion_criteria),
                authorization_notes=tuple(item.root for item in value.contract.authorization_notes),
                open_questions=tuple(item.root for item in value.contract.open_questions),
            ),
        )
    except ValidationError as error:
        raise InvalidRuntimeRequestError("work-contract") from error


def handoff_current_work_request(value: HandoffCurrentWorkRequest) -> RuntimeHandoffCurrentWork:
    try:
        return RuntimeHandoffCurrentWork(
            source_id=value.source_id,
            handoff=RuntimeCurrentWorkHandoff(
                objective=value.handoff.objective,
                state=tuple(_runtime_work_claim(claim) for claim in value.handoff.state),
                disposition=value.handoff.disposition.value,
                next_action=(
                    None if value.handoff.next_action is None else _runtime_work_claim(value.handoff.next_action)
                ),
                omissions=tuple(item.root for item in value.handoff.omissions),
            ),
        )
    except ValidationError as error:
        raise InvalidRuntimeRequestError("current-work-handoff") from error


def record_task_outcome_request(value: RecordTaskOutcomeRequest) -> RuntimeRecordTaskOutcome:
    try:
        return RuntimeRecordTaskOutcome(
            source_id=value.source_id,
            outcome=RuntimeTaskOutcome(
                objective=value.outcome.objective,
                status=value.outcome.status.value,
                summary=value.outcome.summary,
                handoff_receipt_ref=(
                    None
                    if value.outcome.handoff_receipt_ref is None
                    else runtime_source_reference(value.outcome.handoff_receipt_ref)
                ),
                observations=tuple(_runtime_work_claim(claim) for claim in value.outcome.observations),
                checks=tuple(_runtime_task_check(check) for check in value.outcome.checks),
                produced_artifacts=tuple(runtime_artifact_reference(ref) for ref in value.outcome.produced_artifacts),
                remaining_work=tuple(item.root for item in value.outcome.remaining_work),
                stop_reason=(
                    None
                    if value.outcome.stop_reason is None
                    else RuntimeTaskStopReason(
                        kind=value.outcome.stop_reason.kind.value,
                        condition=value.outcome.stop_reason.condition,
                        basis=value.outcome.stop_reason.basis.value,
                        evidence=tuple(
                            runtime_handoff_citation(citation) for citation in value.outcome.stop_reason.evidence
                        ),
                    )
                ),
            ),
        )
    except ValidationError as error:
        raise InvalidRuntimeRequestError("task-outcome") from error


def acknowledge_handoff_request(value: AcknowledgeHandoffRequest) -> RuntimeAcknowledgeHandoff:
    try:
        return RuntimeAcknowledgeHandoff(
            source_id=value.source_id,
            receiver=value.receiver,
            status=value.status.value,
            selection=value.selection.value,
            receiver_checks=(
                None
                if value.receiver_checks is None
                else RuntimeReceiverChecks(
                    live_state=value.receiver_checks.live_state.value,
                    capability=value.receiver_checks.capability.value,
                    authorization=value.receiver_checks.authorization.value,
                )
            ),
            prepared=None if value.prepared is None else runtime_prepared_handoff(value.prepared),
            revision=None if value.revision is None else runtime_artifact_reference(value.revision),
            message=value.message,
        )
    except ValidationError as error:
        raise InvalidRuntimeRequestError("handoff-acknowledgement") from error


def work_source_receipt_response(value: RuntimeWorkSourceReceipt) -> WorkSourceReceipt:
    return WorkSourceReceipt(
        kind=WorkSourceKind(value.kind),
        source=source_reference(value.source_ref),
        position=value.position,
        content_digest=value.content_digest,
    )


def prepared_work_handoff_response(value: RuntimePreparedWorkHandoff) -> PreparedWorkHandoff:
    return PreparedWorkHandoff(
        boundary=work_source_receipt_response(value.boundary),
        handoff=prepared_handoff_response(value.handoff),
    )


def handoff_acknowledgement_response(value: RuntimeHandoffAcknowledgement) -> HandoffAcknowledgement:
    return HandoffAcknowledgement(
        resolution=handoff_resolution_response(value.resolution),
        receipt=work_source_receipt_response(value.receipt),
    )


def _runtime_work_claim(value: WorkClaim) -> RuntimeWorkClaim:
    return RuntimeWorkClaim(
        text=value.text,
        basis=value.basis.value,
        evidence=tuple(runtime_handoff_citation(citation) for citation in value.evidence),
    )


def _runtime_task_check(value: TaskCheck) -> RuntimeTaskCheck:
    return RuntimeTaskCheck(
        name=value.name,
        status=value.status.value,
        details=value.details,
        basis=value.basis.value,
        evidence=tuple(runtime_handoff_citation(citation) for citation in value.evidence),
    )


def capture_response(value: SourceReceipt) -> CaptureContentSourceResponse:
    return CaptureContentSourceResponse(
        status=CaptureStatus.ACCEPTED,
        source=source_reference(value.source_ref),
        position=value.sequence,
    )


def captures_response(values: Sequence[SourceReceipt]) -> CaptureContentSourcesResponse:
    return CaptureContentSourcesResponse(
        status=CaptureStatus.ACCEPTED,
        sources=[
            CapturedContentSource(source=source_reference(value.source_ref), position=value.sequence)
            for value in values
        ],
    )


def runtime_source_definition_manifest(value: SourceDefinitionManifest) -> RuntimeSourceDefinitionManifest:
    try:
        return RuntimeSourceDefinitionManifest.model_validate(value.model_dump(mode="json", by_alias=True))
    except ValidationError as error:
        raise InvalidRuntimeRequestError("source-definition-manifest") from error


def source_definition_manifest_response(value: RuntimeSourceDefinitionManifest) -> SourceDefinitionManifest:
    return SourceDefinitionManifest.model_validate(value.model_dump(mode="json", by_alias=True))


def runtime_connector_binding(value: HttpConnectorBinding) -> RuntimeConnectorBinding:
    try:
        return RuntimeConnectorBinding.model_validate(value.model_dump(mode="json"))
    except ValidationError as error:
        raise InvalidRuntimeRequestError("connector-binding") from error


def connector_checkpoint_request(value: GetConnectorCheckpointRequest) -> RuntimeConnectorBinding:
    return runtime_connector_binding(value.binding)


def submit_source_observation_request(value: SubmitSourceObservationRequest) -> RuntimeSubmitSourceObservation:
    try:
        return RuntimeSubmitSourceObservation(
            scope_id=value.scope_id,
            observation=RuntimeSourceObservation.model_validate(value.observation.model_dump(mode="json")),
        )
    except ValidationError as error:
        raise InvalidRuntimeRequestError("source-observation") from error


def commit_connector_checkpoint_request(
    value: CommitConnectorCheckpointRequest,
) -> RuntimeCommitConnectorCheckpoint:
    try:
        return RuntimeCommitConnectorCheckpoint(
            binding=runtime_connector_binding(value.binding),
            expected=value.expected,
            checkpoint=value.checkpoint,
        )
    except ValidationError as error:
        raise InvalidRuntimeRequestError("connector-checkpoint") from error


def connector_checkpoint_response(value: RuntimeConnectorCheckpointState) -> ConnectorCheckpointState:
    return ConnectorCheckpointState.model_validate(value.model_dump(mode="json"))


def source_observation_receipt_response(value: SourceReceipt) -> SourceObservationReceipt:
    return SourceObservationReceipt(
        source=source_reference(value.source_ref),
        position=value.sequence,
    )


def statistics_response(value: RuntimeStatistics) -> ScopedStats:
    return ScopedStats.model_validate(value.model_dump(mode="json"))


def flush_response(value: MemoryFlushResult) -> FlushMemoryResponse:
    return FlushMemoryResponse(
        status=FlushStatus.PROCESSED if value.processed else FlushStatus.IDLE,
        previous_cursor=value.previous_cursor,
        current_cursor=value.current_cursor,
        high_watermark=value.high_watermark,
        processed_source_count=value.source_count,
        memory=None if value.memory_ref is None else artifact_reference(value.memory_ref),
        remaining_work=value.remaining_work,
        held_count=value.held_count,
        hold_codes=list(value.hold_codes),
    )


def propose_experience_request(value: ProposeExperienceRequest) -> RuntimeProposeExperienceRequest:
    return RuntimeProposeExperienceRequest(
        proposal=experience_content(value.proposal),
        sources=tuple(runtime_source_reference(source) for source in value.source_refs),
        artifacts=tuple(runtime_artifact_reference(artifact) for artifact in value.artifact_refs),
        target=None if value.target is None else runtime_artifact_reference(value.target),
        reason=value.reason,
    )


def generate_experience_request(value: GenerateExperienceRequest) -> RuntimeGenerateExperienceRequest:
    return RuntimeGenerateExperienceRequest(
        sources=tuple(runtime_source_reference(source) for source in value.source_refs),
        artifacts=tuple(runtime_artifact_reference(artifact) for artifact in value.artifact_refs),
        target=None if value.target is None else runtime_artifact_reference(value.target),
        reason=value.reason,
    )


def get_experience_request(value: GetExperienceRequest) -> RuntimeGetExperienceRequest:
    return RuntimeGetExperienceRequest(artifact=runtime_artifact_reference(value.artifact))


def propose_skill_request(value: ProposeSkillRequest) -> RuntimeProposeSkillRequest:
    return RuntimeProposeSkillRequest(
        proposal=skill_content(value.proposal),
        sources=tuple(runtime_source_reference(source) for source in value.source_refs),
        artifacts=tuple(runtime_artifact_reference(artifact) for artifact in value.artifact_refs),
        target=None if value.target is None else runtime_artifact_reference(value.target),
        reason=value.reason,
    )


def generate_skill_request(value: GenerateSkillRequest) -> RuntimeGenerateSkillRequest:
    return RuntimeGenerateSkillRequest(
        origin=RuntimeSkillGenerationOrigin(value.origin.value),
        sources=tuple(runtime_source_reference(source) for source in value.source_refs),
        artifacts=tuple(runtime_artifact_reference(artifact) for artifact in value.artifact_refs),
        target=None if value.target is None else runtime_artifact_reference(value.target),
        reason=value.reason,
    )


def get_skill_request(value: GetSkillRequest) -> RuntimeGetSkillRequest:
    return RuntimeGetSkillRequest(artifact=runtime_artifact_reference(value.artifact))


def list_candidates_request(value: ListCandidatesRequest) -> RuntimeListCandidatesRequest:
    return RuntimeListCandidatesRequest(
        candidate_kind=None if value.candidate_kind is None else value.candidate_kind.value,
        status=RuntimeCandidateStatus(value.status.value),
        family=None if value.family is None else value.family.value,
        cursor=value.cursor,
        limit=value.limit,
    )


def get_candidate_request(value: GetCandidateRequest) -> RuntimeGetCandidateRequest:
    return RuntimeGetCandidateRequest(candidate_id=value.candidate_id)


def approve_candidate_request(value: ApproveCandidateRequest) -> RuntimeApproveCandidateRequest:
    return RuntimeApproveCandidateRequest(
        candidate_id=value.candidate_id,
        expected_version=value.expected_version,
    )


def reject_candidate_request(value: RejectCandidateRequest) -> RuntimeRejectCandidateRequest:
    return RuntimeRejectCandidateRequest(
        candidate_id=value.candidate_id,
        expected_version=value.expected_version,
        reason=value.reason,
    )


def revise_candidate_request(value: ReviseCandidateRequest) -> RuntimeReviseCandidateRequest:
    from powercontext.builtin.review.errors import InvalidCandidateError

    tag = isinstance(value.proposal, CatalogChangeProposal)
    if (value.sources is not None or value.artifacts is not None) and not tag:
        raise InvalidCandidateError("evidence", "sources/artifacts are only accepted for Tag proposals")
    if (value.sources is not None and "source_refs" in value.model_fields_set) or (
        value.artifacts is not None and "artifact_refs" in value.model_fields_set
    ):
        raise InvalidCandidateError("evidence", "use one spelling for each evidence collection")
    sources = (
        None if value.source_refs is None else tuple(runtime_source_reference(source) for source in value.source_refs)
    )
    artifacts = (
        None
        if value.artifact_refs is None
        else tuple(runtime_artifact_reference(artifact) for artifact in value.artifact_refs)
    )
    if tag:
        sources = (
            (None if "source_refs" not in value.model_fields_set else sources)
            if value.sources is None
            else tuple(runtime_source_type_reference(source) for source in value.sources)
        )
        artifacts = (
            (None if "artifact_refs" not in value.model_fields_set else artifacts)
            if value.artifacts is None
            else tuple(runtime_artifact_reference(ref) for ref in value.artifacts)
        )
    return RuntimeReviseCandidateRequest(
        candidate_id=value.candidate_id,
        expected_version=value.expected_version,
        proposal=RuntimeTagProposal.model_validate_json(value.proposal.model_dump_json())
        if tag
        else reviewed_content(value.proposal),
        sources=sources,
        artifacts=artifacts,
        target=None if value.target is None else runtime_artifact_reference(value.target),
        reason=value.reason,
    )


def topic_memory_search_request(value: SearchTopicMemoryRequest) -> RuntimeSearchTopicMemoryRequest:
    return RuntimeSearchTopicMemoryRequest(query=value.query, limit=value.limit)


def topic_memory_get_request(value: GetTopicMemoryRequest) -> RuntimeGetTopicMemoryRequest:
    return RuntimeGetTopicMemoryRequest(artifact=runtime_artifact_reference(value.artifact))


def prepare_context_request(value: TransportPrepareContextRequest) -> PrepareContextRequest:
    return PrepareContextRequest.model_validate_json(value.model_dump_json(exclude={"scope_id"}, exclude_unset=True))


def bootstrap_context_request(value: TransportBootstrapContextRequest) -> RuntimeBootstrapContextRequest:
    return RuntimeBootstrapContextRequest.model_validate_json(
        value.model_dump_json(exclude={"scope_id"}, exclude_unset=True)
    )


def record_bootstrap_delivery_request(
    value: TransportRecordBootstrapDeliveryRequest,
) -> RuntimeRecordBootstrapDeliveryRequest:
    return RuntimeRecordBootstrapDeliveryRequest.model_validate_json(value.model_dump_json(exclude={"scope_id"}))


def activate_handoff_request(value: ActivateHandoffRequest) -> ActivateHandoff:
    return ActivateHandoff(
        boundary_source=runtime_source_reference(value.boundary_source),
        objective=value.objective,
        rollover_reasons=tuple(reason.value for reason in value.rollover_reasons),
        evidence=tuple(runtime_handoff_citation(citation) for citation in value.evidence),
        max_bytes=value.max_bytes,
    )


def handoff_activation_response(value: HandoffActivation) -> TransportHandoffActivation:
    return TransportHandoffActivation(
        status=HandoffActivationStatus(value.status),
        boundary_source=source_reference(value.boundary_source),
        previous_position=value.previous_position,
        current_position=value.current_position,
        draft=None if value.draft is None else handoff_draft_response(value.draft),
    )


def prepare_handoff_request(value: PrepareHandoffRequest) -> PrepareHandoff:
    return PrepareHandoff(
        objective=value.objective,
        rollover_reasons=tuple(reason.value for reason in value.rollover_reasons),
        evidence=tuple(runtime_handoff_citation(citation) for citation in value.evidence),
        max_bytes=value.max_bytes,
    )


def runtime_handoff_draft(value: TransportHandoffDraft) -> HandoffDraft:
    return HandoffDraft(
        generation=None
        if value.generation is None
        else HandoffGenerationEnvelope.model_validate_json(value.generation.model_dump_json()),
        objective=value.objective,
        state=tuple(runtime_handoff_statement(statement) for statement in value.state),
        disposition=value.disposition.value,
        next_action=None if value.next_action is None else runtime_handoff_statement(value.next_action),
        omissions=tuple(runtime_handoff_omission(omission) for omission in value.omissions),
    )


def runtime_prepared_handoff(value: TransportPreparedHandoff) -> PreparedHandoff:
    return PreparedHandoff(
        generation=None
        if value.generation is None
        else HandoffGenerationEnvelope.model_validate_json(value.generation.model_dump_json()),
        scope_id=value.scope_id,
        base=None if value.base is None else runtime_artifact_reference(value.base),
        content=runtime_handoff_content(value.content),
    )


def handoff_draft_response(value: HandoffDraft) -> TransportHandoffDraft:
    return TransportHandoffDraft(
        generation=None
        if value.generation is None
        else TransportHandoffGenerationEnvelope.model_validate_json(value.generation.model_dump_json()),
        objective=value.objective,
        state=[handoff_statement(statement) for statement in value.state],
        disposition=HandoffDisposition(value.disposition),
        next_action=None if value.next_action is None else handoff_statement(value.next_action),
        omissions=[handoff_omission(omission) for omission in value.omissions],
    )


def prepared_handoff_response(value: PreparedHandoff) -> TransportPreparedHandoff:
    return TransportPreparedHandoff.model_validate({
        "generation": None if value.generation is None else value.generation.model_dump(mode="json"),
        "schema": PreparedHandoffSchema(value.schema_version),
        "scope_id": value.scope_id,
        "base": None if value.base is None else artifact_reference(value.base),
        "content": handoff_content(value.content),
    })


def committed_handoff_response(value: Handoff) -> CommittedHandoff:
    return CommittedHandoff(
        reference=artifact_reference(value.as_ref()),
        content=handoff_content(value.content),
        source_refs=[source_reference(reference) for reference in value.lineage.sources],
        artifact_refs=[artifact_reference(reference) for reference in value.lineage.artifacts],
    )


def handoff_resolution_response(value: HandoffResolution) -> TransportHandoffResolution:
    return TransportHandoffResolution.model_validate({
        "trust": value.trust,
        "status": HandoffResolutionStatus(value.status),
        "scope_id": value.scope_id,
        "content": None if value.content is None else handoff_content(value.content),
        "selection": None if value.selection is None else HandoffSelection(value.selection),
        "selected_revision": (None if value.selected_revision is None else artifact_reference(value.selected_revision)),
        "current_revision": None if value.current_revision is None else artifact_reference(value.current_revision),
        "evidence_checks": [handoff_evidence_check(check) for check in value.evidence_checks],
    })


def search_response(value: AtomicMemorySearchPage) -> SearchMemoryResponse:
    return SearchMemoryResponse.model_validate({
        "mode": value.mode,
        "hits": [
            {
                "memory": {
                    "artifact": hit.hit.artifact_ref.model_dump(mode="json"),
                    "state_version": hit.hit.state_version,
                    "kind": hit.hit.kind,
                    "text": hit.hit.text,
                    "state": "active",
                    "merged_into_id": None,
                },
                "score": hit.hit.score,
                "matched_by": list(hit.matched_by),
            }
            for hit in value.hits
        ],
    })


def topic_memory_flush_response(value: TopicMemoryFlushResult) -> FlushTopicMemoryResponse:
    return FlushTopicMemoryResponse(status=TopicMemoryFlushStatus(value.status))


def topic_memory_search_response(value: TopicMemorySearchResult) -> SearchTopicMemoryResponse:
    return SearchTopicMemoryResponse(
        mode=TopicMemoryUsedSearchMode(value.mode),
        hits=[
            SearchTopicMemoryHit(
                artifact=artifact_reference(hit.artifact_ref),
                title=hit.title,
                summary=hit.summary,
                snippet=hit.snippet,
                score=hit.score,
                matched_by=[TopicMemoryMatchedBy(channel) for channel in hit.matched_by],
            )
            for hit in value.hits
        ],
    )


def topic_memory_publication_source(address: ArtifactAddress) -> TopicMemoryPublicationSource:
    return TopicMemoryPublicationSource(
        scope_id=address.scope_id, artifact_id=address.artifact.artifact_id, revision=address.artifact.revision
    )


def topic_memory_response(value: PublishedTopicMemory) -> TopicMemoryArtifact:
    topic = value.topic
    result = TopicMemoryArtifact(
        artifact=artifact_reference(topic.as_ref()),
        title=topic.content.title,
        summary=topic.content.summary,
        detail=topic.content.detail,
        source_refs=[source_reference(reference) for reference in topic.lineage.sources],
    )
    if topic.lineage.publication_parent is not None:
        result.published_from = topic_memory_publication_source(topic.lineage.publication_parent)
    return result


def prepared_context_response(value: PreparedContext) -> TransportPreparedContext:
    payload: dict[str, object] = {
        "schema": PreparedContextSchema(value.schema_version),
        "status": PreparedContextStatus(value.status),
        "content": value.content,
        "content_bytes": value.content_bytes,
    }
    if value.receipt is not None:
        payload["receipt"] = value.receipt.model_dump(mode="json", by_alias=True)
    try:
        response = TransportPreparedContext.model_validate(payload)
    except ValidationError:
        if value.receipt is None:
            raise
        return _prepared_context_without_receipt(payload, "receipt-schema-invalid")
    if response.receipt is not None:
        wire = json.dumps(
            response.receipt.model_dump(mode="json", by_alias=True, exclude_unset=True),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        if len(wire.encode("utf-8")) > 8192:
            return _prepared_context_without_receipt(payload, "receipt-byte-limit")
    return response


def _prepared_context_without_receipt(payload: dict[str, object], error_code: str) -> TransportPreparedContext:
    log_safely(
        logging.getLogger(__name__),
        logging.WARNING,
        "PreparedContext Receipt omitted",
        extra={
            "event": "context.receipt.omitted",
            "operation": "prepare_context",
            "outcome": "failure",
            "unit": "context",
            "error_code": error_code,
        },
    )
    return TransportPreparedContext.model_validate({key: item for key, item in payload.items() if key != "receipt"})


def prepare_context_result_response(value: PrepareContextResult) -> TransportPrepareContextResult:
    if isinstance(value, PreparedContextWithReuse):
        result = TransportPreparedContextWithReuse.model_validate({
            "schema": value.schema_version,
            "context": prepared_context_response(value.context).model_dump(by_alias=True, exclude_unset=True),
            "reuse": value.reuse.model_dump(mode="json", by_alias=True),
        })
        return TransportPrepareContextResult(root=result)
    return TransportPrepareContextResult(root=prepared_context_response(value))


def bootstrap_context_response(value: RuntimeBootstrapContext) -> TransportBootstrapContext:
    return TransportBootstrapContext.model_validate_json(value.model_dump_json(by_alias=True))


def bootstrap_delivery_response(value: RuntimeBootstrapDeliveryReceipt) -> BootstrapDeliveryReceipt:
    return BootstrapDeliveryReceipt.model_validate_json(value.model_dump_json())


def entries_response(value: AtomicMemoryPage) -> ListMemoryEntriesResponse:
    return ListMemoryEntriesResponse(
        entries=[record_response(item) for item in value.items], next_cursor=value.next_cursor
    )


def mutation_response(value: AtomicMemoryMutationResult) -> MemoryMutationResponse:
    return MemoryMutationResponse(changed=value.changed, records=[record_response(item) for item in value.records])


def candidate_response(value: RuntimeCandidate[Any] | RuntimeTagCandidate) -> Candidate:
    if isinstance(value, RuntimeTagCandidate):
        return Candidate.model_validate({
            "candidate_kind": "tag",
            "candidate_id": value.candidate_id,
            "version": value.version,
            "family": CandidateFamily(value.proposal.target.family),
            "status": CandidateStatus(value.status),
            "proposal": CatalogChangeProposal.model_validate_json(value.proposal.model_dump_json()),
            "source_refs": [source_reference(ref) for ref in value.sources],
            "artifact_refs": [artifact_reference(ref) for ref in value.artifacts],
            "target": None,
            "reason": value.reason,
            "result_artifact": None,
            "decision_reason": value.decision_reason,
            "audit": None
            if value.audit is None
            else CandidateAudit.model_validate(value.audit.model_dump(mode="json")),
            "result": None
            if value.result is None
            else {**value.result.model_dump(mode="json"), "etag": value.result.etag},
            "operation": value.operation,
            "origin": value.origin,
            "dream_run_id": value.dream_run_id,
        })
    return Candidate(
        candidate_kind=CandidateKind.ARTIFACT,
        candidate_id=value.candidate_id,
        version=value.version,
        family=CandidateFamily(value.family),
        status=CandidateStatus(value.status.value),
        proposal=reviewed_proposal(value.proposal),
        source_refs=[source_reference(source) for source in value.sources],
        artifact_refs=[artifact_reference(artifact) for artifact in value.artifacts],
        target=None if value.target is None else artifact_reference(value.target),
        reason=value.reason,
        result_artifact=None if value.result_artifact is None else artifact_reference(value.result_artifact),
        decision_reason=value.decision_reason,
        audit=None if value.audit is None else CandidateAudit.model_validate(value.audit.model_dump(mode="json")),
    )


def generated_candidate_response(value: RuntimeGeneratedCandidateResult) -> GeneratedCandidateResponse:
    return GeneratedCandidateResponse(
        status=GeneratedCandidateStatus.PENDING if value.generated else GeneratedCandidateStatus.NO_OP,
        candidate=None if value.candidate is None else candidate_response(value.candidate),
    )


def candidate_page_response(value: RuntimeCandidatePage[Any]) -> CandidatePage:
    return CandidatePage(
        candidates=[candidate_response(candidate) for candidate in value.candidates],
        next_cursor=value.next_cursor,
    )


def experience_response(value: Experience) -> ExperienceArtifact:
    return ExperienceArtifact(
        artifact=artifact_reference(value.as_ref()),
        content=experience_proposal(value.content),
        source_refs=[source_reference(source) for source in value.lineage.sources],
        artifact_refs=[artifact_reference(artifact) for artifact in value.lineage.artifacts],
    )


def skill_response(value: Skill) -> SkillArtifact:
    return SkillArtifact(
        artifact=artifact_reference(value.as_ref()),
        content=skill_proposal(value.content),
        source_refs=[source_reference(source) for source in value.lineage.sources],
        artifact_refs=[artifact_reference(artifact) for artifact in value.lineage.artifacts],
    )


def skill_governance(value: ArtifactGovernance) -> SkillGovernance:
    return SkillGovernance(
        artifact=artifact_reference(value.artifact),
        lifecycle_state=SkillLifecycleState(value.lifecycle_state.value),
        replacement_artifact_id=value.replacement_artifact_id,
        governance_generation=value.governance_generation,
    )


def managed_skill_library_entry(value: Skill, governance: ArtifactGovernance) -> ManagedSkillLibraryEntry:
    response = skill_response(value)
    return ManagedSkillLibraryEntry(
        artifact=response.artifact,
        content=response.content,
        source_refs=response.source_refs,
        artifact_refs=response.artifact_refs,
        governance=skill_governance(governance),
    )


def list_external_skills_request(value: ListExternalSkillsRequest) -> RuntimeListExternalSkillsRequest:
    return RuntimeListExternalSkillsRequest(include_unavailable=value.include_unavailable)


def resolve_external_skill_request(value: ResolveExternalSkillRequest) -> RuntimeResolveExternalSkillRequest:
    return RuntimeResolveExternalSkillRequest(
        external_skill_id=value.external_skill_id,
        fingerprint=value.fingerprint,
    )


def import_external_skill_request(value: ImportExternalSkillRequest) -> RuntimeImportExternalSkillRequest:
    return RuntimeImportExternalSkillRequest(
        external_skill_id=value.external_skill_id,
        fingerprint=value.fingerprint,
        mode=RuntimeExternalSkillImportMode(value.mode.value),
        reason=value.reason,
    )


def scan_external_skills_response(value: ExternalSkillProviderScan) -> ScanExternalSkillsResponse:
    return ScanExternalSkillsResponse(
        registrations=[external_skill_registration(registration) for registration in value.registrations],
        skipped=value.skipped,
    )


def list_external_skills_response(
    values: tuple[RuntimeExternalSkillResolution, ...],
) -> ListExternalSkillsResponse:
    return ListExternalSkillsResponse(skills=[external_skill_resolution(value) for value in values])


def external_skill_resolution(value: RuntimeExternalSkillResolution) -> ExternalSkillResolution:
    return ExternalSkillResolution(
        registration=external_skill_registration(value.registration),
        status=ExternalSkillResolutionStatus(value.status.value),
        entrypoint=value.entrypoint,
    )


def external_skill_registration(value: RuntimeExternalSkillRegistration) -> ExternalSkillRegistration:
    return ExternalSkillRegistration.model_validate(value.model_dump(mode="json"))


def experience_content(value: ExperienceProposal) -> ExperienceContent:
    return ExperienceContent(
        situation=value.situation,
        action=value.action,
        outcome=value.outcome,
        lesson=value.lesson,
        failure=None if value.failure is None else runtime_failure_record(value.failure),
    )


def runtime_failure_record(value: TransportFailureRecord) -> FailureRecord:
    return FailureRecord(
        signature=FailureSignature(
            recall_cue=value.signature.recall_cue,
            symptom=value.signature.symptom,
        ),
        repair_surface=value.repair_surface.value,
        verification=FailureVerification(
            condition=value.verification.condition,
            check_subject=value.verification.check_subject,
        ),
    )


def experience_proposal(value: ExperienceContent) -> ExperienceProposal:
    return ExperienceProposal(
        situation=value.situation,
        action=value.action,
        outcome=value.outcome,
        lesson=value.lesson,
        failure=None if value.failure is None else transport_failure_record(value.failure),
    )


def transport_failure_record(value: FailureRecord) -> TransportFailureRecord:
    return TransportFailureRecord(
        signature=TransportFailureSignature(
            recall_cue=value.signature.recall_cue,
            symptom=value.signature.symptom,
        ),
        repair_surface=TransportRepairSurface(value.repair_surface),
        verification=TransportFailureVerification(
            condition=value.verification.condition,
            check_subject=value.verification.check_subject,
        ),
    )


def skill_content(value: SkillProposal) -> SkillContent:
    return SkillContent(
        name=value.name,
        description=value.description,
        instructions=value.instructions,
        validation=tuple(item.root for item in value.validation),
        package=None if value.package is None else SkillPackageRef.model_validate(value.package.model_dump()),
        license=value.license,
        compatibility=value.compatibility,
        metadata={} if value.metadata is None else value.metadata,
        allowed_tools=value.allowed_tools,
    )


def skill_proposal(value: SkillContent) -> SkillProposal:
    return SkillProposal(
        name=value.name,
        description=value.description,
        instructions=value.instructions,
        validation=[SkillValidationItem(item) for item in value.validation],
        package=(None if value.package is None else SkillPackageReference.model_validate(value.package.model_dump())),
        license=value.license,
        compatibility=value.compatibility,
        metadata=value.metadata,
        allowed_tools=value.allowed_tools,
    )


def reviewed_content(
    value: ExperienceProposal
    | SkillProposal
    | ProfileWriteContent
    | AtomicMemoryContent
    | AtomicMemoryReadContent
    | TopicMemoryDreamProposal
    | TransportHandoffContent
    | PromptContent,
) -> (
    ExperienceContent
    | SkillContent
    | RuntimeProfileWriteContent
    | RuntimeAtomicMemoryContent
    | RuntimeTopicMemoryContent
    | HandoffContent
    | RuntimePromptContent
):
    if isinstance(value, PromptContent):
        return RuntimePromptContent.model_validate_json(value.model_dump_json())
    if isinstance(value, TransportHandoffContent):
        return runtime_handoff_content(value)
    if isinstance(value, TopicMemoryDreamProposal):
        return RuntimeTopicMemoryContent.model_validate(value.model_dump(mode="json"))
    if isinstance(value, (AtomicMemoryContent, AtomicMemoryReadContent)):
        return RuntimeAtomicMemoryContent.model_validate(value.model_dump(mode="json"))
    if isinstance(value, ProfileWriteContent):
        return RuntimeProfileWriteContent.model_validate(value.model_dump(mode="json"))
    if isinstance(value, ExperienceProposal):
        return experience_content(value)
    return skill_content(value)


def reviewed_proposal(
    value: object,
) -> (
    ExperienceProposal
    | SkillProposal
    | ProfileCandidateProposal
    | AtomicMemoryReadContent
    | TopicMemoryDreamProposal
    | TransportHandoffContent
    | PromptContent
):
    if isinstance(value, RuntimePromptContent):
        return PromptContent.model_validate_json(value.model_dump_json())
    if isinstance(value, HandoffContent):
        return handoff_content(value)
    if isinstance(value, RuntimeTopicMemoryContent):
        return TopicMemoryDreamProposal.model_validate(value.model_dump(mode="json"))
    if isinstance(value, RuntimeAtomicMemoryContent):
        return AtomicMemoryReadContent.model_validate(
            value.model_dump(mode="json", by_alias=True, exclude={"creation"})
        )
    if isinstance(value, RuntimeProfileCandidateProposal):
        return ProfileCandidateProposal.model_validate(value.model_dump(mode="json", by_alias=True))
    if isinstance(value, ExperienceContent):
        return experience_proposal(value)
    if isinstance(value, SkillContent):
        return skill_proposal(value)
    raise TypeError("Candidate proposal belongs to an unsupported Artifact Family")  # noqa: TRY003


def artifact_reference(value: ArtifactRef) -> ArtifactReference:
    return ArtifactReference(family=value.family, artifact_id=value.artifact_id, revision=value.revision)


def runtime_artifact_reference(value: ArtifactReference) -> ArtifactRef:
    return ArtifactRef(
        family=value.family,
        artifact_id=value.artifact_id,
        revision=value.revision,
    )


def source_reference(value: SourceRef) -> SourceReference:
    return SourceReference.model_validate({
        "name": value.source_type,
        "source_id": value.source_id,
        "locator": None if value.locator is None else value.locator.model_dump(mode="json"),
    })


def runtime_source_reference(value: SourceReference) -> SourceRef:
    return SourceRef.model_validate({
        "source_type": value.name,
        "source_id": value.source_id,
        "locator": None if value.locator is None else value.locator.model_dump(mode="json"),
    })


def source_type_reference(value: SourceRef) -> SourceTypeReference:
    return SourceTypeReference.model_validate(value.model_dump(mode="json"))


def runtime_source_type_reference(value: SourceTypeReference | DreamSourceReference) -> SourceRef:
    return SourceRef.model_validate(value.model_dump(mode="json"))


def runtime_handoff_citation(value: TransportHandoffCitation) -> RuntimeHandoffCitation:
    citation = value.root
    if isinstance(citation, TransportHandoffSourceCitation):
        return HandoffSourceCitation(source_ref=runtime_source_reference(citation.source_ref))
    if isinstance(citation, TransportHandoffArtifactCitation):
        return HandoffArtifactCitation(artifact_ref=runtime_artifact_reference(citation.artifact_ref))
    raise TypeError(f"unsupported Handoff citation: {type(citation).__name__}")  # noqa: TRY003


def handoff_citation(value: RuntimeHandoffCitation) -> TransportHandoffCitation:
    if isinstance(value, HandoffSourceCitation):
        citation = TransportHandoffSourceCitation(
            kind="source",
            source_ref=source_reference(value.source_ref),
        )
    elif isinstance(value, HandoffArtifactCitation):
        citation = TransportHandoffArtifactCitation(
            kind="artifact",
            artifact_ref=artifact_reference(value.artifact_ref),
        )
    else:
        raise TypeError(f"unsupported Handoff citation: {type(value).__name__}")  # noqa: TRY003
    return TransportHandoffCitation(root=citation)


def runtime_handoff_statement(value: TransportHandoffStatement) -> HandoffStatement:
    return HandoffStatement(
        text=value.text,
        citations=tuple(runtime_handoff_citation(citation) for citation in value.citations),
    )


def handoff_statement(value: HandoffStatement) -> TransportHandoffStatement:
    return TransportHandoffStatement(
        text=value.text,
        citations=[handoff_citation(citation) for citation in value.citations],
    )


def runtime_handoff_omission(value: TransportHandoffOmission) -> HandoffOmission:
    return HandoffOmission(
        text=value.text,
        citation=None if value.citation is None else runtime_handoff_citation(value.citation),
    )


def handoff_omission(value: HandoffOmission) -> TransportHandoffOmission:
    return TransportHandoffOmission(
        text=value.text,
        citation=None if value.citation is None else handoff_citation(value.citation),
    )


def runtime_handoff_content(value: TransportHandoffContent) -> HandoffContent:
    return HandoffContent(
        generation=None
        if value.generation is None
        else HandoffGenerationMetadata.model_validate_json(value.generation.model_dump_json()),
        objective=value.objective,
        state=tuple(runtime_handoff_statement(statement) for statement in value.state),
        disposition=value.disposition.value,
        next_action=None if value.next_action is None else runtime_handoff_statement(value.next_action),
        omissions=tuple(runtime_handoff_omission(omission) for omission in value.omissions),
    )


def handoff_content(value: HandoffContent) -> TransportHandoffContent:
    return TransportHandoffContent.model_validate({
        "generation": None
        if value.generation is None
        else TransportHandoffGenerationMetadata.model_validate_json(value.generation.model_dump_json()),
        "schema": HandoffSchema(value.schema_version),
        "objective": value.objective,
        "state": [handoff_statement(statement) for statement in value.state],
        "disposition": HandoffDisposition(value.disposition),
        "next_action": None if value.next_action is None else handoff_statement(value.next_action),
        "omissions": [handoff_omission(omission) for omission in value.omissions],
    })


def handoff_evidence_check(value: HandoffEvidenceCheck) -> TransportHandoffEvidenceCheck:
    return TransportHandoffEvidenceCheck(
        claim=HandoffClaim(value.claim),
        state_index=value.state_index,
        status=HandoffEvidenceStatus(value.status),
        unavailable_evidence=[handoff_citation(citation) for citation in value.unavailable_evidence],
    )


def entry_change(value: MemoryChange) -> EntryChange:
    return EntryChange(
        op=EntryChangeOperation(value.op),
        entry_id=value.entry_id,
        from_entry_version_id=value.from_entry_version_id,
        to_entry_version_id=value.to_entry_version_id,
        reason=value.reason,
    )
