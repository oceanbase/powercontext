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

"""FastAPI application factory for the PowerContext Server."""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial, wraps
from hashlib import sha256
from time import perf_counter
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, TypeVar, cast
from urllib.parse import quote
from uuid import uuid4

import rfc8785
from fastapi import Depends, FastAPI, Header, Path, Query, Request, Response, status
from fastapi import Path as PathParameter
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opentelemetry.trace import SpanKind
from pydantic import JsonValue
from pydantic import ValidationError as PydanticValidationError
from scalar_fastapi import AgentScalarConfig, get_scalar_api_reference
from starlette.middleware import Middleware
from starlette.types import ASGIApp, Lifespan
from typing_extensions import override

from powercontext._logging import current_log_context, error_category, log_context, log_safely
from powercontext.artifacts import ArtifactAddress, ArtifactLineage, ArtifactRef, StableHandle
from powercontext.artifacts.search import (
    ArtifactSearchExecutionContext,
    ArtifactSearchFamilyNotFound,
    ArtifactSearchUnavailable,
    ArtifactSearchUnsupported,
)
from powercontext.builtin.artifacts.atomic_memory.errors import (
    AtomicMemoryError,
    InvalidAtomicMemoryPreviewError,
)
from powercontext.builtin.artifacts.atomic_memory.models import (
    AtomicMemoryContent,
)
from powercontext.builtin.artifacts.experience import Experience
from powercontext.builtin.artifacts.handoff import (
    HandoffCitation,
    HandoffEvidenceUnavailableError,
    HandoffGenerationUnavailableError,
    HandoffScopeMismatchError,
    InvalidHandoffGenerationError,
    InvalidHandoffReferenceError,
    PrepareHandoffHint,
)
from powercontext.builtin.artifacts.memory.errors import (
    CapabilityNotSupportedError,
    InvalidMemoryCandidateError,
    InvalidMemoryEvidenceError,
    MemoryCapacityExceededError,
    MemoryEntryInactiveError,
    MemoryEntryNotFoundError,
    MemoryWriteRejectedError,
)
from powercontext.builtin.artifacts.merge_models import (
    ArtifactMergeConflictError,
    ArtifactMergePreviewExpiredError,
    ArtifactMergeRead,
    ArtifactMergeRelationError,
    InvalidArtifactMergePreviewError,
    InvalidArtifactMergeStateError,
)
from powercontext.builtin.artifacts.prompt import GeneratePromptDemonstrations, PromptError
from powercontext.builtin.artifacts.skill import (
    AgentKind,
    AgentSkillTarget,
    ExternalSkillNotFoundError,
    ExternalSkillRegistryUnavailableError,
    ExternalSkillSnapshotUnavailableError,
    Skill,
    SkillPackageRef,
    SkillPackageSnapshot,
    SkillSearchHit,
)
from powercontext.builtin.artifacts.skill import (
    ExternalSkillResolution as RuntimeExternalSkillResolution,
)
from powercontext.builtin.artifacts.skill.distribution import (
    RemotePublicationGenerationError,
    RemoteSkillDistributionError,
    RemoteSkillLifecycleError,
    RemoteTargetAuthenticationError,
    RemoteTargetEnrollmentError,
    RemoteTargetStateError,
)
from powercontext.builtin.artifacts.skill.distribution import (
    RemoteSkillObservation as DomainRemoteSkillObservation,
)
from powercontext.builtin.artifacts.skill.distribution import (
    RemoteSkillReceipt as DomainRemoteSkillReceipt,
)
from powercontext.builtin.artifacts.skill.distribution import (
    RemoteSkillReceiptResult as DomainRemoteSkillReceiptResult,
)
from powercontext.builtin.artifacts.skill.distribution import (
    RemoteSkillReconcileResult as DomainRemoteSkillReconcileResult,
)
from powercontext.builtin.artifacts.skill.distribution import (
    RemoteSkillTargetStatus as DomainRemoteSkillTargetStatus,
)
from powercontext.builtin.artifacts.skill.distribution import (
    RemoteTargetCredential as DomainRemoteTargetCredential,
)
from powercontext.builtin.artifacts.skill.distribution import (
    RemoteTargetEnrollment as DomainRemoteTargetEnrollment,
)
from powercontext.builtin.artifacts.skill.publication import ManagedSkillPublicationStatus
from powercontext.builtin.artifacts.topic_memory import (
    PublishedTopicMemory,
    TopicMemoryBrowseCursor,
    TopicMemoryCurrentItem,
    TopicMemorySearchResult,
)
from powercontext.builtin.artifacts.topic_memory.processing import (
    TopicMemoryBlockConflictError,
    TopicMemoryBlockNotFoundError,
)
from powercontext.builtin.artifacts.topic_memory.processing import (
    TopicMemoryProcessingStatus as RuntimeTopicMemoryProcessingStatus,
)
from powercontext.builtin.artifacts.topic_memory.processing import (
    TopicMemoryRetryResult as RuntimeTopicMemoryRetryResult,
)
from powercontext.builtin.artifacts.topic_memory.processing import TopicMemoryWorkBlock as RuntimeTopicMemoryWorkBlock
from powercontext.builtin.authz import (
    AccessAction,
    AccessAuditContext,
    AccessAuditEvent,
    AccessBinding,
    AccessBindingNotFoundError,
    AccessBindingState,
    AccessConflictError,
    AccessControlError,
    AccessControlService,
    AccessDecision,
    AccessDeniedError,
    AccessIdentityRequiredError,
    AccessInvalidRequestError,
    AccessResourceType,
    AccessRole,
    AccessSubjectRef,
    AccessUnavailableError,
    AuditSearchRequest,
    AuthorizedResourceFilter,
    BindingSearchRequest,
    CreateBinding,
    GroupRef,
    MemoryEntrySelector,
    PrincipalRef,
    ReplaceBinding,
    ResourceRef,
    access_control_for_mode,
    bounded_idempotency_key,
)
from powercontext.builtin.authz._pat import current_pat, require_pat_scope
from powercontext.builtin.authz.dream import principal_identity
from powercontext.builtin.authz.models import (
    ROLE_ACTIONS,
    ROLE_CARDINALITIES,
    ROLE_RESOURCE_TYPES,
    ROLE_SUBJECT_TYPES,
    HandoffReceiptIdentity,
)
from powercontext.builtin.authz.owner_recovery import (
    flush_owner_writes,
    owner_recovery_available,
    owner_recovery_session,
    owner_write_access,
)
from powercontext.builtin.authz.profiles import (
    ARTIFACT_FAMILY_PROFILES,
    artifact_family_profile,
)
from powercontext.builtin.authz.service import _require_allowed
from powercontext.builtin.catalog_changes.models import CatalogChangeCandidate as RuntimeTagCandidate
from powercontext.builtin.code.application import CodeApplication
from powercontext.builtin.code.errors import CodeError
from powercontext.builtin.code.models import CodeQueryRequest as RuntimeCodeQueryRequest
from powercontext.builtin.dream.application import DreamApplication
from powercontext.builtin.dream.models import CreateDreamRunRequest as RuntimeCreateDreamRunRequest
from powercontext.builtin.dream.models import DreamError
from powercontext.builtin.dream.models import GetDreamRunRequest as RuntimeGetDreamRunRequest
from powercontext.builtin.dream.models import ListDreamRunsRequest as RuntimeListDreamRunsRequest
from powercontext.builtin.evidence.models import EvidenceResolutionError
from powercontext.builtin.handoff_report import (
    HandoffReportApplication,
    HandoffReportError,
    HandoffReportInconsistentError,
    HandoffReportTooLargeError,
)
from powercontext.builtin.inference.errors import (
    InferenceBudgetExceededError,
    InferencePrivacyError,
    InferenceTimeoutError,
    InferenceUnavailableError,
    InvalidInferenceOutputError,
)
from powercontext.builtin.persistence.agent_skill_targets import RemoteAgentSkillTarget
from powercontext.builtin.persistence.artifact_governance import (
    ArtifactGovernance,
    ArtifactLifecycleState,
    InvalidArtifactLifecycleError,
)
from powercontext.builtin.persistence.atomic_memory_identity import legacy_entry_artifact_id
from powercontext.builtin.persistence.atomic_memory_index import AtomicMemoryIndexError
from powercontext.builtin.persistence.errors import (
    PersistenceError,
    RepositoryNotFoundError,
    StoredPayloadConflictError,
)
from powercontext.builtin.persistence.skill_publications import SkillPublication
from powercontext.builtin.persistence.source_collection import SourceCollectionError
from powercontext.builtin.processing_status import ProcessingStatusApplication
from powercontext.builtin.publication import (
    ArtifactPublicationApplication,
    ArtifactPublicationConflictError,
    ArtifactPublicationUnsupportedError,
)
from powercontext.builtin.publication import (
    ArtifactPublicationRequest as DomainArtifactPublicationRequest,
)
from powercontext.builtin.records import (
    ArtifactAlreadyExistsError,
    ArtifactRevisionActor,
    ArtifactRevisionPreconditionError,
    BaseAccessError,
    BaseOperationNotSupportedError,
    BaseValueConflictError,
    BaseValueNotFoundError,
    CursorExpiredError,
    InvalidBaseAccessRequestError,
    InvalidCursorError,
)
from powercontext.builtin.records import (
    ArtifactCollectionItem as RuntimeArtifactCollectionItem,
)
from powercontext.builtin.records import (
    ArtifactCreated as RuntimeArtifactCreated,
)
from powercontext.builtin.records import (
    ArtifactRecord as RuntimeArtifactRecord,
)
from powercontext.builtin.records import (
    ArtifactRecordPage as RuntimeArtifactRecordPage,
)
from powercontext.builtin.records import (
    ArtifactRevisionPage as RuntimeArtifactRevisionPage,
)
from powercontext.builtin.records import (
    ArtifactWrite as RuntimeArtifactWrite,
)
from powercontext.builtin.records import (
    LogicalArtifactRecord as RuntimeLogicalArtifactRecord,
)
from powercontext.builtin.records import (
    SourceRecord as RuntimeSourceRecord,
)
from powercontext.builtin.records import (
    SourceRecordPage as RuntimeSourceRecordPage,
)
from powercontext.builtin.review import (
    ArtifactTargetConflictError,
    CandidateConflictError,
    CandidateNotFoundError,
    CandidateTerminalError,
    InvalidCandidateError,
)
from powercontext.builtin.review.generation import (
    GeneratedCandidateResult as RuntimeGeneratedCandidateResult,
)
from powercontext.builtin.review.generation import GenerationCapabilityUnavailableError
from powercontext.builtin.review.models import Candidate as RuntimeCandidate
from powercontext.builtin.runtime import (
    ActivateHandoff,
    CaptureSource,
    ExperienceCandidate,
    ExternalSkillList,
    ExternalSkillScanResult,
    Handoff,
    HandoffActivation,
    HandoffDraft,
    HandoffResolution,
    InvalidRuntimeRequestError,
    PreparedHandoff,
    PrepareHandoff,
    ReviewedCandidate,
    ReviewedCandidatePage,
    SkillCandidate,
    SourceReceipt,
    TopicMemoryFlushResult,
    TopicMemoryProcessingUnavailableError,
)
from powercontext.builtin.runtime import (
    ApproveCandidateRequest as RuntimeApproveCandidateRequest,
)
from powercontext.builtin.runtime import BootstrapContext as RuntimeBootstrapContext
from powercontext.builtin.runtime import BootstrapContextRequest as RuntimeBootstrapContextRequest
from powercontext.builtin.runtime import BootstrapDeliveryReceipt as RuntimeBootstrapDeliveryReceipt
from powercontext.builtin.runtime import (
    CaptureWorkingNote as RuntimeCaptureWorkingNote,
)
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
    PrepareContextRequest as RuntimePrepareContextRequest,
)
from powercontext.builtin.runtime import (
    PrepareContextResult as RuntimePrepareContextResult,
)
from powercontext.builtin.runtime import (
    PreparedContext as RuntimePreparedContext,
)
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
    StatisticsPeriod as RuntimeStatisticsPeriod,
)
from powercontext.builtin.runtime import (
    SubmitSourceObservation as RuntimeSubmitSourceObservation,
)
from powercontext.builtin.runtime.application import BuiltinRuntime, PromptApplication
from powercontext.builtin.runtime.context_check import (
    CHECK_CONTEXT_REQUEST,
    ContextCheckTooLargeError,
)
from powercontext.builtin.runtime.context_check import (
    CheckContextRequest as RuntimeCheckContextRequest,
)
from powercontext.builtin.runtime.context_check import (
    ContextCheckResult as RuntimeContextCheckResult,
)
from powercontext.builtin.runtime.models import BUILTIN_CONTEXT_FAMILIES, ContextPluginHit
from powercontext.builtin.runtime.skill_search import search_skill_library
from powercontext.builtin.scope import (
    ScopeApplication,
    ScopeBindingNotFoundError,
    ScopeBindingTargetMissingError,
    ScopeDraft,
    ScopeIdempotencyConflictError,
    ScopeMutation,
    ScopeNotFoundError,
    ScopeRelationshipError,
    ScopeVersionConflictError,
)
from powercontext.builtin.scope import (
    ScopeBindingKey as DomainScopeBindingKey,
)
from powercontext.builtin.scope import (
    ScopeDescriptor as DomainScopeDescriptor,
)
from powercontext.builtin.scope import (
    ScopeDiscovery as DomainScopeDiscovery,
)
from powercontext.builtin.scope import (
    ScopeExternalReference as DomainScopeExternalReference,
)
from powercontext.builtin.scope import (
    ScopeSelection as DomainScopeSelection,
)
from powercontext.builtin.scope.models import PLUGIN_SCOPE_REFERENCE_KIND
from powercontext.builtin.source_eligibility import SourceNotEligibleError
from powercontext.builtin.sources import (
    ObservedInvocation,
    ObservedOutcome,
    ObservedValidation,
    SkillUsageCapture,
)
from powercontext.builtin.tags import (
    ArtifactTagSet as RuntimeArtifactTagSet,
)
from powercontext.builtin.tags import (
    ArtifactTagTarget,
    TagPreconditionError,
    TagQuery,
    TagQueryPage,
    TagTarget,
)
from powercontext.builtin.tags import (
    TagFilter as RuntimeTagFilter,
)
from powercontext.builtin.work import (
    AcknowledgeHandoff as RuntimeAcknowledgeHandoff,
)
from powercontext.builtin.work import (
    CreateWorkContract as RuntimeCreateWorkContract,
)
from powercontext.builtin.work import (
    HandoffAcknowledgement as RuntimeHandoffAcknowledgement,
)
from powercontext.builtin.work import (
    HandoffCurrentWork as RuntimeHandoffCurrentWork,
)
from powercontext.builtin.work import PreparedWorkHandoff as RuntimePreparedWorkHandoff
from powercontext.builtin.work import RecordTaskOutcome as RuntimeRecordTaskOutcome
from powercontext.builtin.work import WorkSourceReceipt as RuntimeWorkSourceReceipt
from powercontext.errors import (
    ArtifactNotFoundError,
    InvalidConnectorRunError,
    InvalidSourceDefinitionError,
    InvalidSourceObservationError,
    InvalidSourceReferenceError,
    PowerContextError,
    RevisionConflictError,
    SourceConflictError,
    SourceDefinitionNotFoundError,
)
from powercontext.http import (
    AccessAction as TransportAccessAction,
)
from powercontext.http import (
    AccessArtifactIdentity as TransportAccessArtifactIdentity,
)
from powercontext.http import (
    AccessAuditEvent as TransportAccessAuditEvent,
)
from powercontext.http import (
    AccessAuditPage,
    AccessBindingPage,
    AccessCheckRequest,
    AccessCheckResponse,
    AccessMeResponse,
    AccessProviderCapabilities,
    AccessResourcePage,
    AccessRolePage,
    AcknowledgeHandoffRequest,
    ActivateHandoffRequest,
    ApplyAccessOwnershipRequest,
    ApproveCandidateRequest,
    ArtifactAccessResource,
    ArtifactCollectionItem,
    ArtifactCreated,
    ArtifactFamilyAccessCapability,
    ArtifactGovernanceRecord,
    ArtifactGovernanceResponse,
    ArtifactHandleBinding,
    ArtifactPage,
    ArtifactProcessingStatusResponse,
    ArtifactReadFamily,
    ArtifactReference,
    ArtifactRendering,
    ArtifactRestorationOperation,
    ArtifactRestorationResult,
    ArtifactRevision,
    ArtifactRevisionPage,
    BaseArtifactFamily,
    BindArtifactHandleRequest,
    BootstrapContext,
    BootstrapContextRequest,
    BootstrapDeliveryReceipt,
    Candidate,
    CandidateHistory,
    CandidatePage,
    CandidatePermissions,
    Capabilities,
    CaptureContentSourceRequest,
    CaptureContentSourceResponse,
    CaptureContentSourcesRequest,
    CaptureContentSourcesResponse,
    CaptureWorkingNoteRequest,
    CheckContextRequest,
    ClearScopeBindingRequest,
    ClearScopeBindingResponse,
    CodeQueryRequest,
    CodeQueryResponse,
    CommitConnectorCheckpointRequest,
    CommitHandoffRequest,
    CommittedHandoff,
    ConnectionAuthentication,
    ConnectionIdentity,
    ConnectorCheckpointState,
    ContextCheckResult,
    ContinueHandoffRequest,
    CreateAccessBindingRequest,
    CreateArtifactRequest,
    CreateBuiltinArtifactRequest,
    CreateDreamRunRequest,
    CreatePluginArtifactRequest,
    CreatePromptArtifactRequest,
    CreateRemoteSkillTargetRequest,
    CreateScopeRequest,
    CreateSourceRequest,
    CreateSubjectSourceRequest,
    CreateSubjectSourceResponse,
    CreateWorkContractRequest,
    DeploymentPromptAssignment,
    DownloadRemoteSkillPackageRequest,
    DreamRun,
    DreamRunPage,
    EnrollRemoteSkillTargetRequest,
    ErrorDetail,
    ErrorResponse,
    ExperienceArtifact,
    ExternalSkillResolution,
    FinalizeHandoffRequest,
    FlushMemoryRequest,
    FlushMemoryResponse,
    FlushProfileRequest,
    FlushProfileResponse,
    FlushTopicMemoryRequest,
    FlushTopicMemoryResponse,
    ForgetArtifactRequest,
    GeneratedCandidateResponse,
    GenerateExperienceRequest,
    GeneratePromptDemonstrationsRequest,
    GenerateSkillRequest,
    GetCandidateRequest,
    GetConnectorCheckpointRequest,
    GetExperienceRequest,
    GetHandoffReportRequest,
    GetMemoryCapacityRequest,
    GetMemoryEntryRequest,
    GetMemoryEntryResponse,
    GetSkillPackageRequest,
    GetSkillRequest,
    GetStatsRequest,
    GetTopicMemoryRequest,
    HandoffAcknowledgement,
    HandoffCurrentWorkRequest,
    HandoffReportResponse,
    HandoffSelection,
    HealthResponse,
    ImportExternalSkillRequest,
    ListAccessAuditRequest,
    ListAccessBindingsRequest,
    ListAccessResourcesRequest,
    ListAccessRolesRequest,
    ListArtifactRevisionsRequest,
    ListArtifactsRequest,
    ListCandidatesRequest,
    ListDreamRunsRequest,
    ListExternalSkillsRequest,
    ListExternalSkillsResponse,
    ListManagedSkillsRequest,
    ListManagedSkillsResponse,
    ListMemoryChangesRequest,
    ListMemoryChangesResponse,
    ListMemoryEntriesRequest,
    ListMemoryEntriesResponse,
    ListPluginScopesRequest,
    ListRemoteSkillTargetsRequest,
    ListRemoteSkillTargetsResponse,
    ListScopesRequest,
    ListSourcesRequest,
    MemoryCapacity,
    MemoryEntryAccessSelector,
    MemoryMutationResponse,
    MergeArtifactsRequest,
    PlanAccessOwnershipRequest,
    PluginOpenApiDocument,
    PluginPage,
    PluginScopePage,
    PluginState,
    PrepareContextRequest,
    PrepareContextResult,
    PreparedContext,
    PreparedWorkHandoff,
    PrepareHandoffHintRequest,
    PrepareHandoffRequest,
    ProfilePolicyResponse,
    PromptConfiguration,
    PromptDemonstrationResult,
    PromptKey,
    ProposeExperienceRequest,
    ProposeSkillPackageRequest,
    ProposeSkillRequest,
    PublishArtifactRequest,
    PublishRemoteSkillRequest,
    PutProfilePolicyRequest,
    ReadinessResponse,
    ReadinessStatus,
    ReconcileRemoteSkillsRequest,
    ReconcileRemoteSkillsResponse,
    RecordBootstrapDeliveryRequest,
    RecordRemoteSkillReceiptRequest,
    RecordSkillUsageRequest,
    RecordTaskOutcomeRequest,
    RegisterSourceDefinitionRequest,
    RejectCandidateRequest,
    RememberMemoryRequest,
    RemoteSkillAction,
    RemoteSkillPublication,
    RemoteSkillReceiptResponse,
    RemoteSkillTarget,
    RemoteSkillTargetCredential,
    RemoteSkillTargetEnrollment,
    RemoteSkillTargetStatus,
    RenameRemoteSkillTargetRequest,
    ReplaceAccessBindingRequest,
    ReplaceArtifactRequest,
    ReplacePluginArtifactRequest,
    ResolveExternalSkillRequest,
    ResolveScopeBindingRequest,
    ResolveScopeSelectionRequest,
    RestoreArtifactRequest,
    RetireMemoryEntryRequest,
    ReviseCandidateRequest,
    ReviseMemoryEntryRequest,
    RevokeAccessBindingRequest,
    RevokeRemoteSkillTargetRequest,
    ScanExternalSkillsRequest,
    ScanExternalSkillsResponse,
    ScopeAccessResource,
    ScopeBinding,
    ScopeBindingKey,
    ScopeDescriptor,
    ScopedStats,
    ScopePage,
    ScopeQueryField,
    ScopeSelection,
    SearchArtifactsRequest,
    SearchArtifactsResponse,
    SearchMemoryRequest,
    SearchMemoryResponse,
    SearchTopicMemoryRequest,
    SearchTopicMemoryResponse,
    ServerAccessResource,
    ServerInfo,
    SetDefaultScopeRequest,
    SetDeploymentPromptAssignment,
    SetScopeBindingRequest,
    SkillArtifact,
    SkillGovernance,
    SkillPackageDownload,
    SkillPackageFile,
    SkillPackageManifest,
    SourceDefinitionManifest,
    SourceLimits,
    SourceObservationReceipt,
    SourcePage,
    SourceRecord,
    SourceRunnerPage,
    SourceRunnerRegisterRequest,
    SourceRunnerRegistration,
    SourceRunnerSyncRequest,
    SourceRunnerSyncResult,
    SourceRunnerUpdateRequest,
    SourceTarget,
    SourceTargetCreateRequest,
    SourceTargetPage,
    SourceTargetTransferRequest,
    SourceTargetUpdateRequest,
    SourceType,
    SubmitSourceObservationRequest,
    TopicMemoryArtifact,
    UnpublishRemoteSkillRequest,
    UpdateScopeRequest,
    UpdateSkillLifecycleRequest,
    WorkSourceReceipt,
)
from powercontext.http import (
    AccessBinding as TransportAccessBinding,
)
from powercontext.http import (
    AccessBindingReplacement as TransportAccessBindingReplacement,
)
from powercontext.http import (
    AccessBindingState as TransportAccessBindingState,
)
from powercontext.http import (
    AccessDecision as TransportAccessDecision,
)
from powercontext.http import (
    AccessGroup as TransportAccessGroup,
)
from powercontext.http import (
    AccessPrincipal as TransportAccessPrincipal,
)
from powercontext.http import (
    AccessResource as TransportAccessResource,
)
from powercontext.http import (
    AccessResourceType as TransportAccessResourceType,
)
from powercontext.http import (
    AccessRole as TransportAccessRole,
)
from powercontext.http import (
    AccessRoleCardinality as TransportAccessRoleCardinality,
)
from powercontext.http import (
    AccessRoleDescriptor as TransportAccessRoleDescriptor,
)
from powercontext.http import (
    AccessSubject as TransportAccessSubject,
)
from powercontext.http import (
    ArtifactLifecycleState as TransportArtifactLifecycleState,
)
from powercontext.http import (
    ArtifactPublication as TransportArtifactPublication,
)
from powercontext.http import (
    AssignableSubjectType as TransportAssignableSubjectType,
)
from powercontext.http import (
    HandoffActivation as TransportHandoffActivation,
)
from powercontext.http import HandoffContent as TransportHandoffContent
from powercontext.http import (
    HandoffDraft as TransportHandoffDraft,
)
from powercontext.http import (
    HandoffReceiptIdentity as TransportHandoffReceiptIdentity,
)
from powercontext.http import (
    HandoffResolution as TransportHandoffResolution,
)
from powercontext.http import (
    PreparedHandoff as TransportPreparedHandoff,
)
from powercontext.http._generated.models import (
    AccessControlMode as TransportAccessControlMode,
)
from powercontext.http._generated.models import (
    AccessOwnershipApplyResult,
    AccessOwnershipPlan,
    AccessOwnershipScopePlan,
    ArtifactTagPage,
    ArtifactTagSet,
    BackgroundPermissionGap,
    GetTopicMemoryProcessingBlockRequest,
    OwnershipGapItem,
    QueryArtifactTagsRequest,
    ReplaceArtifactTagsRequest,
    RetryTopicMemoryProcessingRequest,
    RetryTopicMemoryProcessingResponse,
    TagMatch,
    TagTargetType,
    TopicMemoryProcessingBlock,
    TopicMemoryProcessingStatus,
    TopicMemoryProcessingStatusRequest,
)
from powercontext.http._generated.models import Allowed as TransportOwnershipAllowed
from powercontext.http._generated.models import (
    ArtifactFamily as TransportArtifactFamily,
)
from powercontext.http._generated.models import OwnershipGapKind as TransportOwnershipGapKind
from powercontext.http._generated.models import ScopeId1 as TransportScopeId
from powercontext.http._generated.models import (
    ShareUnit as TransportShareUnit,
)
from powercontext.http._generated.models import Type6 as TransportMemoryEntrySelectorType
from powercontext.http._generated.operations import (
    ACKNOWLEDGE_HANDOFF,
    ACTIVATE_HANDOFF,
    API_DESCRIPTION,
    API_TITLE,
    API_VERSION,
    APPLY_ACCESS_OWNERSHIP,
    APPROVE_CANDIDATE,
    BIND_ARTIFACT_HANDLE,
    CAPTURE_CONTENT_SOURCE,
    CAPTURE_CONTENT_SOURCES,
    CAPTURE_WORKING_NOTE,
    CHECK_ACCESS,
    CHECK_CONTEXT,
    CLEAR_SCOPE_BINDING,
    COMMIT_CONNECTOR_CHECKPOINT,
    COMMIT_HANDOFF,
    CONTINUE_HANDOFF,
    CREATE_ACCESS_BINDING,
    CREATE_ARTIFACT,
    CREATE_DREAM_RUN,
    CREATE_REMOTE_SKILL_TARGET,
    CREATE_SCOPE,
    CREATE_SOURCE,
    CREATE_SUBJECT_SOURCE,
    CREATE_WORK_CONTRACT,
    DELETE_SOURCE_RUNNER,
    DOWNLOAD_REMOTE_SKILL_PACKAGE,
    DOWNLOAD_SKILL_PACKAGE,
    ENROLL_REMOTE_SKILL_TARGET,
    FINALIZE_HANDOFF,
    FLUSH_MEMORY,
    FLUSH_PROFILE,
    FLUSH_TOPIC_MEMORY,
    FORGET_ARTIFACT,
    GENERATE_EXPERIENCE,
    GENERATE_PROMPT_DEMONSTRATIONS,
    GENERATE_SKILL,
    GET_ACCESS_PRINCIPAL,
    GET_ARTIFACT,
    GET_ARTIFACT_GOVERNANCE,
    GET_ARTIFACT_PROCESSING_STATUS,
    GET_ARTIFACT_RENDERING,
    GET_ARTIFACT_REVISION,
    GET_ARTIFACT_TAGS,
    GET_CANDIDATE,
    GET_CANDIDATE_HISTORY,
    GET_CAPABILITIES,
    GET_CONNECTION_IDENTITY,
    GET_CONNECTOR_CHECKPOINT,
    GET_DEFAULT_SCOPE,
    GET_DEPLOYMENT_PROMPT_ASSIGNMENT,
    GET_DREAM_RUN,
    GET_EXPERIENCE,
    GET_HANDOFF_REPORT,
    GET_LIVENESS,
    GET_MEMORY_CAPACITY,
    GET_MEMORY_ENTRY,
    GET_MEMORY_ENTRY_TAGS,
    GET_PLUGIN,
    GET_PLUGIN_OPENAPI,
    GET_PROFILE_POLICY,
    GET_PROMPT_CONFIGURATION,
    GET_READINESS,
    GET_SCOPE,
    GET_SERVER_INFO,
    GET_SKILL,
    GET_SKILL_PACKAGE_MANIFEST,
    GET_SOURCE,
    GET_SOURCE_LIMITS,
    GET_STATS,
    GET_TOPIC_MEMORY,
    GET_TOPIC_MEMORY_PROCESSING_BLOCK,
    GET_TOPIC_MEMORY_PROCESSING_STATUS,
    HANDOFF_CURRENT_WORK,
    IMPORT_EXTERNAL_SKILL,
    LIST_ACCESS_AUDIT,
    LIST_ACCESS_BINDINGS,
    LIST_ACCESS_RESOURCES,
    LIST_ACCESS_ROLES,
    LIST_ARTIFACT_REVISIONS,
    LIST_ARTIFACTS,
    LIST_CANDIDATES,
    LIST_DREAM_RUNS,
    LIST_EXTERNAL_SKILLS,
    LIST_MANAGED_SKILLS,
    LIST_MEMORY_CHANGES,
    LIST_MEMORY_ENTRIES,
    LIST_PLUGIN_SCOPES,
    LIST_PLUGINS,
    LIST_REMOTE_SKILL_TARGETS,
    LIST_SCOPES,
    LIST_SOURCES,
    MERGE_ARTIFACTS,
    OPENAPI_VERSION,
    PC_SOURCE_ADD,
    PC_SOURCE_RUNNERS,
    PC_SOURCE_STATUS,
    PC_SOURCE_TARGET_DELETE,
    PC_SOURCE_TARGET_SET_ENABLED,
    PC_SOURCE_TARGET_TRANSFER,
    PLAN_ACCESS_OWNERSHIP,
    PREPARE_BOOTSTRAP_CONTEXT,
    PREPARE_CONTEXT,
    PREPARE_HANDOFF,
    PREPARE_HANDOFF_HINT,
    PROPOSE_EXPERIENCE,
    PROPOSE_SKILL,
    PROPOSE_SKILL_PACKAGE,
    PUBLISH_ARTIFACT,
    PUBLISH_REMOTE_SKILL,
    PUT_PROFILE_POLICY,
    QUERY_ARTIFACT_TAGS,
    QUERY_CODE,
    RECONCILE_REMOTE_SKILLS,
    RECORD_BOOTSTRAP_DELIVERY,
    RECORD_REMOTE_SKILL_RECEIPT,
    RECORD_SKILL_USAGE,
    RECORD_TASK_OUTCOME,
    REGISTER_SOURCE_DEFINITION,
    REGISTER_SOURCE_RUNNER,
    REJECT_CANDIDATE,
    REMEMBER_MEMORY,
    RENAME_REMOTE_SKILL_TARGET,
    REPLACE_ACCESS_BINDING,
    REPLACE_ARTIFACT,
    REPLACE_ARTIFACT_TAGS,
    REPLACE_MEMORY_ENTRY_TAGS,
    RESOLVE_ARTIFACT_HANDLE,
    RESOLVE_EXTERNAL_SKILL,
    RESOLVE_SCOPE_BINDING,
    RESOLVE_SCOPE_SELECTION,
    RESTORE_ARTIFACT,
    RETIRE_MEMORY_ENTRY,
    RETRY_TOPIC_MEMORY_PROCESSING,
    REVISE_CANDIDATE,
    REVISE_MEMORY_ENTRY,
    REVOKE_ACCESS_BINDING,
    REVOKE_REMOTE_SKILL_TARGET,
    SCAN_EXTERNAL_SKILLS,
    SEARCH_ARTIFACTS,
    SEARCH_MEMORY,
    SEARCH_TOPIC_MEMORY,
    SET_DEFAULT_SCOPE,
    SET_DEPLOYMENT_PROMPT_ASSIGNMENT,
    SET_SCOPE_BINDING,
    SUBMIT_SOURCE_OBSERVATION,
    SYNC_SOURCE_RUNNER,
    UNPUBLISH_REMOTE_SKILL,
    UPDATE_SCOPE,
    UPDATE_SKILL_LIFECYCLE,
    UPDATE_SOURCE_RUNNER,
    AccessRequirement,
    Operation,
)
from powercontext.http._generated.schema import OPENAPI_SCHEMA
from powercontext.limits import (
    MAX_QUERY_TAG_LABELS_CEILING,
    MAX_SOURCE_CONTENT_CHARS,
    MAX_SOURCE_CONTENT_CHARS_CEILING,
    TagLimits,
)
from powercontext.server import mapping
from powercontext.server.account_passwords import AuthenticationRateLimit
from powercontext.server.artifact_read_observation import observe_artifact_read
from powercontext.server.atomic_memory import add_atomic_memory_routes
from powercontext.server.atomic_memory import record_response as atomic_record_response
from powercontext.server.authentication import AuthenticationProvider
from powercontext.server.context import (
    access_audit_context as _access_audit_context,
)
from powercontext.server.context import (
    current_authentication,
    current_principal,
    current_request_id,
)
from powercontext.server.context import (
    require_principal as _require_principal,
)
from powercontext.server.dream_access import DreamAccess
from powercontext.server.dream_compatibility import (
    LEGACY_DREAM_OPERATIONS,
    DreamContractMiddleware,
    require_extended_dream,
)
from powercontext.server.metrics import HttpMetricsMiddleware, HttpResponseMetricsMiddleware, http_operations
from powercontext.server.organization.accounts import OrganizationDirectoryUnavailableError
from powercontext.server.organization.application import OrganizationError
from powercontext.server.organization.routes import ROUTES as ORGANIZATION_ROUTES
from powercontext.server.organization.routes import VALIDATION_OPERATIONS as ORGANIZATION_VALIDATION_OPERATIONS
from powercontext.server.ownership import (
    ArtifactOwnershipGap,
    CandidateOwnershipGap,
    apply_ownership_migration,
    plan_ownership_migration,
)
from powercontext.server.plugins import PluginManager
from powercontext.server.processing_status import ProcessingStatusCacheControl, processing_status_response
from powercontext.server.request_id import REQUEST_ID_HEADER, HttpRequestIdMiddleware
from powercontext.server.retrieval_observation import observe_retrieval
from powercontext.server.routing import EncodedPathAPIRoute
from powercontext.server.tracing import request_id_from_span
from powercontext.sources import ConnectorBinding as RuntimeConnectorBinding
from powercontext.sources import SourceDefinitionManifest as RuntimeSourceDefinitionManifest
from powercontext.sources import SourceRef

if TYPE_CHECKING:
    from starlette.datastructures import State

    from powercontext.server.metrics import ServerMetrics
    from powercontext.server.tracing import ServerTracing

_SCALAR_JS_URL = "https://cdn.jsdelivr.net/npm/@scalar/api-reference@1.66.1"
_SECURITY_PROVIDER_READINESS_TIMEOUT_SECONDS = 5
REPORT_SELECTION_DIGEST_HEADER = "X-PowerContext-Selection-Digest"
REPORT_DIGEST_HEADER = "X-PowerContext-Report-Digest"
MAX_HANDOFF_REPORT_BYTES = 10 * 1024 * 1024
logger = logging.getLogger(__name__)

CapabilityProvider = Callable[[], Capabilities]
ReadinessProbe = Callable[[], Awaitable[ReadinessResponse]]
_RequestT = TypeVar("_RequestT")
_ResponseT = TypeVar("_ResponseT")
_ScopePathId = Annotated[str, PathParameter(min_length=1, max_length=256, pattern=r".*\S.*")]


class _ScopedSourceApplication(Protocol):
    async def capture(self, value: CaptureSource, /) -> SourceReceipt: ...

    async def capture_many(self, values: Sequence[CaptureSource], /) -> tuple[SourceReceipt, ...]: ...

    async def capture_working_note(self, value: RuntimeCaptureWorkingNote, /) -> SourceReceipt: ...


class _SourceApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedSourceApplication: ...


class _ScopedRecordApplication(Protocol):
    async def list_artifact_revisions(
        self, family: str, artifact_id: str, /, *, limit: int, cursor: str | None
    ) -> RuntimeArtifactRevisionPage: ...

    async def get_tags(self, target: TagTarget) -> RuntimeArtifactTagSet: ...

    async def replace_tags(
        self, target: TagTarget, tags: tuple[str, ...], *, expected_etag: str, execution_context=None
    ) -> RuntimeArtifactTagSet: ...

    async def query_tags(self, query: TagQuery, *, caller: str = "runtime") -> TagQueryPage: ...

    async def create_source(
        self,
        source_type: str,
        content: JsonValue,
        /,
    ) -> RuntimeSourceRecord: ...

    async def get_source(self, source_type: str, source_id: str, /) -> RuntimeSourceRecord: ...

    async def list_sources(
        self,
        *,
        limit: int,
        cursor: str | None,
        caller: str = "runtime",
    ) -> RuntimeSourceRecordPage: ...

    async def create_artifact(
        self,
        family: str,
        write: RuntimeArtifactWrite,
        /,
    ) -> RuntimeArtifactCreated: ...

    async def bind_artifact_handle(self, handle: StableHandle, target: ArtifactRef, /) -> ArtifactRef: ...

    async def resolve_artifact_handle(self, handle: StableHandle, /) -> ArtifactRef: ...

    async def get_artifact(
        self, family: str, artifact_id: str, /, *, execution_context: Any = None
    ) -> RuntimeArtifactRecord: ...

    async def get_artifact_revision(
        self,
        family: str,
        artifact_id: str,
        revision: int,
        /,
        *,
        execution_context: Any = None,
    ) -> RuntimeArtifactRecord: ...

    async def logical_artifacts(self) -> tuple[RuntimeLogicalArtifactRecord, ...]: ...

    async def query_artifacts(
        self,
        family: str,
        /,
        *,
        limit: int,
        cursor: str | None,
        tag_filter: RuntimeTagFilter | None = None,
    ) -> RuntimeArtifactRecordPage: ...

    async def replace_artifact(
        self,
        family: str,
        artifact_id: str,
        expected_etag: str,
        write: RuntimeArtifactWrite,
        /,
        *,
        actor_type: str | None = None,
        actor_id: str | None = None,
    ) -> RuntimeArtifactRecord: ...


class _RecordApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedRecordApplication: ...


class _RemoteIngestionApplication(Protocol):
    async def register(self, manifest: RuntimeSourceDefinitionManifest, /) -> RuntimeSourceDefinitionManifest: ...

    async def checkpoint(self, binding: RuntimeConnectorBinding, /) -> RuntimeConnectorCheckpointState: ...

    async def submit(self, request: RuntimeSubmitSourceObservation, /) -> SourceReceipt: ...

    async def commit(self, request: RuntimeCommitConnectorCheckpoint, /) -> RuntimeConnectorCheckpointState: ...


class _ScopedContextApplication(Protocol):
    async def prepare(
        self,
        request: RuntimePrepareContextRequest,
        /,
        *,
        authorize_scopes: Callable[[tuple[str, ...]], Awaitable[None]] | None = None,
        atomic_context=None,
        binding_identity: str = "local",
        diagnostic_sink: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> RuntimePrepareContextResult: ...

    async def check(
        self,
        request: RuntimeCheckContextRequest,
        /,
        *,
        authorize_scopes: Callable[[tuple[str, ...]], Awaitable[None]] | None = None,
        atomic_context=None,
        binding_identity: str = "local",
        resolve_target: bool = False,
    ) -> RuntimeContextCheckResult: ...


class _ContextApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedContextApplication: ...


class _ScopedBootstrapApplication(Protocol):
    async def prepare(
        self,
        request: RuntimeBootstrapContextRequest,
        /,
        *,
        authorize_scopes: Callable[[tuple[str, ...]], Awaitable[None]] | None = None,
    ) -> RuntimeBootstrapContext: ...

    async def record_delivery(
        self,
        request: RuntimeRecordBootstrapDeliveryRequest,
        /,
    ) -> RuntimeBootstrapDeliveryReceipt: ...


class _BootstrapApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedBootstrapApplication: ...


class _ScopedExperienceApplication(Protocol):
    async def propose(self, request: RuntimeProposeExperienceRequest, /) -> ExperienceCandidate: ...

    async def generate(self, request: RuntimeGenerateExperienceRequest, /) -> RuntimeGeneratedCandidateResult: ...

    async def get(self, request: RuntimeGetExperienceRequest, /) -> Experience: ...


class _ExperienceApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedExperienceApplication: ...


class _ScopedSkillApplication(Protocol):
    async def propose(self, request: RuntimeProposeSkillRequest, /) -> SkillCandidate: ...

    async def generate(self, request: RuntimeGenerateSkillRequest, /) -> RuntimeGeneratedCandidateResult: ...

    async def get(self, request: RuntimeGetSkillRequest, /) -> Skill: ...

    async def search(self, query: str, limit: int, /) -> tuple[SkillSearchHit, ...]: ...

    async def list(
        self, *, include_deprecated: bool = False, limit: int = 100
    ) -> tuple[tuple[Skill, ArtifactGovernance], ...]: ...

    async def package(self, artifact: ArtifactRef, /) -> SkillPackageSnapshot: ...

    async def package_snapshot(self, package: SkillPackageRef, /) -> SkillPackageSnapshot: ...

    async def upload_package(
        self,
        archive_bytes: bytes,
        reason: str | None,
        target: ArtifactRef | None,
        /,
    ) -> SkillCandidate: ...

    async def record_usage(self, observation: SkillUsageCapture, /) -> SourceReceipt: ...

    async def governance(self, artifact_id: str, /) -> ArtifactGovernance: ...

    async def update_lifecycle(
        self,
        artifact_id: str,
        expected_generation: int,
        lifecycle_state: ArtifactLifecycleState,
        replacement_artifact_id: str | None,
        /,
    ) -> ArtifactGovernance: ...

    async def inspect_publication(
        self, artifact: ArtifactRef, target: AgentSkillTarget, /
    ) -> ManagedSkillPublicationStatus: ...

    async def publish(
        self,
        artifact: ArtifactRef,
        target: AgentSkillTarget,
        /,
        *,
        allow_deprecated: bool = False,
    ) -> ManagedSkillPublicationStatus: ...

    async def unpublish(self, artifact: ArtifactRef, target: AgentSkillTarget, /) -> ManagedSkillPublicationStatus: ...


class _SkillApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedSkillApplication: ...


class _RemoteSkillApplication(Protocol):
    async def authenticate_target(self, credential: str, /) -> None: ...

    async def list_targets(
        self,
        scope_id: str,
        /,
        *,
        target_id: str | None = None,
        limit: int = 100,
    ) -> tuple[DomainRemoteSkillTargetStatus, ...]: ...

    async def create_target(
        self,
        scope_id: str,
        agent_kind: AgentKind,
        display_name: str,
        /,
    ) -> DomainRemoteTargetEnrollment: ...

    async def enroll(
        self,
        enrollment_code: str,
        installation_id: str,
        receiver_version: str,
        environment_fingerprint: str | None,
        machine_hostname: str | None,
        workspace_name: str | None,
        /,
    ) -> DomainRemoteTargetCredential: ...

    async def rename_target(
        self,
        scope_id: str,
        target_id: str,
        expected_generation: int,
        display_name: str,
        /,
    ) -> RemoteAgentSkillTarget: ...

    async def revoke_target(
        self, scope_id: str, target_id: str, expected_generation: int, /
    ) -> RemoteAgentSkillTarget: ...

    async def publish(
        self,
        scope_id: str,
        target_id: str,
        artifact: ArtifactRef,
        expected_generation: int | None,
        /,
        *,
        allow_deprecated: bool = False,
    ) -> SkillPublication: ...

    async def unpublish(
        self, scope_id: str, target_id: str, artifact_id: str, expected_generation: int, /
    ) -> SkillPublication: ...

    async def reconcile(
        self,
        credential: str,
        observations: tuple[DomainRemoteSkillObservation, ...],
        receiver_version: str,
        environment_fingerprint: str | None,
        /,
    ) -> DomainRemoteSkillReconcileResult: ...

    async def download(
        self,
        credential: str,
        generation: int,
        artifact: ArtifactRef,
        package: SkillPackageRef,
        /,
    ) -> SkillPackageSnapshot: ...

    async def receipt(
        self, credential: str, receipt: DomainRemoteSkillReceipt, /
    ) -> DomainRemoteSkillReceiptResult: ...


class _ScopedExternalSkillApplication(Protocol):
    async def scan(self) -> ExternalSkillScanResult: ...

    async def list(self, request: RuntimeListExternalSkillsRequest, /) -> ExternalSkillList: ...

    async def resolve(self, request: RuntimeResolveExternalSkillRequest, /) -> RuntimeExternalSkillResolution: ...

    async def import_managed(
        self, request: RuntimeImportExternalSkillRequest, /
    ) -> RuntimeGeneratedCandidateResult: ...


class _ExternalSkillApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedExternalSkillApplication: ...


class _ScopedReviewApplication(Protocol):
    async def history(self, request: RuntimeGetCandidateRequest, /) -> tuple[ReviewedCandidate, ...]: ...

    async def list(self, request: RuntimeListCandidatesRequest, /) -> ReviewedCandidatePage: ...

    async def get(self, request: RuntimeGetCandidateRequest, /) -> ReviewedCandidate: ...

    async def approve(self, request: RuntimeApproveCandidateRequest, /) -> ReviewedCandidate: ...

    async def reject(self, request: RuntimeRejectCandidateRequest, /) -> ReviewedCandidate: ...

    async def revise(self, request: RuntimeReviseCandidateRequest, /) -> ReviewedCandidate: ...


class _ReviewApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedReviewApplication: ...


class _ScopedHandoffApplication(Protocol):
    async def activate(self, request: ActivateHandoff, /) -> HandoffActivation: ...

    async def prepare(self, request: PrepareHandoff, /) -> HandoffDraft: ...

    async def finalize(self, draft: HandoffDraft, /) -> PreparedHandoff: ...

    async def commit(self, prepared: PreparedHandoff, /) -> Handoff: ...

    async def hint(self, request: PrepareHandoffHint, /) -> RuntimePreparedContext: ...

    async def continue_from(
        self,
        handoff: PreparedHandoff | ArtifactRef,
        /,
        *,
        evidence_authorizer: Callable[[HandoffCitation], Awaitable[bool]] | None = None,
    ) -> HandoffResolution: ...

    async def continue_latest(
        self,
        *,
        evidence_authorizer: Callable[[HandoffCitation], Awaitable[bool]] | None = None,
    ) -> HandoffResolution: ...

    async def revision(self, reference: ArtifactRef, /) -> Handoff: ...

    async def revisions(self) -> tuple[Handoff, ...]: ...


class _HandoffApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedHandoffApplication: ...


class _ScopedWorkApplication(Protocol):
    async def create_contract(self, request: RuntimeCreateWorkContract, /) -> RuntimeWorkSourceReceipt: ...

    async def handoff_current(self, request: RuntimeHandoffCurrentWork, /) -> RuntimePreparedWorkHandoff: ...

    async def acknowledge(self, request: RuntimeAcknowledgeHandoff, /) -> RuntimeHandoffAcknowledgement: ...

    async def record_outcome(self, request: RuntimeRecordTaskOutcome, /) -> RuntimeWorkSourceReceipt: ...


class _WorkApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedWorkApplication: ...


class _ScopedTopicMemoryApplication(Protocol):
    async def processing_status(self) -> RuntimeTopicMemoryProcessingStatus: ...

    async def get_block(self, block_id: str) -> RuntimeTopicMemoryWorkBlock: ...

    async def retry(self, block_id: str) -> RuntimeTopicMemoryRetryResult: ...

    async def search(
        self,
        request: RuntimeSearchTopicMemoryRequest,
        /,
        *,
        execution_context: ArtifactSearchExecutionContext | None = None,
    ) -> TopicMemorySearchResult: ...

    async def get(self, request: RuntimeGetTopicMemoryRequest, /) -> PublishedTopicMemory: ...

    async def browse(
        self,
        *,
        limit: int,
        after: TopicMemoryBrowseCursor | None = None,
    ) -> tuple[TopicMemoryCurrentItem, ...]: ...

    async def flush(self) -> TopicMemoryFlushResult: ...


class _TopicMemoryApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedTopicMemoryApplication: ...


class _ScopedStatisticsApplication(Protocol):
    async def overview(
        self, *, period: RuntimeStatisticsPeriod, include_processing: bool = False
    ) -> RuntimeStatistics: ...


class _StatisticsApplication(Protocol):
    def for_scope(self, scope_id: str, /) -> _ScopedStatisticsApplication: ...

    async def overview(
        self,
        selection: DomainScopeSelection,
        *,
        period: RuntimeStatisticsPeriod,
        include_processing: bool = False,
        filter_scopes: Callable[[Sequence[DomainScopeDescriptor]], Awaitable[Sequence[DomainScopeDescriptor]]]
        | None = None,
    ) -> RuntimeStatistics: ...


class ServerApplication(Protocol):
    atomic_memory: Any
    prompts: PromptApplication
    profiles: Any
    subject_sources: Any

    catalog_changes: Any
    dream: DreamApplication
    scopes: ScopeApplication | None
    publications: ArtifactPublicationApplication | None
    sources: _SourceApplication
    records: _RecordApplication
    ingestion: _RemoteIngestionApplication
    code: CodeApplication
    context: _ContextApplication
    bootstrap: _BootstrapApplication
    experience: _ExperienceApplication
    external_skills: _ExternalSkillApplication
    handoff: _HandoffApplication
    work: _WorkApplication
    topic_memory: _TopicMemoryApplication
    review: _ReviewApplication
    skill: _SkillApplication
    remote_skills: _RemoteSkillApplication
    statistics: _StatisticsApplication
    handoff_report: HandoffReportApplication | None


class _RuntimeNotReadyError(RuntimeError):
    """Raised when an application operation is called without a Runtime binding."""


class _PreconditionRequiredError(RuntimeError):
    """Raised when an Artifact mutation omits If-Match."""


class _ServerApp(FastAPI):
    @override
    def build_middleware_stack(self) -> ASGIApp:
        stack = super().build_middleware_stack()
        for middleware in self.user_middleware:
            if middleware.cls is HttpMetricsMiddleware:
                # ServerErrorMiddleware sends unhandled-error responses outside user middleware.
                stack = HttpResponseMetricsMiddleware(
                    stack,
                    metrics=middleware.kwargs["metrics"],
                    operations=http_operations(self.routes),
                    skip_paths=middleware.kwargs.get("skip_paths", ()),
                )
                break
        return ProcessingStatusCacheControl(stack)


def create_app(
    *,
    application: ServerApplication | None = None,
    infrastructure_only: bool = False,
    capability_provider: CapabilityProvider | None = None,
    readiness_probe: ReadinessProbe | None = None,
    lifespan: Lifespan[FastAPI] | None = None,
    middleware: Sequence[Middleware] = (),
    metrics: ServerMetrics | None = None,
    tracing: ServerTracing | None = None,
    handoff_report_enabled: bool = False,
    access_control: AccessControlService | None = None,
    access_mode: Literal["disabled", "enforced"] | None = None,
    authentication_provider: AuthenticationProvider | None = None,
    allow_insecure_remote_http: bool = False,
    tag_limits: TagLimits | None = None,
) -> FastAPI:
    """Build the HTTP adapter around an optional Runtime application binding."""

    app = _ServerApp(
        title=API_TITLE,
        version=API_VERSION,
        description=API_DESCRIPTION,
        openapi_url=None if infrastructure_only else "/openapi.json",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
        middleware=list(middleware),
    )
    app.openapi_version = OPENAPI_VERSION
    app.state.plugin_manager = None
    app.state.plugin_api_max_body_bytes = 32 * 1024 * 1024
    app.state.source_content_max_chars = MAX_SOURCE_CONTENT_CHARS
    app.state.tag_limits = tag_limits or TagLimits()
    app.state.application = application
    app.state.capability_provider = capability_provider
    app.state.readiness_probe = readiness_probe
    app.state.builtin_readiness_probe = None
    app.state.access_control = access_control
    app.state.authentication_provider = authentication_provider
    app.state.owner_recovery = None
    app.state.organization = None
    app.state.organization_access_guard = None
    app.state.access_mode = (
        ("disabled" if access_control is None else access_control.mode) if access_mode is None else access_mode
    )
    _bind_evidence_access(application, app.state.access_control, app.state.access_mode)
    app.state.metrics = metrics
    app.state.tracing = tracing
    app.state.allow_insecure_remote_http = allow_insecure_remote_http
    app.state.capabilities = Capabilities(
        source_types=[],
        artifact_families=[],
        memory_extraction=False,
        experience_generation=False,
        managed_skill_generation=False,
        external_skill_registry=False,
        handoff_generation=False,
        search_modes=[],
        context_versions=[],
    )
    app.state.server_info = None

    app.add_middleware(DreamContractMiddleware)
    app.add_middleware(HttpRequestIdMiddleware, reuse_bound_request_id=True)

    @app.exception_handler(RequestValidationError)
    @app.exception_handler(PydanticValidationError)
    async def invalid_request(
        request: Request,
        error: RequestValidationError | PydanticValidationError,
    ) -> JSONResponse:
        # Discriminator messages and unknown-field locations can contain raw
        # model data. This boundary returns no caller-controlled validation text.
        errors = (
            [{"type": "context_check_invalid", "loc": ["body"], "msg": "Invalid context check request."}]
            if request.url.path == CHECK_CONTEXT.path
            else [
                {"type": "registration_invalid", "loc": ["body"], "msg": "Invalid organization registration request."}
            ]
            if request.url.path == "/v1/org-registration"
            else [{"type": "credential_invalid", "loc": ["body"], "msg": "Invalid credential request."}]
            if request.url.path.startswith(("/v1/auth/", "/v1/my/tokens", "/v1/my/sessions", "/v1/admin/accounts/"))
            else _validation_error_details(error)
        )
        scoped_resource_syntax_error = request.url.path.startswith("/v1/scopes/") and any(
            isinstance(item, dict)
            and isinstance(item.get("loc"), (list, tuple))
            and item["loc"]
            and item["loc"][0] == "query"
            for item in errors
        )
        operation_id = getattr(request.scope.get("route"), "operation_id", None)
        organization_request = operation_id in ORGANIZATION_VALIDATION_OPERATIONS
        return _error_response(
            status.HTTP_400_BAD_REQUEST
            if scoped_resource_syntax_error or organization_request
            else status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="invalid_request",
            message="The request violates the API contract.",
            details={"errors": errors},
        )

    @app.exception_handler(_RuntimeNotReadyError)
    @app.exception_handler(_PreconditionRequiredError)
    @app.exception_handler(BaseAccessError)
    @app.exception_handler(PromptError)
    @app.exception_handler(SourceNotEligibleError)
    @app.exception_handler(PluginCallError)
    @app.exception_handler(SourceCollectionError)
    @app.exception_handler(OrganizationError)
    @app.exception_handler(OrganizationDirectoryUnavailableError)
    @app.exception_handler(PowerContextError)
    @app.exception_handler(PersistenceError)
    async def application_error(request: Request, error: Exception) -> JSONResponse:
        response = _application_error_response(error)
        if isinstance(error, AuthenticationRateLimit):
            response.headers["Retry-After"] = str(error.retry_after)
        return response

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, error: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", request_id_from_span())
        response = _error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="internal_error",
            message="The Server failed.",
            details=None,
        )
        response.headers[REQUEST_ID_HEADER] = request_id
        return response

    if infrastructure_only:
        _add_route(app, GET_LIVENESS, get_liveness)
        return app

    _add_organization_routes(app)

    _add_route(app, CREATE_DREAM_RUN, create_dream_run)
    _add_route(app, GET_DREAM_RUN, get_dream_run)
    _add_route(app, GET_ARTIFACT_PROCESSING_STATUS, get_artifact_processing_status)
    _add_route(app, LIST_DREAM_RUNS, list_dream_runs)
    _add_route(app, GET_LIVENESS, get_liveness)
    _add_route(app, GET_READINESS, get_readiness)
    _add_route(app, GET_SERVER_INFO, get_server_info)
    _add_route(app, GET_CAPABILITIES, get_capabilities)
    _add_route(app, GET_SOURCE_LIMITS, get_source_limits)
    _add_route(app, LIST_PLUGINS, list_plugins)
    _add_route(app, GET_PLUGIN, get_plugin)
    _add_route(app, GET_PLUGIN_OPENAPI, get_plugin_openapi)
    # Plugin routes are outside the main contract; core authenticates, the plugin host authorizes.
    app.router.add_api_route(
        "/v1/plugins/{name}/api/{path:path}",
        call_plugin_api,
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        include_in_schema=False,
    )
    _add_route(app, LIST_PLUGIN_SCOPES, list_plugin_scopes)
    _add_route(app, GET_ARTIFACT_GOVERNANCE, get_artifact_governance)
    _add_route(app, MERGE_ARTIFACTS, merge_artifacts)
    _add_route(app, FORGET_ARTIFACT, forget_artifact)
    _add_route(app, RESTORE_ARTIFACT, restore_artifact)
    _add_route(app, LIST_SCOPES, list_scopes)
    _add_route(app, CREATE_SCOPE, create_scope)
    _add_route(app, GET_DEFAULT_SCOPE, get_default_scope)
    _add_route(app, SET_DEFAULT_SCOPE, set_default_scope)
    _add_route(app, GET_SCOPE, get_scope)
    _add_route(app, UPDATE_SCOPE, update_scope)
    _add_route(app, RESOLVE_SCOPE_SELECTION, resolve_scope_selection)
    _add_route(app, RESOLVE_SCOPE_BINDING, resolve_scope_binding)
    _add_route(app, SET_SCOPE_BINDING, set_scope_binding)
    _add_route(app, CLEAR_SCOPE_BINDING, clear_scope_binding)
    _add_route(app, PUBLISH_ARTIFACT, publish_artifact)
    _add_route(app, GET_STATS, get_stats)
    _add_route(app, GET_ACCESS_PRINCIPAL, get_access_principal)
    _add_route(app, GET_CONNECTION_IDENTITY, get_connection_identity)
    _add_route(app, CHECK_ACCESS, check_access)
    _add_route(app, LIST_ACCESS_RESOURCES, list_access_resources)
    _add_route(app, LIST_ACCESS_ROLES, list_access_roles)
    _add_route(app, LIST_ACCESS_BINDINGS, list_access_bindings)
    _add_route(app, CREATE_ACCESS_BINDING, create_access_binding)
    _add_route(app, REVOKE_ACCESS_BINDING, revoke_access_binding)
    _add_route(app, REPLACE_ACCESS_BINDING, replace_access_binding)
    _add_route(app, LIST_ACCESS_AUDIT, list_access_audit)
    _add_route(app, PLAN_ACCESS_OWNERSHIP, plan_access_ownership)
    _add_route(app, APPLY_ACCESS_OWNERSHIP, apply_access_ownership)
    if handoff_report_enabled:
        _add_route(app, GET_HANDOFF_REPORT, get_handoff_report)
    _add_route(app, LIST_SOURCES, list_sources)
    _add_route(app, CREATE_SOURCE, create_source)
    _add_route(app, CREATE_SUBJECT_SOURCE, create_subject_source)
    _add_route(app, GET_PROFILE_POLICY, get_profile_policy)
    _add_route(app, PUT_PROFILE_POLICY, put_profile_policy)
    _add_route(app, FLUSH_PROFILE, flush_profile)
    _add_route(app, GET_SOURCE, get_source)
    _add_route(app, CREATE_ARTIFACT, create_artifact)
    _add_route(app, BIND_ARTIFACT_HANDLE, bind_artifact_handle)
    _add_route(app, RESOLVE_ARTIFACT_HANDLE, resolve_artifact_handle)
    _add_route(app, GET_MEMORY_ENTRY_TAGS, get_memory_entry_tags)
    _add_route(app, REPLACE_MEMORY_ENTRY_TAGS, replace_memory_entry_tags)
    _add_route(app, GET_ARTIFACT_TAGS, get_artifact_tags)
    _add_route(app, REPLACE_ARTIFACT_TAGS, replace_artifact_tags)
    _add_route(app, QUERY_ARTIFACT_TAGS, query_artifact_tags)
    _add_route(app, GET_ARTIFACT_REVISION, get_artifact_revision)
    _add_route(app, GET_ARTIFACT, get_artifact)
    _add_route(app, LIST_ARTIFACTS, list_artifacts)
    _add_route(app, LIST_ARTIFACT_REVISIONS, list_artifact_revisions)
    _add_route(app, GET_ARTIFACT_RENDERING, get_artifact_rendering)
    _add_route(app, GENERATE_PROMPT_DEMONSTRATIONS, generate_prompt_demonstrations)
    _add_route(app, GET_PROMPT_CONFIGURATION, get_prompt_configuration, response_model_exclude_unset=True)
    _add_route(app, GET_DEPLOYMENT_PROMPT_ASSIGNMENT, get_deployment_prompt_assignment)
    _add_route(app, SET_DEPLOYMENT_PROMPT_ASSIGNMENT, set_deployment_prompt_assignment)
    _add_route(app, REPLACE_ARTIFACT, replace_artifact)
    _add_route(app, CAPTURE_CONTENT_SOURCE, capture_content_source)
    _add_route(app, CAPTURE_CONTENT_SOURCES, capture_content_sources)
    _add_route(app, CAPTURE_WORKING_NOTE, capture_working_note)
    add_atomic_memory_routes(
        app,
        application_dependency=_require_application,
        add_route=_add_route,
        execution_context=_atomic_execution_context,
    )
    _add_route(app, FLUSH_TOPIC_MEMORY, flush_topic_memory)
    _add_route(app, GET_TOPIC_MEMORY_PROCESSING_STATUS, get_topic_memory_processing_status)
    _add_route(app, GET_TOPIC_MEMORY_PROCESSING_BLOCK, get_topic_memory_processing_block)
    _add_route(app, RETRY_TOPIC_MEMORY_PROCESSING, retry_topic_memory_processing)
    _add_route(app, SEARCH_TOPIC_MEMORY, search_topic_memory)
    _add_route(app, SEARCH_ARTIFACTS, search_artifacts)
    _add_route(app, GET_TOPIC_MEMORY, get_topic_memory)
    _add_route(app, REGISTER_SOURCE_DEFINITION, register_source_definition)
    _add_route(app, GET_CONNECTOR_CHECKPOINT, get_connector_checkpoint)
    _add_route(app, SUBMIT_SOURCE_OBSERVATION, submit_source_observation)
    _add_route(app, PC_SOURCE_RUNNERS, list_source_runners)
    _add_route(app, SYNC_SOURCE_RUNNER, sync_source_runner)
    _add_route(app, DELETE_SOURCE_RUNNER, delete_source_runner)
    _add_route(app, REGISTER_SOURCE_RUNNER, register_source_runner)
    _add_route(app, UPDATE_SOURCE_RUNNER, update_source_runner)
    _add_route(app, PC_SOURCE_TARGET_TRANSFER, transfer_source_target)
    _add_route(app, PC_SOURCE_ADD, create_source_target)
    _add_route(app, PC_SOURCE_STATUS, list_source_targets)
    _add_route(app, PC_SOURCE_TARGET_SET_ENABLED, update_source_target)
    _add_route(app, PC_SOURCE_TARGET_DELETE, delete_source_target)
    _add_route(app, COMMIT_CONNECTOR_CHECKPOINT, commit_connector_checkpoint)
    _add_route(app, FLUSH_MEMORY, flush_memory)
    _add_route(app, REMEMBER_MEMORY, remember_memory)
    _add_route(app, SEARCH_MEMORY, search_memory, response_model_exclude_unset=True)
    _add_route(app, PREPARE_BOOTSTRAP_CONTEXT, prepare_bootstrap_context)
    _add_route(app, RECORD_BOOTSTRAP_DELIVERY, record_bootstrap_delivery)
    # Omit the optional Receipt unless it was requested and successfully built; Host validators
    # still require exactly four fields on the ordinary injection path.
    _add_route(app, PREPARE_CONTEXT, prepare_context, response_model_exclude_unset=True)
    _add_route(app, CHECK_CONTEXT, check_context, response_model_exclude_unset=True)
    _add_route(app, QUERY_CODE, query_code)
    _add_route(app, CREATE_WORK_CONTRACT, create_work_contract)
    _add_route(app, HANDOFF_CURRENT_WORK, handoff_current_work)
    _add_route(app, ACKNOWLEDGE_HANDOFF, acknowledge_handoff)
    _add_route(app, RECORD_TASK_OUTCOME, record_task_outcome)
    _add_route(app, ACTIVATE_HANDOFF, activate_handoff)
    _add_route(app, PREPARE_HANDOFF, prepare_handoff)
    _add_route(app, FINALIZE_HANDOFF, finalize_handoff)
    _add_route(app, COMMIT_HANDOFF, commit_handoff)
    _add_route(app, CONTINUE_HANDOFF, continue_handoff)
    # A hint carries no retrieval, so ``reason`` stays unset and the envelope keeps its four fields.
    _add_route(app, PREPARE_HANDOFF_HINT, prepare_handoff_hint, response_model_exclude_unset=True)
    _add_route(app, LIST_MEMORY_ENTRIES, list_memory_entries)
    _add_route(app, GET_MEMORY_CAPACITY, get_memory_capacity)
    _add_route(app, GET_MEMORY_ENTRY, get_memory_entry)
    _add_route(app, REVISE_MEMORY_ENTRY, revise_memory_entry)
    _add_route(app, RETIRE_MEMORY_ENTRY, retire_memory_entry)
    _add_route(app, LIST_MEMORY_CHANGES, list_memory_changes)
    _add_route(app, PROPOSE_EXPERIENCE, propose_experience)
    _add_route(app, GENERATE_EXPERIENCE, generate_experience)
    _add_route(app, GET_EXPERIENCE, get_experience)
    _add_route(app, PROPOSE_SKILL, propose_skill)
    _add_route(app, GENERATE_SKILL, generate_skill)
    _add_route(app, GET_SKILL, get_skill)
    _add_route(app, LIST_MANAGED_SKILLS, list_managed_skills)
    _add_route(app, UPDATE_SKILL_LIFECYCLE, update_skill_lifecycle)
    _add_route(app, GET_SKILL_PACKAGE_MANIFEST, get_skill_package_manifest)
    _add_route(app, DOWNLOAD_SKILL_PACKAGE, download_skill_package)
    _add_route(app, PROPOSE_SKILL_PACKAGE, propose_skill_package)
    _add_route(app, RECORD_SKILL_USAGE, record_skill_usage)
    _add_route(app, LIST_REMOTE_SKILL_TARGETS, list_remote_skill_targets)
    _add_route(app, CREATE_REMOTE_SKILL_TARGET, create_remote_skill_target)
    _add_route(app, ENROLL_REMOTE_SKILL_TARGET, enroll_remote_skill_target)
    _add_route(app, RENAME_REMOTE_SKILL_TARGET, rename_remote_skill_target)
    _add_route(app, REVOKE_REMOTE_SKILL_TARGET, revoke_remote_skill_target)
    _add_route(app, PUBLISH_REMOTE_SKILL, publish_remote_skill)
    _add_route(app, UNPUBLISH_REMOTE_SKILL, unpublish_remote_skill)
    _add_route(app, RECONCILE_REMOTE_SKILLS, reconcile_remote_skills)
    _add_route(app, DOWNLOAD_REMOTE_SKILL_PACKAGE, download_remote_skill_package)
    _add_route(app, RECORD_REMOTE_SKILL_RECEIPT, record_remote_skill_receipt)
    _add_route(app, SCAN_EXTERNAL_SKILLS, scan_external_skills)
    _add_route(app, LIST_EXTERNAL_SKILLS, list_external_skills)
    _add_route(app, RESOLVE_EXTERNAL_SKILL, resolve_external_skill)
    _add_route(app, IMPORT_EXTERNAL_SKILL, import_external_skill)
    _add_route(app, LIST_CANDIDATES, list_candidates)
    _add_route(app, GET_CANDIDATE, get_candidate)
    _add_route(app, GET_CANDIDATE_HISTORY, get_candidate_history)
    _add_route(app, APPROVE_CANDIDATE, approve_candidate)
    _add_route(app, REJECT_CANDIDATE, reject_candidate)
    _add_route(app, REVISE_CANDIDATE, revise_candidate)
    app.add_api_route(
        "/docs",
        scalar_api_reference,
        include_in_schema=False,
        methods=["GET"],
    )

    def canonical_openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = deepcopy(OPENAPI_SCHEMA)
            if not handoff_report_enabled:
                paths = cast(dict[str, Any], app.openapi_schema["paths"])
                app.openapi_schema["paths"] = {
                    path: value for path, value in paths.items() if not path.startswith("/v1/handoff-reports/")
                }
        return app.openapi_schema

    app.openapi = canonical_openapi  # ty: ignore[invalid-assignment]
    return app


async def scalar_api_reference(request: Request) -> Response:
    """Render the runtime OpenAPI contract with Scalar."""

    return get_scalar_api_reference(
        content=request.app.openapi(),
        title=f"{API_TITLE} Reference",
        scalar_js_url=_SCALAR_JS_URL,
        scalar_favicon_url="data:,",
        with_default_fonts=False,
        show_developer_tools="never",
        telemetry=False,
        agent=AgentScalarConfig(disabled=True),
    )


async def get_liveness() -> HealthResponse:
    return HealthResponse(status="ok")


async def get_readiness(request: Request) -> JSONResponse:
    state = request.app.state
    probe: ReadinessProbe | None = state.readiness_probe
    response = await probe() if probe is not None else _runtime_readiness(state.application)
    # Only the probe composed for this Server has already checked its security providers.
    if probe is None or probe is not state.builtin_readiness_probe:
        response = await server_readiness(response, state)
    response_status = (
        status.HTTP_503_SERVICE_UNAVAILABLE if response.status is ReadinessStatus.NOT_READY else status.HTTP_200_OK
    )
    return JSONResponse(content=response.model_dump(mode="json"), status_code=response_status)


async def server_readiness(runtime: ReadinessResponse, state: State) -> ReadinessResponse:
    """Include the required Server security providers in this Runtime observation."""

    try:
        access = await access_readiness_checks(state)
    except Exception:
        # The access layer could not be evaluated. Keep the Runtime evidence and withhold traffic.
        access = {"access_provider": "not_ready"}
    unavailable = any(access.get(name) == "not_ready" for name in ("authentication_provider", "access_provider"))
    return ReadinessResponse(
        status=ReadinessStatus.NOT_READY if unavailable else runtime.status,
        checks={**runtime.checks, **access},
    )


async def access_readiness_checks(state: Any) -> dict[str, str]:
    """Access and authentication readiness installed on Server application state."""

    mode: str = state.access_mode
    access: AccessControlService | None = state.access_control
    if access is None:
        provider = "not_ready" if mode == "enforced" else "disabled"
    else:
        try:
            async with asyncio.timeout(_SECURITY_PROVIDER_READINESS_TIMEOUT_SECONDS):
                provider = "ready" if await access.readiness() else "not_ready"
        except Exception:
            provider = "not_ready"
    guard = getattr(state, "organization_access_guard", None)
    if guard is not None:
        try:
            async with asyncio.timeout(_SECURITY_PROVIDER_READINESS_TIMEOUT_SECONDS):
                if await guard.access_required():
                    provider = "not_ready"
        except Exception:
            provider = "not_ready"
    authentication: AuthenticationProvider | None = state.authentication_provider
    if mode == "disabled":
        authentication_status = "disabled"
    elif authentication is None:
        authentication_status = "not_ready"
    else:
        try:
            async with asyncio.timeout(_SECURITY_PROVIDER_READINESS_TIMEOUT_SECONDS):
                authentication_status = "ready" if (await authentication.readiness()).ready else "not_ready"
        except Exception:
            authentication_status = "not_ready"
    # This process learns families at startup, on access, or through capabilities discovery.
    family_capabilities = ",".join(
        f"{profile.family}:{'enabled' if profile.enabled else 'disabled'}"
        for profile in sorted(ARTIFACT_FAMILY_PROFILES.values(), key=lambda item: item.family)
    )
    return {
        "access_mode": mode,
        "authentication_provider": authentication_status,
        "access_provider": provider,
        "access_resource_kinds": ",".join(resource_type.value for resource_type in AccessResourceType),
        "access_artifact_families": family_capabilities,
    }


def _require_plugin_manager(request: Request) -> PluginManager:
    manager = request.app.state.plugin_manager
    if manager is None:
        raise _RuntimeNotReadyError
    return manager


async def list_plugins(http_request: Request) -> PluginPage:
    return _require_plugin_manager(http_request).page()


async def get_plugin(
    name: Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9-]*$")], http_request: Request
) -> PluginState:
    return _require_plugin_manager(http_request).get(name)


async def get_plugin_openapi(
    name: Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9-]*$")], http_request: Request
) -> PluginOpenApiDocument:
    return PluginOpenApiDocument.model_validate(_require_plugin_manager(http_request).openapi(name))


def _list_plugin_scopes_query(
    http_request: Request,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
) -> ListPluginScopesRequest:
    _require_strict_query(http_request, {"limit", "cursor"})
    return ListPluginScopesRequest(limit=limit, cursor=cursor)


async def list_plugin_scopes(
    name: Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9-]*$")],
    request: Annotated[ListPluginScopesRequest, Depends(_list_plugin_scopes_query)],
    http_request: Request,
) -> PluginScopePage:
    return await _require_plugin_manager(http_request).scopes(name, cursor=request.cursor, limit=request.limit or 50)


def _merge_registry(http_request: Request, family: str) -> Any:
    merge = getattr(_require_application(http_request), "artifact_merge", None)
    if merge is None:
        raise BaseOperationNotSupportedError("artifact_family", family, "registered Artifact merge adapter")
    return merge


def _merge_scope(http_request: Request, scope_id: str, family: str) -> Any:
    return _merge_registry(http_request, family).for_scope(scope_id, family)


def _artifact_execution_context(http_request: Request, operation: str) -> ArtifactSearchExecutionContext | None:
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)
    if access is None:
        return None
    return ArtifactSearchExecutionContext(
        principal=_require_principal(), access=access, audit=_access_audit_context(operation)
    )


def _merge_content(http_request: Request, family: str, content: dict[str, Any]) -> Any:
    from powercontext.builtin.plugins.families import PluginArtifactContent

    manager = http_request.app.state.plugin_manager
    manifest = None if manager is None else manager.plugin_for_family(family)
    if manifest is not None:
        return PluginArtifactContent(content=content)
    content_type = _merge_registry(http_request, family).content_type(family)
    try:
        return content_type.model_validate(content)
    except PydanticValidationError as error:
        raise InvalidBaseAccessRequestError("content", "does not match the Family's content shape") from error


def _artifact_reference(ref: Any) -> ArtifactReference:
    return ArtifactReference(family=ref.family, artifact_id=ref.artifact_id, revision=ref.revision)


def _governance_record(record: Any) -> ArtifactGovernanceRecord:
    return ArtifactGovernanceRecord(
        artifact=_artifact_reference(record.ref),
        lifecycle_state=TransportArtifactLifecycleState(record.state.lifecycle_state.value),
        state_version=record.state.governance_generation,
        merged_into_id=record.state.merged_into_id,
    )


def _governance_response(result: Any) -> ArtifactGovernanceResponse:
    return ArtifactGovernanceResponse(
        changed=result.changed, records=[_governance_record(record) for record in result.records]
    )


async def get_artifact_governance(
    scope_id: _ScopePathId,
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    artifact_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[\x21-\x7E]+$")],
    http_request: Request,
) -> ArtifactGovernanceRecord:
    record = await _merge_scope(http_request, scope_id, family).get(
        artifact_id, context=_artifact_execution_context(http_request, "get_artifact_governance")
    )
    return _governance_record(record)


async def merge_artifacts(
    scope_id: _ScopePathId,
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    request: MergeArtifactsRequest,
    http_request: Request,
) -> ArtifactGovernanceResponse:
    found = _plugin_family_host(http_request, family)
    if found is not None:
        manifest, host = found
        result = await _call_plugin_host(
            http_request,
            host,
            "merge_artifacts",
            scope_id=scope_id,
            payload={
                "inputs": [item.model_dump(mode="json") for item in request.inputs],
                "content": request.content,
            },
            timeout=manifest.spec.change_timeout_seconds,
            operation="merge_artifacts",
        )
        inputs = [item.artifact_id for item in request.inputs]
        merged = result["artifact"]["ref"]["artifact_id"]
        return await _plugin_governance(http_request, scope_id, family, [merged, *inputs], result)
    scoped = _merge_scope(http_request, scope_id, family)
    content = _merge_content(http_request, family, request.content)
    inputs = tuple(
        ArtifactMergeRead(
            ref=ArtifactRef(family=family, artifact_id=item.artifact_id, revision=item.revision),
            lifecycle_state=ArtifactLifecycleState.ACTIVE,
            state_version=item.state_version,
        )
        for item in request.inputs
    )
    references = (
        *(item.ref for item in inputs),
        *(ArtifactRef.model_validate(item.model_dump(mode="json")) for item in request.artifact_refs or ()),
    )
    lineage = ArtifactLineage(
        sources=tuple(SourceRef.model_validate(item.model_dump(mode="json")) for item in request.source_refs or ()),
        artifacts=tuple({(ref.family, ref.artifact_id, ref.revision): ref for ref in references}.values()),
    )
    result = await scoped.merge(
        inputs, content, lineage=lineage, context=_artifact_execution_context(http_request, "merge_artifacts")
    )
    return _governance_response(result)


async def forget_artifact(
    scope_id: _ScopePathId,
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    artifact_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[\x21-\x7E]+$")],
    request: ForgetArtifactRequest,
    http_request: Request,
) -> ArtifactGovernanceResponse:
    found = _plugin_family_host(http_request, family)
    if found is not None:
        manifest, host = found
        result = await _call_plugin_host(
            http_request,
            host,
            "forget_artifact",
            scope_id=scope_id,
            payload={
                "artifact_id": artifact_id,
                "expected_revision": request.revision,
                "expected_state_version": request.state_version,
            },
            timeout=manifest.spec.change_timeout_seconds,
            operation="forget_artifact",
        )
        return await _plugin_governance(http_request, scope_id, family, [artifact_id], result)
    result = await _merge_scope(http_request, scope_id, family).forget(
        artifact_id,
        expected_revision=request.revision,
        expected_state_version=request.state_version,
        context=_artifact_execution_context(http_request, "forget_artifact"),
    )
    return _governance_response(result)


async def restore_artifact(
    scope_id: _ScopePathId,
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    artifact_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[\x21-\x7E]+$")],
    request: RestoreArtifactRequest,
    http_request: Request,
) -> ArtifactRestorationResult:
    found = _plugin_family_host(http_request, family)
    if found is not None:
        manifest, host = found
        result = await _call_plugin_host(
            http_request,
            host,
            "restore_artifact",
            scope_id=scope_id,
            payload={
                "artifact_id": artifact_id,
                "operation": (request.operation or ArtifactRestorationOperation.RESTORE).value,
                "revision": request.revision,
            },
            timeout=manifest.spec.change_timeout_seconds,
            operation="restore_artifact",
        )
        return ArtifactRestorationResult(
            changed=True,
            restored=[_artifact_reference(ArtifactRef.model_validate(item)) for item in result["restored"]],
            retired=[_artifact_reference(ArtifactRef.model_validate(item)) for item in result["retired"]],
            undo_merge_results=result["undo_merge_results"],
        )
    result = await _merge_scope(http_request, scope_id, family).restore(
        artifact_id,
        operation=(request.operation or ArtifactRestorationOperation.RESTORE).value,
        revision=request.revision,
        context=_artifact_execution_context(http_request, "restore_artifact"),
    )
    return ArtifactRestorationResult(
        changed=result.changed,
        restored=[_artifact_reference(ref) for ref in result.restored],
        retired=[_artifact_reference(ref) for ref in result.retired],
        undo_merge_results=list(result.undo_merge_results),
    )


async def get_capabilities(request: Request, include_vector_backfill: bool = False) -> Capabilities | JSONResponse:
    capability_provider: CapabilityProvider | None = request.app.state.capability_provider
    value = capability_provider() if capability_provider is not None else request.app.state.capabilities
    # Only the families this Server's plugins provide; the process-wide family registry may hold others.
    manager: PluginManager | None = request.app.state.plugin_manager
    added = [] if manager is None else sorted(manager.families() - set(value.artifact_families))
    if added:
        value = value.model_copy(update={"artifact_families": [*value.artifact_families, *added]})
    if not include_vector_backfill:
        # Older clients reject unknown top-level keys, including a null vector_backfill.
        return JSONResponse(content=value.model_dump(mode="json", by_alias=True, exclude={"vector_backfill"}))
    return value


async def get_source_limits(request: Request) -> SourceLimits:
    """Report the deployment's effective Source capture limit; reads never depend on it."""

    return SourceLimits(
        source_content_max_chars=request.app.state.source_content_max_chars,
        source_content_max_chars_ceiling=MAX_SOURCE_CONTENT_CHARS_CEILING,
    )


async def get_server_info(request: Request) -> ServerInfo:
    info: ServerInfo | None = request.app.state.server_info
    if info is None:
        raise _RuntimeNotReadyError
    return info


async def get_connection_identity(request: Request) -> ConnectionIdentity:
    info = await get_server_info(request)
    principal = current_principal()
    if principal is None and (
        request.app.state.access_mode != "disabled" or request.app.state.authentication_provider is not None
    ):
        raise AccessIdentityRequiredError
    return ConnectionIdentity(
        server_id=info.server_id,
        authentication=ConnectionAuthentication.DISABLED
        if principal is None
        else ConnectionAuthentication.AUTHENTICATED,
        access_mode=request.app.state.access_mode,
        principal=None if principal is None else _access_principal_response(principal),
    )


async def get_access_principal(request: Request) -> AccessMeResponse:
    access = _require_access_control(request)
    provider = access.provider_capabilities
    return AccessMeResponse(
        principal=_access_principal_response(_require_principal()),
        mode=TransportAccessControlMode(access.mode),
        resource_kinds=[TransportAccessResourceType(resource_type.value) for resource_type in AccessResourceType],
        provider_capabilities=AccessProviderCapabilities(
            safe_resource_filtering=provider.safe_resource_filtering,
            multi_requirement_check=provider.multi_requirement_check,
            relationship_management=provider.relationship_management,
            group_subjects=provider.group_subjects,
            multi_principal=provider.multi_principal,
            max_direct_resource_keys=provider.max_direct_resource_keys,
        ),
        artifact_families=[
            ArtifactFamilyAccessCapability(
                family=profile.family,
                enabled=profile.enabled,
                share_unit=TransportShareUnit(profile.share_unit),
                actions=[TransportAccessAction(action.value) for action in sorted(profile.actions, key=str)],
                grantable_roles=[TransportAccessRole(role.value) for role in sorted(profile.grantable_roles, key=str)],
            )
            for profile in ARTIFACT_FAMILY_PROFILES.values()
        ],
    )


async def check_access(payload: AccessCheckRequest, request: Request) -> AccessCheckResponse:
    access = _require_access_control(request)
    requirements = tuple([
        (
            AccessAction(requirement.action.value),
            _supported_access_resource(_access_resource(requirement.resource)),
        )
        for requirement in payload.requirements
    ])
    decisions = await access.check_batch(
        _require_principal(),
        requirements,
        context=_access_audit_context(CHECK_ACCESS.operation_id),
    )
    allowed = (
        all(decision.allowed for decision in decisions)
        if payload.match.value == "all"
        else any(decision.allowed for decision in decisions)
    )
    return AccessCheckResponse(
        allowed=allowed,
        decisions=[_access_decision_response(decision) for decision in decisions],
    )


async def list_access_resources(payload: ListAccessResourcesRequest, request: Request) -> AccessResourcePage:
    access = _require_access_control(request)
    resource_type = AccessResourceType(payload.resource_type.value)
    page = await access.list_resources(
        _require_principal(),
        action=AccessAction(payload.action.value),
        resource_type=resource_type,
        family=payload.family,
        cursor=payload.cursor,
        limit=payload.limit,
        context=_access_audit_context(LIST_ACCESS_RESOURCES.operation_id),
        query_resources=lambda authorized: _query_authorized_resources(
            request,
            authorized,
            resource_type=resource_type,
            family=payload.family,
        ),
    )
    return AccessResourcePage(
        items=[_access_resource_response(resource) for resource in page.items],
        total=page.total,
        next_cursor=page.next_cursor,
    )


async def _query_authorized_resources(
    request: Request,
    authorized: AuthorizedResourceFilter,
    *,
    resource_type: AccessResourceType,
    family: str | None,
) -> tuple[ResourceRef, ...]:
    resources = {resource.key: resource for resource in authorized.exact_resources}
    if not authorized.parent_constraints:
        return tuple(resources.values())
    if resource_type not in {AccessResourceType.SCOPE, AccessResourceType.ARTIFACT}:
        raise AccessUnavailableError("safe_resource_filtering_unavailable")

    application = _require_application(request)
    access = _require_access_control(request)
    scope_ids = await _authorized_scope_ids(request, authorized.parent_constraints)
    families = (family,) if family is not None else ("handoff", "atomic-memory", "experience", "skill", "profile")
    for scope_id in scope_ids:
        if resource_type is AccessResourceType.SCOPE:
            resource = ResourceRef.scope(scope_id)
            resources[resource.key] = resource
        else:
            for selected_family in families:
                discovered = await _discover_scope_artifact_resources(application, scope_id, selected_family)
                for resource in discovered:
                    if await access.artifact_owner(resource) is not None:
                        resources[resource.key] = resource
                    if len(resources) > authorized.max_direct_resource_keys:
                        raise AccessUnavailableError("resource_filter_limit_exceeded")
        if len(resources) > authorized.max_direct_resource_keys:
            raise AccessUnavailableError("resource_filter_limit_exceeded")
    return tuple(resources.values())


async def _authorized_scope_ids(request: Request, parents: Sequence[ResourceRef]) -> tuple[str, ...]:
    access = _require_access_control(request)
    scope_ids: set[str] = set()
    for parent in parents:
        if parent.type is AccessResourceType.SERVER and parent.deployment_id == access.deployment_id:
            scope_ids.update(scope.scope_id for scope in await _require_scope_application(request).list())
        elif parent.type is AccessResourceType.SCOPE and parent.scope_id is not None:
            scope_ids.add(parent.scope_id)
        else:
            raise AccessUnavailableError("safe_resource_filtering_unavailable")
    return tuple(sorted(scope_ids))


async def _discover_scope_artifact_resources(
    application: ServerApplication,
    scope_id: str,
    family: str,
) -> tuple[ResourceRef, ...]:
    if family == "handoff":
        if not await application.handoff.for_scope(scope_id).revisions():
            return ()
        return (ResourceRef.artifact(scope_id, family="handoff", artifact_id="handoff"),)
    if family == "memory":
        return ()
    if family in {"atomic-memory", "experience", "skill", "profile"}:
        return await _committed_artifact_resources(
            application,
            scope_id,
            cast(Literal["atomic-memory", "experience", "skill", "profile"], family),
        )
    raise AccessInvalidRequestError("artifact-family")


async def _committed_artifact_resources(
    application: ServerApplication,
    scope_id: str,
    family: Literal["atomic-memory", "experience", "skill", "profile"],
) -> tuple[ResourceRef, ...]:
    resources: list[ResourceRef] = []
    cursor: str | None = None
    while True:
        page = await application.records.for_scope(scope_id).query_artifacts(
            family,
            cursor=cursor,
            limit=100,
        )
        resources.extend(
            ResourceRef.artifact(scope_id, family=artifact.family, artifact_id=artifact.artifact_id)
            for artifact in page.items
        )
        cursor = page.next_cursor
        if cursor is None:
            return tuple(resources)


async def list_access_roles(payload: ListAccessRolesRequest, request: Request) -> AccessRolePage:
    _require_access_control(request)
    resource_type = None if payload.resource_type is None else AccessResourceType(payload.resource_type.value)
    selected_profile = None
    if payload.family is not None:
        if resource_type not in {None, AccessResourceType.ARTIFACT}:
            raise AccessInvalidRequestError("action-resource")
        selected_profile = ARTIFACT_FAMILY_PROFILES.get(payload.family)
        if selected_profile is None:
            raise AccessInvalidRequestError("artifact-family")
        if not selected_profile.enabled:
            raise AccessInvalidRequestError("artifact-family-disabled")
    roles = [
        role
        for role in AccessRole
        if (resource_type is None or ROLE_RESOURCE_TYPES[role] is resource_type)
        and (
            ROLE_RESOURCE_TYPES[role] is not AccessResourceType.ARTIFACT
            or role is AccessRole.ARTIFACT_OWNER
            or (
                role in selected_profile.grantable_roles
                if selected_profile is not None
                else any(
                    profile.enabled and role in profile.grantable_roles for profile in ARTIFACT_FAMILY_PROFILES.values()
                )
            )
        )
    ]
    return AccessRolePage(
        items=[
            TransportAccessRoleDescriptor(
                role=TransportAccessRole(role.value),
                resource_type=TransportAccessResourceType(ROLE_RESOURCE_TYPES[role].value),
                cardinality=TransportAccessRoleCardinality(ROLE_CARDINALITIES[role].value),
                actions=[
                    TransportAccessAction(action.value)
                    for action in sorted(ROLE_ACTIONS[role], key=str)
                    if action is not AccessAction.ACCESS_SELF
                ],
                artifact_families=[
                    TransportArtifactFamily(root=profile.family)
                    for profile in ARTIFACT_FAMILY_PROFILES.values()
                    if profile.enabled
                    and (selected_profile is None or profile.family == selected_profile.family)
                    and (role is AccessRole.ARTIFACT_OWNER or role in profile.grantable_roles)
                ],
                assignable_subject_types=[
                    TransportAssignableSubjectType(subject_type)
                    for subject_type in sorted(ROLE_SUBJECT_TYPES[role])
                    if role is not AccessRole.ARTIFACT_OWNER
                ],
                system_managed=role is AccessRole.ARTIFACT_OWNER,
            )
            for role in roles
        ]
    )


async def list_access_bindings(payload: ListAccessBindingsRequest, request: Request) -> AccessBindingPage:
    access = _require_access_control(request)
    resource = _supported_access_resource(_access_resource(payload.management_resource))
    page = await access.list_bindings(
        _require_principal(),
        BindingSearchRequest(
            management_resource=resource,
            subject=None if payload.subject is None else _access_subject(payload.subject),
            role=None if payload.role is None else AccessRole(payload.role.value),
            state=None if payload.state is None else AccessBindingState(payload.state.value),
            cursor=payload.cursor,
            limit=payload.limit,
        ),
        context=_access_audit_context(LIST_ACCESS_BINDINGS.operation_id),
    )
    return AccessBindingPage(
        items=[_access_binding_response(binding) for binding in page.items],
        next_cursor=page.next_cursor,
    )


async def create_access_binding(payload: CreateAccessBindingRequest, request: Request) -> TransportAccessBinding:
    access = _require_access_control(request)
    resource = _supported_access_resource(_access_resource(payload.resource))
    binding = await access.create_binding(
        _require_principal(),
        CreateBinding(
            subject=_access_subject(payload.subject),
            resource=resource,
            role=AccessRole(payload.role.value),
            idempotency_key=payload.idempotency_key,
            reason=payload.reason,
            expires_at=payload.expires_at,
        ),
        context=_access_audit_context(CREATE_ACCESS_BINDING.operation_id),
        validate_resource=lambda resource: _validate_shareable_resource(request.app.state.application, resource),
    )
    return _access_binding_response(binding)


async def revoke_access_binding(payload: RevokeAccessBindingRequest, request: Request) -> TransportAccessBinding:
    access = _require_access_control(request)
    binding = await access.revoke_binding(
        _require_principal(),
        payload.binding_id,
        expected_version=payload.expected_version,
        idempotency_key=payload.idempotency_key,
        context=_access_audit_context(REVOKE_ACCESS_BINDING.operation_id),
    )
    return _access_binding_response(binding)


async def replace_access_binding(
    payload: ReplaceAccessBindingRequest,
    request: Request,
) -> TransportAccessBindingReplacement:
    access = _require_access_control(request)
    result = await access.replace_binding(
        _require_principal(),
        ReplaceBinding(
            binding_id=payload.binding_id,
            expected_version=payload.expected_version,
            subject=_access_subject(payload.replacement.subject),
            idempotency_key=payload.idempotency_key,
            reason=payload.replacement.reason,
            expires_at=payload.replacement.expires_at,
        ),
        context=_access_audit_context(REPLACE_ACCESS_BINDING.operation_id),
    )
    return TransportAccessBindingReplacement(
        previous=_access_binding_response(result.previous),
        current=_access_binding_response(result.current),
    )


async def list_access_audit(payload: ListAccessAuditRequest, request: Request) -> AccessAuditPage:
    access = _require_access_control(request)
    resource = (
        ResourceRef.server(payload.resource.deployment_id)
        if isinstance(payload.resource, ServerAccessResource)
        else ResourceRef.scope(payload.resource.scope_id)
    )
    page = await access.list_audit(
        _require_principal(),
        AuditSearchRequest(
            resource=resource,
            action=None if payload.action is None else AccessAction(payload.action.value),
            subject=None if payload.subject is None else _access_subject(payload.subject),
            allowed=None if payload.result is None else payload.result.value == "allowed",
            occurred_after=None if payload.time_range is None else payload.time_range.start,
            occurred_before=None if payload.time_range is None else payload.time_range.end,
            cursor=payload.cursor,
            limit=payload.limit,
        ),
        context=_access_audit_context(LIST_ACCESS_AUDIT.operation_id),
    )
    return AccessAuditPage(
        items=[_access_audit_response(event) for event in page.items],
        next_cursor=page.next_cursor,
    )


async def plan_access_ownership(payload: PlanAccessOwnershipRequest, request: Request) -> AccessOwnershipPlan:
    application = _require_application(request)
    access = request.app.state.access_control
    context = _access_audit_context(PLAN_ACCESS_OWNERSHIP.operation_id)
    background = None if payload.background_principal is None else _access_principal(payload.background_principal)
    if request.app.state.access_mode == "enforced":
        access = _require_access_control(request)
        await access.require(
            _require_principal(),
            *_binding_administrative_check(None, deployment_id=access.deployment_id),
            context=context,
        )
    scope_ids = await _migration_scope_ids(payload.scope_ids, request, access=access, context=context)
    plan = await plan_ownership_migration(
        application,
        access,
        scope_ids,
        background_principal=background,
        context=context,
    )
    return AccessOwnershipPlan(
        mode=TransportAccessControlMode(request.app.state.access_mode),
        scopes=[
            AccessOwnershipScopePlan(
                scope_id=scope.scope_id,
                artifact_gaps=[_ownership_gap_item(gap) for gap in scope.artifact_gaps],
                candidate_gaps=[_ownership_gap_item(gap) for gap in scope.candidate_gaps],
            )
            for scope in plan.scopes
        ],
        background=[
            BackgroundPermissionGap(
                scope_id=gap.scope_id,
                principal_id=gap.principal_id,
                allowed=TransportOwnershipAllowed.BOOLEAN_FALSE,
                reason_code=gap.reason_code,
            )
            for gap in plan.background
        ],
    )


async def apply_access_ownership(payload: ApplyAccessOwnershipRequest, request: Request) -> AccessOwnershipApplyResult:
    application = _require_application(request)
    if request.app.state.access_mode != "enforced":
        raise AccessUnavailableError("ownership_migration_unavailable")
    access = _require_access_control(request)
    context = _access_audit_context(APPLY_ACCESS_OWNERSHIP.operation_id)
    await access.require(
        _require_principal(),
        *_binding_administrative_check(None, deployment_id=access.deployment_id),
        context=context,
    )
    scope_ids = await _migration_scope_ids(payload.scope_ids, request, access=access, context=context)
    result = await apply_ownership_migration(
        application,
        access,
        scope_ids,
        owner=_access_principal(payload.owner),
        dry_run=payload.dry_run,
        owner_recovery=request.app.state.owner_recovery,
        context=context,
    )
    return AccessOwnershipApplyResult(
        dry_run=payload.dry_run,
        applied=[_ownership_gap_item(item.gap, item.detail) for item in result.applied],
        conflicts=[_ownership_gap_item(item.gap, item.detail) for item in result.conflicts],
    )


async def _migration_scope_ids(
    requested: Sequence[str | TransportScopeId] | None,
    request: Request,
    *,
    access: AccessControlService | None,
    context: AccessAuditContext,
) -> list[str]:
    if requested is None:
        scope_ids = [scope.scope_id for scope in await _require_scope_application(request).list()]
    else:
        scope_ids = list(
            dict.fromkeys(value.root if isinstance(value, TransportScopeId) else str(value) for value in requested)
        )
    if access is None or access.scope_eligibility is None:
        return scope_ids
    managed = await access.scope_eligibility.managed_scope_ids(scope_ids)
    if not managed:
        return scope_ids
    decisions = await access.check_scope_batch(_require_principal(), AccessAction.SCOPE_ADMIN, managed, context=context)
    denied = {scope_id for scope_id, decision in decisions if not decision.allowed}
    if denied and requested is not None:
        raise AccessDeniedError
    return [scope_id for scope_id in scope_ids if scope_id not in denied]


def _ownership_gap_item(
    gap: ArtifactOwnershipGap | CandidateOwnershipGap,
    conflict_code: str | None = None,
) -> OwnershipGapItem:
    if isinstance(gap, ArtifactOwnershipGap):
        return OwnershipGapItem(
            kind=TransportOwnershipGapKind.ARTIFACT_OWNER,
            scope_id=gap.scope_id,
            family=gap.family,
            artifact_id=gap.artifact_id,
            entry_id=gap.entry_id,
            conflict_code=conflict_code,
        )
    return OwnershipGapItem(
        kind=TransportOwnershipGapKind.CANDIDATE_ATTESTATION,
        scope_id=gap.scope_id,
        family=gap.family,
        candidate_id=gap.candidate_id,
        version=gap.version,
        artifact_id=gap.target_artifact_id,
        conflict_code=conflict_code,
    )


def _list_scopes_query(
    http_request: Request,
    query: Annotated[str | None, Query(max_length=256)] = None,
    query_field: Annotated[ScopeQueryField | None, Query()] = None,
    parent_scope_id: Annotated[str | None, Query(min_length=1, max_length=256, pattern=r".*\S.*")] = None,
    external_reference_kind: Annotated[str | None, Query(min_length=1, max_length=128, pattern=r".*\S.*")] = None,
    binding_integration: Annotated[str | None, Query(min_length=1, max_length=128, pattern=r".*\S.*")] = None,
    binding_kind: Annotated[str | None, Query(min_length=1, max_length=64, pattern=r".*\S.*")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
) -> ListScopesRequest:
    parameter_names = {
        "query",
        "query_field",
        "parent_scope_id",
        "external_reference_kind",
        "binding_integration",
        "binding_kind",
        "limit",
        "cursor",
    }
    if set(http_request.query_params) - parameter_names:
        raise InvalidBaseAccessRequestError("query", "contains unknown parameters")
    if any(len(http_request.query_params.getlist(name)) > 1 for name in parameter_names):
        raise InvalidBaseAccessRequestError("query", "parameters must be provided at most once")
    normalized_query = None if query is None or not query.strip() else query.strip()
    if (normalized_query is None) != (query_field is None):
        raise InvalidBaseAccessRequestError("query", "query and query_field must be provided together")
    return ListScopesRequest(
        query=normalized_query,
        query_field=query_field,
        parent_scope_id=parent_scope_id,
        external_reference_kind=external_reference_kind,
        binding_integration=binding_integration,
        binding_kind=binding_kind,
        limit=limit,
        cursor=cursor,
    )


async def list_scopes(
    request: Annotated[ListScopesRequest, Depends(_list_scopes_query)],
    http_request: Request,
    scopes: Annotated[ScopeApplication, Depends(_require_scope_application)],
) -> ScopePage:
    pagination_requested = (
        request.query is not None
        or any(
            value is not None
            for value in (
                request.parent_scope_id,
                request.external_reference_kind,
                request.binding_integration,
                request.binding_kind,
                request.cursor,
            )
        )
        or "limit" in http_request.query_params
    )
    # A plugin's Scopes hold what the plugin manages and are reached through the plugin. Listings leave
    # them out unless the request asks for that reference kind.
    hidden = None if request.external_reference_kind == PLUGIN_SCOPE_REFERENCE_KIND else PLUGIN_SCOPE_REFERENCE_KIND
    if not pagination_requested:
        listed = await scopes.list(exclude_external_reference_kind=hidden)
        listed = await _visible_organization_scopes(http_request, listed, operation=LIST_SCOPES.operation_id)
        return ScopePage(items=[_scope_descriptor_response(scope) for scope in listed])

    principal = current_principal()
    caller = "anonymous" if principal is None else f"{principal.type}:{principal.id}"
    if current_pat.get() is not None:
        caller = _context_binding_identity()
    discovery = DomainScopeDiscovery(
        query=request.query,
        query_field=None if request.query_field is None else request.query_field.value,
        parent_scope_id=request.parent_scope_id,
        external_reference_kind=request.external_reference_kind,
        exclude_external_reference_kind=hidden,
        binding_integration=request.binding_integration,
        binding_kind=request.binding_kind,
        limit=request.limit,
        cursor=request.cursor,
    )
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)
    if access is not None and (access.scope_eligibility is not None or current_pat.get() is not None):

        async def visible(connection, batch):
            return await _visible_organization_scopes(
                http_request, batch, operation=LIST_SCOPES.operation_id, access=access.for_read(connection)
            )

        async with access.defer_decision_audit():
            page = await scopes.discover(discovery, caller=caller, visible=visible)
    else:
        page = await scopes.discover(discovery, caller=caller)
    return ScopePage(items=[_scope_descriptor_response(scope) for scope in page.items], next_cursor=page.next_cursor)


async def _visible_organization_scopes(
    request: Request,
    scopes: Sequence[DomainScopeDescriptor],
    *,
    operation: str,
    access: AccessControlService | None = None,
) -> Sequence[DomainScopeDescriptor]:
    if access is None:
        access = access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode)
    if access is None or not scopes:
        return scopes
    if (pat := current_pat.get()) is not None:
        # Standalone Scopes also need a positive user grant when listing through a PAT.
        scopes = tuple(scope for scope in scopes if pat.contains(scope.scope_id))
        managed = tuple(scope.scope_id for scope in scopes)
    elif access.scope_eligibility is not None:
        managed = await access.scope_eligibility.managed_scope_ids(tuple(scope.scope_id for scope in scopes))
    else:
        return scopes
    if not managed:
        return scopes
    principal = _require_principal()
    decisions = await access.check_scope_batch(
        principal, AccessAction.SCOPE_READ, managed, context=_access_audit_context(operation)
    )
    hidden = {scope_id for scope_id, decision in decisions if not decision.allowed}
    visible = tuple(scope for scope in scopes if scope.scope_id not in hidden)
    return await _filter_pat_scope_references(request, visible, operation=operation, access=access)


async def _filter_pat_scope_references(
    request: Request,
    scopes: Sequence[DomainScopeDescriptor],
    *,
    operation: str,
    access: AccessControlService | None = None,
) -> Sequence[DomainScopeDescriptor]:
    # Project descriptors before report digests are calculated. A visible child
    # does not confer permission to discover its parent or its context links.
    pat = current_pat.get()
    if pat is None:
        return scopes
    references = {
        reference
        for scope in scopes
        for reference in (scope.parent_scope_id, *scope.context_references)
        if reference is not None
    }
    if not references:
        return scopes
    targets = sorted(reference for reference in references if pat.contains(reference))
    visible: set[str] = set()
    if targets:
        if access is None:
            access = access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode)
        if access is None:
            raise AccessDeniedError
        decisions = await access.check_scope_batch(
            _require_principal(), AccessAction.SCOPE_READ, targets, context=_access_audit_context(operation)
        )
        visible = {target for target, decision in decisions if decision.allowed}
    return tuple(
        scope.model_copy(
            update={
                "parent_scope_id": scope.parent_scope_id if scope.parent_scope_id in visible else None,
                "context_references": tuple(ref for ref in scope.context_references if ref in visible),
            }
        )
        for scope in scopes
    )


def _organization_scope_filter(request: Request, *, operation: str):
    access = access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode)
    if access is None or (access.scope_eligibility is None and current_pat.get() is None):
        return None

    async def filter_scopes(scopes: Sequence[DomainScopeDescriptor]) -> Sequence[DomainScopeDescriptor]:
        return await _visible_organization_scopes(request, scopes, operation=operation)

    return filter_scopes


async def _require_organization_scope_visibility(
    request: Request, scope: DomainScopeDescriptor, *, operation: str
) -> DomainScopeDescriptor:
    visible = await _visible_organization_scopes(request, (scope,), operation=operation)
    if not visible:
        raise AccessDeniedError
    return visible[0]


async def create_scope(
    request: CreateScopeRequest,
    scopes: Annotated[ScopeApplication, Depends(_require_scope_application)],
    http_request: Request,
) -> ScopeDescriptor:
    created = await scopes.create(
        ScopeDraft(
            title=request.title,
            summary=request.summary,
            parent_scope_id=request.parent_scope_id,
            context_references=tuple(reference.root for reference in request.context_references),
            external_references=tuple(
                DomainScopeExternalReference(kind=reference.kind, value=reference.value)
                for reference in request.external_references
            ),
            idempotency_key=request.idempotency_key,
        )
    )
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)
    if access is not None:
        await access.bootstrap_static_scope(
            current_principal(), created.scope_id, context=_access_audit_context(CREATE_SCOPE.operation_id)
        )
    return _scope_descriptor_response(created)


async def get_scope(
    scope_id: _ScopePathId,
    http_request: Request,
    scopes: Annotated[ScopeApplication, Depends(_require_scope_application)],
) -> ScopeDescriptor:
    (scope,) = await _filter_pat_scope_references(
        http_request, (await scopes.get(scope_id),), operation=GET_SCOPE.operation_id
    )
    return _scope_descriptor_response(scope)


async def update_scope(
    scope_id: _ScopePathId,
    request: UpdateScopeRequest,
    scopes: Annotated[ScopeApplication, Depends(_require_scope_application)],
) -> ScopeDescriptor:
    updated = await scopes.update(
        scope_id,
        ScopeMutation(
            expected_version=request.expected_version,
            title=request.title,
            summary=request.summary,
            parent_scope_id=request.parent_scope_id,
            context_references=tuple(reference.root for reference in request.context_references),
            external_references=tuple(
                DomainScopeExternalReference(kind=reference.kind, value=reference.value)
                for reference in request.external_references
            ),
        ),
    )
    return _scope_descriptor_response(updated)


async def get_default_scope(
    scopes: Annotated[ScopeApplication, Depends(_require_scope_application)],
    http_request: Request,
) -> ScopeDescriptor:
    current = await scopes.default_scope()
    if current is None:
        raise ScopeBindingNotFoundError
    current = await _require_organization_scope_visibility(
        http_request, current, operation=GET_DEFAULT_SCOPE.operation_id
    )
    return _scope_descriptor_response(current)


async def set_default_scope(
    request: SetDefaultScopeRequest,
    scopes: Annotated[ScopeApplication, Depends(_require_scope_application)],
    http_request: Request,
) -> ScopeDescriptor:
    await _require_organization_scope_visibility(
        http_request, await scopes.get(request.scope_id), operation=SET_DEFAULT_SCOPE.operation_id
    )
    return _scope_descriptor_response(await scopes.set_default(request.scope_id))


async def resolve_scope_selection(
    request: ResolveScopeSelectionRequest,
    scopes: Annotated[ScopeApplication, Depends(_require_scope_application)],
    http_request: Request,
) -> ScopePage:
    selection = _domain_scope_selection(request.selection)
    listed = await _visible_organization_scopes(
        http_request, await scopes.resolve_selection(selection), operation=RESOLVE_SCOPE_SELECTION.operation_id
    )
    return ScopePage(items=[_scope_descriptor_response(scope) for scope in listed])


# Other keys include the subject mappings used for dual-write ingestion.
_HOST_BINDING_KINDS = frozenset({"workspace", "session"})


async def resolve_scope_binding(
    request: ResolveScopeBindingRequest,
    scopes: Annotated[ScopeApplication, Depends(_require_scope_application)],
    http_request: Request,
) -> ScopeDescriptor:
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)
    context = _access_audit_context(RESOLVE_SCOPE_BINDING.operation_id)
    if access is not None:
        if request.explicit_scope_id is not None:
            await access.require_host_binding_read(_require_principal(), request.explicit_scope_id, context=context)
        elif any(key.kind not in _HOST_BINDING_KINDS for key in request.binding_keys):
            await access.require(
                _require_principal(),
                AccessAction.SERVER_OBSERVE,
                ResourceRef.server(access.deployment_id),
                context=context,
            )
    try:
        resolved = await scopes.resolve_binding(
            explicit_scope_id=request.explicit_scope_id,
            binding_keys=tuple(_domain_binding_key(key) for key in request.binding_keys),
            allow_default=request.allow_default,
        )
    except ScopeBindingTargetMissingError:
        # Only operators may inspect the missing target ID in the repair diagnostic.
        if access is not None:
            await access.require(
                _require_principal(),
                AccessAction.SERVER_OBSERVE,
                ResourceRef.server(access.deployment_id),
                context=context,
            )
        raise
    if access is not None and request.explicit_scope_id is None:
        await access.require_host_binding_read(_require_principal(), resolved.scope_id, context=context)
    (resolved,) = await _filter_pat_scope_references(
        http_request, (resolved,), operation=RESOLVE_SCOPE_BINDING.operation_id, access=access
    )
    return _scope_descriptor_response(resolved)


@asynccontextmanager
async def _host_binding_management(request: Request, key: ScopeBindingKey, *, clearing: bool):
    access = access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode)
    if access is None:
        yield None
        return
    actor = _require_principal()
    operation = CLEAR_SCOPE_BINDING if clearing else SET_SCOPE_BINDING
    context = _access_audit_context(operation.operation_id)
    if key.kind not in _HOST_BINDING_KINDS:
        await access.require(
            actor, AccessAction.SERVER_ADMIN, ResourceRef.server(access.deployment_id), context=context
        )

    async def authorize(connection, scope_id: str) -> None:
        await access.for_read(connection).require_host_binding_management(
            actor, scope_id, clearing=clearing, context=context
        )

    async with access.defer_decision_audit():
        yield authorize


async def set_scope_binding(
    request: SetScopeBindingRequest,
    scopes: Annotated[ScopeApplication, Depends(_require_scope_application)],
    http_request: Request,
) -> ScopeBinding:
    async with _host_binding_management(http_request, request.root.key, clearing=False) as authorize:
        binding = await scopes.bind(_domain_binding_key(request.root.key), request.root.scope_id, authorize=authorize)
    return ScopeBinding(
        key=_transport_binding_key(binding.key),
        scope_id=binding.scope_id,
    )


async def clear_scope_binding(
    request: ClearScopeBindingRequest,
    scopes: Annotated[ScopeApplication, Depends(_require_scope_application)],
    http_request: Request,
) -> ClearScopeBindingResponse:
    async with _host_binding_management(http_request, request.key, clearing=True) as authorize:
        cleared = await scopes.clear_binding(_domain_binding_key(request.key), authorize=authorize)
    return ClearScopeBindingResponse(cleared=cleared)


async def publish_artifact(
    request: PublishArtifactRequest,
    publications: Annotated[ArtifactPublicationApplication, Depends(_require_publication_application)],
    http_request: Request,
) -> TransportArtifactPublication:
    access = _transactional_owner_access(http_request)
    principal = _require_principal() if access is not None else None
    context = _access_audit_context(PUBLISH_ARTIFACT.operation_id)
    owner_committed = False

    async def on_commit(connection, publication):
        nonlocal owner_committed
        if access is None:
            return
        if principal is None:
            raise AccessIdentityRequiredError
        target = publication.target
        if target.artifact.family != "topic-memory":
            await owner_write_access(access, connection).establish_artifact_owner(
                ResourceRef.artifact(
                    target.scope_id, family=target.artifact.family, artifact_id=target.artifact.artifact_id
                ),
                principal,
                idempotency_key=bounded_idempotency_key(
                    f"{target.artifact.family}-owner", target.scope_id, target.artifact.artifact_id
                ),
                context=context,
            )
            owner_committed = True

    result = await publications.publish(
        DomainArtifactPublicationRequest(
            source=ArtifactAddress(
                scope_id=request.source.scope_id,
                artifact=ArtifactRef.model_validate(request.source.artifact.model_dump(mode="json")),
            ),
            target_scope_id=request.target_scope_id,
            idempotency_key=request.idempotency_key,
        ),
        **({"on_commit": on_commit} if access is not None else {}),
    )
    await flush_owner_writes()
    if access is None and result.target.artifact.family != "topic-memory":
        target = result.target
        resource = ResourceRef.artifact(
            target.scope_id,
            family=target.artifact.family,
            artifact_id=target.artifact.artifact_id,
        )
        try:
            await _establish_created_owner(
                http_request,
                resource,
                idempotency_key=bounded_idempotency_key(
                    f"{target.artifact.family}-owner", target.scope_id, target.artifact.artifact_id
                ),
                operation=PUBLISH_ARTIFACT.operation_id,
            )
        except AccessConflictError:
            # Pre-upgrade publications recorded the same owner under artifact-publication-owner:<id>.
            legacy_key = f"artifact-publication-owner:{target.artifact.artifact_id}"
            post_commit_access = access_control_for_mode(
                http_request.app.state.access_control,
                mode=http_request.app.state.access_mode,
            )
            existing = None if post_commit_access is None else await post_commit_access.artifact_owner(resource)
            if existing is None or existing.owner != _require_principal() or existing.idempotency_key != legacy_key:
                raise
            await _establish_created_owner(
                http_request,
                resource,
                idempotency_key=legacy_key,
                operation=PUBLISH_ARTIFACT.operation_id,
            )
    elif access is not None and not owner_committed and result.target.artifact.family != "topic-memory":
        target = result.target
        resource = ResourceRef.artifact(
            target.scope_id,
            family=target.artifact.family,
            artifact_id=target.artifact.artifact_id,
        )
        await flush_owner_writes(artifact=resource)
        if await access.artifact_owner(resource) is None:
            raise AccessUnavailableError("artifact_owner_pending")
    return TransportArtifactPublication.model_validate(result.model_dump(mode="json"))


async def get_stats(
    request: GetStatsRequest,
    response: Response,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> ScopedStats:
    response.headers["Cache-Control"] = "no-store"
    scope_filter = _organization_scope_filter(http_request, operation=GET_STATS.operation_id)
    result = await application.statistics.overview(
        _domain_scope_selection(request.selection),
        period=RuntimeStatisticsPeriod(request.period.value),
        **({"include_processing": True} if request.include_processing else {}),
        **({"filter_scopes": scope_filter} if scope_filter is not None else {}),
    )
    return mapping.statistics_response(result)


async def get_handoff_report(
    request: GetHandoffReportRequest,
    response: Response,
    report: Annotated[HandoffReportApplication, Depends(_require_handoff_report_application)],
    http_request: Request,
) -> HandoffReportResponse | Response:
    scope_filter = _organization_scope_filter(http_request, operation=GET_HANDOFF_REPORT.operation_id)
    result = await report.get_report(
        _domain_scope_selection(request.selection),
        **({"filter_scopes": scope_filter} if scope_filter is not None else {}),
    )
    selection_digest = cast(str, result.selection_digest)
    report_digest = cast(str, result.report_digest)
    response.headers["Cache-Control"] = "no-store"
    response.headers[REPORT_SELECTION_DIGEST_HEADER] = selection_digest
    response.headers[REPORT_DIGEST_HEADER] = report_digest
    payload = result.model_dump(mode="json", by_alias=True)
    markdown = None
    if request.format.value == "markdown":
        from powercontext.builtin.handoff_report.rendering import render_markdown

        markdown = render_markdown(result)
        payload = None
    if markdown is not None:
        _require_report_size(len(markdown.encode("utf-8")), result)
        headers = {
            "Cache-Control": "no-store",
            REPORT_SELECTION_DIGEST_HEADER: selection_digest,
            REPORT_DIGEST_HEADER: report_digest,
        }
        if request.download:
            headers["Content-Disposition"] = 'attachment; filename="handoff-report.md"'
        return Response(markdown, media_type="text/markdown; charset=utf-8", headers=headers)
    if request.download:
        headers = {
            "Cache-Control": "no-store",
            REPORT_SELECTION_DIGEST_HEADER: selection_digest,
            REPORT_DIGEST_HEADER: report_digest,
            "Content-Disposition": 'attachment; filename="handoff-report.json"',
        }
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        _require_report_size(len(encoded), result)
        return Response(encoded, media_type="application/json", headers=headers)
    response_payload = HandoffReportResponse(
        format=request.format,
        report=payload,
        markdown=markdown,
        selection_digest=selection_digest,
        report_digest=report_digest,
    )
    encoded_response = response_payload.model_dump_json(by_alias=True).encode("utf-8")
    _require_report_size(len(encoded_response), result)
    return response_payload


def _list_sources_query(
    http_request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
) -> ListSourcesRequest:
    if set(http_request.query_params) - {"limit", "cursor"}:
        raise InvalidBaseAccessRequestError("query", "contains unknown parameters")
    if any(len(http_request.query_params.getlist(name)) > 1 for name in ("limit", "cursor")):
        raise InvalidBaseAccessRequestError("query", "parameters must be provided at most once")
    return ListSourcesRequest(limit=limit, cursor=cursor)


async def list_sources(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    request: Annotated[ListSourcesRequest, Depends(_list_sources_query)],
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> SourcePage:
    principal = current_principal()
    caller = "anonymous" if principal is None else f"{principal.type}:{principal.id}"
    if current_pat.get() is not None:
        caller = _context_binding_identity()
    result = await application.records.for_scope(scope_id).list_sources(
        limit=request.limit,
        cursor=request.cursor,
        caller=caller,
    )
    items = [_source_record_response(item) for item in result.items]
    if http_request.app.state.access_mode == "enforced":
        access = _require_access_control(http_request)
        for item, source in zip(items, result.items, strict=True):
            if source.handoff_receipt:
                identity = await access.receipt_identity(scope_id, source.source_id)
                if identity is None:
                    raise AccessUnavailableError("receipt_identity_pending")
            elif _is_handoff_receipt_content(source.content):
                identity = await access.committed_receipt_identity(scope_id, source.source_id)
            else:
                continue
            if identity is not None:
                item.receipt_identity = _receipt_identity_response(identity)
    return SourcePage(items=items, next_cursor=result.next_cursor)


async def create_source(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    request: CreateSourceRequest,
    response: Response,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> SourceRecord:
    if request.source_type != SourceType.CONTENT:
        return await _create_plugin_source(scope_id, request, response, http_request, application)
    _reject_reserved_handoff_receipt_content(request.content)
    _require_source_content_length(http_request, request.content, ("body", "content"))
    result = await application.records.for_scope(scope_id).create_source(
        request.source_type,
        request.content,
    )
    response.headers["Location"] = _source_location(result)
    return _source_record_response(result)


async def _create_plugin_source(
    scope_id: str,
    request: CreateSourceRequest,
    response: Response,
    http_request: Request,
    application: ServerApplication,
) -> SourceRecord:
    manager = http_request.app.state.plugin_manager
    found = None if manager is None else manager.host_for_source_type(request.source_type)
    if found is None:
        raise BaseValueNotFoundError("source_type", request.source_type)
    manifest, host = found
    ref = await _call_plugin_host(
        http_request,
        host,
        "create_source",
        scope_id=scope_id,
        payload={"source_type": request.source_type, "content": request.content},
        timeout=manifest.spec.change_timeout_seconds,
        operation=CREATE_SOURCE.operation_id,
    )
    result = await application.records.for_scope(scope_id).get_source(ref["source_type"], ref["source_id"])
    response.headers["Location"] = _source_location(result)
    return _source_record_response(result)


async def create_subject_source(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    request: CreateSubjectSourceRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> CreateSubjectSourceResponse:
    if application.subject_sources is None:
        raise _RuntimeNotReadyError
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)

    async def authorize(connection, target, new_binding, new_scope):
        if access is None:
            return
        principal = _require_principal()
        context = _access_audit_context(CREATE_SUBJECT_SOURCE.operation_id)
        if new_binding:
            await access.require(
                principal, AccessAction.SERVER_ADMIN, ResourceRef.server(access.deployment_id), context=context
            )
        if new_scope:
            await access.bootstrap_subject_scope(connection, principal, target, context=context)
        if access.uses_static_preset(principal):
            # The subject Scope is resolved inside the atomic dual-write transaction,
            # so materialize the fixed static preset through the same connection.
            bound = access.with_connection(connection)
            await bound.bootstrap_static_scope(principal, target, context=context)
            # Bootstrap is idempotent and must not bypass a previously revoked grant.
            if not new_scope:
                await bound.require(
                    principal, AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(target), context=context
                )
        elif not new_scope:
            await access.require(principal, AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(target), context=context)

    target, sources = await application.subject_sources.create(
        scope_id,
        request.subject_key,
        request.content,
        subject_type=request.subject_type.value,
        subject_scope_id=request.subject_scope_id,
        authorize=authorize,
    )
    return CreateSubjectSourceResponse.model_validate({
        "subject_key": request.subject_key,
        "subject_type": "user",
        "subject_scope_id": target,
        "sources": [source.model_dump(mode="json") for source in sources],
    })


async def get_profile_policy(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ProfilePolicyResponse:
    if application.profiles is None:
        raise _RuntimeNotReadyError
    return ProfilePolicyResponse.model_validate(
        (await application.profiles.get_policy(scope_id)).model_dump(mode="json")
    )


async def put_profile_policy(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    request: PutProfilePolicyRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ProfilePolicyResponse:
    if application.profiles is None:
        raise _RuntimeNotReadyError
    policy = await application.profiles.put_policy(
        scope_id,
        generation_enabled=request.generation_enabled,
        activation_mode=request.activation_mode.value,
        expected_version=request.expected_version,
    )
    return ProfilePolicyResponse.model_validate(policy.model_dump(mode="json"))


async def flush_profile(
    request: FlushProfileRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> FlushProfileResponse:
    if application.profiles is None:
        raise _RuntimeNotReadyError
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)
    resource = ResourceRef.artifact(request.scope_id, family="profile", artifact_id="profile")
    context = _access_audit_context(FLUSH_PROFILE.operation_id)
    principal = _require_principal() if access is not None else None

    async def authorize_snapshot(current):
        if access is not None and current is not None:
            await access.require(principal, AccessAction.ARTIFACT_WRITE, resource, context=context)

    async def on_commit(connection, artifact, candidate):
        if access is None:
            return
        if principal is None:
            raise AccessIdentityRequiredError
        bound = owner_write_access(access, connection)
        if artifact is not None and await bound.artifact_owner(resource) is None:
            await bound.establish_artifact_owner(
                resource,
                principal,
                idempotency_key=bounded_idempotency_key("profile-owner", request.scope_id),
                context=context,
            )
        if candidate is not None:
            await bound.attest_candidate_owner(
                scope_id=request.scope_id,
                candidate_id=candidate.candidate_id,
                family="profile",
                proposed_owner=principal,
                target=None if candidate.target is None else resource,
                idempotency_key=bounded_idempotency_key("candidate-owner", request.scope_id, candidate.candidate_id),
            )

    result = await application.profiles.flush(
        request.scope_id, authorize_snapshot=authorize_snapshot, on_commit=on_commit
    )
    await flush_owner_writes(
        artifact=resource,
        candidate=None if result.candidate_id is None else (request.scope_id, result.candidate_id),
    )
    return FlushProfileResponse.model_validate(result.model_dump(mode="json"))


async def get_source(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    source_type: Annotated[str, Path(min_length=1, max_length=128, pattern=r".*\S.*")],
    source_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> SourceRecord:
    result = await application.records.for_scope(scope_id).get_source(source_type, source_id)
    response = _source_record_response(result)
    if http_request.app.state.access_mode == "enforced" and result.handoff_receipt:
        identity = await _require_access_control(http_request).receipt_identity(scope_id, source_id)
        if identity is None:
            raise AccessUnavailableError("receipt_identity_pending")
        response.receipt_identity = _receipt_identity_response(identity)
    elif http_request.app.state.access_mode == "enforced" and _is_handoff_receipt_content(result.content):
        identity = await _require_access_control(http_request).committed_receipt_identity(scope_id, source_id)
        if identity is not None:
            response.receipt_identity = _receipt_identity_response(identity)
    return response


async def create_artifact(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    request: CreateArtifactRequest,
    response: Response,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ArtifactCreated:
    if isinstance(request.root, CreatePluginArtifactRequest):
        return await _create_plugin_artifact(scope_id, request.root, response, http_request, application)
    builtin = request.root
    result = await application.records.for_scope(scope_id).create_artifact(
        builtin.root.family,
        _artifact_write(builtin),
        **(
            {"execution_context": _atomic_execution_context(http_request, CREATE_ARTIFACT.operation_id)}
            if builtin.root.family == "atomic-memory"
            else {}
        ),
        **_artifact_owner_commit(http_request, scope_id, builtin.root.family),
    )
    await _establish_base_artifact_owners(
        http_request,
        application,
        result,
    )
    response.headers["Location"] = _artifact_location(result)
    response.headers["ETag"] = _artifact_etag(result.revision)
    return _artifact_created_response(result)


async def bind_artifact_handle(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[\x21-\x7E]+$")],
    key: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")],
    request: BindArtifactHandleRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ArtifactHandleBinding:
    handle = StableHandle(family=family, key=key)
    target = ArtifactRef(family=family, artifact_id=request.artifact_id, revision=request.revision)
    result = await application.records.for_scope(scope_id).bind_artifact_handle(handle, target)
    return _artifact_handle_binding(handle, result)


async def resolve_artifact_handle(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[\x21-\x7E]+$")],
    key: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")],
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ArtifactHandleBinding:
    handle = StableHandle(family=family, key=key)
    result = await application.records.for_scope(scope_id).resolve_artifact_handle(handle)
    return _artifact_handle_binding(handle, result)


def _artifact_handle_binding(handle: StableHandle, target: ArtifactRef) -> ArtifactHandleBinding:
    return ArtifactHandleBinding(
        family=handle.family,
        key=handle.key,
        artifact=ArtifactReference(
            family=target.family,
            artifact_id=target.artifact_id,
            revision=target.revision,
        ),
    )


def _require_strict_query(
    http_request: Request,
    parameter_names: set[str],
    *,
    repeatable: set[str] | None = None,
) -> None:
    if set(http_request.query_params) - parameter_names:
        raise InvalidBaseAccessRequestError("query", "contains unknown parameters")
    singleton_names = parameter_names - (repeatable or set())
    if any(len(http_request.query_params.getlist(name)) > 1 for name in singleton_names):
        raise InvalidBaseAccessRequestError("query", "parameters must be provided at most once")


def _list_artifacts_query(
    http_request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
    tag: Annotated[list[str] | None, Query(min_length=1, max_length=MAX_QUERY_TAG_LABELS_CEILING)] = None,
    tag_match: Annotated[TagMatch | None, Query()] = None,
) -> ListArtifactsRequest:
    _require_strict_query(http_request, {"limit", "cursor", "tag", "tag_match"}, repeatable={"tag"})
    if tag is not None:
        _require_tag_admission(http_request, len(tag), write=False, location=("query", "tag"))
    if tag is None and tag_match is not None:
        raise InvalidBaseAccessRequestError("tag_match", "requires at least one tag")
    return ListArtifactsRequest.model_validate({"limit": limit, "cursor": cursor, "tag": tag, "tag_match": tag_match})


async def list_artifacts(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    request: Annotated[ListArtifactsRequest, Depends(_list_artifacts_query)],
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ArtifactPage:
    result = await application.records.for_scope(scope_id).query_artifacts(
        family,
        limit=request.limit,
        cursor=request.cursor,
        **(
            {}
            if request.tag is None
            else {
                "tag_filter": RuntimeTagFilter(
                    tags=tuple(tag.root for tag in request.tag),
                    match="all" if request.tag_match is None else request.tag_match.value,
                )
            }
        ),
    )
    return ArtifactPage(
        items=[_artifact_collection_item_response(item) for item in result.items],
        next_cursor=result.next_cursor,
    )


async def get_topic_memory_processing_status(
    request: TopicMemoryProcessingStatusRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> TopicMemoryProcessingStatus:
    result = await application.topic_memory.for_scope(request.scope_id).processing_status()
    return TopicMemoryProcessingStatus.model_validate(result.model_dump())


async def get_topic_memory_processing_block(
    request: GetTopicMemoryProcessingBlockRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> TopicMemoryProcessingBlock:
    result = await application.topic_memory.for_scope(request.scope_id).get_block(request.block_id)
    return TopicMemoryProcessingBlock.model_validate(result.model_dump())


async def retry_topic_memory_processing(
    request: RetryTopicMemoryProcessingRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> RetryTopicMemoryProcessingResponse:
    result = await application.topic_memory.for_scope(request.scope_id).retry(request.block_id)
    return RetryTopicMemoryProcessingResponse.model_validate(result.model_dump())


async def flush_topic_memory(
    request: FlushTopicMemoryRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> FlushTopicMemoryResponse:
    result = await application.topic_memory.for_scope(request.scope_id).flush()
    return mapping.topic_memory_flush_response(result)


async def search_topic_memory(
    request: SearchTopicMemoryRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> SearchTopicMemoryResponse:
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)
    execution_context = ArtifactSearchExecutionContext(
        principal=_require_principal() if access is not None else None,
        access=access,
        audit=_access_audit_context(SEARCH_TOPIC_MEMORY.operation_id),
        trusted_local=access is None and http_request.app.state.access_mode == "disabled",
    )
    result = await application.topic_memory.for_scope(request.scope_id).search(
        mapping.topic_memory_search_request(request),
        **({} if access is None else {"execution_context": execution_context}),
    )
    return mapping.topic_memory_search_response(result)


async def search_artifacts(
    scope_id: _ScopePathId,
    family: Annotated[str, Path(min_length=1)],
    request: SearchArtifactsRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> Response:
    found = _plugin_family_host(http_request, family)
    if found is not None:
        # Plugins search their own families and interpret the whole request; core alone presents scores.
        manifest, host = found
        search = request.model_dump(mode="json", exclude_unset=True, exclude={"include_scores"})
        result = await _call_plugin_host(
            http_request,
            host,
            "search_artifacts",
            scope_id=scope_id,
            payload={"search": search, "max_bytes": None},
            timeout=manifest.spec.change_timeout_seconds,
            operation=SEARCH_ARTIFACTS.operation_id,
        )
        return JSONResponse(
            content=await _plugin_search_response(
                application, scope_id, family, result["hits"], include_scores=request.include_scores
            )
        )
    artifacts = getattr(application, "artifacts", None)
    if artifacts is None:
        raise ArtifactSearchUnsupported(family, field="family")
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)
    execution_context = ArtifactSearchExecutionContext(
        principal=_require_principal() if access is not None else None,
        access=access,
        audit=_access_audit_context(SEARCH_ARTIFACTS.operation_id),
        trusted_local=access is None and http_request.app.state.access_mode == "disabled",
    )
    outcome = await artifacts.for_scope(scope_id).search(
        family,
        request.model_dump(mode="json", exclude_unset=True),
        execution_context=execution_context,
    )
    result = mapping.artifact_search_response(outcome, include_scores=request.include_scores)
    return JSONResponse(content=result.model_dump(mode="json", exclude_unset=True))


async def get_topic_memory(
    request: GetTopicMemoryRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> TopicMemoryArtifact:
    result = await application.topic_memory.for_scope(request.scope_id).get(mapping.topic_memory_get_request(request))
    return mapping.topic_memory_response(result)


async def _plugin_search_response(
    application: ServerApplication, scope_id: str, family: str, hits: list[dict[str, Any]], *, include_scores: bool
) -> dict[str, Any]:
    """Present plugin hits in the generic search shape, reading each exact revision from core."""

    records = application.records.for_scope(scope_id)
    results = []
    for hit in hits:
        ref = hit["ref"]
        record = await records.get_artifact_revision(family, ref["artifact_id"], ref["revision"])
        item: dict[str, Any] = {
            "family": family,
            "artifact_id": record.artifact_id,
            "revision": record.revision,
            "content": record.content,
            "lineage": {
                "sources": [source.model_dump(mode="json") for source in record.sources],
                "artifacts": [artifact.model_dump(mode="json") for artifact in record.artifacts],
            },
        }
        if include_scores:
            score = hit.get("score")
            item["scores"] = {
                "retrieval": 0.0 if score is None else min(max(float(score), 0.0), 1.0),
                "channels": {}
                if score is None
                else {"plugin": {"raw": float(score), "metric": "plugin", "higher_is_better": True}},
            }
        results.append(item)
    return SearchArtifactsResponse.model_validate({"results": results}).model_dump(mode="json", exclude_unset=True)


async def get_artifact_rendering(
    scope_id: _ScopePathId,
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    artifact_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[\x21-\x7E]+$")],
    http_request: Request,
    revision: Annotated[int | None, Query(ge=1)] = None,
) -> ArtifactRendering:
    _require_strict_query(http_request, {"revision"})
    found = _plugin_family_host(http_request, family)
    if found is None:
        raise InvalidBaseAccessRequestError("family", "must be a loaded plugin family")
    manifest, host = found
    result = await _call_plugin_host(
        http_request,
        host,
        "render_artifact",
        scope_id=scope_id,
        payload={"artifact_id": artifact_id, "revision": revision},
        timeout=manifest.spec.change_timeout_seconds,
        operation=GET_ARTIFACT_RENDERING.operation_id,
    )
    return ArtifactRendering(
        family=family,
        artifact_id=result["ref"]["artifact_id"],
        revision=result["ref"]["revision"],
        format=result["format"],
        text=result["text"],
    )


def _list_artifact_revisions_query(
    http_request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
) -> ListArtifactRevisionsRequest:
    _require_strict_query(http_request, {"limit", "cursor"})
    return ListArtifactRevisionsRequest(limit=limit, cursor=cursor)


async def list_artifact_revisions(
    scope_id: _ScopePathId,
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    artifact_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[\x21-\x7E]+$")],
    request: Annotated[ListArtifactRevisionsRequest, Depends(_list_artifact_revisions_query)],
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ArtifactRevisionPage:
    result = await application.records.for_scope(scope_id).list_artifact_revisions(
        family, artifact_id, limit=request.limit, cursor=request.cursor
    )
    return ArtifactRevisionPage(
        items=[_artifact_collection_item_response(item) for item in result.items],
        next_cursor=result.next_cursor,
    )


async def get_deployment_prompt_assignment(
    scope_id: _ScopePathId,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> DeploymentPromptAssignment:
    entry_id, revision = await application.prompts.for_scope(scope_id).read_assignment()
    return DeploymentPromptAssignment(entry_id=entry_id, revision=revision)


async def set_deployment_prompt_assignment(
    scope_id: _ScopePathId,
    request: SetDeploymentPromptAssignment,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> DeploymentPromptAssignment:
    entry_id, revision = await application.prompts.for_scope(scope_id).write_assignment(
        request.entry_id, request.expected_revision
    )
    return DeploymentPromptAssignment(entry_id=entry_id, revision=revision)


async def get_prompt_configuration(
    scope_id: _ScopePathId,
    prompt_key: Annotated[PromptKey, Path()],
    response: Response,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> PromptConfiguration:
    result = await application.prompts.for_scope(scope_id).read_configuration(prompt_key.value)
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)
    if access is not None and result.artifact is not None:
        await access.require(
            current_principal(),
            AccessAction.ARTIFACT_READ,
            ResourceRef.artifact(scope_id, family="prompt", artifact_id=result.artifact.artifact_id),
            context=_access_audit_context(GET_PROMPT_CONFIGURATION.operation_id),
        )
    response.headers["Cache-Control"] = "no-store"
    excluded = {"deployment_entry_missing"}
    if result.system_prompt_id is None:
        excluded.update(("system_prompt_id", "system_prompt_version"))
    return PromptConfiguration.model_validate({
        **result.model_dump(mode="json", exclude=excluded),
        "artifact_etag": None if result.artifact is None else _artifact_etag(result.artifact.revision),
    })


async def generate_prompt_demonstrations(
    scope_id: _ScopePathId,
    prompt_key: Annotated[PromptKey, Path()],
    request: GeneratePromptDemonstrationsRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> PromptDemonstrationResult:
    result = await application.prompts.for_scope(scope_id).generate_demonstrations(
        prompt_key.value,
        GeneratePromptDemonstrations.model_validate_json(request.model_dump_json()),
    )
    return PromptDemonstrationResult.model_validate_json(result.model_dump_json())


async def get_artifact_tags(
    scope_id: _ScopePathId,
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    artifact_id: Annotated[str, Path(min_length=1, max_length=128)],
    response: Response,
    application: Annotated[ServerApplication, Depends(_require_application)],
    if_none_match: Annotated[str | None, Header(alias="If-None-Match", min_length=1)] = None,
) -> ArtifactTagSet | Response:
    target = ArtifactTagTarget(family=_tag_family(family), artifact_id=artifact_id)
    result = await application.records.for_scope(scope_id).get_tags(target)
    return _tag_response(result, response, if_none_match=if_none_match)


async def replace_artifact_tags(
    scope_id: _ScopePathId,
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    artifact_id: Annotated[str, Path(min_length=1, max_length=128)],
    request: ReplaceArtifactTagsRequest,
    response: Response,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> ArtifactTagSet:
    _require_tag_admission(http_request, len(request.tags), write=True, location=("body", "tags"))
    target = ArtifactTagTarget(family=_tag_family(family), artifact_id=artifact_id)
    if target.family == "atomic-memory":
        await _authorize_atomic_tag_write(http_request, scope_id, artifact_id, "replace_artifact_tags")
    result = await application.records.for_scope(scope_id).replace_tags(
        target,
        tuple(tag.root for tag in request.tags),
        expected_etag=_require_artifact_etag(if_match),
        execution_context=_atomic_execution_context(http_request, "replace_artifact_tags")
        if target.family == "atomic-memory"
        else None,
    )
    response.headers["ETag"] = result.etag
    return ArtifactTagSet.model_validate(result.model_dump(mode="json"))


def _tag_family(family: str) -> str:
    if family == BaseArtifactFamily.MEMORY.value:
        raise BaseOperationNotSupportedError("artifact_family", "memory", "collection tags")
    return family


async def get_memory_entry_tags(
    scope_id: _ScopePathId,
    artifact_id: Annotated[str, Path(min_length=1, max_length=128)],
    entry_id: Annotated[str, Path(min_length=1, max_length=128)],
    response: Response,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
    if_none_match: Annotated[str | None, Header(alias="If-None-Match", min_length=1)] = None,
) -> ArtifactTagSet | Response:
    raise BaseOperationNotSupportedError("artifact_family", "memory", "entry tags")


async def replace_memory_entry_tags(
    scope_id: _ScopePathId,
    artifact_id: Annotated[str, Path(min_length=1, max_length=128)],
    entry_id: Annotated[str, Path(min_length=1, max_length=128)],
    request: ReplaceArtifactTagsRequest,
    response: Response,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> ArtifactTagSet:
    raise BaseOperationNotSupportedError("artifact_family", "memory", "entry tags")


def _require_tag_admission(
    request: Request,
    count: int,
    *,
    write: bool,
    location: tuple[str | int, ...],
) -> None:
    """Reject tag arrays beyond the deployment's effective policy, inside the contract ceiling."""

    limits = request.app.state.tag_limits
    limit = limits.max_per_artifact if write else limits.max_query_labels
    if count > limit:
        kind = "Artifact" if write else "query"
        raise RequestValidationError([
            {
                "type": "too_long",
                "loc": location,
                "msg": f"tags must not exceed the deployment's {limit}-label {kind} limit.",
            }
        ])


def _if_none_match_matches(if_none_match: str | None, etag: str) -> bool:
    if if_none_match is None:
        return False
    return any(value.strip().removeprefix("W/") == etag for value in if_none_match.split(","))


def _tag_response(
    result: RuntimeArtifactTagSet,
    response: Response,
    *,
    if_none_match: str | None,
) -> ArtifactTagSet | Response:
    etag = result.etag
    if _if_none_match_matches(if_none_match, etag):
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return ArtifactTagSet.model_validate(result.model_dump(mode="json"))


async def query_artifact_tags(
    scope_id: _ScopePathId,
    request: QueryArtifactTagsRequest,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ArtifactTagPage:
    _require_tag_admission(http_request, len(request.tags), write=False, location=("body", "tags"))
    principal = current_principal()
    caller = (
        f"{principal.type}:{principal.id}"
        if principal is not None
        else sha256(http_request.headers.get("authorization", "anonymous").encode()).hexdigest()
    )
    if current_pat.get() is not None:
        caller = _context_binding_identity()
    if any(
        family.root == BaseArtifactFamily.MEMORY.value for family in request.families or ()
    ) or TagTargetType.MEMORY_ENTRY in (request.target_types or ()):
        raise BaseOperationNotSupportedError("artifact_family", "memory", "tag query")
    query = TagQuery.model_validate_json(request.model_dump_json(exclude_none=True))
    result = await application.records.for_scope(scope_id).query_tags(query, caller=caller)
    return ArtifactTagPage.model_validate(result.model_dump(mode="json"))


async def get_artifact(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    artifact_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[\x21-\x7E]+$")],
    http_request: Request,
    response: Response,
    application: Annotated[ServerApplication, Depends(_require_application)],
    if_none_match: Annotated[
        str | None,
        Header(alias="If-None-Match", min_length=1),
    ] = None,
) -> ArtifactRevision | Response:
    result = await application.records.for_scope(scope_id).get_artifact(
        family,
        artifact_id,
        **(
            {"execution_context": _atomic_execution_context(http_request, GET_ARTIFACT.operation_id)}
            if family == "atomic-memory"
            else {}
        ),
    )
    etag = _artifact_etag(result.revision)
    if _if_none_match_matches(if_none_match, etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return _artifact_revision_response(result)


async def replace_artifact(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    family_name: Annotated[str, Path(alias="family", min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    artifact_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[\x21-\x7E]+$")],
    request: ReplaceArtifactRequest,
    response: Response,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> ArtifactRevision:
    from powercontext.builtin.plugins.families import is_plugin_family

    if is_plugin_family(family_name):
        return await _replace_plugin_artifact(
            scope_id, family_name, artifact_id, response, http_request, application, if_match
        )
    try:
        family = BaseArtifactFamily(family_name)
    except ValueError:
        raise BaseValueNotFoundError("artifact_family", family_name) from None
    if family.value == "memory":
        raise BaseOperationNotSupportedError("artifact_family", "memory", "collection writes")
    expected_etag = _require_artifact_etag(if_match)
    principal = current_principal()
    result = await application.records.for_scope(scope_id).replace_artifact(
        family.value,
        artifact_id,
        expected_etag,
        _artifact_write(request),
        actor_type=None if principal is None else principal.type,
        actor_id=None if principal is None else principal.id,
        **(
            {"execution_context": _atomic_execution_context(http_request, REPLACE_ARTIFACT.operation_id)}
            if family.value == "atomic-memory"
            else {}
        ),
    )
    await _establish_new_memory_entry_owners(
        http_request,
        result,
        previous_entry_ids=frozenset(),
        operation=REPLACE_ARTIFACT.operation_id,
    )
    response.headers["ETag"] = _artifact_etag(result.revision)
    return _artifact_revision_response(result)


PLUGIN_API_JSON_BODY_BYTES = 1024 * 1024


class PluginCallError(Exception):
    """A plugin host outcome that becomes the shared HTTP error envelope."""

    def __init__(self, status_code: int, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status_code
        self.code = code
        self.message = message
        self.details = details


_PLUGIN_OUTCOMES = {
    "not_implemented": (422, "plugin_operation_not_supported", "The plugin does not support this operation."),
    "forbidden": (403, "access_denied", "The caller is not allowed to perform this operation."),
    "not_found": (404, "not_found", "The requested resource was not found."),
    "precondition_failed": (412, "precondition_failed", "The Artifact changed after it was read."),
    "conflict": (409, "conflict", "The Artifact changed after it was read."),
    "contract_violation": (502, "plugin_contract_violation", "The plugin did not complete its agreed write."),
    "model_unavailable": (503, "model_unavailable", "The Server has no model of the kind the plugin needs."),
    "error": (500, "plugin_error", "The plugin failed."),
}


async def _call_plugin_host(
    http_request: Request,
    host: Any,
    method: str,
    *,
    scope_id: str | None,
    payload: dict[str, Any],
    timeout: float,  # noqa: ASYNC109 - forwarded to the host as its deadline
    operation: str,
    body: Any = None,
) -> Any:
    """Forward an authenticated request to the plugin host and translate its outcome."""

    from powercontext.server.plugin_hosts import PluginHostTimeout, PluginHostUnavailable

    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)
    caller = None if access is None else _require_principal()
    audit = None if access is None else _access_audit_context(operation)
    try:
        response = await host.call(
            method, scope_id=scope_id, caller=caller, audit=audit, payload=payload, body=body, timeout=timeout
        )
    except PluginHostUnavailable:
        raise PluginCallError(503, "plugin_unavailable", "The plugin is temporarily unavailable.") from None
    except PluginHostTimeout:
        raise PluginCallError(504, "plugin_timeout", "The plugin did not finish within its time limit.") from None
    if response.outcome == "ok":
        return response.result
    if response.outcome == "invalid_content":
        details = None if response.field is None else {"field": response.field}
        raise PluginCallError(422, "invalid_content", response.message or "The plugin rejected the content.", details)
    if response.outcome == "api_error":
        raise PluginCallError(response.status or 400, response.field or "plugin_error", response.message or "")
    status_code, code, message = _PLUGIN_OUTCOMES[response.outcome]
    raise PluginCallError(status_code, code, message)


def _plugin_family_host(http_request: Request, family: str) -> tuple[Any, Any] | None:
    manager = http_request.app.state.plugin_manager
    return None if manager is None else manager.host_for_family(family)


async def _plugin_governance(
    http_request: Request, scope_id: str, family: str, ids: Sequence[str], result: dict[str, Any]
) -> ArtifactGovernanceResponse:
    """Report the governance the plugin's change committed; a record it left unchanged is read as it is now."""

    committed = {item["ref"]["artifact_id"]: item for item in result["records"]}
    scoped = _merge_scope(http_request, scope_id, family)
    context = _artifact_execution_context(http_request, "get_artifact_governance")
    records = []
    for artifact_id in ids:
        item = committed.get(artifact_id)
        if item is None:
            records.append(_governance_record(await scoped.get(artifact_id, context=context)))
            continue
        records.append(
            ArtifactGovernanceRecord(
                artifact=_artifact_reference(ArtifactRef.model_validate(item["ref"])),
                lifecycle_state=TransportArtifactLifecycleState(item["lifecycle_state"]),
                state_version=item["governance_generation"],
                merged_into_id=item["merged_into_id"],
            )
        )
    return ArtifactGovernanceResponse(changed=True, records=records)


async def _replace_plugin_artifact(
    scope_id: str,
    family: str,
    artifact_id: str,
    response: Response,
    http_request: Request,
    application: ServerApplication,
    if_match: str | None,
) -> ArtifactRevision:
    expected_etag = _require_artifact_etag(if_match)
    # Plugin content is opaque: forward the submitted JSON, not a built-in model's re-serialization.
    body = await http_request.json()
    content = body.get("content") if isinstance(body, dict) else None
    if not isinstance(content, dict) or set(body) != {"content"}:
        raise InvalidBaseAccessRequestError("content", "must be the complete plugin content object")
    prefix, _, number = expected_etag.strip('"').partition(":")
    if prefix != "revision" or not number.isdigit():
        raise ArtifactRevisionPreconditionError(expected_etag, expected_etag)
    expected_revision = int(number)
    found = _plugin_family_host(http_request, family)
    if found is None:
        raise BaseValueNotFoundError("artifact_family", family)
    manifest, host = found
    written = await _call_plugin_host(
        http_request,
        host,
        "update_artifact",
        scope_id=scope_id,
        payload={"artifact_id": artifact_id, "expected_revision": expected_revision, "content": content},
        timeout=manifest.spec.change_timeout_seconds,
        operation=REPLACE_ARTIFACT.operation_id,
    )
    # The revision this change committed, not a head a later write may already have replaced.
    result = await application.records.for_scope(scope_id).get_artifact_revision(
        family, artifact_id, written["artifact"]["ref"]["revision"]
    )
    response.headers["ETag"] = _artifact_etag(result.revision)
    return _artifact_revision_response(result)


async def _create_plugin_artifact(
    scope_id: str,
    request: CreatePluginArtifactRequest,
    response: Response,
    http_request: Request,
    application: ServerApplication,
) -> ArtifactCreated:
    found = _plugin_family_host(http_request, request.family)
    if found is None:
        # Like the other generic routes, a family no loaded plugin provides is an invalid request.
        raise InvalidBaseAccessRequestError("family", "must be a built-in or loaded plugin family")
    manifest, host = found
    result = await _call_plugin_host(
        http_request,
        host,
        "create_artifact",
        scope_id=scope_id,
        payload={"artifact_id": uuid4().hex, "content": request.content},
        timeout=manifest.spec.change_timeout_seconds,
        operation=CREATE_ARTIFACT.operation_id,
    )
    ref = result["artifact"]["ref"]
    created = await application.records.for_scope(scope_id).get_artifact_revision(
        request.family, ref["artifact_id"], ref["revision"]
    )
    response.headers["Location"] = _artifact_location(created)
    response.headers["ETag"] = _artifact_etag(created.revision)
    return _artifact_created_response(created)


async def call_plugin_api(name: str, path: str, http_request: Request) -> Response:  # noqa: C901 - one route from match to response
    """Mount every plugin route under ``/v1/plugins/{name}/api``; the host authorizes and handles it."""

    from starlette.routing import compile_path

    manager = _require_plugin_manager(http_request)
    target = "/" + path
    ceiling = http_request.app.state.plugin_api_max_body_bytes
    runner_version = http_request.headers.get("x-powercontext-plugin-version")
    while True:
        # One plugin version serves the whole request: its route decides how the body is read, and
        # its host receives the call. A reload while the body arrives starts over with the new version.
        manifest = manager.loaded_manifest(name)
        if manifest is None or manifest.spec.api is None:
            raise BaseValueNotFoundError("plugin", name)
        if runner_version is not None and (manifest.source is None or not manifest.source.accepts(runner_version)):
            # A device's copy of the plugin calls its own routes here; versions follow the Source plugin range.
            raise PluginCallError(
                409, "plugin_version_incompatible", "This Server does not accept the plugin version of the caller."
            )
        host = manager.host(name)
        routes = sorted(manifest.spec.api.routes, key=lambda route: "{" in route.path)
        for route in routes:
            if route.method != http_request.method:
                continue
            pattern, _, _ = compile_path(route.path)
            matched = pattern.match(target)
            if matched is not None:
                break
        else:
            raise BaseValueNotFoundError("plugin_route", f"{http_request.method} {target}")
        raw = b""
        if route.body != "none":
            default = PLUGIN_API_JSON_BODY_BYTES if route.body == "json" else ceiling
            limit = min(route.max_body_bytes or default, ceiling)
            declared = http_request.headers.get("content-length", "")
            if declared.isdecimal() and int(declared) > limit:
                raise PluginCallError(413, "request_too_large", "The request body is too large.")
            raw = await http_request.body()
            if len(raw) > limit:
                raise PluginCallError(413, "request_too_large", "The request body is too large.")
        if manager.loaded_manifest(name) is manifest:
            break
    body: Any = None
    if route.body == "json":
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            raise PluginCallError(422, "invalid_json", "The request body is not JSON.") from None
    elif route.body == "binary":
        body = raw
    result = await _call_plugin_host(
        http_request,
        host,
        "api",
        scope_id=None,
        payload={
            "method": route.method,
            "route": route.path,
            "path_params": matched.groupdict(),
            "query": {key: http_request.query_params.getlist(key) for key in http_request.query_params},
        },
        body=body,
        timeout=route.timeout_seconds,
        operation=f"plugin:{name}:{route.handler}",
    )
    kind = result[0]
    if kind == "none":
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    if kind == "binary":
        _, content, content_type, filename = result
        if len(content) > ceiling:
            raise PluginCallError(500, "plugin_error", "The plugin response is too large.")
        headers = {} if filename is None else {"Content-Disposition": f'attachment; filename="{filename}"'}
        return Response(content=content, media_type=content_type, headers=headers)
    return JSONResponse(content=result[1])


async def get_artifact_revision(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    family: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9-]*$")],
    artifact_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[\x21-\x7E]+$")],
    revision: Annotated[int, Path(ge=1)],
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ArtifactRevision:
    result = await application.records.for_scope(scope_id).get_artifact_revision(
        family,
        artifact_id,
        revision,
        **(
            {"execution_context": _atomic_execution_context(http_request, GET_ARTIFACT_REVISION.operation_id)}
            if family == "atomic-memory"
            else {}
        ),
    )
    return _artifact_revision_response(result)


def _source_record_response(value: RuntimeSourceRecord) -> SourceRecord:
    return SourceRecord(
        scope_id=value.scope_id,
        source_type=value.source_type,
        source_id=value.source_id,
        content=value.content,
        metadata=value.metadata,
        position=value.position,
        content_digest=value.content_digest,
    )


def _transport_actor(actor: ArtifactRevisionActor | None) -> TransportAccessPrincipal | None:
    if actor is None:
        return None
    return TransportAccessPrincipal(type=actor.type, id=actor.id)


def _artifact_revision_response(value: RuntimeArtifactRecord) -> ArtifactRevision:
    return ArtifactRevision(
        scope_id=value.scope_id,
        family=value.family,
        artifact_id=value.artifact_id,
        revision=value.revision,
        content=value.content,
        sources=[mapping.source_type_reference(ref) for ref in value.sources],
        artifacts=[mapping.artifact_reference(ref) for ref in value.artifacts],
        content_digest=value.content_digest,
        created_at=value.created_at,
        created_by=_transport_actor(value.created_by),
        restored_from_revision=value.restored_from_revision,
        reason=value.reason,
    )


def _artifact_created_response(value: RuntimeArtifactCreated | RuntimeArtifactRecord) -> ArtifactCreated:
    return ArtifactCreated(
        scope_id=value.scope_id,
        family=ArtifactReadFamily(value.family),
        artifact_id=value.artifact_id,
        revision=value.revision,
        sources=[mapping.source_type_reference(ref) for ref in value.sources],
        artifacts=[mapping.artifact_reference(ref) for ref in value.artifacts],
    )


def _artifact_collection_item_response(value: RuntimeArtifactCollectionItem) -> ArtifactCollectionItem:
    return ArtifactCollectionItem(
        scope_id=value.scope_id,
        family=value.family,
        artifact_id=value.artifact_id,
        revision=value.revision,
        sources=[mapping.source_type_reference(ref) for ref in value.sources],
        artifacts=[mapping.artifact_reference(ref) for ref in value.artifacts],
        content_digest=value.content_digest,
        title=value.title,
        summary=value.summary,
        published_at=value.published_at,
        source_count=value.source_count,
        created_at=value.created_at,
        created_by=_transport_actor(value.created_by),
        restored_from_revision=value.restored_from_revision,
        reason=value.reason,
    )


def _artifact_write(value: CreateBuiltinArtifactRequest | ReplaceArtifactRequest) -> RuntimeArtifactWrite:
    root = value.root
    if isinstance(root, ReplacePluginArtifactRequest):
        raise InvalidBaseAccessRequestError("content", "does not match a built-in Artifact contract")
    content = root.content
    if isinstance(content, TransportHandoffContent):
        content = mapping.runtime_handoff_content(content)
    return RuntimeArtifactWrite(
        prompt_key=value.root.prompt_key.value if isinstance(value.root, CreatePromptArtifactRequest) else None,
        restored_from_revision=getattr(value.root, "restored_from_revision", None),
        reason=getattr(value.root, "reason", None),
        content=cast(
            dict[str, JsonValue],
            content.model_dump(
                mode="json", by_alias=True, exclude_none=not isinstance(value.root.content, TransportHandoffContent)
            ),
        ),
    )


def _source_location(value: RuntimeSourceRecord) -> str:
    source_id = quote(value.source_id, safe="")
    scope_id = quote(value.scope_id, safe="")
    source_type = quote(value.source_type, safe="")
    return f"/v1/scopes/{scope_id}/sources/{source_type}/{source_id}"


def _artifact_location(value: RuntimeArtifactCreated | RuntimeArtifactRecord) -> str:
    artifact_id = quote(value.artifact_id, safe="")
    scope_id = quote(value.scope_id, safe="")
    family = quote(value.family, safe="")
    return f"/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}"


def _artifact_etag(revision: int) -> str:
    return f'"revision:{revision}"'


def _require_artifact_etag(value: str | None) -> str:
    if value is None:
        raise _PreconditionRequiredError
    return value


def _require_report_size(estimated_bytes: int, report: Any) -> None:
    if estimated_bytes <= MAX_HANDOFF_REPORT_BYTES:
        return
    raise HandoffReportTooLargeError(
        estimated_bytes=estimated_bytes,
        selected_scopes=len(report.scopes),
    )


def _source_content_characters(content: JsonValue) -> int:
    """Characters of the stored Content Source text: raw for strings, canonical JSON otherwise."""

    if isinstance(content, str):
        return len(content)
    try:
        return len(rfc8785.dumps(cast(Any, content)).decode("utf-8"))
    except (TypeError, ValueError):
        # Persistence validates JSON content and reports the contract violation.
        return 0


def _require_source_content_length(request: Request, content: JsonValue, location: tuple[str | int, ...]) -> None:
    """Enforce the deployment's effective Content Source limit behind the schema's storage ceiling."""

    limit = request.app.state.source_content_max_chars
    if _source_content_characters(content) > limit:
        raise RequestValidationError([
            {
                "type": "string_too_long",
                "loc": location,
                "msg": f"Content must not exceed the deployment's {limit}-character Source limit.",
            }
        ])


async def capture_content_source(
    request: CaptureContentSourceRequest,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> CaptureContentSourceResponse:
    _reject_reserved_handoff_receipt_content(request.content)
    _require_source_content_length(http_request, request.content, ("body", "content"))
    result = await application.sources.for_scope(request.scope_id).capture(mapping.capture_request(request))
    return mapping.capture_response(result)


async def capture_content_sources(
    request: CaptureContentSourcesRequest,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> CaptureContentSourcesResponse:
    for index, item in enumerate(request.sources):
        _reject_reserved_handoff_receipt_content(item.content)
        _require_source_content_length(http_request, item.content, ("body", "sources", index, "content"))
    results = await application.sources.for_scope(request.scope_id).capture_many(mapping.capture_requests(request))
    return mapping.captures_response(results)


async def capture_working_note(
    request: CaptureWorkingNoteRequest,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> CaptureContentSourceResponse:
    _require_source_content_length(http_request, request.content, ("body", "content"))
    result = await application.sources.for_scope(request.scope_id).capture_working_note(
        mapping.working_note_capture_request(request)
    )
    return mapping.capture_response(result)


async def register_source_definition(
    request: RegisterSourceDefinitionRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> SourceDefinitionManifest:
    result = await application.ingestion.register(mapping.runtime_source_definition_manifest(request.manifest))
    return mapping.source_definition_manifest_response(result)


async def get_connector_checkpoint(
    request: GetConnectorCheckpointRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ConnectorCheckpointState:
    result = await application.ingestion.checkpoint(mapping.connector_checkpoint_request(request))
    return mapping.connector_checkpoint_response(result)


async def submit_source_observation(
    request: SubmitSourceObservationRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> SourceObservationReceipt:
    if request.plugin is not None:
        manifest, host = _accepted_source_plugin(http_request, request.plugin)
        if not any(item["name"] == request.observation.source_type for item in manifest.source_manifests):
            raise PluginCallError(422, "invalid_content", "The Source type does not belong to this plugin.")
        _require_declared_scope(manifest, request.scope_id)
        if host is None:
            raise PluginCallError(503, "plugin_unavailable", "The plugin is temporarily unavailable.")
        # The Server's own plugin version resolves and projects what the runner collected.
        projected = await _call_plugin_host(
            http_request,
            host,
            "project_source",
            scope_id=request.scope_id,
            payload={"observation": request.observation.model_dump(mode="json")},
            timeout=manifest.spec.change_timeout_seconds,
            operation=SUBMIT_SOURCE_OBSERVATION.operation_id,
        )
        request = request.model_copy(update={"observation": type(request.observation).model_validate(projected)})
    result = await application.ingestion.submit(mapping.submit_source_observation_request(request))
    return mapping.source_observation_receipt_response(result)


async def commit_connector_checkpoint(
    request: CommitConnectorCheckpointRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> ConnectorCheckpointState:
    from powercontext.builtin.runtime.models import CollectionCommit

    if request.plugin is not None:
        _accepted_source_plugin(http_request, request.plugin)
    principal = _runner_principal()
    status = request.status
    # Whether the binding is a collection target is decided with the commit, from what is stored; the
    # caller and what it reports go along so that the decision never depends on the request's optional fields.
    collection = CollectionCommit(
        principal_type=principal.type,
        principal_id=principal.id,
        plugin=None if request.plugin is None else request.plugin.name,
        config_version=request.config_version,
        succeeded=None if status is None else status.succeeded,
        error_code=None if status is None else status.error_code,
        error_message=None if status is None else status.error_message,
    )
    runtime_request = mapping.commit_connector_checkpoint_request(request).model_copy(update={"collection": collection})
    result = await application.ingestion.commit(runtime_request)
    return mapping.connector_checkpoint_response(result)


def _caller_id() -> str:
    principal = current_principal()
    return "local" if principal is None else f"{principal.type}:{principal.id}"


def _require_declared_scope(manifest: Any, scope_id: str) -> None:
    """A plugin that declares its Scopes writes Sources only there, whichever path they arrive by."""

    scopes = manifest.spec.scopes
    if scopes is not None and scope_id not in scopes:
        raise PluginCallError(403, "access_denied", "The Scope is outside the plugin's declared scopes.")


def _accepted_source_plugin(http_request: Request, plugin: Any) -> tuple[Any, Any]:
    """The loaded Source plugin a runner used, when this Server accepts the runner's version."""

    found = _require_plugin_manager(http_request).source_plugin(plugin.name)
    if found is None or found[0].source is None or not found[0].source.accepts(plugin.version):
        raise PluginCallError(
            409,
            "plugin_version_incompatible",
            "This Server does not accept the plugin version; upgrade the Server first, then the runner.",
        )
    return found


def _runner_principal() -> Any:
    """The identity a runner is registered under: the authenticated principal's type and identifier."""

    from powercontext.builtin.persistence.source_collection import LOCAL_PRINCIPAL, RunnerPrincipal

    principal = current_principal()
    return LOCAL_PRINCIPAL if principal is None else RunnerPrincipal(principal.type, principal.id)


async def _own_runner(connection: Any, repository: Any, runner: str) -> Any:
    """The registered runner of this name, when the caller is the principal that registered it."""

    from powercontext.builtin.persistence.source_collection import SourceCollectionError

    record = await repository.runner(connection, runner)
    if record is None:
        raise SourceCollectionError(404, "runner_not_registered", "The runner is not registered; register it first.")
    if record.principal != _runner_principal():
        raise SourceCollectionError(
            403, "access_denied", "A runner syncs and reports only as the principal it is registered under."
        )
    return record


async def _runner_assigner(http_request: Request, runner: str, operation: str) -> Any:
    """Authorize deciding what a runner collects; the principal the runner must still belong to at the write.

    A device runner collects with its device's credential, network position, and files, so only the
    principal that registered it, or an administrator, gives it work. The Server's runner is an
    operator's. None means an administrator decided, for whichever principal the runner belongs to.
    """

    from powercontext.builtin.persistence.source_collection import SERVER_RUNNER, SourceCollectionRepository

    if runner == SERVER_RUNNER:
        await _require_server_admin(http_request, operation)
        return None
    caller = _runner_principal()
    async with _require_plugin_manager(http_request).database.transaction() as connection:
        record = await SourceCollectionRepository().runner(connection, runner)
    if record is not None and record.principal != caller:
        await _require_server_admin(http_request, operation)
        return None
    return caller


async def _require_server_admin(http_request: Request, operation: str) -> None:
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)
    if access is None:
        return
    await access.require(
        _require_principal(),
        AccessAction.SERVER_ADMIN,
        ResourceRef.server(access.deployment_id),
        context=_access_audit_context(operation),
    )


def _capability(manager: Any, name: str, version: str | None, error: str | None) -> dict[str, Any]:
    found = manager.source_plugin(name)
    declared = None if found is None else found[0].source
    target = None if declared is None else declared.target
    return {
        "name": name,
        "version": version,
        "error": error,
        "compatible": declared is not None and error is None and version is not None and declared.accepts(version),
        "description": None if target is None else target.description,
        "parameters_schema": None if target is None else target.parameters_schema,
        "identity": None if target is None else {key: list(steps) for key, steps in target.identity.items()},
    }


async def list_source_runners(http_request: Request) -> SourceRunnerPage:
    from powercontext.builtin.persistence.source_collection import SERVER_RUNNER, SourceCollectionRepository

    manager = _require_plugin_manager(http_request)
    async with manager.database.transaction() as connection:
        runners = await SourceCollectionRepository().runners(connection)
    collecting = [
        (name, declared.version)
        for name in sorted(manager.plugins)
        if (manifest := manager.loaded_manifest(name)) is not None
        and (declared := manifest.source) is not None
        and declared.collect is not None
    ]
    items: list[dict[str, Any]] = [
        {
            "runner": SERVER_RUNNER,
            "display_name": SERVER_RUNNER,
            "last_seen_at": None,
            "capabilities": [_capability(manager, name, version, None) for name, version in collecting],
        }
    ]
    for runner in runners:
        if runner.runner == SERVER_RUNNER:
            continue
        capabilities = []
        for item in runner.capabilities:
            version, error = item.get("version"), item.get("error")
            capabilities.append(
                _capability(
                    manager,
                    str(item["name"]),
                    None if version is None else str(version),
                    None if error is None else str(error),
                )
            )
        items.append({
            "runner": runner.runner,
            "display_name": runner.display_name,
            "last_seen_at": runner.last_seen_at,
            "capabilities": capabilities,
        })
    return SourceRunnerPage.model_validate({"items": items})


async def sync_source_runner(
    runner: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$")],
    request: SourceRunnerSyncRequest,
    http_request: Request,
) -> SourceRunnerSyncResult:
    from powercontext.builtin.persistence.connectors import ConnectorCheckpointRepository
    from powercontext.builtin.persistence.source_collection import (
        SERVER_RUNNER,
        TARGET_CHECKPOINT_VERSION,
        SourceCollectionError,
        SourceCollectionRepository,
    )
    from powercontext.sources import ConnectorBinding

    if runner == SERVER_RUNNER:
        raise SourceCollectionError(403, "access_denied", "The name server is reserved for the Server's own runner.")
    manager = _require_plugin_manager(http_request)
    accepted = []
    rejected = []
    for plugin in request.plugins:
        found = manager.source_plugin(plugin.name)
        declared = None if found is None else found[0].source
        if declared is None or declared.collect is None:
            rejected.append({"name": plugin.name, "code": "plugin_not_loaded"})
        elif plugin.error is None and plugin.version is not None and declared.accepts(plugin.version):
            accepted.append(plugin.name)
        elif plugin.error is None:
            rejected.append({"name": plugin.name, "code": "plugin_version_incompatible"})
    repository = SourceCollectionRepository()
    checkpoints = ConnectorCheckpointRepository()
    async with manager.database.transaction() as connection:
        # A sync never creates a runner: the name must be registered, by this principal. The record is
        # held first, so it is not deleted or registered again by someone else before the sync is recorded.
        await repository.lock_runner(connection, runner)
        await _own_runner(connection, repository, runner)
        await repository.record_sync(connection, runner, [plugin.model_dump(mode="json") for plugin in request.plugins])
        targets = []
        for target in await repository.assigned(connection, runner, accepted):
            checkpoint = await checkpoints.load(
                connection,
                ConnectorBinding(
                    scope_id=target.scope_id,
                    binding_id=target.target_id,
                    connector_name=target.capability,
                    connector_version=TARGET_CHECKPOINT_VERSION,
                ),
            )
            targets.append({
                "scope_id": target.scope_id,
                "target_id": target.target_id,
                "capability": target.capability,
                "parameters": target.parameters,
                "config_version": target.config_version,
                "checkpoint": checkpoint,
            })
    return SourceRunnerSyncResult.model_validate({"targets": targets, "rejected": rejected})


async def delete_source_runner(
    runner: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$")],
    http_request: Request,
) -> Response:
    from powercontext.builtin.persistence.source_collection import SourceCollectionError, SourceCollectionRepository

    repository = SourceCollectionRepository()
    database = _require_plugin_manager(http_request).database
    async with database.transaction() as connection:
        record = await repository.runner(connection, runner)
    if record is None:
        raise SourceCollectionError(404, "not_found", "The runner was not found.")
    if record.principal != _runner_principal():
        # Other principals' records are an operator's to remove.
        await _require_server_admin(http_request, DELETE_SOURCE_RUNNER.operation_id)
    async with database.transaction() as connection:
        await repository.delete_runner(connection, record)
    return Response(status_code=204)


def _runner_registration(runner: Any) -> SourceRunnerRegistration:
    return SourceRunnerRegistration(runner=runner.runner, display_name=runner.display_name)


async def register_source_runner(
    request: SourceRunnerRegisterRequest, http_request: Request, response: Response
) -> SourceRunnerRegistration:
    from powercontext.builtin.persistence.source_collection import SourceCollectionRepository

    if (request.name is None) == (request.registration_id is None) or (
        request.name is not None and request.suggested_name is not None
    ):
        raise InvalidBaseAccessRequestError(
            "name", "give either registration_id, optionally with suggested_name, or name"
        )
    repository = SourceCollectionRepository()
    principal = _runner_principal()
    async with _require_plugin_manager(http_request).database.transaction() as connection:
        if request.name is not None:
            runner, created = await repository.register_fixed(connection, principal, request.name)
        else:
            assert request.registration_id is not None  # noqa: S101 - checked above
            runner, created = await repository.register_suggested(
                connection, principal, request.registration_id, request.suggested_name
            )
    if not created:
        response.status_code = 200
    return _runner_registration(runner)


async def update_source_runner(
    runner: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$")],
    request: SourceRunnerUpdateRequest,
    http_request: Request,
) -> SourceRunnerRegistration:
    from powercontext.builtin.persistence.source_collection import SourceCollectionRepository

    async with _require_plugin_manager(http_request).database.transaction() as connection:
        updated = await SourceCollectionRepository().set_display_name(connection, runner, request.display_name.strip())
    return _runner_registration(updated)


def _source_target_response(target: Any) -> SourceTarget:
    return SourceTarget.model_validate({
        "scope_id": target.scope_id,
        "target_id": target.target_id,
        "runner": target.runner,
        "capability": target.capability,
        "target_key": target.target_key,
        "parameters": target.parameters,
        "enabled": target.enabled,
        "config_version": target.config_version,
        "updated_at": target.updated_at,
        "updated_by": target.updated_by,
        "status": vars(target.status),
    })


def _target_key(manager: Any, capability: str, parameters: dict[str, Any]) -> str:
    from powercontext.builtin.portability.bundle import BundleFormatError, require_exportable_target_parameters
    from powercontext.sources.collection import InvalidTargetParameters, target_key, validate_parameters

    found = manager.source_plugin(capability)
    declared = None if found is None else found[0].source
    if declared is None or declared.target is None:
        raise InvalidBaseAccessRequestError("capability", "must be a loaded Source plugin that collects")
    try:
        validate_parameters(declared.target.parameters_schema, parameters)
        key = target_key(capability, parameters, declared.target.identity)
    except InvalidTargetParameters as error:
        raise PluginCallError(422, "invalid_parameters", str(error)) from None
    try:
        # Targets are stored centrally, shown to the Scope's readers, and exported with the Scope.
        require_exportable_target_parameters(parameters)
    except BundleFormatError:
        raise PluginCallError(
            422, "invalid_parameters", "Target parameters cannot hold credentials; the plugin reads them on its runner."
        ) from None
    return key


async def create_source_target(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    request: SourceTargetCreateRequest,
    http_request: Request,
    response: Response,
) -> SourceTarget:
    from powercontext.builtin.persistence.source_collection import SERVER_RUNNER, SourceCollectionRepository

    owner = await _runner_assigner(http_request, request.runner, PC_SOURCE_ADD.operation_id)
    manager = _require_plugin_manager(http_request)
    key = _target_key(manager, request.capability, request.parameters)
    found = manager.source_plugin(request.capability)
    assert found is not None  # noqa: S101 - _target_key refused an unknown capability
    _require_declared_scope(found[0], scope_id)
    async with manager.database.transaction() as connection:
        target, created = await SourceCollectionRepository().add_target(
            connection,
            scope_id=scope_id,
            runner=request.runner,
            capability=request.capability,
            target_key=key,
            parameters=request.parameters,
            actor=_caller_id(),
            owner=owner,
        )
    if not created:
        response.status_code = 200
    elif request.runner == SERVER_RUNNER:
        await manager.request_collection(request.capability, scope_id)
    return _source_target_response(target)


async def list_source_targets(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")], http_request: Request
) -> SourceTargetPage:
    from powercontext.builtin.persistence.source_collection import SourceCollectionRepository

    async with _require_plugin_manager(http_request).database.transaction() as connection:
        targets = await SourceCollectionRepository().targets(connection, scope_id)
    return SourceTargetPage(items=[_source_target_response(target) for target in targets])


async def _managed_target(http_request: Request, scope_id: str, target_id: str, operation: str) -> Any:
    from powercontext.builtin.persistence.source_collection import SERVER_RUNNER, SourceCollectionRepository

    async with _require_plugin_manager(http_request).database.transaction() as connection:
        target = await SourceCollectionRepository().target(connection, scope_id, target_id)
    if target is None:
        raise BaseValueNotFoundError("source_target", target_id)
    if target.runner == SERVER_RUNNER:
        await _require_server_admin(http_request, operation)
    return target


async def update_source_target(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    target_id: Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[0-9a-f]{1,64}$")],
    request: SourceTargetUpdateRequest,
    http_request: Request,
) -> SourceTarget:
    from powercontext.builtin.persistence.source_collection import SourceCollectionRepository

    target = await _managed_target(http_request, scope_id, target_id, PC_SOURCE_TARGET_SET_ENABLED.operation_id)
    manager = _require_plugin_manager(http_request)
    if request.parameters is not None or request.enabled:
        # New parameters and enabling give the runner work, like a new target; disabling does not.
        await _runner_assigner(http_request, target.runner, PC_SOURCE_TARGET_SET_ENABLED.operation_id)
    if (
        request.parameters is not None
        and _target_key(manager, target.capability, request.parameters) != target.target_key
    ):
        # A checkpoint always belongs to one external object; collect another one with a new target.
        raise PluginCallError(422, "identity_immutable", "Identity parameters of a target cannot change.")
    async with manager.database.transaction() as connection:
        updated = await SourceCollectionRepository().update_target(
            connection, target, parameters=request.parameters, enabled=request.enabled, actor=_caller_id()
        )
    return _source_target_response(updated)


async def delete_source_target(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    target_id: Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[0-9a-f]{1,64}$")],
    http_request: Request,
) -> Response:
    from powercontext.builtin.persistence.source_collection import SourceCollectionRepository

    target = await _managed_target(http_request, scope_id, target_id, PC_SOURCE_TARGET_DELETE.operation_id)
    async with _require_plugin_manager(http_request).database.transaction() as connection:
        await SourceCollectionRepository().delete_target(connection, target)
    return Response(status_code=204)


async def transfer_source_target(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    target_id: Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[0-9a-f]{1,64}$")],
    request: SourceTargetTransferRequest,
    http_request: Request,
) -> SourceTarget:
    from powercontext.builtin.persistence.source_collection import SERVER_RUNNER, SourceCollectionRepository

    operation = PC_SOURCE_TARGET_TRANSFER.operation_id
    # Moving a target away from the Server's runner needs what changing it there needs.
    target = await _managed_target(http_request, scope_id, target_id, operation)
    manager = _require_plugin_manager(http_request)
    # Transferring a target is adding it to the destination runner.
    owner = await _runner_assigner(http_request, request.runner, operation)
    async with manager.database.transaction() as connection:
        transferred = await SourceCollectionRepository().transfer_target(
            connection,
            target,
            request.runner,
            reset_checkpoint=bool(request.reset_checkpoint),
            actor=_caller_id(),
            owner=owner,
        )
    if request.runner == SERVER_RUNNER:
        await manager.request_collection(transferred.capability, scope_id)
    return _source_target_response(transferred)


async def flush_memory(
    request: FlushMemoryRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> FlushMemoryResponse:
    result = await _scoped_atomic_memory(application, request.scope_id).flush(
        context=_atomic_execution_context(http_request, FLUSH_MEMORY.operation_id),
    )
    return mapping.flush_response(result)


async def remember_memory(
    request: RememberMemoryRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> MemoryMutationResponse:
    if request.expected_revision is not None:
        raise BaseOperationNotSupportedError("artifact_family", "memory", "collection revision precondition")
    result = await _scoped_atomic_memory(application, request.scope_id).create(
        (AtomicMemoryContent(kind=request.kind, text=request.text, description=request.description),),
        context=_atomic_execution_context(http_request, REMEMBER_MEMORY.operation_id),
    )
    return mapping.mutation_response(result)


async def search_memory(
    request: SearchMemoryRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> SearchMemoryResponse:
    if request.tag_filter is not None:
        _require_tag_admission(
            http_request, len(request.tag_filter.tags), write=False, location=("body", "tag_filter", "tags")
        )
    result = await _scoped_atomic_memory(application, request.scope_id).search(
        request.query,
        mode="text" if request.mode.value == "fts" else request.mode.value,
        limit=request.limit,
        tag_filter=None
        if request.tag_filter is None
        else RuntimeTagFilter.model_validate_json(request.tag_filter.model_dump_json()),
        context=_atomic_execution_context(http_request, SEARCH_MEMORY.operation_id),
    )
    return mapping.search_response(result)


async def query_code(
    scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
    request: CodeQueryRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> CodeQueryResponse:
    try:
        query = RuntimeCodeQueryRequest.model_validate_json(request.model_dump_json(exclude_unset=True))
    except ValueError as error:
        raise CodeError("invalid_code_request", status=422) from error
    result = await application.code.for_scope(scope_id).query(query)
    return CodeQueryResponse.model_validate_json(result.model_dump_json(by_alias=True))


@asynccontextmanager
async def _context_decision_audit(access: AccessControlService | None) -> AsyncIterator[None]:
    if access is None:
        yield
        return
    async with access.defer_decision_audit():
        yield


async def prepare_context(
    request: PrepareContextRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> PrepareContextResult:
    prepared_request = await _with_plugin_sections(
        http_request, request.scope_id, mapping.prepare_context_request(request)
    )
    scoped = application.context.for_scope(request.scope_id)
    reuse_arguments = {"binding_identity": _context_binding_identity()} if request.include_reuse else {}
    from powercontext.server.context_diagnostics import diagnostic_sink

    sink = diagnostic_sink(application)
    if sink is not None:
        reuse_arguments["diagnostic_sink"] = sink
    access = access_control_for_mode(
        http_request.app.state.access_control,
        mode=http_request.app.state.access_mode,
    )
    if access is None:
        result = await scoped.prepare(prepared_request, **reuse_arguments)
    else:

        async def authorize_scopes(scope_ids: tuple[str, ...]) -> None:
            await access.require_all(
                _require_principal(),
                tuple((AccessAction.SCOPE_READ, ResourceRef.scope(scope_id)) for scope_id in scope_ids),
                context=_access_audit_context(PREPARE_CONTEXT.operation_id),
            )

        async with _context_decision_audit(access):
            result = await scoped.prepare(
                prepared_request,
                authorize_scopes=authorize_scopes,
                atomic_context=_atomic_execution_context(http_request, PREPARE_CONTEXT.operation_id),
                **reuse_arguments,
            )
    return mapping.prepare_context_result_response(result)


async def _with_plugin_sections(http_request: Request, scope_id: str, request: Any) -> Any:
    """Fill each plugin section with the plugin's search hits before the Runtime assembles context."""

    assembly = request.assembly
    if assembly is None or all(section.family in BUILTIN_CONTEXT_FAMILIES for section in assembly.sections):
        return request
    sections = []
    for section in assembly.sections:
        if section.family in BUILTIN_CONTEXT_FAMILIES:
            sections.append(section)
            continue
        found = _plugin_family_host(http_request, section.family)
        if found is None:
            raise InvalidBaseAccessRequestError(
                "assembly.sections.family", "must be a built-in or loaded plugin family"
            )
        manifest, host = found
        search = {**(section.search or {}), "query": request.query, "limit": section.limit}
        try:
            result = await _call_plugin_host(
                http_request,
                host,
                "search_artifacts",
                scope_id=scope_id,
                payload={"search": search, "max_bytes": request.max_bytes},
                timeout=manifest.spec.change_timeout_seconds,
                operation=PREPARE_CONTEXT.operation_id,
            )
        except PluginCallError as error:
            if error.status < 500:
                raise
            # An unavailable plugin leaves its section empty; the receipt records the failed search.
            log_safely(
                logger,
                logging.INFO,
                "Plugin context unavailable",
                extra={"event": "context.plugin.unavailable", "reason": error.code},
            )
            sections.append(section.model_copy(update={"search_failed": True}))
            continue
        hits = tuple(
            ContextPluginHit(artifact=ArtifactRef.model_validate(hit["ref"]), text=hit["text"])
            for hit in result["hits"][: section.limit]
        )
        sections.append(section.model_copy(update={"hits": hits}))
    return request.model_copy(update={"assembly": assembly.model_copy(update={"sections": tuple(sections)})})


async def check_context(
    request: CheckContextRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
    x_powercontext_resolve_target: Annotated[bool, Header()] = False,
) -> ContextCheckResult:
    value = request.root
    checked_request = CHECK_CONTEXT_REQUEST.validate_json(value.model_dump_json(by_alias=True, exclude={"scope_id"}))
    scoped = application.context.for_scope(value.scope_id)
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)

    # An endpoint is privileged deployment metadata, not a scope.read response. UDS is not authentication.
    if x_powercontext_resolve_target:
        principal = _require_principal()
        if principal.type != "service" or access is None or value.phase != "before_send":
            raise AccessDeniedError
        await access.require(
            principal,
            AccessAction.GATEWAY_INVOKE,
            ResourceRef.scope(value.scope_id),
            context=_access_audit_context(CHECK_CONTEXT.operation_id),
        )

    async def authorize_scopes(scope_ids: tuple[str, ...]) -> None:
        if access is not None:
            await access.require_all(
                _require_principal(),
                tuple((AccessAction.SCOPE_READ, ResourceRef.scope(scope_id)) for scope_id in scope_ids),
                context=_access_audit_context(CHECK_CONTEXT.operation_id),
            )

    async with _context_decision_audit(access):
        result = await scoped.check(
            checked_request,
            binding_identity=_context_binding_identity(),
            resolve_target=x_powercontext_resolve_target,
            atomic_context=_atomic_execution_context(http_request, CHECK_CONTEXT.operation_id),
            authorize_scopes=authorize_scopes,
        )
    return ContextCheckResult.model_validate_json(result.model_dump_json(by_alias=True, exclude_none=True))


def _context_binding_identity() -> str:
    """Partition short-lived bindings using current trusted authentication only."""
    authentication = current_authentication()
    principal = current_principal()
    facts = {
        "subject": None if principal is None else (principal.type, principal.id),
        "actor": (
            None
            if authentication is None or authentication.actor is None
            else (authentication.actor.type, authentication.actor.id)
        ),
        "groups": [] if authentication is None else sorted(group.id for group in authentication.subject_groups),
        "credential_id": None if authentication is None else authentication.credential_id,
    }
    return sha256(json.dumps(facts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def prepare_bootstrap_context(
    request: BootstrapContextRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> BootstrapContext:
    prepared_request = mapping.bootstrap_context_request(request)
    scoped = application.bootstrap.for_scope(request.scope_id)
    access = access_control_for_mode(
        http_request.app.state.access_control,
        mode=http_request.app.state.access_mode,
    )
    if access is None:
        result = await scoped.prepare(prepared_request)
    else:

        async def authorize_scopes(scope_ids: tuple[str, ...]) -> None:
            await access.require_all(
                _require_principal(),
                tuple((AccessAction.SCOPE_READ, ResourceRef.scope(scope_id)) for scope_id in scope_ids),
                context=_access_audit_context(PREPARE_BOOTSTRAP_CONTEXT.operation_id),
            )

        result = await scoped.prepare(prepared_request, authorize_scopes=authorize_scopes)
    return mapping.bootstrap_context_response(result)


async def record_bootstrap_delivery(
    request: RecordBootstrapDeliveryRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> BootstrapDeliveryReceipt:
    result = await application.bootstrap.for_scope(request.scope_id).record_delivery(
        mapping.record_bootstrap_delivery_request(request)
    )
    return mapping.bootstrap_delivery_response(result)


async def create_work_contract(
    request: CreateWorkContractRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> WorkSourceReceipt:
    result = await application.work.for_scope(request.scope_id).create_contract(
        mapping.create_work_contract_request(request)
    )
    return mapping.work_source_receipt_response(result)


async def handoff_current_work(
    request: HandoffCurrentWorkRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> PreparedWorkHandoff:
    result = await application.work.for_scope(request.scope_id).handoff_current(
        mapping.handoff_current_work_request(request)
    )
    return mapping.prepared_work_handoff_response(result)


async def acknowledge_handoff(
    request: AcknowledgeHandoffRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> HandoffAcknowledgement:
    principal = current_principal()
    if (
        http_request.app.state.access_control is not None
        and request.status.value == "accepted"
        and principal is not None
        and request.receiver != principal.id
    ):
        raise AccessInvalidRequestError("receiver-principal")
    access = access_control_for_mode(http_request.app.state.access_control, mode=http_request.app.state.access_mode)
    identity = None
    if access is not None:
        # Reserve attribution before capturing the Source so a failed write or a
        # concurrent replay cannot attach another Principal to this receipt ID.
        identity = await access.record_receipt_identity(
            HandoffReceiptIdentity(
                request.scope_id, request.source_id, _require_principal(), request.receiver == _require_principal().id
            )
        )
    result = await application.work.for_scope(request.scope_id).acknowledge(
        mapping.acknowledge_handoff_request(request)
    )
    if identity is not None and access is not None:
        # A reservation prevents concurrent attribution changes. This second,
        # durable event proves that the receipt Source was actually committed.
        identity = await access.commit_receipt_identity(identity)
    response = mapping.handoff_acknowledgement_response(result)
    if identity is not None:
        response.receipt_identity = _receipt_identity_response(identity)
    return response


def _receipt_identity_response(identity: HandoffReceiptIdentity) -> TransportHandoffReceiptIdentity:
    return TransportHandoffReceiptIdentity(
        principal=_access_principal_response(identity.principal),
        receiver_identity_matches=identity.receiver_identity_matches,
    )


def _is_handoff_receipt_content(content: JsonValue) -> bool:
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (ValueError, RecursionError):
            return False
    return isinstance(content, dict) and content.get("schema") == "powercontext.handoff-receipt.v1"


def _reject_reserved_handoff_receipt_content(content: JsonValue) -> None:
    if _is_handoff_receipt_content(content):
        raise InvalidBaseAccessRequestError("content", "uses a server-reserved handoff receipt schema")


async def record_task_outcome(
    request: RecordTaskOutcomeRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> WorkSourceReceipt:
    result = await application.work.for_scope(request.scope_id).record_outcome(
        mapping.record_task_outcome_request(request)
    )
    return mapping.work_source_receipt_response(result)


async def prepare_handoff(
    request: PrepareHandoffRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> TransportHandoffDraft:
    result = await application.handoff.for_scope(request.scope_id).prepare(mapping.prepare_handoff_request(request))
    return mapping.handoff_draft_response(result)


async def activate_handoff(
    request: ActivateHandoffRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> TransportHandoffActivation:
    result = await application.handoff.for_scope(request.scope_id).activate(mapping.activate_handoff_request(request))
    return mapping.handoff_activation_response(result)


async def finalize_handoff(
    request: FinalizeHandoffRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> TransportPreparedHandoff:
    result = await application.handoff.for_scope(request.scope_id).finalize(
        mapping.runtime_handoff_draft(request.draft)
    )
    return mapping.prepared_handoff_response(result)


async def commit_handoff(
    request: CommitHandoffRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> CommittedHandoff:
    access = _transactional_owner_access(http_request)
    principal = _require_principal() if access is not None else None
    context = _access_audit_context(COMMIT_HANDOFF.operation_id)
    committed = False

    async def on_commit(connection, artifact):
        nonlocal committed
        if access is None:
            return
        if principal is None:
            raise AccessIdentityRequiredError
        if artifact.revision == 1:
            await owner_write_access(access, connection).establish_artifact_owner(
                ResourceRef.artifact(request.scope_id, family="handoff", artifact_id=artifact.artifact_id),
                principal,
                idempotency_key=bounded_idempotency_key("handoff-owner", request.scope_id, artifact.artifact_id),
                context=context,
            )
        committed = True

    result = await application.handoff.for_scope(request.scope_id).commit(
        mapping.runtime_prepared_handoff(request.handoff),
        **({"on_commit": on_commit} if access is not None else {}),
    )
    await flush_owner_writes()
    if access is None and result.revision == 1:
        await _establish_created_owner(
            http_request,
            ResourceRef.artifact(
                request.scope_id,
                family="handoff",
                artifact_id=result.artifact_id,
            ),
            idempotency_key=bounded_idempotency_key("handoff-owner", request.scope_id, result.artifact_id),
            operation=COMMIT_HANDOFF.operation_id,
        )
    elif access is not None and not committed:
        resource = ResourceRef.artifact(request.scope_id, family="handoff", artifact_id=result.artifact_id)
        await flush_owner_writes(artifact=resource)
        if await access.artifact_owner(resource) is None:
            raise AccessUnavailableError("artifact_owner_pending")
    return mapping.committed_handoff_response(result)


async def continue_handoff(
    request: ContinueHandoffRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> TransportHandoffResolution:
    handoff = application.handoff.for_scope(request.scope_id)
    if request.selection is HandoffSelection.LATEST:
        _require_handoff_selection(request, prepared=False, revision=False)
        result = await handoff.continue_latest()
    elif request.selection is HandoffSelection.PREPARED:
        _require_handoff_selection(request, prepared=True, revision=False)
        prepared = request.prepared
        if prepared is None:
            raise InvalidRuntimeRequestError("handoff-selection")
        result = await handoff.continue_from(mapping.runtime_prepared_handoff(prepared))
    else:
        _require_handoff_selection(request, prepared=False, revision=True)
        revision = request.revision
        if revision is None:
            raise InvalidRuntimeRequestError("handoff-selection")
        result = await handoff.continue_from(mapping.runtime_artifact_reference(revision))
    return mapping.handoff_resolution_response(result)


async def prepare_handoff_hint(
    request: PrepareHandoffHintRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> PreparedContext:
    try:
        action = PrepareHandoffHint(
            selection=request.selection.value,
            prepared=None if request.prepared is None else mapping.runtime_prepared_handoff(request.prepared),
            revision=None if request.revision is None else mapping.runtime_artifact_reference(request.revision),
            max_bytes=request.max_bytes,
        )
    except ValueError as error:
        raise InvalidRuntimeRequestError("handoff-hint") from error
    result = await application.handoff.for_scope(request.scope_id).hint(action)
    return mapping.prepared_context_response(result)


async def get_memory_capacity(
    request: GetMemoryCapacityRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> MemoryCapacity:
    raise BaseOperationNotSupportedError("artifact_family", "memory", "collection capacity")


async def list_memory_entries(
    request: ListMemoryEntriesRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> ListMemoryEntriesResponse:
    if request.tag_filter is not None:
        _require_tag_admission(
            http_request, len(request.tag_filter.tags), write=False, location=("body", "tag_filter", "tags")
        )
    result = await _scoped_atomic_memory(application, request.scope_id).list(
        states=("active", "forgotten", "merged", "retired") if request.include_inactive else ("active",),
        limit=request.limit,
        cursor=request.cursor,
        tag_filter=None
        if request.tag_filter is None
        else RuntimeTagFilter.model_validate_json(request.tag_filter.model_dump_json()),
        context=_atomic_execution_context(http_request, LIST_MEMORY_ENTRIES.operation_id),
    )
    return mapping.entries_response(result)


async def get_memory_entry(
    request: GetMemoryEntryRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> GetMemoryEntryResponse:
    if request.target is None:
        raise BaseOperationNotSupportedError("artifact_family", "memory", "citation read")
    artifact_id = legacy_entry_artifact_id(
        request.scope_id, request.target.root.artifact_id, request.target.root.entry_id
    )
    result = await _scoped_atomic_memory(application, request.scope_id).get(
        artifact_id,
        context=_atomic_execution_context(http_request, GET_MEMORY_ENTRY.operation_id),
    )
    return GetMemoryEntryResponse(root=atomic_record_response(result))


async def revise_memory_entry(
    request: ReviseMemoryEntryRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> MemoryMutationResponse:
    raise BaseOperationNotSupportedError("artifact_family", "memory", "citation revise")


async def retire_memory_entry(
    request: RetireMemoryEntryRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> MemoryMutationResponse:
    raise BaseOperationNotSupportedError("artifact_family", "memory", "citation retire")


async def list_memory_changes(
    request: ListMemoryChangesRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ListMemoryChangesResponse:
    raise BaseOperationNotSupportedError("artifact_family", "memory", "continuous collection changes")


def _scoped_atomic_memory(application: ServerApplication, scope_id: str):
    if application.atomic_memory is None:
        raise BaseOperationNotSupportedError("artifact_family", "atomic-memory", "runtime application")
    return application.atomic_memory.for_scope(scope_id)


def _atomic_execution_context(request: Request, operation: str) -> ArtifactSearchExecutionContext | None:
    application = _require_application(request)
    access = access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode)
    if access is None:
        if getattr(application, "atomic_memory", None) is None:
            raise BaseOperationNotSupportedError("artifact_family", "atomic-memory", "runtime application")
        return None
    return ArtifactSearchExecutionContext(
        principal=_require_principal(), access=access, audit=_access_audit_context(operation)
    )


def _atomic_memory_domain_access(payload: Mapping[str, Any], _deployment_id: str):
    # Dynamic impact and read filtering are authorized by the domain service.
    return ()


def _artifact_merge_domain_access(payload: Mapping[str, Any], _deployment_id: str):
    # Every input, result and restored group is authorized by the shared merge service.
    return ()


def _atomic_memory_state_access(payload: Mapping[str, Any], _deployment_id: str):
    return (
        (
            AccessAction.ARTIFACT_READ,
            ResourceRef.artifact(
                _nested_request_value(payload, "scope_id"),
                family="atomic-memory",
                artifact_id=_nested_request_value(payload, "artifact_id"),
            ),
        ),
    )


def _bind_evidence_access(
    application: ServerApplication | BuiltinRuntime | None,
    access: AccessControlService | None,
    mode: str,
) -> None:
    if mode == "enforced" and isinstance(access, AccessControlService) and isinstance(application, BuiltinRuntime):
        DreamAccess(access).bind(application)


def _dream_principal(request: Request) -> str:
    if request.app.state.access_mode == "disabled":
        return "runtime"
    principal = _require_principal()
    return principal_identity(principal)


async def create_dream_run(
    scope_id: _ScopePathId,
    request: CreateDreamRunRequest,
    response: Response,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> DreamRun:
    if request.operation.value not in LEGACY_DREAM_OPERATIONS:
        require_extended_dream(http_request)
    result = await application.dream.for_scope(scope_id, principal_id=_dream_principal(http_request)).create(
        RuntimeCreateDreamRunRequest.model_validate_json(request.model_dump_json(exclude_unset=True)),
    )
    response.status_code = 200 if result.terminal else 202
    return DreamRun.model_validate_json(result.model_dump_json())


async def get_dream_run(
    scope_id: _ScopePathId,
    run_id: Annotated[str, Path(min_length=1, max_length=64)],
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> DreamRun:
    result = await application.dream.for_scope(scope_id, principal_id=_dream_principal(http_request)).get(
        RuntimeGetDreamRunRequest(run_id=run_id),
    )
    return DreamRun.model_validate_json(result.model_dump_json())


def _list_dreams_query(
    http_request: Request,
    status: str | None = None,
    operation: str | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ListDreamRunsRequest:
    _require_strict_query(http_request, {"status", "operation", "cursor", "limit"})
    return ListDreamRunsRequest.model_validate({
        "status": status,
        "operation": operation,
        "cursor": cursor,
        "limit": limit,
    })


async def get_artifact_processing_status(
    scope_id: _ScopePathId,
    family: Annotated[str, Query(min_length=1, max_length=128)],
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> ArtifactProcessingStatusResponse | JSONResponse:
    from powercontext.builtin.runtime.atomic_memory import deferred_decision_audit

    _require_strict_query(http_request, {"family"})
    if not isinstance(application, BuiltinRuntime):
        return _error_response(
            503,
            code="processing_status_unavailable",
            message="This application does not provide passive processing inspection.",
        )
    context = _artifact_execution_context(http_request, GET_ARTIFACT_PROCESSING_STATUS.operation_id)
    async with deferred_decision_audit(context):
        result = await ProcessingStatusApplication(application).for_scope(scope_id).status(family, context=context)
    return processing_status_response(result)


async def list_dream_runs(
    scope_id: _ScopePathId,
    request: Annotated[ListDreamRunsRequest, Depends(_list_dreams_query)],
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> DreamRunPage:
    result = await application.dream.for_scope(scope_id, principal_id=_dream_principal(http_request)).list(
        RuntimeListDreamRunsRequest.model_validate_json(request.model_dump_json(exclude_unset=True)),
    )
    return DreamRunPage.model_validate_json(result.model_dump_json())


async def propose_experience(
    request: ProposeExperienceRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> Candidate:
    result = await application.experience.for_scope(request.scope_id).propose(
        mapping.propose_experience_request(request),
        **_candidate_owner_commit(http_request, request.scope_id),
    )
    await _attest_candidate_owner(
        http_request,
        scope_id=request.scope_id,
        candidate_id=result.candidate_id,
        family=result.family,
        target=result.target,
    )
    return await _candidate_response(http_request, request.scope_id, result)


async def generate_experience(
    request: GenerateExperienceRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> GeneratedCandidateResponse:
    result = await application.experience.for_scope(request.scope_id).generate(
        mapping.generate_experience_request(request),
        **_candidate_owner_commit(http_request, request.scope_id),
    )
    if result.candidate is not None:
        await _attest_candidate_owner(
            http_request,
            scope_id=request.scope_id,
            candidate_id=result.candidate.candidate_id,
            family=result.candidate.family,
            target=result.candidate.target,
        )
    response = mapping.generated_candidate_response(result)
    if result.candidate is not None:
        response.candidate = await _candidate_response(http_request, request.scope_id, result.candidate)
    return response


async def get_experience(
    request: GetExperienceRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ExperienceArtifact:
    result = await application.experience.for_scope(request.scope_id).get(mapping.get_experience_request(request))
    return mapping.experience_response(result)


async def propose_skill(
    request: ProposeSkillRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> Candidate:
    result = await application.skill.for_scope(request.scope_id).propose(
        mapping.propose_skill_request(request), **_candidate_owner_commit(http_request, request.scope_id)
    )
    await _attest_candidate_owner(
        http_request,
        scope_id=request.scope_id,
        candidate_id=result.candidate_id,
        family=result.family,
        target=result.target,
    )
    return await _candidate_response(http_request, request.scope_id, result)


async def generate_skill(
    request: GenerateSkillRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> GeneratedCandidateResponse:
    result = await application.skill.for_scope(request.scope_id).generate(
        mapping.generate_skill_request(request), **_candidate_owner_commit(http_request, request.scope_id)
    )
    if result.candidate is not None:
        await _attest_candidate_owner(
            http_request,
            scope_id=request.scope_id,
            candidate_id=result.candidate.candidate_id,
            family=result.candidate.family,
            target=result.candidate.target,
        )
    response = mapping.generated_candidate_response(result)
    if result.candidate is not None:
        response.candidate = await _candidate_response(http_request, request.scope_id, result.candidate)
    return response


async def get_skill(
    request: GetSkillRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> SkillArtifact:
    result = await application.skill.for_scope(request.scope_id).get(mapping.get_skill_request(request))
    return mapping.skill_response(result)


async def list_managed_skills(
    request: ListManagedSkillsRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ListManagedSkillsResponse:
    scoped = application.skill.for_scope(request.scope_id)
    search = getattr(scoped, "search_library", partial(search_skill_library, scoped))
    values = await search(
        "" if request.query is None else request.query,
        request.limit,
        include_deprecated=request.include_deprecated,
    )
    return ListManagedSkillsResponse(
        skills=[mapping.managed_skill_library_entry(skill, governance) for skill, governance in values[: request.limit]]
    )


async def update_skill_lifecycle(
    request: UpdateSkillLifecycleRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> SkillGovernance:
    result = await application.skill.for_scope(request.scope_id).update_lifecycle(
        request.artifact_id,
        request.expected_generation,
        ArtifactLifecycleState(request.lifecycle_state.value),
        request.replacement_artifact_id,
    )
    return mapping.skill_governance(result)


async def get_skill_package_manifest(
    request: GetSkillPackageRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> SkillPackageManifest:
    package = await application.skill.for_scope(request.scope_id).package(
        mapping.runtime_artifact_reference(request.artifact)
    )
    return _skill_package_manifest(package)


async def download_skill_package(
    request: GetSkillPackageRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> SkillPackageDownload:
    package = await application.skill.for_scope(request.scope_id).package(
        mapping.runtime_artifact_reference(request.artifact)
    )
    return SkillPackageDownload(
        package=package.reference.model_dump(mode="json"),
        archive_base64=base64.b64encode(package.archive_bytes).decode("ascii"),
    )


async def propose_skill_package(
    request: ProposeSkillPackageRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> Candidate:
    try:
        archive_bytes = base64.b64decode(request.archive_base64, validate=True)
    except (binascii.Error, ValueError) as error:
        raise InvalidRuntimeRequestError("skill-package-base64") from error
    try:
        candidate = await application.skill.for_scope(request.scope_id).upload_package(
            archive_bytes,
            request.reason,
            None if request.target is None else mapping.runtime_artifact_reference(request.target),
            **_candidate_owner_commit(http_request, request.scope_id),
        )
    except ValueError as error:
        raise InvalidRuntimeRequestError("skill-package") from error
    await _attest_candidate_owner(
        http_request,
        scope_id=request.scope_id,
        candidate_id=candidate.candidate_id,
        family=candidate.family,
        target=candidate.target,
    )
    return await _candidate_response(http_request, request.scope_id, candidate)


async def record_skill_usage(
    request: RecordSkillUsageRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> CaptureContentSourceResponse:
    try:
        receipt = await application.skill.for_scope(request.scope_id).record_usage(
            SkillUsageCapture(
                observation_id=request.observation_id,
                skill_ref=mapping.runtime_artifact_reference(request.skill_ref),
                package_digest=request.package_digest,
                target_id=request.target_id,
                selected=request.selected,
                invoked=ObservedInvocation(request.invoked.value),
                validation=ObservedValidation(request.validation.value),
                outcome=ObservedOutcome(request.outcome.value),
                task_source=(
                    None if request.task_source is None else mapping.runtime_source_reference(request.task_source)
                ),
                environment_fingerprint=request.environment_fingerprint,
            )
        )
    except ValueError as error:
        raise InvalidRuntimeRequestError("skill-usage") from error
    return mapping.capture_response(receipt)


async def create_remote_skill_target(
    request: CreateRemoteSkillTargetRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> RemoteSkillTargetEnrollment:
    enrollment = await application.remote_skills.create_target(
        request.scope_id,
        request.agent_kind.value,
        request.display_name,
    )
    expires_at = enrollment.target.enrollment_expires_at
    if expires_at is None:
        raise RuntimeError("pending remote target is missing enrollment expiry")  # noqa: TRY003
    return RemoteSkillTargetEnrollment(
        target=_remote_skill_target(enrollment.target),
        enrollment_code=enrollment.enrollment_code.get_secret_value(),
        enrollment_expires_at=_aware_datetime(expires_at),
    )


async def list_remote_skill_targets(
    request: ListRemoteSkillTargetsRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ListRemoteSkillTargetsResponse:
    statuses = await application.remote_skills.list_targets(
        request.scope_id,
        target_id=request.target_id,
        limit=request.limit,
    )
    return ListRemoteSkillTargetsResponse(targets=[_remote_skill_target_status(value) for value in statuses])


async def enroll_remote_skill_target(
    request: EnrollRemoteSkillTargetRequest,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> RemoteSkillTargetCredential:
    _require_secure_remote_transport(http_request)
    credential = await application.remote_skills.enroll(
        request.enrollment_code,
        request.installation_id,
        request.receiver_version,
        request.environment_fingerprint,
        request.machine_hostname,
        request.workspace_name,
    )
    return RemoteSkillTargetCredential.model_validate({
        "scope_id": credential.scope_id,
        "target_id": credential.target_id,
        "agent_kind": credential.agent_kind,
        "credential": credential.credential.get_secret_value(),
    })


async def rename_remote_skill_target(
    request: RenameRemoteSkillTargetRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> RemoteSkillTarget:
    target = await application.remote_skills.rename_target(
        request.scope_id,
        request.target_id,
        request.expected_generation,
        request.display_name,
    )
    return _remote_skill_target(target)


async def revoke_remote_skill_target(
    request: RevokeRemoteSkillTargetRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> RemoteSkillTarget:
    target = await application.remote_skills.revoke_target(
        request.scope_id,
        request.target_id,
        request.expected_generation,
    )
    return _remote_skill_target(target)


async def publish_remote_skill(
    request: PublishRemoteSkillRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> RemoteSkillPublication:
    publication = await application.remote_skills.publish(
        request.scope_id,
        request.target_id,
        mapping.runtime_artifact_reference(request.artifact),
        request.expected_generation,
        allow_deprecated=request.allow_deprecated,
    )
    return _remote_skill_publication(publication)


async def unpublish_remote_skill(
    request: UnpublishRemoteSkillRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> RemoteSkillPublication:
    publication = await application.remote_skills.unpublish(
        request.scope_id,
        request.target_id,
        request.artifact_id,
        request.expected_generation,
    )
    return _remote_skill_publication(publication)


async def reconcile_remote_skills(
    request: ReconcileRemoteSkillsRequest,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ReconcileRemoteSkillsResponse:
    _require_secure_remote_transport(http_request)
    credential = _target_credential(http_request)
    observations = tuple(
        DomainRemoteSkillObservation.model_validate(observation.model_dump(mode="json"))
        for observation in request.observations
    )
    result = await application.remote_skills.reconcile(
        credential,
        observations,
        request.receiver_version,
        request.environment_fingerprint,
    )
    return ReconcileRemoteSkillsResponse(
        scope_id=result.scope_id,
        target_id=result.target_id,
        actions=[RemoteSkillAction.model_validate(action.model_dump(mode="json")) for action in result.actions],
    )


async def download_remote_skill_package(
    request: DownloadRemoteSkillPackageRequest,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> SkillPackageDownload:
    _require_secure_remote_transport(http_request)
    package = await application.remote_skills.download(
        _target_credential(http_request),
        request.generation,
        mapping.runtime_artifact_reference(request.artifact),
        SkillPackageRef.model_validate(request.package.model_dump(mode="json")),
    )
    return SkillPackageDownload(
        package=package.reference.model_dump(mode="json"),
        archive_base64=base64.b64encode(package.archive_bytes).decode("ascii"),
    )


async def record_remote_skill_receipt(
    request: RecordRemoteSkillReceiptRequest,
    http_request: Request,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> RemoteSkillReceiptResponse:
    _require_secure_remote_transport(http_request)
    try:
        receipt = DomainRemoteSkillReceipt.model_validate(request.model_dump(mode="json"))
    except ValueError as error:
        raise InvalidRuntimeRequestError("remote-skill-receipt") from error
    result = await application.remote_skills.receipt(_target_credential(http_request), receipt)
    return RemoteSkillReceiptResponse(
        accepted=result.accepted,
        stale=result.stale,
        publication=_remote_skill_publication(result.publication),
    )


def _remote_skill_target(target: RemoteAgentSkillTarget) -> RemoteSkillTarget:
    return RemoteSkillTarget.model_validate({
        "scope_id": target.scope_id,
        "target_id": target.target_id,
        "display_name": target.display_name,
        "agent_kind": target.agent_kind,
        "installation_scope": target.installation_scope,
        "delivery_mode": target.delivery_mode,
        "installation_id": target.installation_id,
        "state": target.state.value,
        "receiver_version": target.receiver_version,
        "environment_fingerprint": target.environment_fingerprint,
        "machine_hostname": target.machine_hostname,
        "workspace_name": target.workspace_name,
        "last_seen_at": None if target.last_seen_at is None else _aware_datetime(target.last_seen_at),
        "generation": target.generation,
    })


def _remote_skill_target_status(status: DomainRemoteSkillTargetStatus) -> RemoteSkillTargetStatus:
    return RemoteSkillTargetStatus(
        target=_remote_skill_target(status.target),
        publications=[_remote_skill_publication(publication) for publication in status.publications],
    )


def _remote_skill_publication(publication: SkillPublication) -> RemoteSkillPublication:
    return RemoteSkillPublication.model_validate({
        "scope_id": publication.scope_id,
        "target_id": publication.target_id,
        "artifact_id": publication.artifact_id,
        "desired_state": publication.desired_state.value,
        "desired_revision": publication.desired_revision,
        "desired_tree_digest": publication.desired_tree_digest,
        "observed_revision": publication.observed_revision,
        "observed_tree_digest": publication.observed_tree_digest,
        "observed_generation": publication.observed_generation,
        "state": publication.state.value,
        "last_error_code": publication.last_error_code,
        "observed_at": None if publication.observed_at is None else _aware_datetime(publication.observed_at),
        "generation": publication.generation,
    })


async def _authenticate_remote_skill_request(request: Request) -> Response | None:
    try:
        _require_secure_remote_transport(request)
        if request.scope["path"] == ENROLL_REMOTE_SKILL_TARGET.path:
            # The one-time enrollment code is in the size-limited JSON body.
            return None
        # The Receiver operation checks the credential again within its transaction.
        credential = _target_credential(request)
        await _require_application(request).remote_skills.authenticate_target(credential)
    except (_RuntimeNotReadyError, PowerContextError, PersistenceError) as error:
        return _application_error_response(error)
    return None


def _target_credential(request: Request) -> str:
    authorization = request.headers.get("authorization")
    if authorization is None:
        raise RemoteTargetAuthenticationError("the target credential is missing")  # noqa: TRY003
    scheme, separator, credential = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer" or not credential:
        raise RemoteTargetAuthenticationError("the target credential is invalid")  # noqa: TRY003
    return credential


def _require_secure_remote_transport(request: Request, *, reason: str = "remote-skill-https") -> None:
    if request.url.scheme.casefold() == "https":
        return
    peer = request.client
    if peer is not None and _loopback_peer(peer.host):
        return
    if request.app.state.allow_insecure_remote_http:
        return
    raise InvalidRuntimeRequestError(reason)


def _loopback_peer(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _aware_datetime(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _skill_package_manifest(package: SkillPackageSnapshot) -> SkillPackageManifest:
    return SkillPackageManifest(
        package=package.reference.model_dump(mode="json"),
        name=package.metadata.name,
        description=package.metadata.description,
        license=package.metadata.license,
        compatibility=package.metadata.compatibility,
        metadata=package.metadata.metadata,
        allowed_tools=package.metadata.allowed_tools,
        files=[
            SkillPackageFile(
                path=entry.path,
                digest=entry.digest,
                size=entry.size,
                media_type=entry.media_type,
                executable=bool(entry.mode & 0o111),
            )
            for entry in package.entries
        ],
    )


async def _validate_shareable_resource(application: ServerApplication | None, resource: ResourceRef) -> None:
    if resource.type is not AccessResourceType.ARTIFACT:
        return
    if application is None:
        raise _RuntimeNotReadyError
    profile = artifact_family_profile(resource)
    identity = resource.identity
    if identity is None or resource.scope_id is None:
        raise AccessInvalidRequestError("artifact-identity")
    artifact = ArtifactRef(
        family=identity.family,
        artifact_id=identity.artifact_id,
        revision=1,
    )
    if profile.family == "handoff":
        await application.handoff.for_scope(resource.scope_id).revision(artifact)
        return
    if profile.family == "memory":
        raise BaseOperationNotSupportedError("artifact_family", "memory", "collection share target")
    if profile.family == "atomic-memory":
        await application.records.for_scope(resource.scope_id).get_artifact("atomic-memory", identity.artifact_id)
        return
    if profile.family in {"experience", "skill", "profile"}:
        await _validate_shareable_managed_artifact(
            application,
            resource.scope_id,
            cast(Literal["experience", "skill", "profile"], profile.family),
            artifact,
        )
        return
    raise AccessInvalidRequestError("artifact-family-disabled")


async def _validate_shareable_managed_artifact(
    application: ServerApplication,
    scope_id: str,
    family: Literal["experience", "skill", "profile"],
    artifact: ArtifactRef,
) -> None:
    if family == "experience":
        await application.experience.for_scope(scope_id).get(RuntimeGetExperienceRequest(artifact=artifact))
    elif family == "skill":
        await application.skill.for_scope(scope_id).get(RuntimeGetSkillRequest(artifact=artifact))
    else:
        await application.records.for_scope(scope_id).get_artifact("profile", artifact.artifact_id)


async def _establish_created_owner(
    request: Request,
    resource: ResourceRef,
    *,
    idempotency_key: str,
    operation: str,
) -> None:
    access = access_control_for_mode(
        request.app.state.access_control,
        mode=request.app.state.access_mode,
    )
    if access is None:
        return
    await access.establish_artifact_owner(
        resource,
        _require_principal(),
        idempotency_key=idempotency_key,
        context=_access_audit_context(operation),
    )


async def _establish_base_artifact_owners(
    request: Request,
    application: ServerApplication,
    result: RuntimeArtifactCreated,
) -> None:
    if _transactional_owner_access(request) is not None:
        await flush_owner_writes()
        return
    if result.family in {"topic-memory", "atomic-memory"}:
        return
    if access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode) is None:
        return
    resource = ResourceRef.artifact(result.scope_id, family=result.family, artifact_id=result.artifact_id)
    if result.family != BaseArtifactFamily.MEMORY.value:
        await _establish_created_owner(
            request,
            resource,
            idempotency_key=_base_owner_idempotency_key(resource),
            operation=CREATE_ARTIFACT.operation_id,
        )
        return
    artifact = await application.records.for_scope(result.scope_id).get_artifact(result.family, result.artifact_id)
    await _establish_new_memory_entry_owners(
        request,
        artifact,
        previous_entry_ids=frozenset(),
        operation=CREATE_ARTIFACT.operation_id,
    )


async def _establish_new_memory_entry_owners(
    request: Request,
    result: RuntimeArtifactRecord,
    *,
    previous_entry_ids: frozenset[str],
    operation: str,
) -> None:
    if result.family != BaseArtifactFamily.MEMORY.value:
        return
    for entry_id in sorted(_memory_manifest_entry_ids(result) - previous_entry_ids):
        resource = ResourceRef.artifact(
            result.scope_id,
            family=result.family,
            artifact_id=result.artifact_id,
            selector=MemoryEntrySelector(entry_id=entry_id),
        )
        await _establish_created_owner(
            request,
            resource,
            idempotency_key=_base_owner_idempotency_key(resource),
            operation=operation,
        )


def _memory_manifest_entry_ids(result: RuntimeArtifactRecord) -> frozenset[str]:
    manifest = result.content.get("manifest")
    entries = manifest.get("entries") if isinstance(manifest, Mapping) else None
    if not isinstance(entries, list):
        raise AccessUnavailableError
    entry_ids: set[str] = set()
    for entry in entries:
        entry_id = entry.get("entry_id") if isinstance(entry, Mapping) else None
        if not isinstance(entry_id, str) or not entry_id or entry_id in entry_ids:
            raise AccessUnavailableError
        entry_ids.add(entry_id)
    return frozenset(entry_ids)


def _base_owner_idempotency_key(resource: ResourceRef) -> str:
    return f"base-artifact-owner:{sha256(resource.key.encode()).hexdigest()}"


async def _attest_candidate_owner(
    request: Request,
    *,
    scope_id: str,
    candidate_id: str,
    family: str,
    target: ArtifactRef | None,
) -> None:
    if _transactional_owner_access(request) is not None:
        await flush_owner_writes()
        return
    access = access_control_for_mode(
        request.app.state.access_control,
        mode=request.app.state.access_mode,
    )
    if access is None:
        return
    logical_target = (
        None
        if target is None
        else ResourceRef.artifact(
            scope_id,
            family=target.family,
            artifact_id=target.artifact_id,
        )
    )
    await access.attest_candidate_owner(
        scope_id=scope_id,
        candidate_id=candidate_id,
        family=family,
        proposed_owner=_require_principal(),
        target=logical_target,
        idempotency_key=bounded_idempotency_key("candidate-owner", scope_id, candidate_id),
    )


def _transactional_owner_access(request: Request) -> AccessControlService | None:
    access = access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode)
    runtime = request.app.state.application
    if (
        access is not None
        and isinstance(runtime, BuiltinRuntime)
        and runtime.owner_write_database is not None
        and (
            access.supports_write_transaction(runtime.owner_write_database.engine)
            or owner_recovery_available(access, runtime.owner_write_database)
        )
    ):
        return access
    return None


def _artifact_owner_commit(request: Request, scope_id: str, family: str) -> dict[str, Any]:
    access = _transactional_owner_access(request)
    if access is None or family in {"atomic-memory", "topic-memory"}:
        return {}
    principal = _require_principal()
    context = _access_audit_context(CREATE_ARTIFACT.operation_id)

    async def on_commit(connection, artifact):
        resource = ResourceRef.artifact(scope_id, family=family, artifact_id=artifact.artifact_id)
        await owner_write_access(access, connection).establish_artifact_owner(
            resource, principal, idempotency_key=_base_owner_idempotency_key(resource), context=context
        )

    return {"on_commit": on_commit}


def _candidate_owner_commit(request: Request, scope_id: str) -> dict[str, Any]:
    access = _transactional_owner_access(request)
    if access is None:
        return {}
    principal = _require_principal()

    async def on_commit(connection, candidate):
        target = candidate.target
        await owner_write_access(access, connection).attest_candidate_owner(
            scope_id=scope_id,
            candidate_id=candidate.candidate_id,
            family=candidate.family,
            proposed_owner=principal,
            target=None
            if target is None
            else ResourceRef.artifact(
                scope_id,
                family=target.family,
                artifact_id=target.artifact_id,
            ),
            idempotency_key=bounded_idempotency_key("candidate-owner", scope_id, candidate.candidate_id),
        )

    return {"on_commit": on_commit}


async def scan_external_skills(
    request: ScanExternalSkillsRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ScanExternalSkillsResponse:
    result = await application.external_skills.for_scope(request.scope_id).scan()
    return mapping.scan_external_skills_response(result)


async def list_external_skills(
    request: ListExternalSkillsRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ListExternalSkillsResponse:
    result = await application.external_skills.for_scope(request.scope_id).list(
        mapping.list_external_skills_request(request)
    )
    return mapping.list_external_skills_response(result)


async def resolve_external_skill(
    request: ResolveExternalSkillRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
) -> ExternalSkillResolution:
    result = await application.external_skills.for_scope(request.scope_id).resolve(
        mapping.resolve_external_skill_request(request)
    )
    return mapping.external_skill_resolution(result)


async def import_external_skill(
    request: ImportExternalSkillRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> GeneratedCandidateResponse:
    result = await application.external_skills.for_scope(request.scope_id).import_managed(
        mapping.import_external_skill_request(request),
        **_candidate_owner_commit(http_request, request.scope_id),
    )
    if result.candidate is not None:
        await _attest_candidate_owner(
            http_request,
            scope_id=request.scope_id,
            candidate_id=result.candidate.candidate_id,
            family=result.candidate.family,
            target=result.candidate.target,
        )
    response = mapping.generated_candidate_response(result)
    if result.candidate is not None:
        response.candidate = await _candidate_response(http_request, request.scope_id, result.candidate)
    return response


async def _candidate_response(
    request: Request, scope_id: str, candidate: RuntimeCandidate[Any] | RuntimeTagCandidate
) -> Candidate:
    return (await _candidate_responses(request, scope_id, (candidate,)))[0]


async def _candidate_responses(request, scope_id, candidates):
    responses = [mapping.candidate_response(candidate) for candidate in candidates]
    access = access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode)
    artifact_candidates = [candidate for candidate in candidates if candidate.candidate_kind == "artifact"]
    if access is None or not artifact_candidates:
        return responses
    principal = _require_principal()
    decision = await access.check(
        principal,
        AccessAction.SCOPE_REVIEW,
        ResourceRef.scope(scope_id),
        context=_access_audit_context("candidate_permissions"),
    )
    owners = (
        await access.candidate_owners(scope_id, tuple(candidate.candidate_id for candidate in artifact_candidates))
        if decision.allowed and access.provider_capabilities.relationship_management
        else {}
    )
    for candidate, response in zip(candidates, responses, strict=True):
        if candidate.candidate_kind == "tag":
            continue
        pending = candidate.status.value == "pending"
        owner = owners.get(candidate.candidate_id)
        response.permissions = CandidatePermissions(
            can_revise=pending and decision.allowed and owner is not None and owner.proposed_owner == principal,
            can_approve=pending and decision.allowed and owner is not None,
            can_reject=pending and decision.allowed,
        )
    return responses


async def _require_catalog_target_write(request: Request, scope_id: str, candidate: Any) -> None:
    access = access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode)
    if access is None:
        return
    target = candidate.proposal.target
    payload = {"scope_id": scope_id, **target.model_dump(mode="json")}
    checks = (
        _path_memory_entry_write_access(payload, access.deployment_id)
        if target.type == "memory_entry"
        else _path_artifact_tags_write_access(payload, access.deployment_id)
    )
    await access.require_all(_require_principal(), checks, context=_access_audit_context("review_catalog_change"))


async def list_candidates(
    request: ListCandidatesRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> CandidatePage:
    result = await application.review.for_scope(request.scope_id).list(mapping.list_candidates_request(request))
    response = CandidatePage(candidates=[], next_cursor=result.next_cursor)
    response.candidates = await _candidate_responses(http_request, request.scope_id, result.candidates)
    return response


async def get_candidate(
    request: GetCandidateRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> Candidate:
    result = await application.review.for_scope(request.scope_id).get(mapping.get_candidate_request(request))
    return await _candidate_response(http_request, request.scope_id, result)


async def get_candidate_history(
    request: GetCandidateRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> CandidateHistory:
    service = application.review.for_scope(request.scope_id)
    versions = await service.history(mapping.get_candidate_request(request))
    return CandidateHistory(versions=[mapping.candidate_response(item) for item in versions])


async def approve_candidate(
    request: ApproveCandidateRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> Candidate:
    review = application.review.for_scope(request.scope_id)
    current = await review.get(RuntimeGetCandidateRequest(candidate_id=request.candidate_id))
    if current.candidate_kind == "tag":
        await _require_catalog_target_write(http_request, request.scope_id, current)
        result = await review.approve(mapping.approve_candidate_request(request))
        return mapping.candidate_response(result)
    await _require_candidate_target_write(http_request, request.scope_id, current)
    access = access_control_for_mode(
        http_request.app.state.access_control,
        mode=http_request.app.state.access_mode,
    )
    attestation = None if access is None else await access.candidate_owner(request.scope_id, request.candidate_id)
    if access is not None and attestation is None:
        raise AccessUnavailableError("artifact_owner_pending")
    try:
        result = await review.approve(mapping.approve_candidate_request(request))
    except CandidateTerminalError:
        current = await review.get(RuntimeGetCandidateRequest(candidate_id=request.candidate_id))
        if current.status.value != "approved" or current.version != request.expected_version:
            raise
        result = current
    if access is not None and attestation is not None and attestation.target is None:
        artifact = result.result_artifact
        if artifact is None:
            raise AccessUnavailableError("artifact_owner_pending")
        try:
            await access.establish_artifact_owner(
                ResourceRef.artifact(
                    request.scope_id,
                    family=artifact.family,
                    artifact_id=artifact.artifact_id,
                ),
                attestation.proposed_owner,
                idempotency_key=bounded_idempotency_key(
                    "candidate-artifact-owner", request.scope_id, request.candidate_id
                ),
                context=_access_audit_context(APPROVE_CANDIDATE.operation_id),
            )
        except AccessConflictError:
            # Ownership migration may already have recorded this owner under its own idempotency key.
            existing = await access.artifact_owner(
                ResourceRef.artifact(request.scope_id, family=artifact.family, artifact_id=artifact.artifact_id)
            )
            if existing is None or existing.owner != attestation.proposed_owner:
                raise
    return await _candidate_response(http_request, request.scope_id, result)


async def reject_candidate(
    request: RejectCandidateRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> Candidate:
    result = await application.review.for_scope(request.scope_id).reject(mapping.reject_candidate_request(request))
    return await _candidate_response(http_request, request.scope_id, result)


async def revise_candidate(
    request: ReviseCandidateRequest,
    application: Annotated[ServerApplication, Depends(_require_application)],
    http_request: Request,
) -> Candidate:
    current = await application.review.for_scope(request.scope_id).get(
        RuntimeGetCandidateRequest(candidate_id=request.candidate_id)
    )
    if current.candidate_kind == "tag":
        await _require_catalog_target_write(http_request, request.scope_id, current)
        result = await application.review.for_scope(request.scope_id).revise(mapping.revise_candidate_request(request))
        return mapping.candidate_response(result)
    await _require_candidate_target_write(http_request, request.scope_id, current)
    access = access_control_for_mode(
        http_request.app.state.access_control,
        mode=http_request.app.state.access_mode,
    )
    if access is not None:
        attestation = await access.candidate_owner(request.scope_id, request.candidate_id)
        if attestation is None:
            raise AccessUnavailableError("artifact_owner_pending")
        if attestation.proposed_owner != _require_principal():
            raise AccessDeniedError
    result = await application.review.for_scope(request.scope_id).revise(mapping.revise_candidate_request(request))
    return await _candidate_response(http_request, request.scope_id, result)


async def _require_candidate_target_write(request: Request, scope_id: str, candidate: RuntimeCandidate[Any]) -> None:
    access = access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode)
    if access is None or candidate.target is None:
        return
    if candidate.family in {"prompt", "topic-memory"}:
        checks = ((AccessAction.SCOPE_ADMIN, ResourceRef.scope(scope_id)),)
    elif candidate.family == "memory":
        checks = _base_memory_write_access({
            "scope_id": scope_id,
            "artifact_id": candidate.target.artifact_id,
            "content": {"entries": [{"entry_id": item.entry_id} for item in candidate.proposal.changes]},
        })
    else:
        return
    await access.require_all(_require_principal(), checks, context=_access_audit_context("review_candidate_target"))


def _require_handoff_selection(
    request: ContinueHandoffRequest,
    *,
    prepared: bool,
    revision: bool,
) -> None:
    if (request.prepared is not None) != prepared or (request.revision is not None) != revision:
        raise InvalidRuntimeRequestError("handoff-selection")


def _runtime_readiness(application: ServerApplication | None) -> ReadinessResponse:
    if application is None:
        return ReadinessResponse(
            status=ReadinessStatus.NOT_READY,
            checks={"runtime": "not_ready"},
        )
    return ReadinessResponse(
        status=ReadinessStatus.READY,
        checks={"runtime": "ready"},
    )


def _require_application(request: Request) -> ServerApplication:
    application: ServerApplication | None = request.app.state.application
    if application is None:
        raise _RuntimeNotReadyError
    return application


def _require_scope_application(request: Request) -> ScopeApplication:
    application = _require_application(request)
    if application.scopes is None:
        raise _RuntimeNotReadyError
    return application.scopes


def _require_publication_application(request: Request) -> ArtifactPublicationApplication:
    application = _require_application(request)
    if application.publications is None:
        raise _RuntimeNotReadyError
    return application.publications


def _require_handoff_report_application(request: Request) -> HandoffReportApplication:
    application = _require_application(request)
    if application.handoff_report is None:
        raise _RuntimeNotReadyError
    return application.handoff_report


def _require_access_control(request: Request) -> AccessControlService:
    access = access_control_for_mode(
        request.app.state.access_control,
        mode=request.app.state.access_mode,
    )
    if access is None:
        raise _RuntimeNotReadyError
    return access


def _access_principal(value: TransportAccessPrincipal) -> PrincipalRef:
    # IDs are canonical. A description in an Access mutation payload is not a
    # trusted directory assertion, so never persist it as identity metadata.
    return PrincipalRef(type=value.type, id=value.id)


def _access_subject(value: TransportAccessSubject) -> AccessSubjectRef:
    subject = value.root
    if isinstance(subject, TransportAccessGroup):
        return GroupRef(type=subject.type, id=subject.id)
    return _access_principal(subject)


def _access_principal_response(value: PrincipalRef) -> TransportAccessPrincipal:
    return TransportAccessPrincipal(
        type=cast(Literal["user", "service"], value.type),
        id=value.id,
        description=value.description,
    )


def _access_subject_response(value: AccessSubjectRef) -> TransportAccessSubject:
    if isinstance(value, GroupRef):
        return TransportAccessSubject(
            root=TransportAccessGroup(type="group", id=value.id, description=value.description)
        )
    return TransportAccessSubject(root=_access_principal_response(value))


def _supported_access_resource(resource: ResourceRef) -> ResourceRef:
    if resource.family == "memory":
        raise BaseOperationNotSupportedError("artifact_family", "memory", "access target")
    return resource


async def _authorize_atomic_tag_write(request: Request, scope_id: str, artifact_id: str, operation: str) -> None:
    atomic = getattr(_require_application(request), "atomic_memory", None)
    if atomic is None:
        raise BaseOperationNotSupportedError("artifact_family", "atomic-memory", "tag writes")
    application = atomic._application
    context = _atomic_execution_context(request, operation)
    async with application.database.transaction() as connection:
        artifact = await application.artifacts.latest(connection, scope_id, "atomic-memory", artifact_id)
        await application.security.authorize(connection, scope_id, context, "write", artifact.as_ref())


def _access_resource(value: TransportAccessResource) -> ResourceRef:
    resource = value.root
    if isinstance(resource, ServerAccessResource):
        return ResourceRef.server(resource.deployment_id)
    if isinstance(resource, ScopeAccessResource):
        return ResourceRef.scope(resource.scope_id)
    selector = (
        None
        if resource.selector is None
        else MemoryEntrySelector(
            entry_id=resource.selector.entry_id,
        )
    )
    return ResourceRef.artifact(
        resource.scope_id,
        family=resource.identity.family,
        artifact_id=resource.identity.artifact_id,
        selector=selector,
    )


def _access_resource_response(value: ResourceRef) -> TransportAccessResource:
    if value.type is AccessResourceType.SERVER:
        return TransportAccessResource(
            root=ServerAccessResource(type="server", deployment_id=value.deployment_id or "")
        )
    if value.type is AccessResourceType.SCOPE:
        return TransportAccessResource(root=ScopeAccessResource(type="scope", scope_id=value.scope_id or ""))
    if value.identity is None:
        raise AccessUnavailableError
    selector = value.selector
    return TransportAccessResource(
        root=ArtifactAccessResource(
            type="artifact",
            scope_id=value.scope_id or "",
            identity=TransportAccessArtifactIdentity(
                family=value.identity.family,
                artifact_id=value.identity.artifact_id,
            ),
            selector=(
                None
                if selector is None
                else MemoryEntryAccessSelector(
                    type=TransportMemoryEntrySelectorType.MEMORY_ENTRY,
                    entry_id=selector.entry_id,
                )
            ),
        )
    )


def _access_decision_response(value: AccessDecision) -> TransportAccessDecision:
    return TransportAccessDecision(
        allowed=value.allowed,
        reason_code=value.reason_code,
    )


def _access_binding_response(value: AccessBinding) -> TransportAccessBinding:
    return TransportAccessBinding(
        binding_id=value.binding_id,
        subject=_access_subject_response(value.subject),
        resource=_access_resource_response(value.resource),
        role=TransportAccessRole(value.role.value),
        granted_by=_access_principal_response(value.granted_by),
        reason=value.reason,
        created_at=value.created_at,
        expires_at=value.expires_at,
        state=TransportAccessBindingState(value.state.value),
        version=value.version,
        policy_revision=value.policy_revision,
        idempotency_key=value.idempotency_key,
        revoked_at=value.revoked_at,
        revoked_by=None if value.revoked_by is None else _access_principal_response(value.revoked_by),
    )


def _access_audit_response(value: AccessAuditEvent) -> TransportAccessAuditEvent:
    if value.cursor is None:
        raise AccessUnavailableError
    return TransportAccessAuditEvent(
        cursor=value.cursor,
        event_id=value.event_id,
        occurred_at=value.occurred_at,
        request_id=value.request_id,
        transport=value.transport,
        operation=value.operation,
        principal=_access_principal_response(value.principal),
        actor=None if value.actor is None else _access_principal_response(value.actor),
        action=TransportAccessAction(value.action.value),
        resource=_access_resource_response(value.resource),
        allowed=value.allowed,
        reason_code=value.reason_code,
        policy_revision=value.policy_revision,
        matched_subject=(None if value.matched_subject is None else _access_subject_response(value.matched_subject)),
        binding_id=value.binding_id,
        target=None if value.target is None else _access_subject_response(value.target),
        role=None if value.role is None else TransportAccessRole(value.role.value),
        expected_version=value.expected_version,
        result_version=value.result_version,
    )


def _binding_administrative_check(
    resource: ResourceRef | None,
    *,
    deployment_id: str,
) -> tuple[AccessAction, ResourceRef]:
    if resource is None or resource.type is AccessResourceType.SERVER:
        if resource is not None and resource.deployment_id != deployment_id:
            raise AccessInvalidRequestError("deployment")
        return AccessAction.SERVER_ADMIN, ResourceRef.server(deployment_id)
    if resource.type is AccessResourceType.SCOPE:
        return AccessAction.SCOPE_ADMIN, resource
    parent = resource.parent_scope
    if parent is None:
        raise AccessInvalidRequestError("artifact-reference")
    action = (
        AccessAction.SCOPE_DELEGATE
        if artifact_family_profile(resource).family == "handoff"
        else AccessAction.SCOPE_ADMIN
    )
    return action, parent


def _scope_descriptor_response(value: DomainScopeDescriptor) -> ScopeDescriptor:
    return ScopeDescriptor.model_validate(value.model_dump(mode="json"))


def _domain_binding_key(value: ScopeBindingKey) -> DomainScopeBindingKey:
    return DomainScopeBindingKey(
        integration=value.integration,
        kind=value.kind,
        external_id=value.external_id,
    )


def _domain_scope_selection(value: ScopeSelection) -> DomainScopeSelection:
    return DomainScopeSelection.model_validate(value.root.model_dump(mode="json"))


def _transport_binding_key(value: DomainScopeBindingKey) -> ScopeBindingKey:
    return ScopeBindingKey(
        integration=value.integration,
        kind=value.kind,
        external_id=value.external_id,
    )


def _add_organization_routes(app: FastAPI) -> None:
    for operation, handler in ORGANIZATION_ROUTES:
        _add_route(app, operation, handler, response_model_exclude_unset=operation.operation_id == "create_my_token")


def _add_route(
    app: FastAPI,
    operation: Operation[_RequestT, _ResponseT],
    endpoint: Callable[..., Awaitable[_ResponseT | Response]],
    *,
    response_model_exclude_unset: bool = False,
) -> None:
    observed = _observe_application_operation(app, operation, endpoint)
    app.router.add_api_route(
        operation.path,
        observed,
        methods=[operation.method],
        operation_id=operation.operation_id,
        response_model=operation.response_type,
        status_code=operation.success_status,
        responses=operation.responses,
        summary=operation.summary,
        tags=list(operation.tags),
        dependencies=[] if operation.access is None else [Depends(_authorization_dependency(operation))],
        route_class_override=EncodedPathAPIRoute if operation.path.startswith("/v1/scopes/") else None,
        response_model_exclude_unset=response_model_exclude_unset,
    )


def _authorization_dependency(
    operation: Operation[Any, Any],
) -> Callable[[Request], Awaitable[None]]:
    requirement = operation.access
    if requirement is None:
        raise AccessInvalidRequestError("resource")

    async def authorize(request: Request) -> None:
        access = access_control_for_mode(
            request.app.state.access_control,
            mode=request.app.state.access_mode,
        )
        if access is not None:
            # Organization routes with static authority have no request-derived Access target.
            if requirement.resolver == "static" and operation.operation_id in ORGANIZATION_VALIDATION_OPERATIONS:
                payload = {}
            else:
                payload = await _authorization_payload(request, operation)
            # Some domain-authorized operations resolve their point checks after loading business data.
            if current_pat.get() is not None:
                for candidate in (request.path_params.get("scope_id"), payload.get("scope_id")):
                    if candidate is not None:
                        require_pat_scope(candidate)
            checks = _resolve_access_requirements(requirement, payload, deployment_id=access.deployment_id)
            await _authorize_checks(request, access, checks, operation=operation.operation_id)

    return authorize


async def _authorize_checks(
    request: Request,
    access: AccessControlService,
    checks: Sequence[tuple[AccessAction, ResourceRef]],
    *,
    operation: str,
) -> None:
    context = _access_audit_context(operation)
    principal = current_principal()
    decisions = (
        (await access.check(principal, *checks[0], context=context),)
        if len(checks) == 1
        else await access.check_batch(principal, checks, context=context)
    )
    scopes = set()
    for (action, resource), decision in zip(checks, decisions, strict=True):
        if decision.allowed:
            continue
        if decision.reason_code not in {
            "no-matching-binding",
            "no-matching-policy",
        } or not access.can_bootstrap_static_scope(principal, action, resource):
            _require_allowed(decision)
        scopes.add(cast(str, resource.scope_id))
    if not scopes:
        return
    for scope_id in sorted(scopes):
        await access.bootstrap_static_scope(principal, scope_id, context=context)
    if len(checks) == 1:
        await access.require(principal, *checks[0], context=context)
    else:
        await access.require_all(principal, checks, context=context)


async def _authorization_payload(request: Request, operation: Operation[Any, Any]) -> Mapping[str, Any]:
    path_values = dict(request.path_params)
    if operation.request_type is None:
        return path_values
    if operation.request_location == "query":
        return {**request.query_params, **path_values}
    try:
        value = await request.json()
    except (UnicodeDecodeError, ValueError) as error:
        raise AccessInvalidRequestError("resource") from error
    if not isinstance(value, dict):
        raise AccessInvalidRequestError("resource")
    request_type = operation.request_type
    if request_type is None:
        return value
    try:
        validated = request_type.model_validate(value)
    except PydanticValidationError as error:
        # Access dependencies run before FastAPI validates the endpoint argument.
        # Preserve the public body-validation envelope and safe field locations
        # that the same request receives when access control is disabled.
        errors = []
        for item in error.errors():
            if isinstance(item, dict):
                errors.append({**item, "loc": ("body", *item.get("loc", ()))})
            else:
                errors.append(item)
        raise RequestValidationError(errors, body=value) from error
    except ValueError as error:
        raise AccessInvalidRequestError("resource") from error
    return {**path_values, **cast(Mapping[str, Any], validated.model_dump(mode="json"))}


def _resolve_access_requirements(
    requirement: AccessRequirement,
    payload: Mapping[str, Any],
    *,
    deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    if requirement.resolver == "static":
        if requirement.action is None:
            raise AccessInvalidRequestError("resource")
        return ((AccessAction(requirement.action), ResourceRef.server(deployment_id)),)
    if requirement.resolver == "request":
        if requirement.action is None:
            raise AccessInvalidRequestError("resource")
        scope_id = _nested_request_value(payload, requirement.scope_id_field)
        return ((AccessAction(requirement.action), ResourceRef.scope(scope_id)),)
    resolver = _NAMED_ACCESS_RESOLVERS.get(requirement.resolver)
    if resolver is None:
        raise AccessInvalidRequestError("resource")
    return resolver(payload, deployment_id)


def _continue_handoff_access(payload: Mapping[str, Any]) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    scope_id = _nested_request_value(payload, "scope_id")
    selection = str(_nested_request_value(payload, "selection"))
    if selection == "prepared":
        return ((AccessAction.SCOPE_READ, ResourceRef.scope(scope_id)),)
    resource = (
        _artifact_resource(payload, "revision", family="handoff")
        if selection == "exact"
        else ResourceRef.artifact(scope_id, family="handoff", artifact_id="handoff")
    )
    return (
        (AccessAction.ARTIFACT_READ, resource),
        (AccessAction.HANDOFF_EVIDENCE_INSPECT, resource),
    )


def _acknowledge_handoff_access(payload: Mapping[str, Any]) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    scope_id = _nested_request_value(payload, "scope_id")
    selection = str(_nested_request_value(payload, "selection"))
    if selection != "exact":
        return ((AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(scope_id)),)
    return ((AccessAction.HANDOFF_ACKNOWLEDGE, _artifact_resource(payload, "revision", family="handoff")),)


def _artifact_resource(payload: Mapping[str, Any], field: str, *, family: str) -> ResourceRef:
    reference = payload.get(field)
    if not isinstance(reference, Mapping) or _mapping_text(reference, "family") != family:
        raise AccessInvalidRequestError("artifact-reference")
    return ResourceRef.artifact(
        _nested_request_value(payload, "scope_id"),
        family=family,
        artifact_id=_mapping_text(reference, "artifact_id"),
    )


def _memory_artifact_resource(payload: Mapping[str, Any]) -> ResourceRef:
    citation = payload.get("citation")
    if not isinstance(citation, Mapping):
        raise AccessInvalidRequestError("memory-entry-selector")
    reference = citation.get("memory_ref")
    if not isinstance(reference, Mapping) or _mapping_text(reference, "family") != "memory":
        raise AccessInvalidRequestError("artifact-reference")
    return ResourceRef.artifact(
        _nested_request_value(payload, "scope_id"),
        family="memory",
        artifact_id=_mapping_text(reference, "artifact_id"),
        selector=MemoryEntrySelector(
            entry_id=_mapping_text(citation, "entry_id"),
        ),
    )


def _exact_memory_access(payload: Mapping[str, Any], _deployment_id: str):
    # Exact legacy membership is checked before authorizing its mapped Atomic identity.
    return ()


def _exact_memory_write_access(payload: Mapping[str, Any], _deployment_id: str):
    # Citation writes have no equivalent Atomic collection precondition.
    return ()


def _commit_handoff_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    scope_id = _nested_request_value(payload, "scope_id")
    checks = [(AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(scope_id))]
    handoff = payload.get("handoff")
    base = handoff.get("base") if isinstance(handoff, Mapping) else None
    if isinstance(base, Mapping):
        checks.append((
            AccessAction.ARTIFACT_WRITE,
            ResourceRef.artifact(
                scope_id,
                family="handoff",
                artifact_id=_mapping_text(base, "artifact_id"),
            ),
        ))
    return tuple(checks)


def _candidate_write_access(
    payload: Mapping[str, Any],
    *,
    family: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    scope_id = _nested_request_value(payload, "scope_id")
    checks = [(AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(scope_id))]
    target = payload.get("target")
    if isinstance(target, Mapping):
        if _mapping_text(target, "family") != family:
            raise AccessInvalidRequestError("artifact-family")
        checks.append((
            AccessAction.ARTIFACT_WRITE,
            ResourceRef.artifact(
                scope_id,
                family=family,
                artifact_id=_mapping_text(target, "artifact_id"),
            ),
        ))
    return tuple(checks)


def _experience_candidate_write_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    return _candidate_write_access(payload, family="experience")


def _skill_candidate_write_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    return _candidate_write_access(payload, family="skill")


def _exact_experience_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    return ((AccessAction.ARTIFACT_READ, _artifact_resource(payload, "artifact", family="experience")),)


def _exact_skill_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    return ((AccessAction.ARTIFACT_READ, _artifact_resource(payload, "artifact", family="skill")),)


def _skill_identity_write_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    return (
        (
            AccessAction.ARTIFACT_WRITE,
            ResourceRef.artifact(
                _nested_request_value(payload, "scope_id"),
                family="skill",
                artifact_id=_nested_request_value(payload, "artifact_id"),
            ),
        ),
    )


def _skill_usage_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    scope_id = _nested_request_value(payload, "scope_id")
    return (
        (AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(scope_id)),
        (AccessAction.ARTIFACT_READ, _artifact_resource(payload, "skill_ref", family="skill")),
    )


def _publish_remote_skill_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    scope_id = _nested_request_value(payload, "scope_id")
    return (
        (AccessAction.SCOPE_ADMIN, ResourceRef.scope(scope_id)),
        (AccessAction.ARTIFACT_READ, _artifact_resource(payload, "artifact", family="skill")),
    )


def _path_scope_access(
    payload: Mapping[str, Any],
    *,
    action: AccessAction,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    return ((action, ResourceRef.scope(_nested_request_value(payload, "scope_id"))),)


def _path_scope_read_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    return _path_scope_access(payload, action=AccessAction.SCOPE_READ)


def _path_scope_admin_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    return _path_scope_access(payload, action=AccessAction.SCOPE_ADMIN)


def _create_artifact_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    action = (
        AccessAction.SCOPE_ADMIN
        if _nested_request_value(payload, "family") == BaseArtifactFamily.PROMPT.value
        else AccessAction.SCOPE_CONTRIBUTE
    )
    return _path_scope_access(payload, action=action)


def _path_artifact_access(
    payload: Mapping[str, Any],
    *,
    action: AccessAction,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    family = _path_artifact_family(payload)
    return (
        (
            action,
            ResourceRef.artifact(
                _nested_request_value(payload, "scope_id"),
                family=family,
                artifact_id=_nested_request_value(payload, "artifact_id"),
            ),
        ),
    )


def _path_artifact_family(payload: Mapping[str, Any]) -> str:
    try:
        return BaseArtifactFamily(_nested_request_value(payload, "family")).value
    except ValueError as error:
        raise AccessInvalidRequestError("artifact-family") from error


def _path_artifact_read_family(payload: Mapping[str, Any]) -> str:
    try:
        return ArtifactReadFamily(_nested_request_value(payload, "family")).root
    except ValueError as error:
        raise AccessInvalidRequestError("artifact-family") from error


def _path_artifact_read_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    if _path_artifact_read_family(payload) in {BaseArtifactFamily.MEMORY.value, "topic-memory"}:
        return _path_scope_access(payload, action=AccessAction.SCOPE_READ)
    return (
        (
            AccessAction.ARTIFACT_READ,
            ResourceRef.artifact(
                _nested_request_value(payload, "scope_id"),
                family=_path_artifact_read_family(payload),
                artifact_id=_nested_request_value(payload, "artifact_id"),
            ),
        ),
    )


def _path_artifact_write_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    from powercontext.builtin.plugins.families import is_plugin_family

    if is_plugin_family(family := _path_artifact_read_family(payload)):
        return (
            (
                AccessAction.ARTIFACT_WRITE,
                ResourceRef.artifact(
                    _nested_request_value(payload, "scope_id"),
                    family=family,
                    artifact_id=_nested_request_value(payload, "artifact_id"),
                ),
            ),
        )
    family = _path_artifact_family(payload)
    if family in {BaseArtifactFamily.PROMPT.value, "topic-memory"}:
        # Scope-owned configuration and knowledge cannot use retained Artifact ownership.
        return _path_scope_access(payload, action=AccessAction.SCOPE_ADMIN)
    if family == BaseArtifactFamily.MEMORY.value:
        return _base_memory_write_access(payload)
    return _path_artifact_access(payload, action=AccessAction.ARTIFACT_WRITE)


def _path_artifact_tags_write_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    family = _path_artifact_read_family(payload)
    if family in {
        BaseArtifactFamily.MEMORY.value,
        BaseArtifactFamily.PROMPT.value,
        "topic-memory",
    }:
        # Scope-owned knowledge and configuration metadata require current
        # Scope administration, even if an Artifact owner binding remains.
        return _path_scope_access(payload, action=AccessAction.SCOPE_ADMIN)
    return (
        (
            AccessAction.ARTIFACT_WRITE,
            ResourceRef.artifact(
                _nested_request_value(payload, "scope_id"),
                family=family,
                artifact_id=_nested_request_value(payload, "artifact_id"),
            ),
        ),
    )


def _path_memory_entry_access(
    payload: Mapping[str, Any],
    *,
    action: AccessAction,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    return (
        (
            action,
            ResourceRef.artifact(
                _nested_request_value(payload, "scope_id"),
                family="memory",
                artifact_id=_nested_request_value(payload, "artifact_id"),
                selector=MemoryEntrySelector(entry_id=_nested_request_value(payload, "entry_id")),
            ),
        ),
    )


def _path_memory_entry_read_access(payload: Mapping[str, Any], _deployment_id: str):
    return ()


def _path_memory_entry_write_access(payload: Mapping[str, Any], _deployment_id: str):
    return ()


def _base_memory_write_access(
    payload: Mapping[str, Any],
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    content = payload.get("content")
    entries = content.get("entries") if isinstance(content, Mapping) else None
    if not isinstance(entries, list) or not entries:
        raise AccessInvalidRequestError("resource")
    scope_id = _nested_request_value(payload, "scope_id")
    artifact_id = _nested_request_value(payload, "artifact_id")
    checks: list[tuple[AccessAction, ResourceRef]] = []
    if any(isinstance(entry, Mapping) and entry.get("entry_id") is None for entry in entries):
        checks.append((AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(scope_id)))
    seen_entry_ids: set[str] = set()
    for entry in entries:
        entry_id = entry.get("entry_id") if isinstance(entry, Mapping) else None
        if entry_id is None:
            continue
        if not isinstance(entry_id, str) or not entry_id:
            raise AccessInvalidRequestError("memory-entry-selector")
        if entry_id in seen_entry_ids:
            continue
        seen_entry_ids.add(entry_id)
        checks.append((
            AccessAction.ARTIFACT_WRITE,
            ResourceRef.artifact(
                scope_id,
                family=BaseArtifactFamily.MEMORY.value,
                artifact_id=artifact_id,
                selector=MemoryEntrySelector(entry_id=entry_id),
            ),
        ))
    if not checks:
        raise AccessInvalidRequestError("resource")
    return tuple(checks)


def _scope_selection_read_access(
    payload: Mapping[str, Any],
    deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    selection = payload.get("selection")
    if not isinstance(selection, Mapping):
        raise AccessInvalidRequestError("scope-selection")
    mode = _mapping_text(selection, "mode")
    if mode != "exact":
        return ((AccessAction.SERVER_OBSERVE, ResourceRef.server(deployment_id)),)
    scope_ids = selection.get("scope_ids")
    if (
        not isinstance(scope_ids, list)
        or not scope_ids
        or not all(isinstance(item, str) and item for item in scope_ids)
    ):
        raise AccessInvalidRequestError("scope-selection")
    return tuple((AccessAction.SCOPE_READ, ResourceRef.scope(scope_id)) for scope_id in scope_ids)


def _publish_artifact_access(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    source = payload.get("source")
    if not isinstance(source, Mapping):
        raise AccessInvalidRequestError("artifact-reference")
    artifact = source.get("artifact")
    if not isinstance(artifact, Mapping):
        raise AccessInvalidRequestError("artifact-reference")
    if _mapping_text(artifact, "family") == "topic-memory":
        return (
            (AccessAction.SCOPE_ADMIN, ResourceRef.scope(_mapping_text(source, "scope_id"))),
            (AccessAction.SCOPE_ADMIN, ResourceRef.scope(_nested_request_value(payload, "target_scope_id"))),
        )
    source_resource = ResourceRef.artifact(
        _mapping_text(source, "scope_id"),
        family=_mapping_text(artifact, "family"),
        artifact_id=_mapping_text(artifact, "artifact_id"),
    )
    target_scope = ResourceRef.scope(_nested_request_value(payload, "target_scope_id"))
    return (
        (AccessAction.ARTIFACT_SHARE, source_resource),
        (AccessAction.SCOPE_ADMIN, target_scope),
    )


def _continue_handoff_resolver(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    return _continue_handoff_access(payload)


def _acknowledge_handoff_resolver(
    payload: Mapping[str, Any],
    _deployment_id: str,
) -> tuple[tuple[AccessAction, ResourceRef], ...]:
    return _acknowledge_handoff_access(payload)


_NAMED_ACCESS_RESOLVERS: dict[
    str,
    Callable[[Mapping[str, Any], str], tuple[tuple[AccessAction, ResourceRef], ...]],
] = {
    "atomic_memory_domain_access": _atomic_memory_domain_access,
    "artifact_merge_domain_access": _artifact_merge_domain_access,
    "atomic_memory_state_access": _atomic_memory_state_access,
    "acknowledge_handoff_access": _acknowledge_handoff_resolver,
    "continue_handoff_access": _continue_handoff_resolver,
    "commit_handoff_access": _commit_handoff_access,
    "create_artifact_access": _create_artifact_access,
    "exact_memory_write_access": _exact_memory_write_access,
    "experience_candidate_write_access": _experience_candidate_write_access,
    "exact_experience_access": _exact_experience_access,
    "exact_memory_access": _exact_memory_access,
    "exact_skill_access": _exact_skill_access,
    "path_scope_admin_access": _path_scope_admin_access,
    "path_scope_read_access": _path_scope_read_access,
    "path_artifact_read_access": _path_artifact_read_access,
    "path_artifact_write_access": _path_artifact_write_access,
    "path_artifact_tags_write_access": _path_artifact_tags_write_access,
    "path_memory_entry_read_access": _path_memory_entry_read_access,
    "path_memory_entry_write_access": _path_memory_entry_write_access,
    "publish_artifact_access": _publish_artifact_access,
    "publish_remote_skill_access": _publish_remote_skill_access,
    "scope_selection_read_access": _scope_selection_read_access,
    "skill_candidate_write_access": _skill_candidate_write_access,
    "skill_identity_write_access": _skill_identity_write_access,
    "skill_usage_access": _skill_usage_access,
}


def _nested_request_value(payload: Mapping[str, Any], field: str | None) -> str:
    if not field:
        raise AccessInvalidRequestError("resource")
    value = payload
    for part in field.split("."):
        value = value.get(part) if isinstance(value, Mapping) else None
        if value is None:
            raise AccessInvalidRequestError("resource")
    text = str(value)
    if not text:
        raise AccessInvalidRequestError("resource")
    return text


def _mapping_text(value: Mapping[str, Any], field: str) -> str:
    item = value.get(field)
    if not isinstance(item, str) or not item:
        raise AccessInvalidRequestError("artifact-reference")
    return item


def _mapping_revision(value: Mapping[str, Any]) -> int:
    revision = value.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise AccessInvalidRequestError("artifact-reference")
    return revision


def _operation_error_status(error: Exception) -> tuple[int, str]:
    """Classify an endpoint exception for logs, spans and metrics."""

    # Endpoints may raise a validation error after dispatch, for example a deployment-configured
    # Source limit. Report the 422 the exception handler returns instead of an internal failure.
    if isinstance(error, (RequestValidationError, PydanticValidationError)):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_request"
    response_status, error_code, _, _ = _map_error(error)
    return response_status, error_code


def _observe_application_operation(
    app: FastAPI,
    operation: Operation[_RequestT, _ResponseT],
    endpoint: Callable[..., Awaitable[_ResponseT | Response]],
) -> Callable[..., Awaitable[_ResponseT | Response]]:
    @wraps(endpoint)
    async def observed_endpoint(*args: Any, **kwargs: Any) -> _ResponseT | Response:
        started_at = perf_counter()
        scope_ids = _application_scope_ids(operation, args, kwargs)
        with log_context({"scope": scope_ids[0] if len(scope_ids) == 1 else None}):
            span = _start_application_span(app, operation)
            _set_scope_attributes(span, scope_ids)
            try:
                async with (
                    owner_recovery_session(app.state.owner_recovery),
                    _current_scope(app, operation, args, kwargs),
                ):
                    result = await endpoint(*args, **kwargs)
            except asyncio.CancelledError:
                observe_artifact_read(
                    app.state.metrics, operation.operation_id, kwargs, started_at=started_at, outcome="cancelled"
                )
                observe_retrieval(
                    app.state.metrics, operation.operation_id, kwargs, started_at=started_at, outcome="cancelled"
                )
                _observe_application(app, operation, "cancelled", started_at)
                _log_operation(
                    logging.INFO,
                    "PowerContext application operation cancelled",
                    operation=operation.operation_id,
                    outcome="cancelled",
                    started_at=started_at,
                )
                _log_scope_operations(operation, scope_ids, "cancelled", started_at)
                _finish_span(span, "cancelled")
                raise
            except Exception as error:
                response_status, error_code = _operation_error_status(error)
                observe_artifact_read(
                    app.state.metrics,
                    operation.operation_id,
                    kwargs,
                    started_at=started_at,
                    outcome="failure",
                    error_code=error_code,
                    status_code=response_status,
                )
                observe_retrieval(
                    app.state.metrics,
                    operation.operation_id,
                    kwargs,
                    started_at=started_at,
                    outcome="failure",
                    error_code=error_code,
                    status_code=response_status,
                )
                _observe_application(app, operation, "failure", started_at)
                diagnostic_error = _application_log_error(operation, response_status, error)
                try:
                    _log_operation(
                        logging.ERROR if response_status >= status.HTTP_500_INTERNAL_SERVER_ERROR else logging.WARNING,
                        "PowerContext application operation failed",
                        operation=operation.operation_id,
                        outcome="failure",
                        started_at=started_at,
                        error=diagnostic_error,
                        error_code=error_code,
                        status_code=response_status,
                    )
                    _log_scope_operations(
                        operation, scope_ids, "failure", started_at, error_code=error_code, status_code=response_status
                    )
                    _finish_span(
                        span, "failure", error=diagnostic_error, error_code=error_code, status_code=response_status
                    )
                finally:
                    # Unlike the except target, this alias is not cleared by Python.
                    # Its traceback can otherwise retain this frame and the entire app.
                    del diagnostic_error
                raise
            resolved = getattr(result, "scope_ids", None)
            if isinstance(resolved, (list, tuple)) and all(isinstance(scope, str) for scope in resolved):
                scope_ids = tuple(sorted(set(resolved)))
                _set_scope_attributes(span, scope_ids)
            observe_artifact_read(
                app.state.metrics,
                operation.operation_id,
                kwargs,
                started_at=started_at,
                outcome="success",
                result=result,
            )
            observe_retrieval(
                app.state.metrics,
                operation.operation_id,
                kwargs,
                started_at=started_at,
                outcome="success",
                result=result,
            )
            outcome = _application_outcome(result)
            _observe_application(app, operation, outcome, started_at)
            _log_scope_operations(operation, scope_ids, outcome, started_at)
            _finish_span(span, outcome)
            return result

    return observed_endpoint


def _application_scope_ids(
    operation: Operation[Any, Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> tuple[str, ...]:
    """Reuse declared resource selectors after route authorization and request validation."""
    if operation.access is None:
        return ()
    with suppress(Exception):
        payload: dict[str, Any] = {}
        for value in (*args, *kwargs.values()):
            if isinstance(value, Request):
                payload.update(value.path_params)
            elif operation.request_type is not None and isinstance(value, operation.request_type):
                payload.update(value.model_dump(mode="json"))
        # Path parameters can also be standalone endpoint arguments.
        payload.update({key: value for key, value in kwargs.items() if isinstance(value, str)})
        checks = _resolve_access_requirements(operation.access, payload, deployment_id="observability")
        return tuple(sorted({resource.scope_id for _, resource in checks if resource.scope_id is not None}))
    return ()


def _set_scope_attributes(span: Any | None, scope_ids: tuple[str, ...]) -> None:
    if span is not None and scope_ids:
        with suppress(Exception):
            span.set_attributes({
                "powercontext.scope.ids": scope_ids,
                **({"powercontext.scope.id": scope_ids[0]} if len(scope_ids) == 1 else {}),
            })


def _log_scope_operations(
    operation: Operation[Any, Any],
    scope_ids: tuple[str, ...],
    outcome: str,
    started_at: float,
    *,
    error_code: str | None = None,
    status_code: int | None = None,
) -> None:
    # Each row is one Scope's involvement, not another unique request. No identity metric labels.
    for scope_id in scope_ids:
        log_safely(
            logger,
            logging.INFO,
            "PowerContext scoped application operation completed",
            extra={
                "event": "application.scope.completed",
                "operation": operation.operation_id,
                "unit": "application",
                "scope": scope_id,
                "outcome": outcome,
                "duration_ms": max(perf_counter() - started_at, 0) * 1000,
                **({"error_code": error_code} if error_code is not None else {}),
                **({"status_code": status_code} if status_code is not None else {}),
            },
        )


def _sensitive_operation_error(error: Exception) -> bool:
    return isinstance(
        error,
        (
            InferencePrivacyError,
            InvalidInferenceOutputError,
            AccessControlError,
            RemoteSkillDistributionError,
        ),
    )


@asynccontextmanager
async def _current_scope(
    app: FastAPI,
    operation: Operation[Any, Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> AsyncIterator[None]:
    scopes = getattr(app.state.application, "scopes", None)
    if operation.scope_mode == "current" and operation.request_type is not None and scopes is not None:
        request = next(
            (value for value in (*args, *kwargs.values()) if isinstance(value, operation.request_type)),
            None,
        )
        scope_id = getattr(request, "scope_id", None)
        if isinstance(scope_id, str):
            if isinstance(app.state.application, BuiltinRuntime):
                async with app.state.application._scope_operation(scope_id):
                    yield
                return
            await scopes.get(scope_id)
    yield


def _start_application_span(app: FastAPI, operation: Operation[Any, Any]) -> Any | None:
    if "health" in operation.tags:
        return None
    tracing = app.state.tracing
    if tracing is None:
        return None
    return tracing.start_span(
        f"powercontext {operation.operation_id}",
        kind=SpanKind.INTERNAL,
        attributes={
            "powercontext.operation.name": operation.operation_id,
            "powercontext.operation.unit": "application",
            **({"powercontext.request.id": request_id} if (request_id := current_request_id()) is not None else {}),
        },
    )


def _finish_span(
    span: Any | None,
    outcome: str,
    *,
    error: BaseException | None = None,
    error_code: str | None = None,
    status_code: int | None = None,
) -> None:
    if span is not None:
        with suppress(Exception):
            attributes: dict[str, Any] = {}
            if status_code is not None:
                attributes["http.response.status_code"] = status_code
            if error_code is not None:
                category = error_category(error_code, status_code=status_code, outcome=outcome)
                if category is not None:
                    attributes["powercontext.error.category"] = category
            span.finish(outcome, error=error, attributes=attributes or None)


def _observe_application(
    app: FastAPI,
    operation: Operation[Any, Any],
    outcome: str,
    started_at: float,
) -> None:
    if "health" in operation.tags:
        return
    metrics = app.state.metrics
    if metrics is not None:
        with suppress(Exception):
            metrics.observe_application(operation.operation_id, outcome, started_at)


def _application_outcome(result: object) -> str:
    if isinstance(result, (FlushMemoryResponse, FlushTopicMemoryResponse)) and result.status.value == "idle":
        return "noop"
    return "success"


def _application_log_error(
    operation: Operation[Any, Any],
    response_status: int,
    error: Exception,
) -> Exception | None:
    if (
        isinstance(error, (OrganizationError, OrganizationDirectoryUnavailableError))
        or _sensitive_operation_error(error)
        or (
            operation.operation_id == SEARCH_TOPIC_MEMORY.operation_id
            and response_status >= status.HTTP_500_INTERNAL_SERVER_ERROR
        )
    ):
        return None
    return error


def _log_operation(
    level: int,
    message: str,
    *,
    operation: str,
    outcome: str,
    started_at: float,
    error: Exception | None = None,
    error_code: str | None = None,
    status_code: int | None = None,
) -> None:
    extra = {
        "event": "application.operation.completed",
        "operation": operation,
        "outcome": outcome,
        "request_id": current_request_id(),
        "unit": "application",
        "duration_ms": max(perf_counter() - started_at, 0) * 1_000,
    }
    if error_code is not None:
        extra["error_code"] = error_code
    if status_code is not None:
        extra["status_code"] = status_code
    log_safely(logger, level, message, exc_info=error, extra=extra)


def _application_error_response(error: Exception) -> JSONResponse:
    response_status, code, message, details = _map_error(error)
    response = _error_response(response_status, code=code, message=message, details=details)
    _set_error_headers(response, error)
    return response


def _error_response(
    response_status: int,
    *,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    error = ErrorResponse(error=ErrorDetail(code=code, message=message, details=details))
    return JSONResponse(status_code=response_status, content=error.model_dump(mode="json"), headers=headers)


def _validation_error_details(error: RequestValidationError | PydanticValidationError) -> list[Any]:
    details: list[Any] = []
    for item in error.errors():
        if isinstance(item, dict):
            details.append({key: value for key, value in item.items() if key not in {"ctx", "input", "url"}})
        else:
            details.append(item)
    return details


def _set_error_headers(response: Response, error: Exception) -> None:
    if isinstance(error, DreamError) and error.code == "capacity_exceeded":
        response.headers["Retry-After"] = "1"
    if isinstance(error, RemoteTargetAuthenticationError):
        response.headers["WWW-Authenticate"] = "Bearer"


def _map_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None]:
    from powercontext.builtin.persistence.source_collection import SourceCollectionError

    if isinstance(error, PluginCallError):
        return error.status, error.code, error.message, error.details
    if isinstance(error, (SourceCollectionError, OrganizationError, OrganizationDirectoryUnavailableError)):
        return error.status, error.code, error.message, None
    if isinstance(error, DreamError) and error.code == "client_upgrade_required":
        return 426, error.code, "Upgrade to a client supporting Dream contract 2.", {"required_dream_contract": 2}
    if isinstance(error, ArtifactSearchFamilyNotFound):
        return status.HTTP_404_NOT_FOUND, "artifact_family_not_found", "The Artifact Family was not found.", None
    if isinstance(error, ArtifactSearchUnavailable):
        return (
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "artifact_search_unavailable",
            "The declared search index or resource is not ready.",
            None,
        )
    if isinstance(error, ArtifactSearchUnsupported):
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "artifact_search_not_supported",
            "The Artifact search capability is unavailable.",
            None if error.field is None else {"field": error.field},
        )
    if isinstance(error, CodeError):
        return error.status, error.code, "The code query could not be completed.", None
    access_error = _map_access_error(error)
    if access_error is not None:
        return access_error
    if isinstance(error, (DreamError, EvidenceResolutionError)):
        statuses = {
            "client_upgrade_required": 426,
            "idempotency_conflict": 409,
            "artifact_conflict": 409,
            "dream_not_found": 404,
            "scope_not_found": 404,
            "reference_not_found": 404,
            "access_revoked": 403,
            "capability_unavailable": 503,
            "access_unavailable": 503,
            "capacity_exceeded": 429,
        }
        return statuses.get(error.code, 422), error.code, "The Dream request could not be completed.", None
    service_error = _map_service_error(error)
    return _map_domain_error(error) if service_error is None else service_error


def _map_service_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:  # noqa: C901
    if isinstance(error, BaseOperationNotSupportedError):
        if error.kind == "artifact_family" and error.name == "memory":
            alternatives, instruction = {
                "citation read": (
                    [
                        "GET /v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/revisions/{revision}",
                        "POST /v1/memory/entries/get",
                    ],
                    "Read the exact Atomic Artifact revision, or resolve the legacy logical identity with target.",
                ),
                "citation revise": (
                    ["PUT /v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}"],
                    "Read the Atomic Artifact and use its content ETag for the replacement precondition.",
                ),
                "citation retire": (
                    ["POST /v1/atomic-memory/lifecycle"],
                    "Use forgotten with the exact Atomic Artifact reference and current state_version.",
                ),
                "collection capacity": (
                    [],
                    "Atomic Memory has no collection capacity budget; this query has no equivalent.",
                ),
                "continuous collection changes": (
                    [],
                    "Legacy collection history is archived offline; there is no continuous changes stream after "
                    "migration.",
                ),
                "collection compaction": (
                    [],
                    "Atomic Memory has no collection compaction or collection capacity recovery operation.",
                ),
                "collection tag query": (
                    ["POST /v1/atomic-memory/list", "POST /v1/atomic-memory/search"],
                    "Apply tag filters to independent Atomic Artifacts.",
                ),
            }.get(
                error.operation,
                (
                    ["POST /v1/scopes/{scope_id}/artifacts", "POST /v1/atomic-memory/list"],
                    "Use independent atomic-memory Artifact identities and their content/state preconditions; "
                    "resolve migrated legacy identities through POST /v1/memory/entries/get with target.",
                ),
            )
            return (
                422,
                "legacy_memory_operation_unsupported",
                "The legacy Memory collection contract cannot continue for this operation. "
                "Update the client/SDK and host plugin to a release compatible with this Server, "
                "rerun powercontext setup for the affected host and profile, fully restart the host, "
                "and rerun Doctor. Search again for an Atomic Memory artifact reference. "
                "Reconstruct the request using Atomic Memory operations; do not drop collection CAS "
                "preconditions and retry automatically.",
                {
                    "kind": error.kind,
                    "name": error.name,
                    "operation": error.operation,
                    "alternatives": alternatives,
                    "instruction": instruction,
                },
            )
        return (
            422,
            "operation_not_supported",
            str(error),
            {"kind": error.kind, "name": error.name, "operation": error.operation},
        )

    if isinstance(error, PromptError):
        if error.code == "system_prompt_assignment_conflict":
            return 409, error.code, str(error), None
        code = 503 if error.during_inference else 500 if error.code == "invalid_prompt_demonstrations" else 422
        return code, error.code, str(error), None
    if isinstance(error, TagPreconditionError):
        return (
            status.HTTP_412_PRECONDITION_FAILED,
            "tag_precondition_failed",
            "Tag ETag does not match the current target state.",
            None,
        )
    if isinstance(error, _RuntimeNotReadyError):
        return status.HTTP_503_SERVICE_UNAVAILABLE, "runtime_not_ready", "The Runtime is not ready.", None
    base_access_error = _map_base_access_error(error)
    if base_access_error is not None:
        return base_access_error
    external_skill_error = _map_external_skill_error(error)
    if external_skill_error is not None:
        return external_skill_error
    remote_skill_error = _map_remote_skill_error(error)
    if remote_skill_error is not None:
        return remote_skill_error
    if isinstance(error, GenerationCapabilityUnavailableError):
        return (
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "generation_unavailable",
            "Artifact generation is not configured.",
            {"family": error.family},
        )
    governance_error = _map_governance_error(error)
    if governance_error is not None:
        return governance_error
    scope_error = _map_scope_error(error)
    if scope_error is not None:
        return scope_error
    candidate_error = _map_candidate_error(error)
    if candidate_error is not None:
        return candidate_error
    availability_error = _map_availability_error(error)
    if availability_error is not None:
        return availability_error
    report_error = _map_report_error(error)
    if report_error is not None:
        return report_error
    return None


def _map_external_skill_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, ExternalSkillRegistryUnavailableError):
        return (
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "external_skill_registry_unavailable",
            "The external Skill Registry is unavailable.",
            None,
        )
    if isinstance(error, ExternalSkillNotFoundError):
        return status.HTTP_404_NOT_FOUND, "external_skill_not_found", "The external Skill was not found.", None
    if isinstance(error, ExternalSkillSnapshotUnavailableError):
        return (
            status.HTTP_409_CONFLICT,
            "external_skill_snapshot_unavailable",
            "The exact external Skill snapshot is unavailable.",
            None,
        )
    return None


def _map_remote_skill_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, RemoteTargetAuthenticationError):
        return status.HTTP_401_UNAUTHORIZED, error.code, "The target credential is invalid or revoked.", None
    if isinstance(error, RemoteTargetEnrollmentError):
        return status.HTTP_409_CONFLICT, error.code, "The enrollment cannot be completed.", None
    if isinstance(error, RemotePublicationGenerationError):
        return status.HTTP_409_CONFLICT, error.code, "The remote publication generation is stale.", None
    if isinstance(error, RemoteSkillLifecycleError):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, error.code, "The Skill lifecycle rejects publication.", None
    if isinstance(error, RemoteTargetStateError):
        return status.HTTP_409_CONFLICT, error.code, "The remote target state rejects this operation.", None
    if isinstance(error, RemoteSkillDistributionError):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, error.code, "The remote Skill request is invalid.", None
    return None


def _map_governance_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, RepositoryNotFoundError):
        return status.HTTP_404_NOT_FOUND, "not_found", "The requested value was not found.", None
    if isinstance(error, StoredPayloadConflictError):
        return status.HTTP_409_CONFLICT, "generation_conflict", "The requested state is stale.", None
    if isinstance(error, InvalidArtifactLifecycleError):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_lifecycle", str(error), None
    return None


def _map_access_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, AccessIdentityRequiredError):
        return status.HTTP_401_UNAUTHORIZED, "unauthorized", "An authenticated Principal is required.", None
    if isinstance(error, AccessDeniedError):
        return status.HTTP_403_FORBIDDEN, "forbidden", "The Principal is not authorized for this operation.", None
    if isinstance(error, AccessBindingNotFoundError):
        return status.HTTP_404_NOT_FOUND, "access_binding_not_found", "The Access Binding was not found.", None
    if isinstance(error, AccessConflictError):
        return status.HTTP_409_CONFLICT, error.code, "The Access Binding conflicts with current state.", None
    if isinstance(error, AccessInvalidRequestError):
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_access_request",
            "The Access request is invalid.",
            None if error.code == "resource" else {"reason": error.code},
        )
    if isinstance(error, AccessUnavailableError):
        return status.HTTP_503_SERVICE_UNAVAILABLE, error.code, "Access Control is unavailable.", None
    return None


def _map_base_access_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, SourceNotEligibleError):
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "source_not_eligible",
            "The Source cannot be used as Artifact generation evidence.",
            {"source_ref": error.source.model_dump(mode="json")},
        )
    if isinstance(error, _PreconditionRequiredError):
        return (
            status.HTTP_428_PRECONDITION_REQUIRED,
            "precondition_required",
            "Artifact mutation requires the current ETag in If-Match.",
            None,
        )
    if isinstance(error, ArtifactRevisionPreconditionError):
        return (
            status.HTTP_412_PRECONDITION_FAILED,
            "revision_conflict",
            "Artifact ETag does not match the current head.",
            {
                "provided_etag": error.provided_etag,
                "current_etag": error.current_etag,
            },
        )
    if isinstance(error, BaseValueNotFoundError):
        return (
            status.HTTP_404_NOT_FOUND,
            f"{error.kind}_not_found",
            f"The requested {error.kind.capitalize()} was not found.",
            None,
        )
    if isinstance(error, BaseValueConflictError):
        return (
            status.HTTP_409_CONFLICT,
            "subject_scope_conflict" if error.kind == "subject_scope" else "idempotency_conflict",
            "The stable identity already names different durable state.",
            {"kind": error.kind},
        )
    if isinstance(error, ArtifactAlreadyExistsError):
        return (
            status.HTTP_409_CONFLICT,
            "artifact_already_exists",
            "The Scope already has this singleton Artifact; use Replace Artifact to update it.",
            {
                "family": error.family,
                "artifact_id": error.artifact_id,
                "use_replace": error.use_replace,
            },
        )
    if isinstance(error, CursorExpiredError):
        return (
            status.HTTP_410_GONE,
            "cursor_expired",
            "The pagination cursor has expired.",
            None,
        )
    if isinstance(error, InvalidCursorError):
        return (
            status.HTTP_400_BAD_REQUEST,
            "invalid_cursor",
            "The pagination cursor is invalid or does not match this request.",
            {"field": error.field, "reason": error.reason},
        )
    if isinstance(error, InvalidBaseAccessRequestError):
        response_status = (
            status.HTTP_400_BAD_REQUEST
            if error.field in {"If-Match", "limit", "mode"}
            else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        return (
            response_status,
            "distinct_scopes_required" if error.reason == "distinct_scopes_required" else "invalid_request",
            "The request is invalid.",
            {"field": error.field, "reason": error.reason},
        )
    return None


def _map_scope_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, ArtifactPublicationUnsupportedError):
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "artifact_publication_unsupported",
            "Profile artifacts cannot be copied or published across Scopes."
            if error.family == "profile"
            else "The Artifact family cannot be published as complete target state.",
            {"family": error.family},
        )
    if isinstance(error, ArtifactPublicationConflictError):
        return (
            status.HTTP_409_CONFLICT,
            "artifact_publication_conflict",
            "The publication key identifies a different source Artifact.",
            None,
        )
    if isinstance(error, ScopeBindingTargetMissingError):
        return (
            status.HTTP_409_CONFLICT,
            "scope_binding_target_missing",
            "The persisted Scope binding references a missing Scope. Operator repair is required.",
            {"scope_id": error.scope_id},
        )
    if isinstance(error, (ScopeNotFoundError, ScopeBindingNotFoundError)):
        return status.HTTP_404_NOT_FOUND, "scope_not_found", "The requested Scope was not found.", None
    if isinstance(error, ScopeVersionConflictError):
        return (
            status.HTTP_409_CONFLICT,
            "scope_version_conflict",
            "The Scope metadata version is stale.",
            {"expected_version": error.expected, "current_version": error.actual},
        )
    if isinstance(error, ScopeIdempotencyConflictError):
        return (
            status.HTTP_409_CONFLICT,
            "scope_idempotency_conflict",
            "The Scope creation key identifies different parameters.",
            None,
        )
    if isinstance(error, ScopeRelationshipError):
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_scope_relationship",
            "The Scope relationship is invalid.",
            {"relationship": error.relationship, "issue": error.issue},
        )
    return None


_CANDIDATE_ERROR_REASONS = {
    ("after_tags", "the candidate exceeds the deployment's"): ("after_tags", "tag_limit_exceeded"),
    ("artifacts", "must include the exact target"): ("artifact_refs", "target_not_in_artifact_refs"),
    ("artifacts", "new managed Skill lineage"): ("artifact_refs", "skill_lineage_not_permitted"),
    ("artifacts", "managed Skill lineage"): ("artifact_refs", "target_not_in_artifact_refs"),
    ("target", "must identify a"): ("target", "target_family_mismatch"),
    ("target", "Artifact is not available in this scope"): ("target", "target_unavailable"),
}


def _candidate_error_details(error: InvalidCandidateError) -> dict[str, Any] | None:
    for (field, prefix), (public_field, reason) in _CANDIDATE_ERROR_REASONS.items():
        if error.field == field and error.detail.startswith(prefix):
            details: dict[str, Any] = {"field": public_field, "reason": reason}
            if field == "after_tags":
                limit = re.search(r"deployment's (\d+)-tag", error.detail)
                if limit is not None:
                    details["limit"] = int(limit.group(1))
            return details
    # Internal-only fields (audit, basis, family) and reasons shared by several
    # public fields (evidence) have no stable name a caller can act on.
    return None


def _map_candidate_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, CandidateNotFoundError):
        return status.HTTP_404_NOT_FOUND, "candidate_not_found", "The requested Candidate was not found.", None
    if isinstance(error, CandidateConflictError):
        return (
            status.HTTP_409_CONFLICT,
            "candidate_conflict",
            "The Candidate version is stale.",
            {"expected_version": error.expected_version, "current_version": error.current_version},
        )
    if isinstance(error, ArtifactTargetConflictError):
        return (
            status.HTTP_409_CONFLICT,
            "artifact_conflict",
            "The Candidate target Artifact is stale.",
            {"current": error.current.model_dump(mode="json")},
        )
    if isinstance(error, CandidateTerminalError):
        return (
            status.HTTP_409_CONFLICT,
            "candidate_terminal",
            "The Candidate is already terminal.",
            {"status": error.status},
        )
    if isinstance(error, InvalidCandidateError):
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_request",
            "The request is invalid.",
            _candidate_error_details(error),
        )
    return None


def _map_report_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, HandoffReportTooLargeError):
        return (
            status.HTTP_413_CONTENT_TOO_LARGE,
            "handoff_report_too_large",
            "The Handoff Report is too large; narrow the Scope selection.",
            {
                "estimated_bytes": error.estimated_bytes,
                "selected_scopes": error.selected_scopes,
            },
        )
    if isinstance(error, HandoffReportInconsistentError):
        return (
            status.HTTP_409_CONFLICT,
            "handoff_report_inconsistent",
            "The frozen Handoff selection could not be read consistently.",
            {"scope_id": error.scope_id},
        )
    if isinstance(error, HandoffReportError):
        return status.HTTP_503_SERVICE_UNAVAILABLE, "handoff_report_unavailable", "Handoff Report is unavailable.", None
    return None


def _map_domain_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None]:
    if isinstance(error, TopicMemoryBlockNotFoundError):
        return (
            status.HTTP_404_NOT_FOUND,
            "topic_memory_block_not_found",
            "The Topic Memory block was not found in this Scope.",
            None,
        )
    if isinstance(error, TopicMemoryBlockConflictError):
        return (
            status.HTTP_409_CONFLICT,
            "topic_memory_block_conflict",
            "The Topic Memory block no longer owns this frontier.",
            None,
        )
    artifact_merge = _map_artifact_merge_error(error)
    if artifact_merge is not None:
        return artifact_merge
    source_ingestion = _map_source_ingestion_error(error)
    if source_ingestion is not None:
        return source_ingestion
    memory_error = _map_memory_error(error)
    if memory_error is not None:
        return memory_error
    if isinstance(
        error,
        (
            HandoffScopeMismatchError,
            InvalidHandoffReferenceError,
            InvalidRuntimeRequestError,
        ),
    ):
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_request",
            "The request is invalid.",
            _invalid_request_details(error),
        )
    inference_error = _map_context_inference_error(error)
    if inference_error is not None:
        return inference_error
    return status.HTTP_500_INTERNAL_SERVER_ERROR, "internal_error", "The Server failed.", None


def _map_context_inference_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, InferenceBudgetExceededError):
        _observe_inference_budget_rejection(error)
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "inference_budget_exceeded",
            "The inference request does not fit the configured budget.",
            error.details(),
        )
    if isinstance(error, InferencePrivacyError):
        code = 403 if error.decision == "block" else 503
        return (
            code,
            f"inference_privacy_{error.decision}",
            "Model content was not admitted.",
            {"phase": error.phase, "reason_codes": list(error.reason_codes)},
        )
    if isinstance(error, ContextCheckTooLargeError):
        return status.HTTP_413_CONTENT_TOO_LARGE, "context_payload_too_large", str(error), None
    if isinstance(error, InferenceTimeoutError):
        return status.HTTP_503_SERVICE_UNAVAILABLE, "inference_timeout", "Model inference timed out.", None
    if isinstance(error, InferenceUnavailableError):
        return status.HTTP_503_SERVICE_UNAVAILABLE, "inference_unavailable", "Model inference is unavailable.", None
    if isinstance(error, InvalidInferenceOutputError):
        return status.HTTP_503_SERVICE_UNAVAILABLE, "invalid_model_output", "Model output failed validation.", None
    return None


def _observe_inference_budget_rejection(error: InferenceBudgetExceededError) -> None:
    """Record one budget rejection with its bounded, content-free facts."""

    # The same exception is classified while building the response and while logging the
    # request outcome, so one rejection must stay one record.
    if getattr(error, "_budget_observed", False):
        return
    setattr(error, "_budget_observed", True)  # noqa: B010 - one exception must yield one record
    decision = error.decision
    log_safely(
        logger,
        logging.INFO,
        "Inference request rejected by budget",
        extra={
            "event": "inference.budget.rejected",
            "outcome": "rejected",
            "operation": decision.operation,
            "unit": "inference",
            "budget_unit": decision.unit,
            "output_reserve_tokens": decision.output_reserve_tokens,
            "safety_margin_tokens": decision.safety_margin_tokens,
            "scope": current_log_context().get("scope"),
            "stage": decision.stage,
            "budget_dimension": decision.dimension,
            "budget_phase": decision.phase,
            "estimated_value": decision.estimated_value,
            "limit_value": decision.limit_value,
            "estimator_id": decision.estimator_id,
            "estimator_version": decision.estimator_version,
        },
    )


def _map_artifact_merge_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    from powercontext.builtin.runtime.vector_readiness import VectorNotReadyError

    if isinstance(error, VectorNotReadyError):
        return 503, error.code, str(error), {"family": error.family}
    if isinstance(error, AtomicMemoryIndexError):
        return 503, error.code, str(error), None
    if isinstance(error, AtomicMemoryError):
        code = 422 if isinstance(error, InvalidAtomicMemoryPreviewError) else 409
        return code, error.code, str(error), None
    if isinstance(
        error,
        (
            ArtifactMergeConflictError,
            ArtifactMergeRelationError,
            InvalidArtifactMergeStateError,
            ArtifactMergePreviewExpiredError,
        ),
    ):
        return status.HTTP_409_CONFLICT, error.code, str(error), None
    if isinstance(error, InvalidArtifactMergePreviewError):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, error.code, str(error), None
    return None


def _map_memory_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, ArtifactNotFoundError):
        return status.HTTP_404_NOT_FOUND, "artifact_not_found", "The requested Artifact was not found.", None
    if isinstance(error, MemoryEntryNotFoundError):
        return status.HTTP_404_NOT_FOUND, "memory_not_found", "The requested Memory value was not found.", None
    memory_conflict = _map_memory_conflict_error(error)
    if memory_conflict is not None:
        return memory_conflict
    if isinstance(error, MemoryWriteRejectedError):
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "memory_write_rejected",
            "The Memory write was rejected by the configured gate.",
            {"code": error.code, "reason": error.reason},
        )
    if isinstance(error, CapabilityNotSupportedError):
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "capability_not_supported",
            "The requested capability is unavailable.",
            {"capability": error.capability},
        )
    if isinstance(
        error,
        (
            InvalidMemoryCandidateError,
            InvalidMemoryEvidenceError,
        ),
    ):
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_request",
            "The request is invalid.",
            _invalid_request_details(error),
        )
    return None


def _map_memory_conflict_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, RevisionConflictError):
        return status.HTTP_409_CONFLICT, "revision_conflict", "The Memory Revision is stale.", None
    if isinstance(error, MemoryCapacityExceededError):
        return (
            status.HTTP_409_CONFLICT,
            "memory_capacity_exceeded",
            "The Memory has reached its capacity budget.",
            {"dimension": error.dimension, "limit": error.limit, "observed": error.observed},
        )
    if isinstance(error, MemoryEntryInactiveError):
        return status.HTTP_409_CONFLICT, "memory_entry_inactive", "The Memory entry is inactive.", None
    return None


def _invalid_request_details(error: Exception) -> dict[str, Any] | None:
    if (
        isinstance(error, InvalidMemoryCandidateError)
        and error.code == "canonical"
        and error.canonical_code is not None
    ):
        return {"code": error.canonical_code, "message": str(error.detail)}
    if isinstance(error, InvalidRuntimeRequestError):
        reason = _WORKING_NOTE_EXPIRY_REASONS.get(error.code)
        if reason is not None:
            return {"field": "expires_at", "reason": reason}
        return {"reason": error.code}
    return None


_WORKING_NOTE_EXPIRY_REASONS = {
    "working-note-expiry-timezone": "missing_time_zone",
    "working-note-expiry-past": "not_in_future",
}


def _map_source_ingestion_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, InvalidSourceReferenceError):
        return (
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_request",
            "The Source reference is invalid.",
            {"field": error.field},
        )
    if isinstance(error, SourceConflictError):
        return status.HTTP_409_CONFLICT, "source_conflict", "The Source identity has different content.", None
    if isinstance(error, InvalidConnectorRunError):
        return status.HTTP_409_CONFLICT, "connector_checkpoint_conflict", "The Connector checkpoint is stale.", None
    if isinstance(error, SourceDefinitionNotFoundError):
        return (
            status.HTTP_404_NOT_FOUND,
            "source_definition_not_found",
            "The Source Definition is not registered.",
            None,
        )
    if isinstance(error, (InvalidSourceDefinitionError, InvalidSourceObservationError)):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_source_ingestion", "Source ingestion is invalid.", None
    return None


def _map_availability_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, _RuntimeNotReadyError):
        return status.HTTP_503_SERVICE_UNAVAILABLE, "runtime_not_ready", "The Runtime is not ready.", None
    if isinstance(error, TopicMemoryProcessingUnavailableError):
        return (
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "topic_memory_processing_unavailable",
            "Topic Memory processing is unavailable.",
            None,
        )
    return _map_handoff_error(error)


def _map_handoff_error(error: Exception) -> tuple[int, str, str, dict[str, Any] | None] | None:
    if isinstance(error, HandoffEvidenceUnavailableError):
        return status.HTTP_404_NOT_FOUND, "handoff_evidence_not_found", "Cited Handoff evidence was not found.", None
    if isinstance(error, HandoffGenerationUnavailableError):
        return (
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "handoff_generation_unavailable",
            "Handoff generation is unavailable.",
            None,
        )
    if isinstance(error, InvalidHandoffGenerationError):
        return (
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "invalid_handoff_generation",
            "Handoff generation violated its contract.",
            {"reason": error.code},
        )
    return None
