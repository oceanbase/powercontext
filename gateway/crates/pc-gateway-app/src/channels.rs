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
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::num::NonZeroU32;
use std::path::PathBuf;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

#[cfg(not(test))]
type ChannelTransport = GatewayTransport;
#[cfg(test)]
pub use crate::mixed_subscription_fixture::ChannelTransport;

pub type ChannelExecutor = Executor<CoreLink, ChannelTransport>;

/// Production builds retain the concrete Gateway transport. Only Rust unit
/// tests can substitute an in-memory transport, with no runtime toggle.
pub fn native_transport(transport: GatewayTransport) -> ChannelTransport {
    #[cfg(not(test))]
    {
        transport
    }
    #[cfg(test)]
    {
        ChannelTransport::Native(transport)
    }
}

/// Wire header that explicitly selects a configured channel.
pub const CHANNEL_HEADER: &str = "x-powercontext-channel";

/// One executable upstream destination.
pub struct Channel {
    pub id: String,
    pub profile: String,
    pub responses_profile: String,
    pub namespace_conversations: bool,
    pub upstream_chat: String,
    pub upstream_responses: String,
    pub upstream_chat_api_key: String,
    pub upstream_responses_api_key: String,
    pub subscription: Option<SubscriptionAuth>,
    #[cfg(test)]
    pub fixture_subscription: Option<Subscription>,
    /// Client-visible model/alias to upstream model translation.
    pub models: BTreeMap<String, String>,
    /// Explicit ceilings keyed by the resolved provider model, not client aliases.
    pub output_token_ceilings: BTreeMap<String, NonZeroU32>,
    pub prefix_extraction: bool,
    pub executor: Arc<ChannelExecutor>,
}

impl Channel {
    /// Use a distinct Core conversation identity for every named destination.
    /// Keep pre-existing Source and replay identities for the legacy layout.
    pub fn conversation_identity(&self, identity: String) -> String {
        conversation_identity(
            self.namespace_conversations.then_some(self.id.as_str()),
            identity,
        )
    }

    pub fn subscription_kind(&self) -> Option<Subscription> {
        #[cfg(test)]
        if let Some(subscription) = self.fixture_subscription {
            return Some(subscription);
        }
        self.subscription.as_ref().map(SubscriptionAuth::kind)
    }

    pub fn chat_enabled(&self) -> bool {
        !self.upstream_chat.is_empty()
    }

    pub fn responses_enabled(&self) -> bool {
        !self.upstream_responses.is_empty()
    }

    fn has_subscription_route(&self) -> bool {
        self.subscription_kind().is_some_and(|kind| {
            let (chat, responses) = kind.default_targets();
            (self.chat_enabled() && !chat.is_empty())
                || (self.responses_enabled() && !responses.is_empty())
        })
    }
}

fn conversation_identity(channel_id: Option<&str>, identity: String) -> String {
    match channel_id {
        Some(channel_id) => format!("channel:{channel_id}:{identity}"),
        None => identity,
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
    AmbiguousModel(String),
    ConflictingChannel,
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
            Self::ConflictingChannel => "conflicting_channel",
            Self::UnknownModel(_) => "unknown_model",
        }
    }

    pub fn detail(&self) -> String {
        match self {
            Self::InvalidChannelId => "channel id is empty or invalid".into(),
            Self::UnknownChannel(id) => format!("channel {id:?} is not configured"),
            Self::AmbiguousModel(model) => {
                format!(
                    "model {model:?} has conflicting channel interpretations; select a channel explicitly"
                )
            }
            Self::ConflictingChannel => "the channel header and model qualifier disagree".into(),
            Self::UnknownModel(model) => {
                format!("model {model:?} has no channel and no default channel is configured")
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ProviderLink {
    Response,
    Conversation,
}

#[derive(Default)]
struct ProviderLinks {
    entries: HashMap<(String, ProviderLink, String), LinkOwner>,
    prune_after: Option<Instant>,
}

struct LinkOwner {
    // IDs may overlap across providers. Once two channels have reported
    // the same ID in one Scope, neither can claim that link for routing.
    channel_id: Option<String>,
    expires: Instant,
}

const LINK_OWNERSHIP_TTL: Duration = Duration::from_secs(15 * 60);
const MAX_PROVIDER_LINKS: usize = 32_768;

impl ProviderLinks {
    fn remember(
        &mut self,
        scope: &str,
        kind: ProviderLink,
        id: &str,
        channel_id: &str,
        now: Instant,
    ) {
        if self.prune_after.is_none_or(|when| when <= now) {
            self.entries.retain(|_, owner| owner.expires > now);
            self.prune_after = Some(now + Duration::from_secs(30));
        }
        let key = (scope.to_owned(), kind, id.to_owned());
        if let Some(owner) = self.entries.get_mut(&key) {
            if owner.expires > now {
                if owner.channel_id.as_deref() != Some(channel_id) {
                    owner.channel_id = None;
                } else if kind == ProviderLink::Conversation {
                    // A successful reply from the known owner keeps its conversation active.
                    owner.expires = now + LINK_OWNERSHIP_TTL;
                }
                return;
            }
        } else if self.entries.len() >= MAX_PROVIDER_LINKS {
            // Do not evict active ownership or ambiguity to admit new links.
            return;
        }
        self.entries.insert(
            key,
            LinkOwner {
                channel_id: Some(channel_id.to_owned()),
                expires: now + LINK_OWNERSHIP_TTL,
            },
        );
    }

    fn owns(
        &self,
        scope: &str,
        kind: ProviderLink,
        id: &str,
        channel_id: &str,
        now: Instant,
    ) -> bool {
        self.entries
            .get(&(scope.to_owned(), kind, id.to_owned()))
            .is_some_and(|owner| {
                owner.expires > now && owner.channel_id.as_deref() == Some(channel_id)
            })
    }
}

pub struct ChannelRegistry {
    channels: BTreeMap<String, Arc<Channel>>,
    default: Option<String>,
    subscription_ids: OnceLock<BTreeSet<String>>,
    provider_links: Mutex<ProviderLinks>,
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
            subscription_ids: OnceLock::new(),
            provider_links: Mutex::default(),
        })
    }

    pub fn remember_provider_link(
        &self,
        channel: &Channel,
        scope: &str,
        kind: ProviderLink,
        id: &str,
    ) {
        if channel.namespace_conversations {
            if let Ok(mut links) = self.provider_links.lock() {
                links.remember(scope, kind, id, &channel.id, Instant::now());
            }
        }
    }

    pub fn owns_provider_link(
        &self,
        channel: &Channel,
        scope: &str,
        kind: ProviderLink,
        id: &str,
    ) -> bool {
        self.provider_links
            .lock()
            .is_ok_and(|links| links.owns(scope, kind, id, &channel.id, Instant::now()))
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

    pub fn subscription_model_ids(&self, headers: &HeaderMap) -> Vec<&str> {
        // With an explicit channel, resolve() gives its literal aliases precedence.
        match explicit_channel(headers) {
            Ok(Some(id)) => self
                .channels
                .get(id)
                .filter(|channel| channel.has_subscription_route())
                .into_iter()
                .flat_map(|channel| channel.models.keys())
                .map(String::as_str)
                .collect(),
            Err(_) => Vec::new(),
            // The route snapshot is immutable. Resolve cross-channel conflicts only once.
            Ok(None) => self
                .subscription_ids
                .get_or_init(|| self.discover_subscription_ids())
                .iter()
                .map(String::as_str)
                .collect(),
        }
    }

    /// Even a qualified ID can conflict with a literal slash alias. Only advertise
    /// an ID that selects the intended channel and upstream model on a new request.
    fn discover_subscription_ids(&self) -> BTreeSet<String> {
        let headers = HeaderMap::new();
        let mut ids = BTreeSet::new();
        for channel in self
            .iter()
            .filter(|channel| channel.has_subscription_route())
        {
            for (alias, upstream) in &channel.models {
                let matches = |id: &str| {
                    self.resolve(&headers, id).is_ok_and(|route| {
                        route.channel.id == channel.id && route.upstream_model == *upstream
                    })
                };
                if matches(alias) {
                    ids.insert(alias.clone());
                } else {
                    let qualified = format!("{}/{alias}", channel.id);
                    if matches(&qualified) {
                        ids.insert(qualified);
                    }
                }
            }
        }
        ids
    }

    /// Explicit selection takes precedence, then a unique configured alias,
    /// then the configured default channel for unlisted model names.
    pub fn resolve(&self, headers: &HeaderMap, model: &str) -> Result<Resolved, RouteError> {
        // Only named channels namespace conversations and accept qualifiers.
        // The implicit legacy channel's internal ID must not rewrite model names.
        let qualified = model.split_once('/').and_then(|(id, rest)| {
            self.channels
                .get(id)
                .filter(|channel| channel.namespace_conversations && !rest.is_empty())
                .map(|channel| (channel, rest))
        });
        if let Some(id) = explicit_channel(headers)? {
            let channel = self
                .channels
                .get(id)
                .ok_or_else(|| RouteError::UnknownChannel(id.to_owned()))?;
            // A declared literal alias on the selected channel wins; otherwise
            // accept a qualifier only when it agrees with the explicit header.
            if let Some(upstream_model) = channel.models.get(model) {
                return Ok(Resolved {
                    channel: channel.clone(),
                    upstream_model: upstream_model.clone(),
                });
            }
            if qualified.is_some_and(|(selected, _)| selected.id != channel.id) {
                return Err(RouteError::ConflictingChannel);
            }
            let model = qualified.map_or(model, |(_, rest)| rest);
            return Ok(resolve_model(channel, model));
        }

        let mut matches = self
            .channels
            .values()
            .filter(|channel| channel.models.contains_key(model));
        let exact = matches.next();
        if matches.next().is_some() {
            return Err(RouteError::AmbiguousModel(model.to_owned()));
        }
        match (exact, qualified) {
            (Some(channel), Some((qualified, rest))) => {
                let literal = resolve_model(channel, model);
                let parsed = resolve_model(qualified, rest);
                if literal.channel.id != parsed.channel.id
                    || literal.upstream_model != parsed.upstream_model
                {
                    return Err(RouteError::AmbiguousModel(model.to_owned()));
                }
                Ok(literal)
            }
            (Some(channel), None) => Ok(resolve_model(channel, model)),
            (None, Some((channel, rest))) => Ok(resolve_model(channel, rest)),
            (None, None) => self
                .default_channel()
                .map(|channel| resolve_model(channel, model))
                .ok_or_else(|| RouteError::UnknownModel(model.to_owned())),
        }
    }

    #[cfg(test)]
    pub fn for_test(channel: Arc<Channel>) -> Self {
        Self::new(vec![channel], None).unwrap()
    }
}

fn resolve_model(channel: &Arc<Channel>, model: &str) -> Resolved {
    Resolved {
        channel: channel.clone(),
        upstream_model: channel
            .models
            .get(model)
            .cloned()
            .unwrap_or_else(|| model.to_owned()),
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
    #[serde(default)]
    pub responses_profile: Option<String>,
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
    #[serde(default, deserialize_with = "output_token_ceilings")]
    pub output_token_ceilings: BTreeMap<String, NonZeroU32>,
}

#[derive(Debug, Clone, Default)]
pub struct ModelsConfig(pub BTreeMap<String, String>);

impl<'de> Deserialize<'de> for ModelsConfig {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct ModelsVisitor;
        impl<'de> serde::de::Visitor<'de> for ModelsVisitor {
            type Value = ModelsConfig;

            fn expecting(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                formatter.write_str("a list of model names or an object of unique aliases")
            }

            fn visit_seq<A: serde::de::SeqAccess<'de>>(
                self,
                mut seq: A,
            ) -> Result<Self::Value, A::Error> {
                let mut models = BTreeMap::new();
                while let Some(id) = seq.next_element::<String>()? {
                    if models.insert(id.clone(), id).is_some() {
                        return Err(serde::de::Error::custom("duplicate model ID"));
                    }
                }
                Ok(ModelsConfig(models))
            }

            fn visit_map<A: serde::de::MapAccess<'de>>(
                self,
                map: A,
            ) -> Result<Self::Value, A::Error> {
                unique_entries(map).map(ModelsConfig)
            }
        }
        deserializer.deserialize_any(ModelsVisitor)
    }
}

impl ModelsConfig {
    fn has_blank_names(&self) -> bool {
        self.0
            .iter()
            .any(|(alias, id)| alias.trim().is_empty() || id.trim().is_empty())
    }
}

fn unique_entries<'de, A, V>(mut map: A) -> Result<BTreeMap<String, V>, A::Error>
where
    A: serde::de::MapAccess<'de>,
    V: Deserialize<'de>,
{
    let mut result = BTreeMap::new();
    while let Some(key) = map.next_key::<String>()? {
        if result.contains_key(&key) {
            return Err(serde::de::Error::custom(format!(
                "duplicate config key {key:?}"
            )));
        }
        result.insert(key, map.next_value()?);
    }
    Ok(result)
}

fn output_token_ceilings<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<BTreeMap<String, NonZeroU32>, D::Error> {
    struct CeilingsVisitor;

    impl<'de> serde::de::Visitor<'de> for CeilingsVisitor {
        type Value = BTreeMap<String, NonZeroU32>;

        fn expecting(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            formatter.write_str("an object of unique upstream model IDs and positive token counts")
        }

        fn visit_map<A: serde::de::MapAccess<'de>>(self, map: A) -> Result<Self::Value, A::Error> {
            let ceilings = unique_entries(map)?;
            if ceilings.keys().any(|model| model.trim().is_empty()) {
                return Err(serde::de::Error::custom("empty output token ceiling model"));
            }
            Ok(ceilings)
        }
    }

    deserializer.deserialize_map(CeilingsVisitor)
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

    pub fn subscription_auth(&self) -> Result<Option<SubscriptionAuth>, String> {
        let Some(kind) = self.subscription()? else {
            return Ok(None);
        };
        let path = if kind == Subscription::Claude {
            PathBuf::from("cli-managed")
        } else {
            self.subscription_credentials
                .clone()
                .ok_or_else(|| format!("channel {:?} requires subscription_credentials", self.id))?
        };
        SubscriptionAuth::new(kind, path)
            .map(Some)
            .map_err(|error| format!("channel {:?}: {error}", self.id))
    }

    pub fn validate(&self) -> Result<(), String> {
        if !valid_channel_id(&self.id) {
            return Err(format!("channel id {:?} is invalid", self.id));
        }
        // API-key channels can map an empty client model to a provider default.
        if self
            .models
            .as_ref()
            .is_some_and(ModelsConfig::has_blank_names)
            && self.subscription()?.is_some()
        {
            return Err(format!(
                "channel {:?}: subscription model aliases and IDs must be nonempty",
                self.id
            ));
        }
        if [&self.profile, &self.responses_profile]
            .iter()
            .any(|profile| {
                profile
                    .as_deref()
                    .is_some_and(|value| value.trim().is_empty())
            })
        {
            return Err(format!("channel {:?} has an empty profile", self.id));
        }
        Ok(())
    }
}

fn channel_map<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<BTreeMap<String, ChannelConfig>, D::Error> {
    struct ChannelsVisitor;
    impl<'de> serde::de::Visitor<'de> for ChannelsVisitor {
        type Value = BTreeMap<String, ChannelConfig>;

        fn expecting(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            formatter.write_str("an object keyed by unique channel IDs")
        }

        fn visit_map<A: serde::de::MapAccess<'de>>(self, map: A) -> Result<Self::Value, A::Error> {
            unique_entries(map)
        }
    }
    deserializer.deserialize_map(ChannelsVisitor)
}

fn parse_channels(raw: &str) -> Result<Vec<ChannelConfig>, String> {
    let invalid = |error: serde_json::Error| format!("invalid channel configuration: {error}");
    if raw.trim_start().starts_with('[') {
        serde_json::from_str(raw).map_err(invalid)
    } else {
        let mut deserializer = serde_json::Deserializer::from_str(raw);
        let entries = channel_map(&mut deserializer).map_err(invalid)?;
        deserializer.end().map_err(invalid)?;
        entries
            .into_iter()
            .map(|(id, mut config)| {
                if !config.id.is_empty() && config.id != id {
                    return Err(format!(
                        "channel {id:?} declares a conflicting id {:?}",
                        config.id
                    ));
                }
                config.id = id;
                Ok(config)
            })
            .collect()
    }
}

pub fn subscription_models_from_env() -> Result<Option<ModelsConfig>, &'static str> {
    match std::env::var("PC_GATEWAY_SUBSCRIPTION_MODELS") {
        Ok(value) => {
            let models: ModelsConfig = serde_json::from_str(&value).map_err(|_| {
                "PC_GATEWAY_SUBSCRIPTION_MODELS requires a JSON list of unique model IDs or an alias map"
            })?;
            if models.has_blank_names() {
                return Err(
                    "PC_GATEWAY_SUBSCRIPTION_MODELS requires nonempty aliases and model IDs",
                );
            }
            Ok(Some(models))
        }
        Err(std::env::VarError::NotPresent) => Ok(None),
        Err(_) => Err("PC_GATEWAY_SUBSCRIPTION_MODELS must be UTF-8 JSON"),
    }
}

/// Parse the optional channel document. `Ok(None)` means the legacy
/// single-channel environment layout should be used.
pub fn configs_from_env() -> Result<Option<Vec<ChannelConfig>>, String> {
    let inline = std::env::var_os("PC_GATEWAY_CHANNELS");
    let path = std::env::var_os("PC_GATEWAY_CHANNELS_FILE");
    let raw = match (inline, path) {
        (Some(_), Some(_)) => {
            return Err("set only one of PC_GATEWAY_CHANNELS and PC_GATEWAY_CHANNELS_FILE".into());
        }
        (Some(value), None) => value
            .into_string()
            .map_err(|_| "PC_GATEWAY_CHANNELS must be valid UTF-8")?,
        (None, Some(path)) => std::fs::read_to_string(path)
            .map_err(|_| "cannot read PC_GATEWAY_CHANNELS_FILE".to_string())?,
        (None, None) => return Ok(None),
    };
    let configs = parse_channels(&raw)?;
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

#[cfg(test)]
mod conversation_tests {
    use super::{
        conversation_identity, parse_channels, ProviderLink, ProviderLinks, LINK_OWNERSHIP_TTL,
    };
    use std::time::Instant;

    #[test]
    fn provider_link_ownership_rejects_collisions_wrong_scopes_and_expiration() {
        let now = Instant::now();
        let mut links = ProviderLinks::default();
        let response = ProviderLink::Response;
        let conversation = ProviderLink::Conversation;
        links.remember("scope", response, "id", "alpha", now);
        assert!(links.owns("scope", response, "id", "alpha", now));
        assert!(!links.owns("other", response, "id", "alpha", now));
        assert!(!links.owns("scope", response, "id", "beta", now));
        assert!(!links.owns("scope", conversation, "id", "alpha", now));
        assert!(!links.owns("scope", response, "id", "alpha", now + LINK_OWNERSHIP_TTL));
        links.remember("scope", response, "id", "beta", now);
        links.remember("scope", response, "id", "alpha", now);
        assert!(!links.owns("scope", response, "id", "alpha", now));
        assert!(!links.owns("scope", response, "id", "beta", now));
    }

    #[test]
    fn successful_replies_renew_only_the_active_conversation() {
        let start = Instant::now();
        let first_reply = start + LINK_OWNERSHIP_TTL / 2;
        let original_deadline = start + LINK_OWNERSHIP_TTL;
        let mut links = ProviderLinks::default();
        let conversation = ProviderLink::Conversation;
        let response = ProviderLink::Response;

        links.remember("scope", conversation, "active", "alpha", start);
        links.remember("scope", conversation, "idle", "alpha", start);
        links.remember("scope", response, "response", "alpha", start);
        links.remember("scope", conversation, "active", "alpha", first_reply);
        links.remember("scope", response, "response", "alpha", first_reply);

        assert!(links.owns("scope", conversation, "active", "alpha", original_deadline));
        assert!(!links.owns("scope", conversation, "idle", "alpha", original_deadline));
        assert!(!links.owns("scope", response, "response", "alpha", original_deadline));

        links.remember("scope", conversation, "active", "alpha", original_deadline);
        assert!(links.owns(
            "scope",
            conversation,
            "active",
            "alpha",
            first_reply + LINK_OWNERSHIP_TTL,
        ));
        assert!(!links.owns(
            "scope",
            conversation,
            "active",
            "alpha",
            original_deadline + LINK_OWNERSHIP_TTL,
        ));
    }

    #[test]
    fn ambiguous_conversation_observations_neither_restore_nor_refresh_ownership() {
        let start = Instant::now();
        let conflict = start + LINK_OWNERSHIP_TTL / 4;
        let observation = start + LINK_OWNERSHIP_TTL / 2;
        let mut links = ProviderLinks::default();
        let kind = ProviderLink::Conversation;

        links.remember("scope", kind, "ambiguous", "alpha", start);
        links.remember("scope", kind, "ambiguous", "beta", conflict);
        links.remember("scope", kind, "ambiguous", "alpha", observation);
        links.remember("scope", kind, "ambiguous", "beta", observation);

        assert!(!links.owns("scope", kind, "ambiguous", "alpha", observation));
        assert!(!links.owns("scope", kind, "ambiguous", "beta", observation));
        let key = ("scope".to_owned(), kind, "ambiguous".to_owned());
        assert_eq!(links.entries[&key].expires, start + LINK_OWNERSHIP_TTL);
    }

    #[test]
    fn configuration_rejects_duplicate_channel_and_model_keys() {
        assert!(parse_channels(r#"{"alpha": {}, "alpha": {}}"#)
            .unwrap_err()
            .contains("duplicate config key"));
        assert!(
            parse_channels(r#"[{"id": "alpha", "models": {"m": "first", "m": "second"}}]"#)
                .unwrap_err()
                .contains("duplicate config key")
        );
        assert!(parse_channels(r#"{"alpha":{"models":["m","m"]}}"#).is_err());
        assert!(parse_channels(r#"{"alpha": {"id": "beta"}}"#)
            .unwrap_err()
            .contains("conflicting id"));
        assert!(parse_channels(r#"{"alpha": {"models": {"literal/name": "upstream"}}}"#).is_ok());
    }

    #[test]
    fn only_subscription_channels_require_nonempty_model_names() {
        use serde_json::json;

        for models in [
            json!({"":"provider-default"}),
            json!({"m":" "}),
            json!([""]),
        ] {
            let mut channel: super::ChannelConfig =
                serde_json::from_value(json!({"id":"alpha", "models":models})).unwrap();
            channel.validate().unwrap();
            channel.adapter = Some("kimi".into());
            assert!(channel.validate().is_err(), "{models}");
        }
    }

    #[test]
    fn configuration_requires_unique_nonempty_models_and_positive_token_ceilings() {
        let config = parse_channels(
            r#"{"alpha": {"output_token_ceilings": {"provider/model": 128}}, "beta": {}}"#,
        )
        .unwrap();
        assert_eq!(config[0].output_token_ceilings["provider/model"].get(), 128);
        assert!(config[1].output_token_ceilings.is_empty());
        for invalid in [
            r#"{"model": 0}"#,
            r#"{"model": -1}"#,
            r#"{"model": 4294967296}"#,
            r#"{"model": "128"}"#,
            r#"{"model": 128, "model": 256}"#,
            r#"{" ": 128}"#,
            "null",
        ] {
            let raw = format!(r#"{{"alpha": {{"output_token_ceilings": {invalid}}}}}"#);
            assert!(parse_channels(&raw).is_err(), "{raw}");
        }
    }

    #[test]
    fn named_channel_conversations_do_not_share_core_identity() {
        for id in [
            "powercontext:example",
            "codex-thread:example",
            "history:chat:abc",
        ] {
            let alpha = conversation_identity(Some("alpha"), id.into());
            let beta = conversation_identity(Some("beta"), id.into());
            assert_ne!(alpha, beta);
            assert_ne!(alpha, id);
            assert_eq!(alpha, conversation_identity(Some("alpha"), id.into()));
            assert_eq!(conversation_identity(None, id.into()), id);
        }
    }
}
