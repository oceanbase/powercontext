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

use crate::{
    authentication::is_bearer_token,
    channels::{self, ChannelConfig},
    steering,
};
use pc_gateway_auth::{Subscription, SubscriptionAuth};
use pc_gateway_core::{trusted_core_transport, HttpGateClient, UdsGateClient};
use std::env::{self, VarError};
use std::net::SocketAddr;
use std::num::NonZeroU32;
use std::path::{Path, PathBuf};

use crate::link::CoreLink;

pub(crate) const DEFAULT_MAX_BODY_BYTES: usize = 16 * 1024 * 1024;

enum CoreEndpoint {
    Uds(PathBuf),
    Tcp(reqwest::Url),
}

pub struct DeploymentConfig {
    pub listen: SocketAddr,
    core: CoreEndpoint,
    core_token: Option<String>,
    pub api_key: Option<String>,
    pub upstream_profile: String,
    pub responses_profile: String,
    pub target_binding_required: bool,
    pub upstream_proxy: Option<Option<reqwest::Proxy>>,
    pub upstream_chat: String,
    pub upstream_responses: String,
    pub upstream_chat_explicit: bool,
    pub upstream_responses_explicit: bool,
    pub upstream_chat_api_key: String,
    pub upstream_responses_api_key: String,
    pub subscription: Option<SubscriptionAuth>,
    /// `PC_GATEWAY_CHANNELS` / `PC_GATEWAY_CHANNELS_FILE`; `None` uses the
    /// legacy single-provider environment layout.
    pub channels: Option<Vec<ChannelConfig>>,
    pub default_channel: Option<String>,
    pub default_scope: String,
    pub max_attempts: NonZeroU32,
    pub max_body_bytes: Option<usize>,
    pub max_concurrent: usize,
    pub degrade: pc_gateway_core::DegradePolicy,
    pub injection: Injection,
    pub inject_responses: bool,
    pub inject_code: bool,
    pub assembly_limit: u32,
    pub sediment: bool,
    pub steering: Option<String>,
    pub prefix_extraction: bool,
    pub context_disambiguation: bool,
    pub evidence: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Injection {
    Off,
    ConversationsOnly,
    All,
}

impl DeploymentConfig {
    pub fn load() -> Result<Self, String> {
        let listen = setting("PC_GATEWAY_LISTEN")?
            .as_deref()
            .unwrap_or("127.0.0.1:8787")
            .parse()
            .map_err(|_| "PC_GATEWAY_LISTEN must be an IP address:port")?;
        let max_body_bytes = number("PC_GATEWAY_MAX_BODY_BYTES");
        let models_enabled = max_body_bytes != Some(0);
        let model_setting = |name| {
            if models_enabled {
                setting(name)
            } else {
                Ok(None)
            }
        };
        let (api_key, core_token) = if models_enabled {
            let (api_key, core_token) = credentials(
                setting("PC_GATEWAY_API_KEY")?,
                setting("PC_GATEWAY_CORE_TOKEN")?,
            )?;
            (Some(api_key), core_token)
        } else {
            (None, None)
        };
        let core = core_endpoint()?;
        let injection = if models_enabled {
            injection_mode(env::var("PC_GATEWAY_INJECTION").ok().as_deref(), &core)
        } else {
            Injection::Off
        };
        let channels = if models_enabled {
            channels::configs_from_env()?
        } else {
            None
        };
        let default_channel = model_setting("PC_GATEWAY_DEFAULT_CHANNEL")?;
        if let Some(configs) = &channels {
            for config in configs {
                config.subscription()?;
            }
        }
        let default_scope =
            model_setting("PC_GATEWAY_DEFAULT_SCOPE")?.unwrap_or_else(|| "gateway:default".into());
        if default_scope.trim().is_empty() || default_scope.chars().count() > 256 {
            return Err("PC_GATEWAY_DEFAULT_SCOPE must be a valid Scope ID".into());
        }
        let max_concurrent = number("PC_GATEWAY_MAX_CONCURRENT")
            .filter(|value| *value > 0)
            .unwrap_or(64);
        if max_concurrent > tokio::sync::Semaphore::MAX_PERMITS {
            return Err("PC_GATEWAY_MAX_CONCURRENT is outside the supported range".into());
        }
        let max_attempts = if models_enabled {
            number("PC_GATEWAY_MAX_ATTEMPTS").unwrap_or(2)
        } else {
            2
        };
        let max_attempts =
            NonZeroU32::new(max_attempts).ok_or("PC_GATEWAY_MAX_ATTEMPTS must be positive")?;

        // Named channels take precedence over the legacy single-provider layout.
        let legacy = channels.is_none();
        let subscription = if models_enabled && legacy {
            subscription_auth_from_env()?
        } else {
            None
        };
        let target_binding_required = match model_setting("PC_GATEWAY_TARGET_BINDING")?.as_deref() {
            Some("required") => true,
            Some("compatible") | None => false,
            _ => return Err("PC_GATEWAY_TARGET_BINDING must be compatible or required".into()),
        };
        let has_claude = subscription
            .as_ref()
            .is_some_and(|auth| auth.kind() == Subscription::Claude)
            || channels.as_ref().is_some_and(|configs| {
                configs
                    .iter()
                    .any(|config| matches!(config.subscription(), Ok(Some(Subscription::Claude))))
            });
        if target_binding_required && has_claude {
            return Err("Claude CLI has unobservable internal sends and cannot use PC_GATEWAY_TARGET_BINDING=required".into());
        }
        let upstream_proxy = if models_enabled {
            match setting("PC_GATEWAY_UPSTREAM_PROXY")? {
                Some(value) if value.trim().eq_ignore_ascii_case("direct") => Some(None),
                Some(value) => Some(Some(
                    reqwest::Url::parse(value.trim())
                        .ok()
                        .filter(|url| {
                            matches!(url.scheme(), "http" | "https") && url.host().is_some()
                        })
                        .and_then(|url| reqwest::Proxy::all(url).ok())
                        .ok_or(
                            "PC_GATEWAY_UPSTREAM_PROXY must be direct or an HTTP/HTTPS proxy URL",
                        )?,
                )),
                None => None,
            }
        } else {
            None
        };
        let upstream_profile = if models_enabled && legacy {
            profile("PC_GATEWAY_UPSTREAM_PROFILE", false)?.unwrap_or_else(|| "default".into())
        } else {
            "default".into()
        };
        let responses_profile = if models_enabled && legacy {
            profile("PC_GATEWAY_UPSTREAM_PROFILE_RESPONSES", true)?
                .unwrap_or_else(|| upstream_profile.clone())
        } else {
            upstream_profile.clone()
        };
        let (default_chat, default_responses) = subscription
            .as_ref()
            .map(|auth| auth.kind().default_targets())
            .unwrap_or(("http://127.0.0.1:9000/v1/chat/completions", ""));
        let explicit_chat_url = (models_enabled && legacy)
            .then(|| {
                env::var("PC_GATEWAY_UPSTREAM_URL_CHAT")
                    .or_else(|_| env::var("PC_GATEWAY_UPSTREAM_URL"))
                    .ok()
            })
            .flatten();
        let explicit_responses_url = (models_enabled && legacy)
            .then(|| env::var("PC_GATEWAY_UPSTREAM_URL_RESPONSES").ok())
            .flatten();
        let upstream_chat_explicit = explicit_chat_url.is_some();
        let upstream_responses_explicit = explicit_responses_url.is_some();
        let upstream_chat = explicit_chat_url.unwrap_or_else(|| default_chat.into());
        let upstream_responses = explicit_responses_url.unwrap_or_else(|| default_responses.into());
        let (upstream_chat_api_key, upstream_responses_api_key) =
            if models_enabled && legacy && subscription.is_none() {
                provider_keys(target_binding_required || !upstream_responses.is_empty())?
            } else {
                (String::new(), String::new())
            };

        let steering = if models_enabled && switch("PC_GATEWAY_STEERING")?.unwrap_or(true) {
            steering::load(setting("PC_GATEWAY_STEERING_FILE")?.as_deref())
                .map_err(|reason| format!("PC_GATEWAY_STEERING_FILE: {reason}"))?
        } else {
            None
        };
        Ok(Self {
            listen,
            core,
            core_token,
            api_key,
            upstream_profile,
            responses_profile,
            target_binding_required,
            upstream_proxy,
            upstream_chat,
            upstream_responses,
            upstream_chat_explicit,
            upstream_responses_explicit,
            upstream_chat_api_key,
            upstream_responses_api_key,
            subscription,
            channels,
            default_channel,
            default_scope,
            max_attempts,
            max_body_bytes,
            max_concurrent,
            degrade: match env::var("PC_GATEWAY_DEGRADE").as_deref() {
                Ok("passthrough") => pc_gateway_core::DegradePolicy::PassthroughWithoutMemory,
                _ => pc_gateway_core::DegradePolicy::Pause,
            },
            injection,
            inject_responses: !matches!(
                env::var("PC_GATEWAY_INJECTION_RESPONSES").as_deref(),
                Ok("off")
            ),
            inject_code: matches!(env::var("PC_GATEWAY_INJECTION_CODE").as_deref(), Ok("on")),
            assembly_limit: number("PC_GATEWAY_ASSEMBLY_LIMIT").unwrap_or(8),
            sediment: matches!(env::var("PC_GATEWAY_SEDIMENT").as_deref(), Ok("on")),
            steering,
            prefix_extraction: models_enabled
                && switch("PC_GATEWAY_PREFIX_EXTRACTION")?.unwrap_or(true),
            context_disambiguation: models_enabled
                && switch("PC_GATEWAY_CONTEXT_DISAMBIGUATION")?.unwrap_or(false),
            evidence: !matches!(env::var("PC_GATEWAY_EVIDENCE").as_deref(), Ok("off")),
        })
    }

    pub fn core_link(&self) -> CoreLink {
        let token = self.core_token.clone();
        match &self.core {
            CoreEndpoint::Uds(path) => CoreLink::Uds(UdsGateClient::with_token(path, token)),
            CoreEndpoint::Tcp(url) => {
                CoreLink::Http(HttpGateClient::with_token(url.as_str(), token))
            }
        }
    }

    pub fn proxy_socket(&self) -> Option<&Path> {
        match &self.core {
            CoreEndpoint::Uds(path) => Some(path),
            CoreEndpoint::Tcp(_) => None,
        }
    }
}

fn core_endpoint() -> Result<CoreEndpoint, String> {
    if let Some(value) = setting("PC_GATEWAY_CORE_UDS")? {
        if !valid_unix_socket_path(&value) {
            return Err("PC_GATEWAY_CORE_UDS must be a valid Unix socket path".into());
        }
        return Ok(CoreEndpoint::Uds(value.into()));
    }
    let value = setting("PC_GATEWAY_CORE_BASE")?.unwrap_or_else(|| "http://127.0.0.1:8000".into());
    let url =
        reqwest::Url::parse(&value).map_err(|_| "PC_GATEWAY_CORE_BASE must be a valid Core URL")?;
    if !trusted_core_transport(&url)
        || url.host().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
        || value
            .bytes()
            .any(|byte| byte.is_ascii_whitespace() || byte.is_ascii_control())
    {
        return Err("PC_GATEWAY_CORE_BASE must be an HTTPS or literal loopback HTTP URL without credentials, query or fragment".into());
    }
    Ok(CoreEndpoint::Tcp(url))
}

#[cfg(unix)]
fn valid_unix_socket_path(value: &str) -> bool {
    !value.trim().is_empty() && std::os::unix::net::SocketAddr::from_pathname(value).is_ok()
}

#[cfg(not(unix))]
fn valid_unix_socket_path(_value: &str) -> bool {
    false
}

fn setting(name: &str) -> Result<Option<String>, String> {
    match env::var(name) {
        Ok(value) => Ok(Some(value)),
        Err(VarError::NotPresent) => Ok(None),
        Err(VarError::NotUnicode(_)) => Err(format!("{name} must be UTF-8")),
    }
}

fn credentials(
    api_key: Option<String>,
    core_token: Option<String>,
) -> Result<(String, Option<String>), String> {
    let api_key = bearer_value("PC_GATEWAY_API_KEY", api_key)?;
    let core_token = core_token
        .filter(|value| !value.is_empty())
        .map(|value| bearer_value("PC_GATEWAY_CORE_TOKEN", Some(value)))
        .transpose()?;
    if core_token.as_deref() == Some(api_key.as_str()) {
        return Err("PC_GATEWAY_API_KEY must differ from PC_GATEWAY_CORE_TOKEN".into());
    }
    Ok((api_key, core_token))
}

fn bearer_value(name: &str, value: Option<String>) -> Result<String, String> {
    let value = value
        .filter(|value| !value.is_empty())
        .ok_or_else(|| format!("{name} is required"))?;
    if !is_bearer_token(&value) {
        return Err(format!("{name} must be a valid Bearer token"));
    }
    Ok(value)
}

fn injection_mode(setting: Option<&str>, core: &CoreEndpoint) -> Injection {
    match setting {
        Some("on") => Injection::All,
        Some("conversations") => Injection::ConversationsOnly,
        Some("off") => Injection::Off,
        None if matches!(core, CoreEndpoint::Uds(_)) => Injection::ConversationsOnly,
        None => Injection::Off,
        Some(_) => {
            tracing::warn!(
                "PC_GATEWAY_INJECTION must be on, conversations or off; injection disabled"
            );
            Injection::Off
        }
    }
}

fn number<T: std::str::FromStr>(name: &str) -> Option<T> {
    env::var(name).ok().and_then(|value| value.parse().ok())
}

fn switch(name: &str) -> Result<Option<bool>, String> {
    match setting(name)?.as_deref() {
        Some("on") => Ok(Some(true)),
        Some("off") => Ok(Some(false)),
        None => Ok(None),
        _ => Err(format!("{name} must be on or off")),
    }
}

fn profile(name: &str, optional: bool) -> Result<Option<String>, String> {
    let value = setting(name)?;
    if optional && value.as_deref() == Some("") {
        return Ok(None);
    }
    if value
        .as_ref()
        .is_some_and(|value| value.is_empty() || value.chars().count() > 128)
    {
        return Err(format!("{name} must be a valid Core profile name"));
    }
    Ok(value)
}

fn provider_keys(responses_enabled: bool) -> Result<(String, String), String> {
    let chat = provider_key("PC_GATEWAY_UPSTREAM_API_KEY_CHAT")?;
    let responses = if responses_enabled {
        provider_key("PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES")?
    } else {
        None
    };
    let default = if chat.is_none() || (responses_enabled && responses.is_none()) {
        provider_key("PC_GATEWAY_UPSTREAM_API_KEY")?.unwrap_or_default()
    } else {
        String::new()
    };
    let chat = chat.unwrap_or_else(|| default.clone());
    let responses = if responses_enabled {
        responses.unwrap_or(default)
    } else {
        String::new()
    };
    Ok((chat, responses))
}

fn provider_key(name: &str) -> Result<Option<String>, String> {
    let value = setting(name)?;
    if value
        .as_ref()
        .is_some_and(|value| reqwest::header::HeaderValue::from_str(value).is_err())
    {
        return Err(format!("{name} must be a valid header value"));
    }
    Ok(value)
}

pub(crate) fn subscription_auth_from_env() -> Result<Option<SubscriptionAuth>, String> {
    let Some(value) = setting("PC_GATEWAY_SUBSCRIPTION")? else {
        return Ok(None);
    };
    let kind = Subscription::parse(&value).map_err(|_| "PC_GATEWAY_SUBSCRIPTION is unsupported")?;
    if kind == Subscription::Claude {
        return SubscriptionAuth::new(kind, "cli-managed".into())
            .map(Some)
            .map_err(|_| "Claude CLI subscription is unavailable".into());
    }
    let path = env::var_os("PC_GATEWAY_SUBSCRIPTION_CREDENTIALS")
        .filter(|path| !path.is_empty())
        .ok_or("PC_GATEWAY_SUBSCRIPTION_CREDENTIALS is required")?;
    SubscriptionAuth::new(kind, path.into())
        .map(Some)
        .map_err(|_| "PC_GATEWAY_SUBSCRIPTION_CREDENTIALS is invalid".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn http_endpoint() -> CoreEndpoint {
        CoreEndpoint::Tcp(reqwest::Url::parse("http://127.0.0.1:8000").unwrap())
    }

    #[test]
    fn gateway_authentication_is_required_but_independent_core_authentication_is_optional() {
        assert!(credentials(None, None).is_err());
        assert_eq!(
            credentials(Some("gateway".into()), None).unwrap(),
            ("gateway".into(), None)
        );
        assert!(credentials(Some(String::new()), Some("core".into())).is_err());
        assert!(credentials(Some("gateway".into()), Some("gateway".into())).is_err());
        assert_eq!(
            credentials(Some("gateway".into()), Some("core".into())).unwrap(),
            ("gateway".into(), Some("core".into()))
        );
    }

    #[test]
    fn credentials_reject_invalid_bearer_and_header_injection_values() {
        for token in [
            "core key",
            "core\r\nx-powercontext-resolve-target: true",
            "core\0key",
        ] {
            assert!(credentials(Some("gateway".into()), Some(token.into())).is_err());
        }
    }

    #[test]
    fn uds_defaults_to_conversation_scoped_injection() {
        let core = CoreEndpoint::Uds("/tmp/powercontext.sock".into());
        assert_eq!(injection_mode(None, &core), Injection::ConversationsOnly);
        assert_eq!(injection_mode(Some("on"), &core), Injection::All);
        assert_eq!(injection_mode(Some("off"), &core), Injection::Off);
    }

    #[test]
    fn http_defaults_to_disabled_injection() {
        let core = http_endpoint();
        assert_eq!(injection_mode(None, &core), Injection::Off);
        assert_eq!(injection_mode(Some("on"), &core), Injection::All);
        assert_eq!(injection_mode(Some("off"), &core), Injection::Off);
    }

    #[test]
    fn conversations_value_selects_conversation_injection_in_any_deployment() {
        for core in [
            CoreEndpoint::Uds("/tmp/powercontext.sock".into()),
            http_endpoint(),
        ] {
            assert_eq!(
                injection_mode(Some("conversations"), &core),
                Injection::ConversationsOnly
            );
        }
    }

    #[test]
    fn unknown_injection_values_never_enable_injection() {
        for core in [
            CoreEndpoint::Uds("/tmp/powercontext.sock".into()),
            http_endpoint(),
        ] {
            for value in [
                "true",
                "",
                "ON",
                " on",
                "Off",
                "off ",
                "Conversations",
                " conversations",
                "conversations\n",
                "conversation",
            ] {
                assert_eq!(
                    injection_mode(Some(value), &core),
                    Injection::Off,
                    "{value:?}"
                );
            }
        }
    }
}
