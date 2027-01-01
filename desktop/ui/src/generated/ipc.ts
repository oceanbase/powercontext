/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

// Generated from Rust IPC types. Do not edit.
export type SafeError = "unauthorized_window" | "invalid_endpoint" | "insecure_transport" | "invalid_certificate" | "credential_unavailable" | "credential_missing" | "invalid_credential" | "timeout" | "tls" | "network" | "redirect" | "unauthorized" | "forbidden" | "server" | "invalid_response" | "response_too_large" | "busy" | "invalid_input" | "not_found" | "cursor_expired" | "conflict" | "authentication_unavailable" | "runtime_not_ready" | "integrity_failure" | "process_failure" | "stale_context" | "compatibility_unverified" | "storage" | "profile_corrupt" | "duplicate_name" | "not_connected" | "scope_required";
export type FoundationInfo = { version: string, phase: string, credentialBackend: string, serverConnected: boolean, };
export type StorageChoice = "persistent" | "session_only";
export type CredentialWriteRequest = { secret: string, storage: StorageChoice, };
export type CredentialWriteReceipt = { storage: StorageChoice, };
export type OpsOperation = "register" | "start" | "stop" | "restart" | "remove_registration" | "config_apply" | "install" | "repair";
export type OpsOutcome = "succeeded" | "pending" | "cancelled" | "failed" | "partial_failure" | "uncertain" | "rejected" | "unknown";
export type OpsBridgeError = "unavailable" | "unsupported_platform" | "integrity_failure" | "invalid_input" | "invalid_response" | "process_failure" | "timeout" | "output_too_large" | "storage" | "busy" | "shutting_down" | "stale_approval" | "unknown_operation" | "forbidden" | "foreign_binding" | "reference_limit";
export type OpsErrorCode = "attempt_conflict" | "attempt_limit" | "authorization_required" | "configuration_conflict" | "configuration_invalid" | "configuration_not_local" | "configuration_not_owned" | "configuration_path_unsupported" | "database_backend_unsupported" | "database_incompatible" | "database_compatibility_unknown" | "database_recovery_required" | "database_migration_required" | "database_processing_migration_required" | "database_configuration_mismatch" | "database_snapshot_too_large" | "database_snapshot_space_insufficient" | "database_admission_timeout" | "database_changed_during_admission" | "activation_failed_restored" | "capability_unsupported" | "credential_exposed_in_staging" | "credential_missing" | "credential_rejected" | "embedding_dimension_mismatch" | "endpoint_invalid" | "endpoint_timeout" | "endpoint_unreachable" | "model_unsupported" | "provider_unavailable" | "rate_limited" | "invalid_input_or_binding" | "resource_archive_invalid" | "resource_catalog_invalid" | "resource_prepare_failed" | "resource_protocol_unsupported" | "resource_timeout" | "resource_unavailable" | "resource_unsafe_path" | "resource_cancelled" | "resource_corrupt" | "resource_download_failed" | "resource_invalid" | "resource_path_unsupported" | "resource_platform_unsupported" | "resource_source_invalid" | "database_location_unsupported" | "existing_independent" | "installation_missing" | "installation_record_invalid" | "insufficient_space_or_permissions" | "invalid_managed_binding" | "invalid_request" | "invalid_target_binding" | "layout_invalid" | "locking_unsupported" | "managed_installation_unavailable" | "operation_busy" | "operation_completed" | "operation_conflict" | "operation_missing" | "operation_superseded" | "option_unsupported" | "outcome_uncertain" | "ownership_conflict" | "plan_invalid" | "plan_stale" | "port_conflict" | "progress_unavailable" | "record_invalid" | "record_unsupported" | "registration_missing" | "repair_ownership_conflict" | "repair_required" | "request_too_large" | "resource_identity_changed" | "resource_untrusted" | "response_too_large" | "runtime_damaged" | "target_conflict" | "target_invalid" | "target_unsupported" | "unsupported_action" | "unsupported_platform" | "unsupported_protocol" | "checkpoint_failed" | "inspection_failed" | "operation_failed" | "unknown";
export type OpsAction = "agent_discover" | "agent_verify" | "inspect" | "config_validate" | "preflight" | "apply" | "operation_status" | "cancel" | "resume" | "model_status" | "model_check";
export type AgentDiscoverInput = { refreshHostVersions: boolean, };
export type AgentDiscoveryReply = { hosts: Array<AgentHostStatus>, otherConfigurations: Array<AgentConfigurationNotice>, };
export type AgentVerifyInput = { hostId: AgentHostId, instanceRef: string, endpointDigest: string, probeNativeMcp: boolean, probeServer: boolean, };
export type AgentCheckCode = "host_found" | "plugin_installed" | "plugin_enabled" | "plugin_disabled" | "mcp_configured" | "invalid_configuration" | "credential_configured" | "mcp_authorized" | "mcp_anonymous" | "mcp_unauthorized" | "mcp_forbidden" | "mcp_unverified" | "no_credential" | "url_mismatch" | "unsafe_permissions" | "invalid" | "tools_discovered" | "snapshot_verified" | "native_failed" | "native_timeout" | "server_live" | "server_unavailable" | "server_timeout";
export type AgentCheck = { code: AgentCheckCode, ok: boolean, count: number | null, };
export type AgentVerifyReply = { hostId: AgentHostId, instanceRef: string, hostVersion: string | null, pluginVersion: string | null, checks: Array<AgentCheck>, diagnosticCode: AgentCheckCode | null, };
export type AgentHostStatus = { hostId: AgentHostId, instanceRef: string | null, installState: AgentInstallState, integrationStatus: AgentIntegrationStatus, pluginEnabled: boolean | null, configuredEndpoint: string | null, endpointDigest: string, allowInsecureHttp: boolean, credentialStatus: AgentCredentialStatus, bindingScopeKind: AgentScopeKind, capturePrompts: boolean | null, hostVersion: string | null, pluginVersion: string | null, bundledPluginVersion: string | null, updateAvailable: boolean, hostGuidanceCode: AgentGuidance | null, diagnosticCode: AgentDiagnostic | null, supportedActions: Array<AgentAction>, serviceRelation: AgentServiceRelation, matchedProfileIds: Array<string>, endpointMatchKind: AgentEndpointMatch | null, };
export type AgentConfigurationNotice = { hostId: AgentHostId, source: AgentConfigurationSource, };
export type AgentHostId = "codex" | "minimax";
export type AgentInstallState = "not_installed" | "installed" | "config_only_cli_not_found" | "unsupported_on_platform";
export type AgentIntegrationStatus = "not_installed" | "installed_not_configured" | "configured" | "disabled" | "needs_repair" | "unreadable_config" | "unsupported_on_platform";
export type AgentCredentialStatus = "configured" | "not_configured" | "url_mismatch" | "invalid" | "unsafe_permissions" | "not_applicable";
export type AgentScopeKind = "none" | "workspace_dynamic" | "static_global" | "mixed" | "unknown";
export type AgentGuidance = "minimax_manage_in_host";
export type AgentDiagnostic = "unreadable_config" | "plugin_damaged" | "endpoint_mismatch" | "url_mismatch" | "invalid" | "unsafe_permissions" | "external_ownership" | "target_conflict" | "mcp_only" | "insecure_endpoint" | "multiple_plugin_versions" | "plugin_state_unknown" | "unsupported_record_version" | "unsupported_transport" | "unsupported_on_platform";
export type AgentAction = "verify";
export type AgentConfigurationSource = "installation_record" | "connection_record" | "known_override";
export type AgentServiceRelation = "active_service" | "saved_service" | "other_service" | "none";
export type AgentEndpointMatch = "exact" | "loopback_alias";
export type OpsOptions = { httpPort?: number, dashboardEnabled?: boolean, startOnLogin?: boolean, restart?: boolean, generationModel?: string, generationBaseUrl?: string, generationProtocol?: ModelProtocol, generationUseEnvCredential?: boolean, generationClear?: boolean, embeddingModel?: string, embeddingBaseUrl?: string, embeddingProtocol?: ModelProtocol, embeddingDimension?: number, embeddingProfileId?: string, embeddingSendDimensions?: boolean, embeddingUseEnvCredential?: boolean, embeddingClear?: boolean, };
export type OpsResumeReference = { operationId: string, expectedAttempt: number, };
export type OpsPreflightInput = { operation: OpsOperation, options: OpsOptions, resume?: OpsResumeReference, setup?: boolean, previousOperationId?: string, };
export type OpsApprovalInput = { approvalId: string, planId: string, };
export type OpsStatusInput = { operationId: string, };
export type OpsCancelInput = { operationId: string, attempt: number, };
export type OpsOperationReference = { operationId: string, bindingStatus: OpsReferenceBindingStatus, operation?: OpsOperation, options?: OpsOptions, };
export type OpsReferenceBindingStatus = "current" | "different" | "unavailable";
export type OpsReferences = { bindingAvailable: boolean, loginStartChoice: boolean, operations: Array<OpsOperationReference>, };
export type OpsInspectionReply = { outcome: OpsOutcome, components?: OpsComponents, error?: OpsErrorCode, bridgeError?: OpsBridgeError, exitCode?: number, };
export type OpsValidationReply = { outcome: OpsOutcome, configuration: OpsConfigurationState, error?: OpsErrorCode, bridgeError?: OpsBridgeError, exitCode?: number, };
export type OpsConfigurationState = "valid" | "missing_or_invalid" | "unknown";
export type OpsPlanApproval = { approvalId: string, planId: string, operation: OpsOperation, options: OpsOptions, target: OpsTargetSummary, effects: OpsPlanEffects, installation?: OpsInstallationSummary, };
export type OpsPreflightReply = { outcome: OpsOutcome, approval?: OpsPlanApproval, connect?: boolean, previous?: OpsOperationReply, error?: OpsErrorCode, bridgeError?: OpsBridgeError, exitCode?: number, };
export type OpsTargetSummary = { targetId: string, pythonExecutable: string, packageVersion: string, envFile: string, endpoint?: string, dataDir?: string, startOnLogin: boolean, };
export type OpsPlanEffects = { mayStart: boolean, preservesData: boolean, };
export type OpsInstallationSummary = { classification: OpsInstallationClassification, resources: OpsInstallationResources, database: OpsDatabaseClassification, spaceRequired: number, verifyRunning: boolean, preserveStopped: boolean, registrationPresent: boolean, };
export type OpsInstallationClassification = "missing" | "owned_current" | "owned_repairable" | "pending_operation";
export type OpsInstallationResources = "missing" | "damaged" | "verified";
export type OpsDatabaseClassification = "new" | "existing_unknown" | "existing_ready" | "incompatible" | "unknown";
export type OpsComponents = { support?: OpsSupportState, registration?: OpsRegistrationState, definition?: OpsDefinitionState, managerOwnership?: OpsManagerOwnership, manager?: OpsManagerState, liveness?: OpsLivenessState, readiness?: OpsReadinessState, endpoint?: string, maintenance?: OpsMaintenancePhase, resources?: OpsRuntimeResources, configuration?: OpsConfigurationState, installationId?: string, resourceId?: string, resourceDigest?: string, database?: OpsDatabaseClassification, connectionCompatibility?: OpsConnectionCompatibility, installationStage?: OpsServicePhase, installationObservation?: OpsObservationState, };
export type OpsProgress = { approvalId?: string, requestId: string, operationId: string, attempt: number, sequence: number | null, phase: OpsServicePhase | null, accepted: boolean, };
export type OpsOperationReply = { operationId: string, outcome: OpsOutcome, attempt?: number, exitCode?: number, error?: OpsErrorCode, bridgeError?: OpsBridgeError, status?: OpsOperationStatus, };
export type OpsOperationStatus = { operationId: string, attempt: number, phase: OpsAttemptPhase, executor: OpsExecutor, executionState: OpsExecutionState, outcome: OpsOutcome, cancelRequested?: boolean, result?: OpsStoredResult, observation?: OpsObservation, history: Array<OpsAttemptSummary>, recoveryActions: Array<OpsRecoveryAction>, };
export type OpsExecutor = { pid?: number, observation: OpsExecutorObservation, };
export type OpsObservation = { state?: OpsObservationState, components?: OpsComponents, error?: OpsErrorCode, };
export type OpsAttemptSummary = { attempt: number, outcome?: OpsOutcome, };
export type OpsStoredResult = { outcome: OpsOutcome, components?: OpsComponents, error?: OpsErrorCode, recoveryActions?: Array<OpsRecoveryAction>, };
export type OpsMaintenancePhase = "manual_stopped" | "start_failed" | "configuration_switching" | "manual_switching" | "runtime_repair" | "stopping" | "stopped" | "switching" | "database_ready";
export type OpsRuntimeResources = "present" | "missing_executable";
export type OpsConnectionCompatibility = "not_checked";
export type OpsSupportState = "supported" | "unsupported" | "unknown";
export type OpsRegistrationState = "installed" | "not_installed" | "invalid" | "unknown";
export type OpsDefinitionState = "current" | "stale" | "missing_executable" | "unknown";
export type OpsManagerOwnership = "not_loaded" | "owned" | "foreign" | "unknown";
export type OpsManagerState = "active" | "inactive" | "failed" | "unknown";
export type OpsLivenessState = "live" | "unreachable" | "unknown";
export type OpsReadinessState = "failed" | "not_probed" | "verified_during_operation" | "unknown";
export type OpsServicePhase = "accepted" | "registration_dispatching" | "service" | "preparing" | "prepared" | "publishing" | "resources_published" | "configuration_prepared" | "configured" | "registering" | "complete";
export type OpsAttemptPhase = "accepted" | "executing" | "finished";
export type OpsExecutionState = "finished" | "interrupted" | "unknown";
export type OpsExecutorObservation = "exited" | "not_confirmed_exited" | "unknown";
export type OpsObservationState = "unknown";
export type OpsRecoveryAction = "inspect" | "preflight" | "operation_status";
export type LocalModelCapability = "generation" | "embedding";
export type ModelProtocol = "openai_chat" | "openai_responses" | "anthropic";
export type LocalModelCredentialState = "vault_stored" | "session_only" | "env_stored" | "missing";
export type OpsCapabilityModelSummary = { configured: boolean, protocol?: ModelProtocol, model?: string, modelId?: string, endpoint?: string, hasEnvCredential: boolean, credentialState: LocalModelCredentialState, dimension?: number, profileId?: string, revision?: string, };
export type OpsStagedModelSummary = { protocol: ModelProtocol, endpoint: string, model: string, dimension?: number, };
export type OpsModelStagingSummary = { path?: string, generation?: OpsStagedModelSummary, embedding?: OpsStagedModelSummary, error?: OpsErrorCode, };
export type OpsLocalModelStatusReply = { outcome: OpsOutcome, generation?: OpsCapabilityModelSummary, embedding?: OpsCapabilityModelSummary, revision?: string, staging?: OpsModelStagingSummary, error?: OpsErrorCode, bridgeError?: OpsBridgeError, exitCode?: number, };
export type OpsLocalModelCheckInput = { capability: LocalModelCapability, protocol: ModelProtocol, endpoint: string, model?: string, dimension?: number, apiKey?: string, useStoredCredential: boolean, };
export type OpsLocalModelCheckReply = { outcome: OpsOutcome, availableModels: Array<string>, modelsListingSupported: boolean, modelValidated: boolean, detectedDimension?: number, sendDimensions?: boolean, error?: OpsErrorCode, bridgeError?: OpsBridgeError, exitCode?: number, };
export type OpsLocalModelSaveInput = { capability: LocalModelCapability, protocol: ModelProtocol, endpoint: string, model: string, dimension?: number, apiKey?: string, useStoredCredential: boolean, storage: StorageChoice, restart: boolean, };
export type OpsLocalModelSaveReply = { outcome: OpsOutcome, modelStatus?: OpsLocalModelStatusReply, operation?: OpsOperationReply, error?: OpsErrorCode, bridgeError?: OpsBridgeError, exitCode?: number, };
export type OpsAgentModelCheckStatus = "applied" | "staged_needs_credential" | "unchanged" | "rejected";
export type OpsAgentModelCheckInput = { capability: LocalModelCapability, baselineRevision?: string, };
export type OpsAgentModelCheckReply = { status: OpsAgentModelCheckStatus, modelStatus?: OpsLocalModelStatusReply, staged?: OpsStagedModelSummary, error?: OpsErrorCode, bridgeError?: OpsBridgeError, };
export type Authentication = "unauthenticated_loopback" | "bearer";
export type ProfileView = { id: string, revision: number, name: string, endpoint: string, authentication: Authentication, caPem: string | null, credentialState: CredentialState, };
export type ProfileInput = { id: string | null, revision: number | null, name: string, endpoint: string, authentication: Authentication, caPem: string | null, keepCredential: boolean, credential: CredentialWriteRequest | null, };
export type CredentialState = "not_required" | "stored" | "session_only" | "missing";
export type Fact<T> = { value: T | null, error: ApiFailure | null, };
export type RuntimeFact<T> = { checkedAt: number, fact: Fact<T>, };
export type RuntimeCapabilities = { memory_extraction: boolean, handoff_generation: boolean, search_modes: Array<MemorySearchMode>, extraction: ExtractionStatus | null, };
export type DiscoveryStatus = "supported" | "missing" | "denied" | "unavailable" | "invalid" | "incompatible";
export type CompatibilityReason = "product_mismatch" | "schema_version" | "api_version" | "discovery_missing" | "discovery_denied" | "discovery_unavailable" | "invalid_discovery" | "discovered_contract" | "verified_identity" | "capabilities_unavailable" | "feature_missing" | "feature_version" | "operation_missing";
export type CompatibilityStatus = "supported" | "attemptable" | "unsupported" | "unverified";
export type OperationCompatibility = { status: CompatibilityStatus, reason: CompatibilityReason, };
export type DiscoveryResult = { status: DiscoveryStatus, server: ServerInfo | null, error: ApiFailure | null, reason: CompatibilityReason | null, operations: { [key in string]: OperationCompatibility }, };
export type CheckReport = { connectionId: string, revision: number, checkedAt: number, liveness: Fact<HealthResponse>, readiness: Fact<ReadinessResponse>, readinessCheckedAt?: number, identity: Fact<AccessMeResponse>, connectionIdentity?: Fact<ConnectionIdentity>, capabilities: Fact<Capabilities>, compatibilityVerified: boolean, anonymousAccess: boolean, supportedOperations: Array<string>, discovery?: DiscoveryResult, };
export type ActiveView = { connectionId: string, generation: number, report: CheckReport, scope: ScopeDescriptor | null, };
export type MemoryContext = { connectionId: string, endpoint: string, serverId: string | null, principal: AccessPrincipal | null, generation: number, scopeId: string, };
export type WriteStatus = "pending" | "succeeded" | "failed" | "unknown";
export type WriteRecord = { operationId: string, context: MemoryContext, status: WriteStatus, references: Array<ArtifactReference>, error: ApiFailure | null, };
export type WriteOutcome = { record: WriteRecord, result: MemorySaveResponse | null, };
export type ScopeMutationResult = { scope: ScopeDescriptor, state: DesktopState, };
export type AtomicMemoryEditOutcome = { record: WriteRecord, result: AtomicMemoryDetail | null, };
export type DesktopState = { generation: number, profiles: Array<ProfileView>, reports: Array<CheckReport>, active: ActiveView | null, retryGeneration?: number, pendingCredentialCleanup: number, lastWrite: WriteRecord | null, };
export type ApiFailure = { code: SafeError, requestId: string | null,
/**
 * Conservatively true once handed to the HTTP client, even if delivery is uncertain.
 */
dispatched: boolean, };
export type MemorySaveResponse = { changed: boolean, records: Array<AtomicMemoryRecord>, };
export type MemorySearchHit = { artifact: ArtifactReference, text: string, score: number, matched_by: Array<string>, };
export type MemorySearchResponse = { hits: Array<MemorySearchHit>, };
export type AtomicMemoryDetail = { artifact: ArtifactReference, kind: string, text: string, description?: string, source_refs: Array<SourceTypeReference>, };
export type ExactScopeStatistics = { selection: ExactScopeSelection, scope_ids: Array<string>, as_of: string, inventory: InventoryStatistics, usage: UsageStatistics, recall: ExactRecallTokenStatistics, by_scope: Array<ExactScopeStatisticsItem>, };
export type ExactRecallTokenStatistics = { period: ResolvedUsagePeriod, estimator: TokenEstimatorProfile | null, totals: RecallTokenValue, daily: Array<RecallTokenDay>, };
export type ExactScopeStatisticsItem = { scope_id: string, inventory: InventoryStatistics, usage: UsageStatistics, recall: ExactRecallTokenStatistics, recurrence: RecurrenceStatistics, processing?: Array<ProcessingObservation>, bootstrap_delivery?: BootstrapDeliveryStatistics, };
export type ObservationUnit = "http_request" | "user_operation";
export type ObservedOperation = "get_liveness" | "get_server_info" | "get_readiness" | "get_capabilities" | "get_access_principal" | "get_connection_identity" | "list_scopes" | "create_scope" | "get_scope" | "update_scope" | "get_default_scope" | "get_stats" | "remember_memory" | "list_atomic_memories" | "search_memory" | "get_artifact_revision" | "replace_artifact" | "get_atomic_memory_state" | "change_atomic_memory_lifecycle";
export type ObservationOutcome = "success" | "failure" | "cancelled" | "unknown";
export type SessionObservation = { unit: ObservationUnit, operation: ObservedOperation, outcome: ObservationOutcome, completedAtMs: number, durationMs: number, httpStatus: number | null, errorCode: SafeError | null, };
export type OutcomeCounts = { success: number, failure: number, cancelled: number, unknown: number, };
export type OperationSummary = { unit: ObservationUnit, operation: ObservedOperation, outcomes: OutcomeCounts, sampleCount: number, minDurationMs: number, meanDurationMs: number, maxDurationMs: number, };
export type SessionCoverage = { desktopSessionOnly: boolean, persistenceEvidence: boolean, httpOperations: Array<ObservedOperation>, userOperations: Array<ObservedOperation>, identityChecksIncluded: boolean, installerOps: boolean, };
export type SessionSummary = { schemaVersion: number, sessionStartedAtMs: number, windowStartedAtMs: number, generatedAtMs: number, capacity: number, evicted: number,
/**
 * Process-lifetime loss count, deliberately not cleared by a window reset.
 */
droppedSinceStart: number, coverage: SessionCoverage, operations: Array<OperationSummary>, recent: Array<SessionObservation>, installerOps: OpsSessionSummary, };
export type OpsSessionObservation = { action: OpsAction,
/**
 * The existing native-generated UUID, supported by ops_operation_status; never a target ID.
 */
operationId: string, attempt: number | null, phase: OpsServicePhase | null, attemptPhase: OpsAttemptPhase | null, outcome: OpsOutcome, errorCode: OpsErrorCode | null, bridgeError: OpsBridgeError | null, observedAtMs: number, };
export type OpsSessionSummary = { capacity: number, evicted: number, droppedSinceStart: number, recent: Array<OpsSessionObservation>, };
export type AccessAction = "server.observe" | "server.admin" | "scope.read" | "scope.contribute" | "scope.review" | "scope.delegate" | "scope.admin" | "gateway.invoke" | "artifact.read" | "artifact.write" | "artifact.share" | "handoff.evidence.inspect" | "handoff.acknowledge" | "prompt.use";
export type AccessControlMode = "disabled" | "enforced";
export type AccessMeResponse = { principal: AccessPrincipal, mode: AccessControlMode, resource_kinds: Array<AccessResourceType>, provider_capabilities: AccessProviderCapabilities, artifact_families: Array<ArtifactFamilyAccessCapability>, };
export type AccessPrincipal = { type: Type, id: string, description?: string | null, };
export type AccessProviderCapabilities = { safe_resource_filtering: boolean, multi_requirement_check: boolean, relationship_management: boolean, group_subjects: boolean, multi_principal: boolean, max_direct_resource_keys: number, };
export type AccessResourceType = "server" | "scope" | "artifact";
export type AccessRole = "handoff.viewer" | "handoff.receiver" | "artifact.viewer" | "prompt.user" | "artifact.owner" | "scope.viewer" | "scope.contributor" | "scope.reviewer" | "scope.delegator" | "scope.admin" | "gateway.user" | "server.observer" | "server.admin";
export type ActualAdoption = "unobserved";
export type AllScopeSelection = { mode: AllScopeSelectionMode, };
export type AllScopeSelectionMode = "all";
export type ArtifactDreamingOperationCapability = { operation: DreamOperation, output_kind: OutputKind, effect: Effect, };
export type ArtifactFamilyAccessCapability = { family: string, enabled: boolean, share_unit: ShareUnit, actions: Array<AccessAction>, grantable_roles: Array<AccessRole>, };
export type ArtifactInventoryStatistics = { total: number, by_family: Array<FamilyCount>, };
export type ArtifactReadFamily = string;
export type ArtifactReference = { family: string, artifact_id: string, revision: number, };
export type ArtifactRevision = { scope_id: string, family: string, artifact_id: string, revision: number,
/**
 * Profile content has schema powercontext.profile.v1 for text or powercontext.profile.v2 for structured snapshots. Both include content (Markdown), media_type and generation. A v2 summary may be empty. The attributes map holds scalars or null. Each optional attribute_details entry gives the value origin, timestamp, evidence, withdrawal or conflict reason, and current lock state.
 */
content: Record<string, unknown>, sources: Array<SourceTypeReference>, artifacts: Array<ArtifactReference>, content_digest: string,
/**
 * When this revision was committed. Absent for revisions stored before this field existed.
 */
created_at?: string | null,
/**
 * Principal that committed a rollback. Ordinary revisions omit it.
 */
created_by?: AccessPrincipal | null,
/**
 * Historical revision restored by this rollback.
 */
restored_from_revision?: number | null,
/**
 * Reason recorded for a rollback.
 */
reason?: string | null, };
export type AtomicMemoryChannelScores = { text?: AtomicMemoryTextScore, vector?: AtomicMemoryVectorScore, };
export type AtomicMemoryContentSchema = "powercontext.atomic-memory.v1";
export type AtomicMemoryInput = { artifact: ArtifactReference, state_version: number, };
export type AtomicMemoryLifecycleRequest = { scope_id: string, target: AtomicMemoryInput, state: AtomicMemoryLifecycleState, };
export type AtomicMemoryLifecycleState = "forgotten";
export type AtomicMemoryMutationResponse = { changed: boolean, records: Array<AtomicMemoryRecord>, };
export type AtomicMemoryRecord = { artifact: ArtifactReference, kind: string, text: string, state: AtomicMemoryState, state_version: number, merged_into_id: string | null, };
export type AtomicMemorySearchHit = { memory: AtomicMemoryRecord,
/**
 * Raw RRF score. Hybrid mode applies the deployment's normalized relative FTS/vector weights. When reranked is true, this is the value before the reranker reordered the hits.
 */
score: number, matched_by: Array<MatchedBy>, scores?: AtomicMemoryChannelScores, };
export type AtomicMemorySearchMode = "text" | "vector" | "hybrid";
export type AtomicMemoryState = "active" | "forgotten" | "merged" | "retired";
export type AtomicMemoryStateResponse = { artifact: ArtifactReference, state: AtomicMemoryState, state_version: number, merged_into_id: string | null, };
export type AtomicMemoryTextScore = {
/**
 * The lexical score normalized to 0 to 1, where higher is a stronger match.
 */
relevance: number,
/**
 * The score as the lexical backend reported it. Its range depends on the backend.
 */
raw: number,
/**
 * The lexical backend that produced raw.
 */
metric: string, };
export type AtomicMemoryVectorScore = {
/**
 * Cosine similarity between the query and the memory vectors. Higher is a stronger match.
 */
similarity: number,
/**
 * The Euclidean distance between the unit vectors, as the index reported it.
 */
distance: number, };
export type AtomicMemoryWriteContent = { schema?: AtomicMemoryContentSchema, kind: string,
/**
 * Memory text is NFC-normalized and trimmed before enforcing an 8192 UTF-8 byte limit.
 */
text: string,
/**
 * Optional supplied single-line summary. When omitted, the Server stores a whitespace-collapsed text prefix of at most 200 Unicode characters, including a trailing ellipsis when truncated. Explicit writes do not invoke a generation model.
 */
description?: string | null, };
export type BootstrapDeliveryReading = { integration: string, state: BootstrapReceiptState, receipts: number,
/**
 * Sum of prepared package UTF-8 bytes in this current receipt state, not model tokens or proof of adoption.
 */
content_bytes: number,
/**
 * Latest preparation time in this group, not the delivery completion time.
 */
last_prepared_at: string, };
export type BootstrapDeliveryStatistics = { period: ResolvedUsagePeriod, retention_days: number, actual_adoption: ActualAdoption, by_integration: Array<BootstrapDeliveryReading>, };
export type BootstrapReceiptState = "pending" | "injected" | "skipped" | "failed";
export type BuiltinProfile = "coding" | "conversation";
export type CandidateFamily = "experience" | "skill" | "profile" | "atomic-memory" | "topic-memory" | "handoff" | "prompt";
export type CandidateFamilyCount = { family: CandidateFamily, total: number, pending: number, approved: number, rejected: number, };
export type CandidateInventoryStatistics = { total: number, pending: number, approved: number, rejected: number, by_family: Array<CandidateFamilyCount>, };
export type Capabilities = { prompts?: { [key in string]: PromptCapability },
/**
 * Whether asynchronous Artifact Dream execution is configured.
 */
artifact_dreaming?: boolean,
/**
 * Dream operations enabled by the current Runtime, including their reviewed effect.
 */
artifact_dreaming_operations?: Array<ArtifactDreamingOperationCapability>, source_types: Array<string>, artifact_families: Array<string>,
/**
 * Whether pending Sources can be extracted into Memory.
 */
memory_extraction: boolean, extraction?: ExtractionStatus,
/**
 * Whether the configured model can generate reviewed Experience Candidates.
 */
experience_generation?: boolean,
/**
 * Whether the configured model can generate reviewed managed Skill Candidates.
 */
managed_skill_generation?: boolean,
/**
 * Whether host-local external Skill discovery and exact resolution are configured.
 */
external_skill_registry?: boolean,
/**
 * Whether exact evidence can be generated into an inspectable Handoff Draft.
 */
handoff_generation: boolean, search_modes: Array<MemorySearchMode>,
/**
 * In-memory historical vector readiness keyed by Artifact family name. Clients must accept new family names. A missing or null map or an omitted family means its state is unreported. Only an explicit absent status means embeddings are not configured. This observation does not change Server health readiness.
 */
vector_backfill?: { [key in string]: FamilyVectorBackfill } | null, context_versions: Array<PreparedContextSchema>, context_protection?: ContextProtectionCapabilities, };
export type Configuration = "configured" | "unconfigured" | "unknown";
export type ConnectionAuthentication = "disabled" | "authenticated";
export type ConnectionIdentity = { server_id: string, authentication: ConnectionAuthentication, access_mode: AccessControlMode, principal: AccessPrincipal | null, };
export type ContextProtectionCapabilities = { check_versions: Array<string>, payload_versions: Array<string>, reuse_versions: Array<string>, reuse_families: Array<string>, enforcing: boolean, limits: ContextProtectionCapabilitiesLimits, };
export type ContextProtectionCapabilitiesLimits = { payload_bytes: number, binding_bytes: number, prepared_contexts: number, dependencies: number, send_seconds: number, correlate_seconds: number,
/**
 * The effective estimated-token limit of one Atomic Memory model input, including a deployment override. A gateway sizes each captured Source against it. Absent when the runtime does not report the limit.
 */
atomic_memory_input_tokens?: number,
/**
 * The most Sources one batch ContentSource capture request accepts. Absent when the Server does not offer the batch capture operation.
 */
capture_batch_sources?: number, };
export type ContractVersion = { major: number, minor: number, };
export type CreateScopeRequest = { title: string, summary: string, parent_scope_id?: string | null, context_references?: Array<string>, external_references?: Array<ScopeExternalReference>, idempotency_key: string, };
export type DreamOperation = "refine_experience" | "derive_skill" | "revise_skill" | "revise_profile" | "revise_memory" | "revise_topic_memory" | "refresh_handoff" | "revise_prompt" | "revise_tags";
export type DreamSourceReference = { source_type: string, source_id: string, locator?: SourceLocator, };
export type EditStatus = "unchanged" | "edited";
export type Effect = "review_then_publish" | "review_then_publish_configuration" | "review_then_replace_tags";
export type ErrorDetail = { code: string, message: string, details: Record<string, unknown> | null, };
export type ErrorResponse = { error: ErrorDetail, };
export type ExactScopeSelection = { mode: ExactScopeSelectionMode, scope_ids: Array<string>, };
export type ExactScopeSelectionMode = "exact";
export type ExperienceProposal = { situation: string, action: string, outcome: string, lesson: string, failure?: FailureRecord, };
export type ExtractionBackground = {
/**
 * Placement of the Memory Supervisor. None means no background executor; synchronous flush may still work.
 */
location: Location,
/**
 * Current local Supervisor leadership role. Standby is normal; null means no running local Supervisor.
 */
role?: Role | null,
/**
 * Local Supervisor lifecycle and control state, independent of individual worker outcomes. A running Supervisor may be retrying failed workers. External state is unknown.
 */
state: State,
/**
 * Whether this process schedules automatic Memory extraction. False still permits explicit flush and recovery of accepted work. Null means the external worker schedule is unknown.
 */
automatic_processing_enabled?: boolean | null, };
export type ExtractionFailure = {
/**
 * Sanitized category: model_configuration_error, model_timeout, model_unavailable, invalid_model_output, worker_timeout, worker_crash, invalid_worker_result, missing_durable_acknowledgement, supervisor_failed, lease_renewal_failed, scope_discovery_failed, or processing_failed. Raw exception messages, model inputs, and credentials are never returned.
 */
code: string,
/**
 * Inference for recognized model failures; otherwise the boundary where failure was observed. Flush or worker does not identify the failing internal component.
 */
stage: Stage,
/**
 * UTC time when this process observed the failure.
 */
occurred_at: string, };
export type ExtractionObservation = {
/**
 * Unverified means no execution outcome or control failure has been observed in this window. Observed means at least one success or failure is recorded; neither value is a health verdict.
 */
status: ExtractionObservationStatus,
/**
 * UTC start of this Runtime's observation window. Records cover this process and its child Memory workers, reset on Runtime restart, and do not include remote workers or a durable per-Scope failure history.
 */
since: string, last_failure?: ExtractionFailure,
/**
 * UTC time of the most recent local successful nonempty synchronous flush or acknowledged Memory worker invocation. This does not prove that a model was called or that any previous failure has recovered.
 */
last_success_at?: string | null, };
export type ExtractionObservationStatus = "unverified" | "observed";
export type ExtractionStatus = {
/**
 * Whether a local extraction model or custom pipeline is assembled. Configured does not verify credentials or connectivity. Unknown means execution is external and its configuration is not observed.
 */
configuration: Configuration, background: ExtractionBackground, observation: ExtractionObservation, };
export type FailureRecord = { signature: FailureSignature, repair_surface: RepairSurface, verification: FailureVerification, };
export type FailureSignature = { recall_cue: string, symptom?: string | null, };
export type FailureVerification = { condition: string, check_subject: string, };
export type FamilyCount = { family: string, total: number, };
export type FamilyVectorBackfill = { status: FamilyVectorBackfillStatus,
/**
 * Sanitized failure category when status is failed, otherwise null.
 */
last_error_code: string | null, };
export type FamilyVectorBackfillStatus = "absent" | "running" | "verifying" | "failed" | "ready";
export type FeatureContract = { version: ContractVersion, operations: Array<string>, };
export type GetStatsRequest = { selection: ScopeSelection, period?: StatsPeriod,
/**
 * Include current processing intent counters and, from a process that runs background processing, the scheduling state read from each processing intent. Does not reconstruct complete history.
 */
include_processing?: boolean, };
export type HandoffArtifactCitation = { kind: HandoffArtifactCitationKind, artifact_ref: ArtifactReference, };
export type HandoffArtifactCitationKind = "artifact";
export type HandoffCitation = HandoffSourceCitation | HandoffArtifactCitation;
export type HandoffContent = { generation?: HandoffGenerationMetadata, schema: HandoffSchema, objective: string, state: Array<HandoffStatement>, disposition: HandoffDisposition, next_action: HandoffStatement, omissions: Array<HandoffOmission>, };
export type HandoffDisposition = "continuable" | "blocked" | "complete";
export type HandoffGenerationMetadata = { scope_id: string, prompt_key: HandoffPromptKey, selection: Selection, artifact: ArtifactReference, definition_version: string, builtin_version: string, compiled_digest: string, original_draft_digest: string, edit_status: EditStatus, };
export type HandoffOmission = { text: string, citation: HandoffCitation, };
export type HandoffPromptKey = "handoff.generate";
export type HandoffSchema = "powercontext.handoff.v1";
export type HandoffSourceCitation = { kind: HandoffSourceCitationKind, source_ref: SourceReference, };
export type HandoffSourceCitationKind = "source";
export type HandoffStatement = { text: string, citations: Array<HandoffCitation>, };
export type HealthResponse = { status: string, };
export type InventoryStatistics = { sources: SourceInventoryStatistics, artifacts: ArtifactInventoryStatistics, candidates: CandidateInventoryStatistics, memory: MemoryInventoryStatistics, };
export type ListAtomicMemoryRequest = { scope_id: string, states?: Array<AtomicMemoryState>, kind?: string | null, tags?: Array<string>, tag_match?: TagMatch, limit?: number, cursor?: string | null, };
export type ListAtomicMemoryResponse = { items: Array<AtomicMemoryRecord>, next_cursor: string | null, };
export type Location = "local" | "external" | "none";
export type MatchedBy = "text" | "vector";
export type MemoryEntryInventoryStatistics = { total: number, active: number, inactive: number, by_kind: Array<MemoryKindCount>, };
export type MemoryInventoryStatistics = { entries: MemoryEntryInventoryStatistics, };
export type MemoryKindCount = { kind: string, total: number, active: number, inactive: number, };
export type MemoryMutationResponse = { changed: boolean, records: Array<AtomicMemoryRecord>, };
export type MemorySearchMode = "auto" | "fts" | "vector" | "hybrid";
export type ModelUsageDay = { date: string, generation: ModelUsageValue, embedding: ModelUsageValue, by_purpose: Array<ModelUsagePurposeBreakdown>, };
export type ModelUsagePurposeBreakdown = { purpose: string, generation: ModelUsageValue, embedding: ModelUsageValue, };
export type ModelUsageStatistics = { generation: ModelUsageValue, embedding: ModelUsageValue, };
export type ModelUsageValue = { requests: number, input_tokens: number | null, output_tokens: number | null, };
export type OutputKind = "candidate" | "tag_candidate";
export type PreparedContextSchema = "powercontext.prepared-context.v1";
export type ProcessingObservation = { binding: string, family?: string | null, state: ProcessingState, observed_at: string, scheduler_observed?: boolean, reason?: ProcessingReason, requested_generation?: number, handled_generation?: number, dirty_generation?: number, clean_generation?: number,
/**
 * When this process first saw the pending request. A lower bound known only to this process, not the durable age of all pending work.
 */
pending_since?: string | null, running_seconds?: number | null,
/**
 * Estimated seconds until a scheduler check, not a promised execution deadline.
 */
next_check_seconds?: number | null, worker_id?: string | null, attempt_generation?: number | null, retry_failures?: number | null, block_code?: string | null,
/**
 * Content-free failure category of the failure report stored on this Scope and binding's processing intent. Survives restarts and leadership changes, and is kept while the Scope is blocked. Absent when the Scope has not failed or after it succeeds. Never an exception message.
 */
last_error_code?: string | null,
/**
 * Owning observation boundary such as authorization, inference, worker, work_admission, or completion. Does not locate an internal domain operation.
 */
last_error_stage?: string | null,
/**
 * UTC database time at which the failure was reported, not the child event time or a durable history.
 */
last_error_at?: string | null,
/**
 * Existing execution identity of the invocation that reported the failure. Not a metric label.
 */
last_error_worker_id?: string | null,
/**
 * Existing trace identity of the last failed worker when supplied by the tracing adapter. Does not prove sampling or backend storage. Cleared with the failure report.
 */
last_error_trace_id?: string | null, };
export type ProcessingReason = "unobserved" | "waiting_schedule" | "waiting_dispatch" | "waiting_capacity" | "executing" | "retry_backoff" | "policy_block" | "idle";
export type ProcessingState = "idle" | "dirty" | "pending" | "acknowledged" | "queued" | "running" | "retry_wait" | "blocked";
export type Product = "powercontext";
export type ProfileAttributeValue = string | null | number | number | boolean;
export type ProfileWriteContent = { schema?: ProfileWriteSchema, content?: string, attribute_updates?: Record<string, unknown>, remove?: Array<string>,
/**
 * Cite the exact original Source references for each field, including any locator.
 */
evidence?: { [key in string]: Array<DreamSourceReference> }, restored_from_revision?: number | null, };
export type ProfileWriteSchema = "powercontext.profile.v2";
export type PromptCapability = { status: PromptCapabilityStatus, reason: Reason | null, definition_version: string, builtin_version: string, builtin_profile: BuiltinProfile | null, };
export type PromptCapabilityStatus = "supported" | "disabled" | "unsupported";
export type PromptContent = { schema_version: SchemaVersion, mode: PromptContentMode, instructions: string, demonstrations: Array<PromptDemonstration>, };
export type PromptContentMode = "auto" | "custom";
export type PromptDemonstration = {
/**
 * Complete JSON input matching the registered Prompt Definition.
 */
input: unknown | null,
/**
 * Desired JSON output matching the registered Prompt Definition.
 */
expected_output: unknown | null, };
export type ReadinessResponse = { status: ReadinessStatus, checks: { [key in string]: string }, };
export type ReadinessStatus = "ready" | "degraded" | "not_ready";
export type Reason = "operation_disabled" | "provider_not_configured" | "injected_component";
export type RecallTokenDay = { date: string, preparations: number, ready_preparations: number, comparable_preparations: number, baseline_tokens: number, recalled_tokens: number, token_reduction: number, };
export type RecallTokenStatistics = { period: ResolvedUsagePeriod, estimator: TokenEstimatorProfile, totals: RecallTokenValue, daily: Array<RecallTokenDay>, };
export type RecallTokenValue = { preparations: number, ready_preparations: number, comparable_preparations: number, baseline_tokens: number, recalled_tokens: number, token_reduction: number, };
export type RecurrenceStatistics = { selected: number, recurred: number, avoided: number, unknown: number, unlinked_handoff_citations: number, needing_review: number, top_revisions: Array<RecurrenceStreak>, };
export type RecurrenceStreak = { artifact_ref: ArtifactReference, signature_key: string, terminal_recurred_streak: number, };
export type RememberMemoryRequest = { scope_id: string, kind: string,
/**
 * Must not exceed 8192 UTF-8 bytes after normalization.
 */
text: string, reason?: string | null, expected_revision?: number | null,
/**
 * Optional supplied single-line summary. When omitted, the Server stores a whitespace-collapsed text prefix of at most 200 Unicode characters, including a trailing ellipsis when truncated. Explicit writes do not invoke a generation model.
 */
description?: string | null, };
export type RepairSurface = "experience_content" | "working_state" | "recall_policy" | "acceptance_check";
export type ReplaceArtifactRequest = { content: Record<string, unknown>,
/**
 * Historical Profile revision restored by this replacement. Must match content.restored_from_revision when both are set.
 */
restored_from_revision?: number | null,
/**
 * Required when restored_from_revision or content.restored_from_revision is set.
 */
reason?: string | null, };
export type ReplaceAtomicMemoryArtifactRequest = { content: AtomicMemoryWriteContent, };
export type ReplaceExperienceArtifactRequest = { content: ExperienceProposal, restored_from_revision?: number | null, reason?: string | null, };
export type ReplaceHandoffArtifactRequest = { content: HandoffContent, restored_from_revision?: number | null, reason?: string | null, };
export type ReplaceMemoryArtifactContent = { entries: Array<ReplaceMemoryArtifactEntry>, };
export type ReplaceMemoryArtifactEntry = {
/**
 * Existing logical entry to revise. Omit to append a new entry.
 */
entry_id?: string | null,
/**
 * Open application-defined kind; the Server preserves the supplied value.
 */
kind: string, text: string, };
export type ReplaceMemoryArtifactRequest = { content: ReplaceMemoryArtifactContent, };
export type ReplacePluginArtifactRequest = { content: Record<string, unknown>, };
export type ReplaceProfileArtifactRequest = { content: ProfileWriteContent,
/**
 * Historical Profile revision restored by this replacement. Must match content.restored_from_revision when both are set.
 */
restored_from_revision?: number | null,
/**
 * Required when restored_from_revision or content.restored_from_revision is set.
 */
reason?: string | null, };
export type ReplacePromptArtifactRequest = { content: PromptContent, restored_from_revision?: number | null, reason?: string | null, };
export type ReplaceSkillArtifactRequest = { content: SkillProposal, restored_from_revision?: number | null, reason?: string | null, };
export type ReplaceTopicMemoryArtifactRequest = { content: TopicMemoryWriteContent, restored_from_revision?: number | null, reason?: string | null, };
export type ResolvedUsagePeriod = { preset: StatsPeriod, start_date: string, end_date: string, timezone: Timezone, };
export type Role = "leader" | "standby";
export type SchemaVersion = "powercontext.prompt.v1";
export type ScopeDescriptor = { scope_id: string, title: string, summary: string, parent_scope_id?: string | null, context_references: Array<string>, external_references: Array<ScopeExternalReference>, version: number, };
export type ScopeExternalReference = { kind: string, value: string, };
export type ScopePage = { items: Array<ScopeDescriptor>, next_cursor?: string | null, };
export type ScopeQueryField = "scope_id" | "title" | "summary" | "external_reference_value" | "binding_external_id";
export type ScopeSelection = AllScopeSelection | ExactScopeSelection | SubtreeScopeSelection;
export type ScopeStats = { scope_id: string, inventory: InventoryStatistics, usage: UsageStatistics, recall: RecallTokenStatistics, recurrence: RecurrenceStatistics,
/**
 * Current durable bindings and locally observed scheduling state for this Scope; not a complete attempt history.
 */
processing?: Array<ProcessingObservation>, bootstrap_delivery?: BootstrapDeliveryStatistics, };
export type ScopedStats = { selection: ScopeSelection, scope_ids: Array<string>, as_of: string, inventory: InventoryStatistics, usage: UsageStatistics, recall: RecallTokenStatistics, by_scope: Array<ScopeStats>, };
export type SearchMemoryRequest = { tag_filter?: TagFilter, scope_id: string, query: string, limit?: number, mode?: MemorySearchMode, };
export type SearchMemoryResponse = { mode: AtomicMemorySearchMode, hits: Array<AtomicMemorySearchHit>, };
export type Selection = "built_in" | "artifact";
export type ServerInfo = {
/**
 * Compatibility version for this response shape and field semantics.
 */
schema_version: ContractVersion, product: Product,
/**
 * Opaque identity of the durable Server deployment. It is unrelated to Access deployment_id and remains stable across restarts, upgrades, backup restore and replicas sharing the same primary database.
 */
server_id: string, package_version: string,
/**
 * Major/minor projection of the OpenAPI info.version served by this package.
 */
api_contract_version: ContractVersion,
/**
 * Stable feature groups keyed by contract name.
 */
feature_contracts: { [key in string]: FeatureContract }, };
export type ShareUnit = "artifact" | "memory_entry";
export type SkillPackageReference = { tree_digest: string, archive_digest: string, file_count: number, uncompressed_size: number, archive_size: number, };
export type SkillProposal = { name: string, description: string, instructions: string, validation: Array<string>, package?: SkillPackageReference, license?: string | null, compatibility?: string | null, metadata?: { [key in string]: string }, allowed_tools?: string | null, };
export type SkillValidationItem = string;
export type SourceInventoryStatistics = { total: number, memory_processed: number, memory_pending: number, };
export type SourceLineRangeLocator = { kind: SourceLineRangeLocatorKind, start_line: number, end_line: number,
/**
 * Optional adapter-supplied heading path, bounded in Unicode characters rather than UTF-8 bytes.
 */
heading_path?: string | null, };
export type SourceLineRangeLocatorKind = "line_range";
export type SourceLocator = SourceSequenceLocator | SourceLineRangeLocator;
export type SourceReference = {
/**
 * Stable Source type.
 */
name: string, source_id: string, locator?: SourceLocator, };
export type SourceSequenceLocator = { kind: SourceSequenceLocatorKind, sequence: number, };
export type SourceSequenceLocatorKind = "sequence";
export type SourceTypeReference = {
/**
 * Stable Source type, including dynamically registered Source names.
 */
source_type: string,
/**
 * Source identity as accepted at ingestion, including Unicode and interior spaces.
 */
source_id: string, locator?: SourceLocator, };
export type Stage = "inference" | "flush" | "worker" | "supervisor" | "lease_renewal" | "scope_discovery";
export type State = "running" | "degraded" | "stopped" | "unknown";
export type StatsPeriod = "today" | "7d" | "30d";
export type SubtreeScopeSelection = { mode: SubtreeScopeSelectionMode, root_scope_id: string, };
export type SubtreeScopeSelectionMode = "subtree";
export type TagFilter = { tags: Array<string>, match?: TagMatch, };
export type TagMatch = "all" | "any";
export type Timezone = "UTC";
export type TokenEstimatorProfile = { estimator_id: string, version: string, };
export type TopicMemoryWriteContent = { title: string, summary: string, detail: string, };
export type Type = "user" | "service";
export type UpdateScopeRequest = { expected_version: number, title: string, summary: string, parent_scope_id?: string | null, context_references?: Array<string>, external_references?: Array<ScopeExternalReference>, };
export type UsageStatistics = { period: ResolvedUsagePeriod, totals: ModelUsageStatistics, by_purpose: Array<ModelUsagePurposeBreakdown>, daily: Array<ModelUsageDay>, };
