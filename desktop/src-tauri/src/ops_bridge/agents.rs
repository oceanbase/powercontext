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

//! Read-only Agent discovery. The helper sees neither profiles nor credentials.
use super::{OpsAction, OpsBridgeError, OpsHost, process, request, wire};
use crate::connections::profiles::ProfileView;
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::{
    sync::Mutex,
    time::{Duration, Instant},
};
use tokio::sync::watch;
use ts_rs::TS;
use url::Url;

#[derive(Deserialize, TS)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
pub struct AgentDiscoverInput {
    pub refresh_host_versions: bool,
}

#[derive(Clone, Debug, Serialize, TS)]
#[serde(rename_all = "camelCase")]
pub struct AgentDiscoveryReply {
    pub hosts: Vec<AgentHostStatus>,
    pub other_configurations: Vec<AgentConfigurationNotice>,
}

#[derive(Clone, Debug, Serialize, TS)]
#[serde(rename_all = "camelCase")]
pub struct AgentHostStatus {
    pub host_id: AgentHostId,
    pub instance_ref: Option<String>,
    pub install_state: AgentInstallState,
    pub integration_status: AgentIntegrationStatus,
    pub plugin_enabled: Option<bool>,
    pub configured_endpoint: Option<String>,
    pub endpoint_digest: String,
    pub allow_insecure_http: bool,
    pub credential_status: AgentCredentialStatus,
    pub binding_scope_kind: AgentScopeKind,
    pub capture_prompts: Option<bool>,
    pub host_version: Option<String>,
    pub plugin_version: Option<String>,
    pub bundled_plugin_version: Option<String>,
    pub update_available: bool,
    pub host_guidance_code: Option<AgentGuidance>,
    pub diagnostic_code: Option<AgentDiagnostic>,
    pub supported_actions: Vec<AgentAction>,
    pub service_relation: AgentServiceRelation,
    pub matched_profile_ids: Vec<String>,
    pub endpoint_match_kind: Option<AgentEndpointMatch>,
}

#[derive(Clone, Debug, Serialize, TS)]
#[serde(rename_all = "camelCase")]
pub struct AgentConfigurationNotice {
    pub host_id: AgentHostId,
    pub source: AgentConfigurationSource,
}

macro_rules! agent_enum {
    ($name:ident { $($variant:ident),+ $(,)? }) => {
        #[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize, TS)]
        #[serde(rename_all = "snake_case")]
        pub enum $name { $($variant),+ }
    };
}
agent_enum!(AgentHostId { Codex, Minimax });
agent_enum!(AgentInstallState {
    NotInstalled,
    Installed,
    ConfigOnlyCliNotFound,
    UnsupportedOnPlatform
});
agent_enum!(AgentIntegrationStatus {
    NotInstalled,
    InstalledNotConfigured,
    Configured,
    Disabled,
    NeedsRepair,
    UnreadableConfig,
    UnsupportedOnPlatform
});
agent_enum!(AgentCredentialStatus {
    Configured,
    NotConfigured,
    UrlMismatch,
    Invalid,
    UnsafePermissions,
    NotApplicable
});
agent_enum!(AgentScopeKind {
    None,
    WorkspaceDynamic,
    StaticGlobal,
    Mixed,
    Unknown
});
agent_enum!(AgentGuidance {
    MinimaxManageInHost
});
agent_enum!(AgentDiagnostic {
    UnreadableConfig,
    PluginDamaged,
    EndpointMismatch,
    UrlMismatch,
    Invalid,
    UnsafePermissions,
    ExternalOwnership,
    TargetConflict,
    McpOnly,
    InsecureEndpoint,
    MultiplePluginVersions,
    PluginStateUnknown,
    UnsupportedRecordVersion,
    UnsupportedTransport,
    UnsupportedOnPlatform
});
agent_enum!(AgentAction { Verify });
agent_enum!(AgentConfigurationSource {
    InstallationRecord,
    ConnectionRecord,
    KnownOverride
});
agent_enum!(AgentServiceRelation {
    ActiveService,
    SavedService,
    OtherService,
    None
});
agent_enum!(AgentEndpointMatch {
    Exact,
    LoopbackAlias
});

impl AgentDiscoveryReply {
    pub(crate) fn correlate(&mut self, profiles: &[ProfileView], active: Option<&str>) {
        for host in &mut self.hosts {
            let Some(base) = host.configured_endpoint.as_deref() else {
                continue;
            };
            let Ok(url) = Url::parse(base) else { continue };
            for profile in profiles {
                // Both sides are service bases. Ops already stripped the terminal MCP
                // route, so a remaining /mcp can itself be the service prefix.
                if profile.endpoint.trim_end_matches('/') == base {
                    host.matched_profile_ids.push(profile.id.clone());
                    host.endpoint_match_kind = Some(AgentEndpointMatch::Exact);
                } else if host.matched_profile_ids.is_empty()
                    && loopback_alias(&url, &profile.endpoint)
                {
                    host.endpoint_match_kind = Some(AgentEndpointMatch::LoopbackAlias);
                }
            }
            // Display correlation only. Never select a profile or access its vault.
            host.service_relation = if host
                .matched_profile_ids
                .iter()
                .any(|id| Some(id.as_str()) == active)
            {
                AgentServiceRelation::ActiveService
            } else if host.matched_profile_ids.is_empty() {
                AgentServiceRelation::OtherService
            } else {
                AgentServiceRelation::SavedService
            };
        }
    }
}

fn loopback_alias(base: &Url, profile: &str) -> bool {
    let Ok(other) = Url::parse(profile) else {
        return false;
    };
    matches!(
        (base.host_str(), other.host_str()),
        (Some("localhost"), Some("127.0.0.1")) | (Some("127.0.0.1"), Some("localhost"))
    ) && base.scheme() == other.scheme()
        && base.port() == other.port()
        && base.path().trim_end_matches('/') == other.path().trim_end_matches('/')
}

type DiscoveryResult = Result<AgentDiscoveryReply, OpsBridgeError>;
#[derive(Clone)]
struct Flight {
    started: Instant,
    reply: watch::Receiver<Option<DiscoveryResult>>,
}
#[derive(Default)]
pub(super) struct DiscoveryFlights(Mutex<[Option<Flight>; 2]>);

impl OpsHost {
    pub async fn agent_discover(&self, input: AgentDiscoverInput) -> DiscoveryResult {
        let deadline = Duration::from_secs(5);
        #[cfg(test)]
        let deadline = self.0.deadline.unwrap_or(deadline);
        let manual = input.refresh_host_versions;
        let mut flight = {
            let mut flights = self
                .0
                .discovery
                .0
                .lock()
                .map_err(|_| OpsBridgeError::Storage)?;
            let slot = &mut flights[usize::from(manual)];
            if let Some(flight) = slot {
                flight.clone()
            } else {
                let started = Instant::now();
                let guard = self.enter(OpsAction::AgentDiscover)?;
                let (sender, reply) = watch::channel(None);
                let flight = Flight { started, reply };
                *slot = Some(flight.clone());
                let host = self.clone();
                tauri::async_runtime::spawn_blocking(move || {
                    let result = (|| {
                        let launch = host.0.trust.host_launch()?;
                        let body = request(
                            OpsAction::AgentDiscover,
                            json!({
                                "hosts": [AgentHostId::Codex, AgentHostId::Minimax],
                                "refresh_host_versions": manual,
                            }),
                        );
                        let remaining = deadline
                            .checked_sub(started.elapsed())
                            .ok_or(OpsBridgeError::Timeout)?;
                        let (value, code) = process::run(launch, body, remaining, guard, |_| {})?;
                        wire::agent_discovery(&value, code)
                    })();
                    if let Ok(mut flights) = host.0.discovery.0.lock() {
                        flights[usize::from(manual)] = None;
                    }
                    sender.send_replace(Some(result));
                });
                flight
            }
        };
        // Subscribers share the original deadline, including bundle verification.
        tokio::time::timeout(
            deadline.saturating_sub(flight.started.elapsed()),
            flight.reply.changed(),
        )
        .await
        .map_err(|_| OpsBridgeError::Timeout)?
        .map_err(|_| OpsBridgeError::ProcessFailure)?;
        flight
            .reply
            .borrow()
            .clone()
            .ok_or(OpsBridgeError::ProcessFailure)?
    }
}
