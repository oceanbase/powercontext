// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Named upstream channels and request routing.
//!
//! One Gateway process may serve several API-key providers and subscription
//! accounts. Client input only selects a configured channel; the endpoint,
//! credential and Core profile of that channel remain server-owned.

use crate::link::CoreLink;
use axum::http::HeaderMap;
use pc_gateway_auth::{Subscription, SubscriptionAuth};
use pc_gateway_core::Executor;
use pc_gateway_transport::GatewayTransport;
use serde::Deserialize;
use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;
use std::sync::Arc;

pub type ChannelExecutor = Executor<CoreLink, GatewayTransport>;

/// Wire header that explicitly selects a configured channel.
pub const CHANNEL_HEADER: &str = "x-powercontext-channel";

/// One executable upstream destination.
pub struct Channel {
    pub id: String,
    pub profile: String,
    pub upstream_chat: String,
    pub upstream_responses: String,
    pub upstream_chat_api_key: String,
    pub upstream_responses_api_key: String,
    pub subscription: Option<SubscriptionAuth>,
    /// Client-visible model/alias to upstream model translation.
    pub models: BTreeMap<String, String>,
    pub prefix_extraction: bool,
    pub executor: Arc<ChannelExecutor>,
}

impl Channel {
    pub fn subscription_kind(&self) -> Option<Subscription> {
        self.subscription.as_ref().map(SubscriptionAuth::kind)
    }

    pub fn chat_enabled(&self) -> bool {
        !self.upstream_chat.is_empty()
    }

    pub fn responses_enabled(&self) -> bool {
        !self.upstream_responses.is_empty()
    }
}

/// A channel selection and the model name to send upstream.
pub struct Resolved {
    pub channel: Arc<Channel>,
    pub upstream_model: String,
}

#[derive(Debug, PartialEq, Eq)]
pub enum RouteError {
    InvalidChannelId,
    UnknownChannel(String),
    AmbiguousModel(Vec<String>),
    UnknownModel(String),
}

impl RouteError {
    pub fn status(&self) -> axum::http::StatusCode {
        axum::http::StatusCode::BAD_REQUEST
    }

    pub fn code(&self) -> &'static str {
        match self {
            Self::InvalidChannelId => "invalid_channel",
            Self::UnknownChannel(_) => "unknown_channel",
            Self::AmbiguousModel(_) => "ambiguous_model",
            Self::UnknownModel(_) => "unknown_model",
        }
    }

    pub fn detail(&self) -> String {
        match self {
            Self::InvalidChannelId => "channel id is empty or invalid".into(),
            Self::UnknownChannel(id) => format!("channel {id:?} is not configured"),
            Self::AmbiguousModel(model) => {
                format!("model {model:?} is configured on more than one channel")
            }
            Self::UnknownModel(model) => {
                format!("model {model:?} has no channel and no default channel is configured")
            }
        }
    }
}

pub struct ChannelRegistry {
    channels: BTreeMap<String, Arc<Channel>>,
    default: Option<String>,
}

impl ChannelRegistry {
    pub fn new(channels: Vec<Arc<Channel>>, default: Option<String>) -> Result<Self, String> {
        let mut by_id = BTreeMap::new();
        for channel in channels {
            if by_id.insert(channel.id.clone(), channel).is_some() {
                return Err("duplicate channel id".into());
            }
        }
        if by_id.is_empty() {
            return Err("no upstream channel is configured".into());
        }
        let default = match default {
            Some(id) => {
                if !by_id.contains_key(&id) {
                    return Err(format!("default channel {id:?} is not configured"));
                }
                Some(id)
            }
            None if by_id.len() == 1 => by_id.keys().next().cloned(),
            None => None,
        };
        Ok(Self {
            channels: by_id,
            default,
        })
    }

    pub fn get(&self, id: &str) -> Option<&Arc<Channel>> {
        self.channels.get(id)
    }

    pub fn iter(&self) -> impl Iterator<Item = &Arc<Channel>> {
        self.channels.values()
    }

    pub fn default_channel(&self) -> Option<&Arc<Channel>> {
        self.default.as_deref().and_then(|id| self.channels.get(id))
    }

    pub fn any_prefix_extraction(&self) -> bool {
        self.channels
            .values()
            .any(|channel| channel.prefix_extraction)
    }

    /// Explicit selection takes precedence, then a unique configured alias,
    /// then the configured default channel for unlisted model names.
    pub fn resolve(&self, headers: &HeaderMap, model: &str) -> Result<Resolved, RouteError> {
        let header = explicit_channel(headers)?;
        if let Some(id) = header {
            let channel = self
                .channels
                .get(id)
                .cloned()
                .ok_or_else(|| RouteError::UnknownChannel(id.to_owned()))?;
            let upstream_model = channel
                .models
                .get(model)
                .cloned()
                .unwrap_or_else(|| model.to_owned());
            return Ok(Resolved {
                channel,
                upstream_model,
            });
        }

        if let Some((id, rest)) = model.split_once('/') {
            if let Some(channel) = self.channels.get(id) {
                let upstream_model = channel
                    .models
                    .get(rest)
                    .cloned()
                    .unwrap_or_else(|| rest.to_owned());
                return Ok(Resolved {
                    channel: channel.clone(),
                    upstream_model,
                });
            }
        }

        let mut matches = self
            .channels
            .values()
            .filter(|channel| channel.models.contains_key(model));
        let first = matches.next();
        let second = matches.next();
        match (first, second) {
            (Some(channel), None) => Ok(Resolved {
                channel: channel.clone(),
                upstream_model: channel
                    .models
                    .get(model)
                    .cloned()
                    .unwrap_or_else(|| model.to_owned()),
            }),
            (Some(_), Some(_)) => {
                let ids: Vec<String> = self
                    .channels
                    .values()
                    .filter(|channel| channel.models.contains_key(model))
                    .map(|channel| channel.id.clone())
                    .collect();
                Err(RouteError::AmbiguousModel(ids))
            }
            _ => match self.default_channel() {
                Some(channel) => Ok(Resolved {
                    channel: channel.clone(),
                    upstream_model: model.to_owned(),
                }),
                None => Err(RouteError::UnknownModel(model.to_owned())),
            },
        }
    }

    #[cfg(test)]
    pub fn for_test(channel: Arc<Channel>) -> Self {
        Self::new(vec![channel], None).unwrap()
    }
}

fn explicit_channel(headers: &HeaderMap) -> Result<Option<&str>, RouteError> {
    let mut values = headers.get_all(CHANNEL_HEADER).into_iter();
    let Some(value) = values.next() else {
        return Ok(None);
    };
    let value = value.to_str().map_err(|_| RouteError::InvalidChannelId)?;
    if !valid_channel_id(value) || values.next().is_some() {
        return Err(RouteError::InvalidChannelId);
    }
    Ok(Some(value))
}

pub fn valid_channel_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.'))
}

/// One entry of `PC_GATEWAY_CHANNELS` or `PC_GATEWAY_CHANNELS_FILE`.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ChannelConfig {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub profile: Option<String>,
    /// `api_key` (the default) or one of the subscription adapter names.
    #[serde(default, alias = "type")]
    pub adapter: Option<String>,
    #[serde(default)]
    pub subscription: Option<String>,
    #[serde(default, alias = "chat_url")]
    pub upstream_url_chat: Option<String>,
    #[serde(default, alias = "responses_url")]
    pub upstream_url_responses: Option<String>,
    #[serde(default, alias = "api_key")]
    pub upstream_api_key: Option<String>,
    #[serde(default, alias = "chat_api_key")]
    pub upstream_api_key_chat: Option<String>,
    #[serde(default, alias = "responses_api_key")]
    pub upstream_api_key_responses: Option<String>,
    #[serde(default, alias = "credentials", alias = "credentials_file")]
    pub subscription_credentials: Option<PathBuf>,
    #[serde(default)]
    pub models: Option<ModelsConfig>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(untagged)]
pub enum ModelsConfig {
    Map(BTreeMap<String, String>),
    List(Vec<String>),
}

impl ChannelConfig {
    pub fn subscription(&self) -> Result<Option<Subscription>, String> {
        let adapter = match (&self.adapter, &self.subscription) {
            (Some(adapter), None) => Some(adapter.as_str()),
            (None, Some(subscription)) => Some(subscription.as_str()),
            (None, None) => None,
            (Some(adapter), Some(subscription)) if adapter == subscription => {
                Some(subscription.as_str())
            }
            (Some(_), Some(_)) => {
                return Err(format!(
                    "channel {:?} configures two different adapters",
                    self.id
                ));
            }
        };
        match adapter {
            None | Some("api_key" | "api-key" | "openai") => Ok(None),
            Some(kind) => Subscription::parse(kind)
                .map(Some)
                .map_err(|_| format!("channel {:?} has an unknown adapter {kind:?}", self.id)),
        }
    }

    pub fn model_map(&self) -> Result<BTreeMap<String, String>, String> {
        match &self.models {
            None => Ok(BTreeMap::new()),
            Some(ModelsConfig::Map(models)) => Ok(models.clone()),
            Some(ModelsConfig::List(models)) => {
                let mut map = BTreeMap::new();
                let mut seen = BTreeSet::new();
                for model in models {
                    if !seen.insert(model.clone()) {
                        return Err(format!(
                            "channel {:?} lists model {model:?} more than once",
                            self.id
                        ));
                    }
                    map.insert(model.clone(), model.clone());
                }
                Ok(map)
            }
        }
    }

    pub fn validate(&self) -> Result<(), String> {
        if !valid_channel_id(&self.id) {
            return Err(format!("channel id {:?} is invalid", self.id));
        }
        if self.profile.as_deref().is_some_and(str::is_empty) {
            return Err(format!("channel {:?} has an empty profile", self.id));
        }
        Ok(())
    }
}

#[derive(Debug, Deserialize)]
#[serde(untagged)]
enum ChannelsDocument {
    List(Vec<ChannelConfig>),
    Map(BTreeMap<String, ChannelConfig>),
}

/// Parse the optional channel document. `Ok(None)` means the legacy
/// single-channel environment layout should be used.
pub fn configs_from_env() -> Result<Option<Vec<ChannelConfig>>, String> {
    let inline = std::env::var("PC_GATEWAY_CHANNELS").ok();
    let path = std::env::var_os("PC_GATEWAY_CHANNELS_FILE");
    let raw = match (inline, path) {
        (Some(_), Some(_)) => {
            return Err("set only one of PC_GATEWAY_CHANNELS and PC_GATEWAY_CHANNELS_FILE".into())
        }
        (Some(value), None) => value,
        (None, Some(path)) => std::fs::read_to_string(path)
            .map_err(|_| "cannot read PC_GATEWAY_CHANNELS_FILE".to_string())?,
        (None, None) => return Ok(None),
    };
    let document: ChannelsDocument = serde_json::from_str(&raw)
        .map_err(|error| format!("invalid channel configuration: {error}"))?;
    let configs = match document {
        ChannelsDocument::List(configs) => configs,
        ChannelsDocument::Map(entries) => entries
            .into_iter()
            .map(|(id, mut config)| {
                config.id = id;
                config
            })
            .collect(),
    };
    if configs.is_empty() {
        return Err("PC_GATEWAY_CHANNELS must contain at least one channel".into());
    }
    let mut ids = BTreeSet::new();
    for config in &configs {
        config.validate()?;
        if !ids.insert(config.id.clone()) {
            return Err(format!("duplicate channel id {:?}", config.id));
        }
    }
    Ok(Some(configs))
}
