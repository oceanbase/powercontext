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

//! Operation-specific adapters. No renderer-supplied route, method or header is accepted.
use super::{Endpoint, MAX_RESPONSE_BYTES, Transport, safe_network_error, wire::*};
use crate::{
    credentials::Secret,
    error::SafeError,
    session_observations::{ObservationUnit, ObservedOperation, SessionObservations},
};
use reqwest::{
    Method,
    header::{AUTHORIZATION, HeaderValue, IF_MATCH},
};
use serde::{Deserialize, Deserializer, Serialize, de::DeserializeOwned};
use ts_rs::TS;

#[derive(Clone, Debug, Serialize, TS)]
#[serde(rename_all = "camelCase")]
pub struct ApiFailure {
    pub code: SafeError,
    pub request_id: Option<String>,
    /// Conservatively true once handed to the HTTP client, even if delivery is uncertain.
    pub dispatched: bool,
}
impl ApiFailure {
    pub fn before(code: SafeError) -> Self {
        Self {
            code,
            request_id: None,
            dispatched: false,
        }
    }
}
impl From<SafeError> for ApiFailure {
    fn from(code: SafeError) -> Self {
        Self::before(code)
    }
}

#[derive(Clone, Serialize, TS)]
pub struct MemorySaveResponse {
    pub changed: bool,
    pub records: Vec<AtomicMemoryRecord>,
}
#[derive(Clone, Serialize, TS)]
pub struct MemorySearchHit {
    pub artifact: ArtifactReference,
    pub text: String,
    pub score: f64,
    pub matched_by: Vec<String>,
}
#[derive(Clone, Serialize, TS)]
pub struct MemorySearchResponse {
    pub hits: Vec<MemorySearchHit>,
}
#[derive(Clone, Debug, Serialize, TS)]
pub struct AtomicMemoryDetail {
    pub artifact: ArtifactReference,
    pub kind: String,
    pub text: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    #[ts(optional)]
    pub description: Option<String>,
    pub source_refs: Vec<SourceTypeReference>,
}

/// Desktop accepts one exact Scope, never an all-Scopes or subtree selection.
/// Use the concrete generated selection so this IPC boundary cannot widen it.
#[derive(Clone, Debug, Serialize, Deserialize, TS)]
#[serde(deny_unknown_fields)]
pub struct ExactScopeStatistics {
    pub selection: ExactScopeSelection,
    pub scope_ids: Vec<String>,
    pub as_of: String,
    pub inventory: InventoryStatistics,
    pub usage: UsageStatistics,
    pub recall: ExactRecallTokenStatistics,
    pub by_scope: Vec<ExactScopeStatisticsItem>,
}

// The public contract permits a null estimator at both aggregation levels.
#[derive(Clone, Debug, Serialize, Deserialize, TS)]
#[serde(deny_unknown_fields)]
pub struct ExactRecallTokenStatistics {
    pub period: ResolvedUsagePeriod,
    pub estimator: Option<TokenEstimatorProfile>,
    pub totals: RecallTokenValue,
    pub daily: Vec<RecallTokenDay>,
}

#[derive(Clone, Debug, Serialize, Deserialize, TS)]
#[serde(deny_unknown_fields)]
pub struct ExactScopeStatisticsItem {
    pub scope_id: String,
    pub inventory: InventoryStatistics,
    pub usage: UsageStatistics,
    pub recall: ExactRecallTokenStatistics,
    pub recurrence: RecurrenceStatistics,
    #[ts(optional)]
    #[serde(skip_serializing_if = "Option::is_none")]
    pub processing: Option<Vec<ProcessingObservation>>,
    #[ts(optional)]
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bootstrap_delivery: Option<BootstrapDeliveryStatistics>,
}

#[derive(Serialize)]
struct ExactStatsRequest {
    selection: ExactScopeSelection,
    period: StatsPeriod,
}

pub struct ServerApi {
    transport: Transport,
    endpoint: Endpoint,
    credential: Option<Secret>,
    observations: SessionObservations,
}

/// A foreign product is a recognizable incompatibility, rather than malformed JSON.
pub enum DiscoveryDocument {
    Server(ServerInfo),
    UnsupportedProduct,
}
impl<'de> Deserialize<'de> for DiscoveryDocument {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        #[derive(Deserialize)]
        #[serde(untagged)]
        enum Document {
            Server(ServerInfo),
            OtherProduct { product: String },
        }
        let server = match Document::deserialize(deserializer)? {
            Document::Server(server) => server,
            Document::OtherProduct { product } if product != "powercontext" => {
                return Ok(Self::UnsupportedProduct);
            }
            _ => return Err(serde::de::Error::custom("invalid discovery document")),
        };
        if server.server_id.is_empty()
            || server.server_id.chars().count() > 128
            || server.package_version.is_empty()
            || server.schema_version.major < 1
            || server.schema_version.minor < 0
            || server.api_contract_version.major < 1
            || server.api_contract_version.minor < 0
            || server.feature_contracts.values().any(|feature| {
                feature.version.major < 1
                    || feature.version.minor < 0
                    || feature.operations.is_empty()
                    || feature
                        .operations
                        .iter()
                        .collect::<std::collections::BTreeSet<_>>()
                        .len()
                        != feature.operations.len()
            })
        {
            return Err(serde::de::Error::custom("invalid discovery document"));
        }
        Ok(Self::Server(server))
    }
}
enum PathBinding<'a> {
    ArtifactRevision(&'a ArtifactReference),
    ArtifactHead(&'a str),
    AtomicMemoryState(&'a str),
}

impl ServerApi {
    pub fn new(
        endpoint: Endpoint,
        ca_pem: Option<&[u8]>,
        credential: Option<Secret>,
    ) -> Result<Self, SafeError> {
        Ok(Self {
            transport: Transport::new(ca_pem)?,
            endpoint,
            credential,
            observations: SessionObservations::default(),
        })
    }
    pub fn with_observations(mut self, observations: SessionObservations) -> Self {
        self.observations = observations;
        self
    }
    async fn execute<T: DeserializeOwned>(
        &self,
        operation: ObservedOperation,
        scope: Option<&str>,
        query: &[(String, String)],
        body: Option<serde_json::Value>,
        allow_not_ready: bool,
    ) -> Result<T, ApiFailure> {
        self.execute_path(operation, scope, query, body, allow_not_ready, None, None)
            .await
    }
    #[allow(clippy::too_many_arguments)]
    async fn execute_path<T: DeserializeOwned>(
        &self,
        operation: ObservedOperation,
        scope: Option<&str>,
        query: &[(String, String)],
        body: Option<serde_json::Value>,
        allow_not_ready: bool,
        binding: Option<PathBinding<'_>>,
        if_match: Option<&str>,
    ) -> Result<T, ApiFailure> {
        let _permit = self
            .transport
            .slots
            .try_acquire()
            .map_err(|_| ApiFailure::before(SafeError::Busy))?;
        let manifest: serde_json::Value = serde_json::from_str(include_str!("operations.json"))
            .map_err(|_| ApiFailure::before(SafeError::InvalidResponse))?;
        let descriptor = &manifest["operations"][operation.id()];
        let method = descriptor["method"]
            .as_str()
            .ok_or(SafeError::InvalidResponse)?;
        let method =
            Method::from_bytes(method.as_bytes()).map_err(|_| SafeError::InvalidResponse)?;
        let mut url = self.endpoint.operation_url(operation.id())?;
        if let Some(binding) = binding {
            let scope = scope.ok_or(SafeError::ScopeRequired)?;
            validate_scope(scope)?;
            match binding {
                PathBinding::ArtifactRevision(artifact) => {
                    if operation != ObservedOperation::GetArtifactRevision
                        || !descriptor["path"].as_str().is_some_and(|p| {
                            p.ends_with(
                                "/scopes/{scope_id}/artifacts/{family}/{artifact_id}/revisions/{revision}",
                            )
                        })
                    {
                        return Err(SafeError::InvalidResponse.into());
                    }
                    let revision = artifact.revision.to_string();
                    let mut segments = url
                        .path_segments_mut()
                        .map_err(|_| SafeError::InvalidEndpoint)?;
                    for _ in 0..7 {
                        segments.pop();
                    }
                    segments.extend([
                        "scopes",
                        scope,
                        "artifacts",
                        "atomic-memory",
                        &artifact.artifact_id,
                        "revisions",
                        &revision,
                    ]);
                }
                PathBinding::ArtifactHead(artifact_id) => {
                    if operation != ObservedOperation::ReplaceArtifact
                        || !descriptor["path"].as_str().is_some_and(|p| {
                            p.ends_with("/scopes/{scope_id}/artifacts/{family}/{artifact_id}")
                        })
                    {
                        return Err(SafeError::InvalidResponse.into());
                    }
                    let mut segments = url
                        .path_segments_mut()
                        .map_err(|_| SafeError::InvalidEndpoint)?;
                    for _ in 0..5 {
                        segments.pop();
                    }
                    segments.extend(["scopes", scope, "artifacts", "atomic-memory", artifact_id]);
                }
                PathBinding::AtomicMemoryState(artifact_id) => {
                    if operation != ObservedOperation::GetAtomicMemoryState
                        || !descriptor["path"].as_str().is_some_and(|p| {
                            p.ends_with(
                                "/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/state",
                            )
                        })
                    {
                        return Err(SafeError::InvalidResponse.into());
                    }
                    let mut segments = url
                        .path_segments_mut()
                        .map_err(|_| SafeError::InvalidEndpoint)?;
                    for _ in 0..6 {
                        segments.pop();
                    }
                    segments.extend([
                        "scopes",
                        scope,
                        "artifacts",
                        "atomic-memory",
                        artifact_id,
                        "state",
                    ]);
                }
            }
        } else if let Some(id) = scope {
            validate_scope(id)?;
            // Replace the generated placeholder using URL path-segment encoding, never string interpolation.
            if !descriptor["path"]
                .as_str()
                .is_some_and(|p| p.ends_with("/{scope_id}"))
            {
                return Err(SafeError::InvalidResponse.into());
            }
            url.path_segments_mut()
                .map_err(|_| SafeError::InvalidEndpoint)?
                .pop()
                .push(id);
        }
        if !query.is_empty() {
            url.query_pairs_mut()
                .extend_pairs(query.iter().map(|(k, v)| (k.as_str(), v.as_str())));
        }
        let mut request = self.transport.client.request(method, url);
        if let Some(secret) = &self.credential {
            let mut value = HeaderValue::from_str(&format!("Bearer {}", secret.expose()))
                .map_err(|_| SafeError::InvalidCredential)?;
            value.set_sensitive(true);
            request = request.header(AUTHORIZATION, value);
        }
        if let Some(etag) = if_match {
            let value = HeaderValue::from_str(etag).map_err(|_| SafeError::InvalidInput)?;
            request = request.header(IF_MATCH, value);
        }
        if let Some(body) = body {
            request = request.json(&body);
        }
        let request = request.build().map_err(|_| SafeError::InvalidInput)?;
        let mut observation = self
            .observations
            .begin(ObservationUnit::HttpRequest, operation);
        let result = async {
            let failure = |code, request_id| ApiFailure {
                code,
                request_id,
                dispatched: true,
            };
            let mut response = self
                .transport
                .client
                .execute(request)
                .await
                .map_err(|e| failure(safe_network_error(e), None))?;
            let request_id = response
                .headers()
                .get("X-PowerContext-Request-ID")
                .and_then(|v| v.to_str().ok())
                .filter(|v| {
                    !v.is_empty()
                        && v.len() <= 128
                        && v.bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
                })
                .map(str::to_owned);
            let status = response.status().as_u16();
            observation.http_status(status);
            let expected_status = if operation == ObservedOperation::CreateScope {
                201
            } else {
                200
            };
            if status != expected_status && !(allow_not_ready && status == 503) {
                let code = match status {
                    300..=399 => SafeError::Redirect,
                    401 => SafeError::Unauthorized,
                    403 => SafeError::Forbidden,
                    404 => SafeError::NotFound,
                    409 | 412 => SafeError::Conflict,
                    410 => SafeError::CursorExpired,
                    400 if operation == ObservedOperation::ListAtomicMemories
                        || (operation == ObservedOperation::ListScopes
                            && query.iter().any(|(name, _)| name == "cursor")) =>
                    {
                        match read_error_code(&mut response).await.as_deref() {
                            Some("invalid_cursor") => SafeError::CursorExpired,
                            _ => SafeError::InvalidInput,
                        }
                    }
                    400 | 422 | 428 => SafeError::InvalidInput,
                    503 => server_error_code(&mut response).await,
                    500..=599 => SafeError::Server,
                    _ => SafeError::InvalidResponse,
                };
                return Err(failure(code, request_id));
            }
            if response
                .content_length()
                .is_some_and(|n| n > MAX_RESPONSE_BYTES as u64)
            {
                return Err(failure(SafeError::ResponseTooLarge, request_id));
            }
            let mut bytes = Vec::new();
            while let Some(chunk) = response
                .chunk()
                .await
                .map_err(|e| failure(safe_network_error(e), request_id.clone()))?
            {
                if bytes.len() + chunk.len() > MAX_RESPONSE_BYTES {
                    return Err(failure(SafeError::ResponseTooLarge, request_id));
                }
                bytes.extend_from_slice(&chunk);
            }
            match serde_json::from_slice(&bytes) {
                Ok(value) => Ok(value),
                // Readiness treats 503 as a fact, but admission can also reject with
                // an ErrorResponse before readiness is evaluated. Distinguish that
                // contract-valid error from a malformed 503 payload.
                Err(_) if status == 503 && allow_not_ready => Err(failure(
                    error_response_code(&bytes).unwrap_or(SafeError::InvalidResponse),
                    request_id,
                )),
                Err(_) => Err(failure(SafeError::InvalidResponse, request_id)),
            }
        }
        .await;
        observation.finish(&result);
        result
    }
    pub async fn live(&self) -> Result<HealthResponse, ApiFailure> {
        let result: HealthResponse = self
            .execute(ObservedOperation::GetLiveness, None, &[], None, false)
            .await?;
        if result.status != "ok" {
            return Err(SafeError::InvalidResponse.into());
        }
        Ok(result)
    }
    pub async fn configuration(&self) -> Result<ServerConfigurationResponse, ApiFailure> {
        self.execute(ObservedOperation::GetConfig, None, &[], None, false)
            .await
    }
    pub async fn update_configuration(
        &self,
        request: UpdateConfigRequest,
    ) -> Result<UpdateConfigResponse, ApiFailure> {
        let body = serde_json::to_value(request).map_err(|_| SafeError::InvalidResponse)?;
        self.execute(
            ObservedOperation::UpdateConfig,
            None,
            &[],
            Some(body),
            false,
        )
        .await
    }
    pub async fn server_info(&self) -> Result<DiscoveryDocument, ApiFailure> {
        self.execute(ObservedOperation::GetServerInfo, None, &[], None, false)
            .await
    }
    pub async fn readiness(&self) -> Result<ReadinessResponse, ApiFailure> {
        self.execute(ObservedOperation::GetReadiness, None, &[], None, true)
            .await
    }
    pub async fn principal(&self) -> Result<AccessMeResponse, ApiFailure> {
        let result: AccessMeResponse = self
            .execute(
                ObservedOperation::GetAccessPrincipal,
                None,
                &[],
                None,
                false,
            )
            .await?;
        if result.principal.id.is_empty()
            || result.principal.id.chars().count() > 255
            || !matches!(
                result.principal.r#type,
                crate::transport::wire::Type::User | crate::transport::wire::Type::Service
            )
        {
            return Err(SafeError::InvalidResponse.into());
        }
        Ok(result)
    }
    pub async fn connection_identity(&self) -> Result<ConnectionIdentity, ApiFailure> {
        let result: ConnectionIdentity = self
            .execute(
                ObservedOperation::GetConnectionIdentity,
                None,
                &[],
                None,
                false,
            )
            .await?;
        let valid = match result.authentication {
            ConnectionAuthentication::Disabled => {
                result.access_mode == AccessControlMode::Disabled && result.principal.is_none()
            }
            ConnectionAuthentication::Authenticated => {
                result.principal.as_ref().is_some_and(|principal| {
                    !principal.id.is_empty()
                        && principal.id.chars().count() <= 255
                        && matches!(principal.r#type, Type::User | Type::Service)
                })
            }
        };
        if result.server_id.is_empty() || result.server_id.chars().count() > 128 || !valid {
            return Err(SafeError::InvalidResponse.into());
        }
        Ok(result)
    }
    pub async fn capabilities(&self) -> Result<Capabilities, ApiFailure> {
        self.execute(ObservedOperation::GetCapabilities, None, &[], None, false)
            .await
    }
    pub async fn scopes(
        &self,
        search: &str,
        cursor: Option<&str>,
    ) -> Result<ScopePage, ApiFailure> {
        if search.chars().count() > 256 || cursor.is_some_and(|v| v.is_empty() || v.len() > 4096) {
            return Err(SafeError::InvalidInput.into());
        }
        let mut query = vec![("limit".into(), "50".into())];
        if !search.is_empty() {
            query.extend([
                ("query".into(), search.into()),
                ("query_field".into(), "title".into()),
            ]);
        }
        if let Some(cursor) = cursor {
            query.push(("cursor".into(), cursor.into()));
        }
        let result: ScopePage = self
            .execute(ObservedOperation::ListScopes, None, &query, None, false)
            .await?;
        if result.items.len() > 50
            || result
                .next_cursor
                .as_ref()
                .and_then(|c| c.as_ref())
                .is_some_and(|c| c.is_empty() || c.len() > 4096)
        {
            return Err(SafeError::InvalidResponse.into());
        }
        for scope in &result.items {
            validate_scope(&scope.scope_id).map_err(|_| SafeError::InvalidResponse)?;
        }
        Ok(result)
    }
    pub async fn scope(&self, id: &str) -> Result<ScopeDescriptor, ApiFailure> {
        let result: ScopeDescriptor = self
            .execute(ObservedOperation::GetScope, Some(id), &[], None, false)
            .await?;
        if result.scope_id != id {
            return Err(SafeError::InvalidResponse.into());
        }
        Ok(result)
    }
    pub async fn create_scope(
        &self,
        title: &str,
        summary: &str,
        idempotency_key: &str,
        parent_scope_id: Option<&str>,
        context_references: Option<&[String]>,
    ) -> Result<ScopeDescriptor, ApiFailure> {
        validate_scope_title(title)?;
        validate_scope_summary(summary)?;
        validate_idempotency_key(idempotency_key)?;
        if let Some(parent) = parent_scope_id {
            validate_scope(parent)?;
        }
        if let Some(references) = context_references {
            validate_context_references(references)?;
        }
        let request = CreateScopeRequest {
            title: title.to_owned(),
            summary: summary.to_owned(),
            parent_scope_id: parent_scope_id.map(|id| Some(id.to_owned())),
            context_references: context_references.map(|refs| refs.to_vec()),
            external_references: None,
            idempotency_key: idempotency_key.to_owned(),
        };
        let body = serde_json::to_value(request)
            .map_err(|_| ApiFailure::before(SafeError::InvalidInput))?;
        let result: ScopeDescriptor = self
            .execute(ObservedOperation::CreateScope, None, &[], Some(body), false)
            .await?;
        if !valid_scope_descriptor(&result) {
            return Err(invalid_received());
        }
        Ok(result)
    }
    #[allow(clippy::too_many_arguments)]
    pub async fn update_scope(
        &self,
        scope_id: &str,
        expected_version: i64,
        title: &str,
        summary: &str,
        parent_scope_id: Option<&str>,
        context_references: Option<&[String]>,
        external_references: Option<&[ScopeExternalReference]>,
    ) -> Result<ScopeDescriptor, ApiFailure> {
        validate_scope(scope_id)?;
        validate_expected_version(expected_version)?;
        validate_scope_title(title)?;
        validate_scope_summary(summary)?;
        if let Some(parent) = parent_scope_id {
            validate_scope(parent)?;
        }
        if let Some(references) = context_references {
            validate_context_references(references)?;
        }
        if let Some(external) = external_references {
            validate_external_references(external)?;
        }
        let request = UpdateScopeRequest {
            expected_version,
            title: title.to_owned(),
            summary: summary.to_owned(),
            parent_scope_id: Some(parent_scope_id.map(str::to_owned)),
            context_references: context_references.map(|refs| refs.to_vec()),
            external_references: external_references.map(|refs| refs.to_vec()),
        };
        let body = serde_json::to_value(request)
            .map_err(|_| ApiFailure::before(SafeError::InvalidInput))?;
        let result: ScopeDescriptor = self
            .execute(
                ObservedOperation::UpdateScope,
                Some(scope_id),
                &[],
                Some(body),
                false,
            )
            .await?;
        if result.scope_id != scope_id || !valid_scope_descriptor(&result) {
            return Err(invalid_received());
        }
        Ok(result)
    }
    pub async fn default_scope(&self) -> Result<ScopeDescriptor, ApiFailure> {
        self.execute(ObservedOperation::GetDefaultScope, None, &[], None, false)
            .await
    }
    pub async fn stats(
        &self,
        scope: &str,
        period: StatsPeriod,
    ) -> Result<ExactScopeStatistics, ApiFailure> {
        validate_scope(scope)?;
        let selection =
            ExactScopeSelection::new(ExactScopeSelectionMode::Exact, vec![scope.into()]);
        let request = ExactStatsRequest {
            selection: selection.clone(),
            period,
        };
        let body = serde_json::to_value(request).map_err(|_| SafeError::InvalidInput)?;
        let result: ExactScopeStatistics = self
            .execute(ObservedOperation::GetStats, None, &[], Some(body), false)
            .await?;
        if result.selection != selection
            || result.scope_ids != [scope]
            || result.by_scope.len() != 1
            || result.by_scope[0].scope_id != scope
            || result.usage.period.preset != period
            || result.recall.period != result.usage.period
            || result.usage.daily.len() > 30
            || result.recall.daily.len() > 30
            || result.usage.by_purpose.len() > 16
        {
            return Err(SafeError::InvalidResponse.into());
        }
        Ok(result)
    }
    pub async fn remember(
        &self,
        scope: &str,
        text: &str,
    ) -> Result<MemorySaveResponse, ApiFailure> {
        validate_scope(scope)?;
        validate_text(text)?;
        let request = RememberMemoryRequest {
            scope_id: scope.to_owned(),
            kind: "note".to_owned(),
            text: text.to_owned(),
            reason: None,
            expected_revision: None,
            description: None,
        };
        let body = serde_json::to_value(request)
            .map_err(|_| ApiFailure::before(SafeError::InvalidInput))?;
        let result: MemoryMutationResponse = self
            .execute(
                ObservedOperation::RememberMemory,
                None,
                &[],
                Some(body),
                false,
            )
            .await?;
        if result
            .records
            .iter()
            .any(|record| !valid_atomic_record(record))
        {
            return Err(invalid_received());
        }
        Ok(MemorySaveResponse {
            changed: result.changed,
            records: result.records,
        })
    }

    pub async fn list_atomic_memories(
        &self,
        scope: &str,
        lifecycle: Option<AtomicMemoryState>,
        cursor: Option<&str>,
    ) -> Result<ListAtomicMemoryResponse, ApiFailure> {
        const LIMIT: usize = 20;
        validate_scope(scope)?;
        if cursor.is_some_and(|value| value.is_empty() || value.len() > 4096) {
            return Err(SafeError::InvalidInput.into());
        }
        let states = lifecycle.map_or_else(
            || {
                vec![
                    AtomicMemoryState::Active,
                    AtomicMemoryState::Forgotten,
                    AtomicMemoryState::Merged,
                    AtomicMemoryState::Retired,
                ]
            },
            |state| vec![state],
        );
        let request = ListAtomicMemoryRequest {
            scope_id: scope.into(),
            states: Some(states),
            kind: None,
            tags: None,
            tag_match: None,
            limit: Some(LIMIT as i64),
            cursor: cursor.map(|value| Some(value.to_owned())),
        };
        let body = serde_json::to_value(request)
            .map_err(|_| ApiFailure::before(SafeError::InvalidInput))?;
        let page: ListAtomicMemoryResponse = self
            .execute(
                ObservedOperation::ListAtomicMemories,
                None,
                &[],
                Some(body),
                false,
            )
            .await?;
        if page.items.len() > LIMIT
            || page.items.iter().any(|record| {
                !valid_atomic_record(record) || lifecycle.is_some_and(|state| record.state != state)
            })
            || page
                .items
                .windows(2)
                .any(|items| items[0].artifact.artifact_id >= items[1].artifact.artifact_id)
            || page.next_cursor.as_deref().is_some_and(|next| {
                next.is_empty()
                    || next.len() > 4096
                    || Some(next) == cursor
                    || page.items.is_empty()
            })
        {
            return Err(invalid_received());
        }
        Ok(page)
    }

    pub async fn search(
        &self,
        scope: &str,
        query: &str,
    ) -> Result<MemorySearchResponse, ApiFailure> {
        validate_scope(scope)?;
        validate_text(query)?;
        let request = SearchMemoryRequest {
            tag_filter: None,
            scope_id: scope.to_owned(),
            query: query.to_owned(),
            limit: Some(10),
            mode: Some(MemorySearchMode::Fts),
        };
        let body = serde_json::to_value(request)
            .map_err(|_| ApiFailure::before(SafeError::InvalidInput))?;
        let result: SearchMemoryResponse = self
            .execute(
                ObservedOperation::SearchMemory,
                None,
                &[],
                Some(body),
                false,
            )
            .await?;
        if result.mode != AtomicMemorySearchMode::Text
            || result.hits.len() > 10
            || result.hits.iter().any(|hit| {
                !valid_atomic_record(&hit.memory)
                    || hit.memory.state != AtomicMemoryState::Active
                    || !hit.score.is_finite()
                    || hit.matched_by.iter().any(|channel| {
                        !matches!(
                            channel,
                            crate::transport::wire::MatchedBy::Text
                                | crate::transport::wire::MatchedBy::Vector
                        )
                    })
            })
        {
            return Err(SafeError::InvalidResponse.into());
        }
        let hits = result
            .hits
            .into_iter()
            .map(|hit| MemorySearchHit {
                artifact: hit.memory.artifact,
                text: hit.memory.text,
                score: hit.score,
                matched_by: hit
                    .matched_by
                    .into_iter()
                    .map(|channel| match channel {
                        crate::transport::wire::MatchedBy::Text => "text".to_owned(),
                        crate::transport::wire::MatchedBy::Vector => "vector".to_owned(),
                    })
                    .collect(),
            })
            .collect();
        Ok(MemorySearchResponse { hits })
    }
    pub async fn atomic_entry(
        &self,
        scope: &str,
        artifact: &ArtifactReference,
    ) -> Result<AtomicMemoryDetail, ApiFailure> {
        validate_scope(scope)?;
        if artifact.family != "atomic-memory" || !valid_reference(artifact) {
            return Err(SafeError::InvalidInput.into());
        }
        let result: ArtifactRevision = self
            .execute_path(
                ObservedOperation::GetArtifactRevision,
                Some(scope),
                &[],
                None,
                false,
                Some(PathBinding::ArtifactRevision(artifact)),
                None,
            )
            .await?;
        parse_atomic_detail(scope, artifact, result, Some(artifact.revision))
            .map_err(ApiFailure::before)
    }
    pub async fn replace_atomic_memory(
        &self,
        scope: &str,
        artifact: &ArtifactReference,
        kind: &str,
        text: &str,
        description: Option<&str>,
    ) -> Result<AtomicMemoryDetail, ApiFailure> {
        validate_scope(scope)?;
        validate_atomic_reference(artifact)?;
        validate_kind(kind)?;
        validate_text(text)?;
        let request = ReplaceAtomicMemoryArtifactRequest {
            content: AtomicMemoryWriteContent {
                schema: Some(AtomicMemoryContentSchema::PowercontextAtomicMemoryV1),
                kind: kind.to_owned(),
                text: text.to_owned(),
                description: description.map(|value| Some(value.to_owned())),
            },
        };
        let body = serde_json::to_value(request)
            .map_err(|_| ApiFailure::before(SafeError::InvalidInput))?;
        let if_match = format!("\"revision:{}\"", artifact.revision);
        let result: ArtifactRevision = self
            .execute_path(
                ObservedOperation::ReplaceArtifact,
                Some(scope),
                &[],
                Some(body),
                false,
                Some(PathBinding::ArtifactHead(&artifact.artifact_id)),
                Some(&if_match),
            )
            .await?;
        parse_atomic_detail(scope, artifact, result, None).map_err(|_| invalid_received())
    }
    pub async fn atomic_memory_state(
        &self,
        scope: &str,
        artifact_id: &str,
    ) -> Result<AtomicMemoryStateResponse, ApiFailure> {
        validate_scope(scope)?;
        validate_artifact_id(artifact_id)?;
        let result: AtomicMemoryStateResponse = self
            .execute_path(
                ObservedOperation::GetAtomicMemoryState,
                Some(scope),
                &[],
                None,
                false,
                Some(PathBinding::AtomicMemoryState(artifact_id)),
                None,
            )
            .await?;
        if result.artifact.family != "atomic-memory"
            || result.artifact.artifact_id != artifact_id
            || !valid_reference(&result.artifact)
            || !(0..=9_007_199_254_740_991).contains(&result.state_version)
            || (result.state == AtomicMemoryState::Merged) != result.merged_into_id.is_some()
        {
            return Err(SafeError::InvalidResponse.into());
        }
        Ok(result)
    }
    pub async fn forget_atomic_memory(
        &self,
        scope: &str,
        artifact: &ArtifactReference,
        state_version: i64,
    ) -> Result<MemorySaveResponse, ApiFailure> {
        validate_scope(scope)?;
        validate_atomic_reference(artifact)?;
        validate_state_version(state_version)?;
        let request = AtomicMemoryLifecycleRequest {
            scope_id: scope.to_owned(),
            target: AtomicMemoryInput {
                artifact: artifact.clone(),
                state_version,
            },
            state: AtomicMemoryLifecycleState::Forgotten,
        };
        let body = serde_json::to_value(request)
            .map_err(|_| ApiFailure::before(SafeError::InvalidInput))?;
        let result: AtomicMemoryMutationResponse = self
            .execute(
                ObservedOperation::ChangeAtomicMemoryLifecycle,
                None,
                &[],
                Some(body),
                false,
            )
            .await?;
        if (result.changed && result.records.is_empty())
            || result.records.iter().any(|record| {
                !valid_atomic_record(record)
                    || record.artifact.artifact_id != artifact.artifact_id
                    || record.state != AtomicMemoryState::Forgotten
            })
        {
            return Err(invalid_received());
        }
        Ok(MemorySaveResponse {
            changed: result.changed,
            records: result.records,
        })
    }
}
fn parse_atomic_detail(
    scope: &str,
    expected: &ArtifactReference,
    result: ArtifactRevision,
    exact_revision: Option<i64>,
) -> Result<AtomicMemoryDetail, SafeError> {
    let revision_ok = match exact_revision {
        Some(revision) => result.revision == revision,
        None => {
            result.revision > expected.revision
                && (1..=9_007_199_254_740_991).contains(&result.revision)
        }
    };
    if result.scope_id != scope
        || result.family != "atomic-memory"
        || result.artifact_id != expected.artifact_id
        || !revision_ok
        || result.content.get("schema").and_then(|v| v.as_str())
            != Some("powercontext.atomic-memory.v1")
        || !result.artifacts.iter().all(valid_reference)
    {
        return Err(SafeError::InvalidResponse);
    }
    let kind = result
        .content
        .get("kind")
        .and_then(|v| v.as_str())
        .filter(|v| !v.trim().is_empty() && v.chars().count() <= 128)
        .ok_or(SafeError::InvalidResponse)?;
    let text = result
        .content
        .get("text")
        .and_then(|v| v.as_str())
        .filter(|v| !v.is_empty())
        .ok_or(SafeError::InvalidResponse)?;
    Ok(AtomicMemoryDetail {
        artifact: ArtifactReference {
            family: result.family,
            artifact_id: result.artifact_id,
            revision: result.revision,
        },
        kind: kind.into(),
        text: text.into(),
        description: match result.content.get("description") {
            None | Some(serde_json::Value::Null) => None,
            Some(serde_json::Value::String(value)) => Some(value.clone()),
            _ => return Err(SafeError::InvalidResponse),
        },
        source_refs: result.sources,
    })
}
pub fn validate_scope(id: &str) -> Result<(), SafeError> {
    if id.trim().is_empty() || id.chars().count() > 256 || matches!(id, "." | "..") {
        return Err(SafeError::InvalidInput);
    }
    Ok(())
}
pub fn validate_scope_title(title: &str) -> Result<(), SafeError> {
    if title.trim().is_empty() || title.chars().count() > 256 {
        return Err(SafeError::InvalidInput);
    }
    Ok(())
}
pub fn validate_scope_summary(summary: &str) -> Result<(), SafeError> {
    if summary.trim().is_empty() || summary.chars().count() > 2000 {
        return Err(SafeError::InvalidInput);
    }
    Ok(())
}
pub fn validate_idempotency_key(key: &str) -> Result<(), SafeError> {
    if key.trim().is_empty() || key.chars().count() > 256 {
        return Err(SafeError::InvalidInput);
    }
    Ok(())
}
pub fn validate_expected_version(version: i64) -> Result<(), SafeError> {
    if !(1..=9_007_199_254_740_991).contains(&version) {
        return Err(SafeError::InvalidInput);
    }
    Ok(())
}
pub fn validate_context_references(references: &[String]) -> Result<(), SafeError> {
    let mut seen = std::collections::BTreeSet::new();
    for reference in references {
        if reference.trim().is_empty()
            || reference.chars().count() > 256
            || !seen.insert(reference.as_str())
        {
            return Err(SafeError::InvalidInput);
        }
    }
    Ok(())
}
pub fn validate_external_references(
    references: &[ScopeExternalReference],
) -> Result<(), SafeError> {
    let mut seen = std::collections::BTreeSet::new();
    for reference in references {
        if reference.kind.trim().is_empty()
            || reference.kind.chars().count() > 128
            || reference.value.trim().is_empty()
            || reference.value.chars().count() > 2000
            || !seen.insert((reference.kind.as_str(), reference.value.as_str()))
        {
            return Err(SafeError::InvalidInput);
        }
    }
    Ok(())
}
fn valid_scope_descriptor(scope: &ScopeDescriptor) -> bool {
    validate_scope(&scope.scope_id).is_ok()
        && !scope.title.trim().is_empty()
        && (1..=9_007_199_254_740_991).contains(&scope.version)
}
pub fn validate_text(text: &str) -> Result<(), SafeError> {
    // Conservative raw UTF-8 budget; do not alter or truncate user content before the Server normalizes it.
    if text.trim().is_empty() || text.len() > 8192 {
        return Err(SafeError::InvalidInput);
    }
    Ok(())
}
pub fn validate_kind(kind: &str) -> Result<(), SafeError> {
    if kind.trim().is_empty() || kind.chars().count() > 128 {
        return Err(SafeError::InvalidInput);
    }
    Ok(())
}
pub fn validate_artifact_id(artifact_id: &str) -> Result<(), SafeError> {
    if artifact_id.is_empty()
        || artifact_id.len() > 128
        || matches!(artifact_id, "." | "..")
        || !artifact_id.bytes().all(|b| b.is_ascii_graphic())
    {
        return Err(SafeError::InvalidInput);
    }
    Ok(())
}
pub fn validate_atomic_reference(reference: &ArtifactReference) -> Result<(), SafeError> {
    if reference.family != "atomic-memory" || !valid_reference(reference) {
        return Err(SafeError::InvalidInput);
    }
    Ok(())
}
pub fn validate_state_version(state_version: i64) -> Result<(), SafeError> {
    if !(0..=9_007_199_254_740_991).contains(&state_version) {
        return Err(SafeError::InvalidInput);
    }
    Ok(())
}
fn valid_reference(reference: &ArtifactReference) -> bool {
    (1..=9_007_199_254_740_991).contains(&reference.revision)
        && !reference.family.is_empty()
        && reference.family.len() <= 128
        && !reference.artifact_id.is_empty()
        && reference.artifact_id.len() <= 128
        && !matches!(reference.artifact_id.as_str(), "." | "..")
        && reference.artifact_id.bytes().all(|b| b.is_ascii_graphic())
}
fn valid_atomic_record(record: &AtomicMemoryRecord) -> bool {
    record.artifact.family == "atomic-memory"
        && valid_reference(&record.artifact)
        && (0..=9_007_199_254_740_991).contains(&record.state_version)
        && !record.kind.trim().is_empty()
        && record.kind.chars().count() <= 128
        && !record.text.is_empty()
        && (record.state == AtomicMemoryState::Merged) == record.merged_into_id.is_some()
}
fn invalid_received() -> ApiFailure {
    ApiFailure {
        code: SafeError::InvalidResponse,
        request_id: None,
        dispatched: true,
    }
}

async fn server_error_code(response: &mut reqwest::Response) -> SafeError {
    read_error_code(response)
        .await
        .as_deref()
        .map(project_server_error_code)
        .unwrap_or(SafeError::Server)
}

fn error_response_code(bytes: &[u8]) -> Option<SafeError> {
    let response: ErrorResponse = serde_json::from_slice(bytes).ok()?;
    Some(project_server_error_code(&response.error.code))
}

fn project_server_error_code(code: &str) -> SafeError {
    match code {
        "authentication_unavailable" => SafeError::AuthenticationUnavailable,
        "runtime_not_ready" => SafeError::RuntimeNotReady,
        _ => SafeError::Server,
    }
}

async fn read_error_code(response: &mut reqwest::Response) -> Option<String> {
    // Inspect only the machine code without exposing response messages or details.
    let mut bytes = Vec::new();
    while let Some(chunk) = response.chunk().await.ok()? {
        if bytes.len() + chunk.len() > 8192 {
            return None;
        }
        bytes.extend_from_slice(&chunk);
    }
    let envelope: serde_json::Value = serde_json::from_slice(&bytes).ok()?;
    envelope
        .get("error")?
        .get("code")?
        .as_str()
        .map(str::to_owned)
}
