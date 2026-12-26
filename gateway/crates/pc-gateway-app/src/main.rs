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

//! 薄二进制：端口接管 + 模型入口。所有执行逻辑在 `pc-gateway-core`。
//!
//! PR #2199 部署形态：
//! - 同机组合：`PC_GATEWAY_CORE_UDS` 指向 Python 的 UDS；网关独占公网端口，
//!   非 `/gateway/*` 流量反向代理到 UDS（原 Core/MCP 路由透传）。
//! - 独立运行：`PC_GATEWAY_CORE_BASE` 直连远端 PowerContext（无代理）。
//!
//! 环境变量：PC_GATEWAY_LISTEN、PC_GATEWAY_CORE_UDS、PC_GATEWAY_CORE_BASE、
//! PC_GATEWAY_API_KEY（网关密钥，替代服务商 key）、PC_GATEWAY_CORE_TOKEN、
//! PC_GATEWAY_UPSTREAM_API_KEY、PC_GATEWAY_UPSTREAM_PROFILE、
//! PC_GATEWAY_MAX_ATTEMPTS、PC_GATEWAY_TARGET_BINDING（=required 时非 bound
//! 姿态启动失败）、PC_GATEWAY_UPSTREAM_PROXY（=direct 或显式代理地址）、
//! PC_GATEWAY_CHANNELS / PC_GATEWAY_CHANNELS_FILE（命名通道）。
//!
//! 默认 compatible 使用部署的上游地址；required 请求 Core 解析目标。
//! 受管部署绑定 enforced service 身份，并在每次 Core 调用中校验。

mod authentication;
mod capacity;
mod channels;
mod codex_task_outcome_guidance;
mod config;
mod connection;
mod core_probe;
mod evidence_body;
mod evidence_diagnostics;
mod ingress;
mod link;
mod metrics;
mod middleware;
#[cfg(test)]
mod mixed_subscription_fixture;
mod models;
mod otlp;
mod proxy;
mod readiness;
mod shutdown;
mod steering;
mod telemetry;

use crate::channels::{ChannelConfig, ChannelRegistry};
use crate::config::{DeploymentConfig, Injection};
use crate::readiness::Readiness;
use axum::routing::{get, post};
use axum::Router;
use pc_gateway_core::{Executor, GatewayDeploymentIdentity};
use pc_gateway_evidence::{EvidenceSink, JsonEvidenceSink, NoopEvidenceSink};
use pc_gateway_transport::{GatewayTransport, ReqwestTransport};
use std::sync::{Arc, OnceLock};
use std::time::Duration;

/// Published as one immutable snapshot, once per process. A failed discovery
/// leaves non-model routes available without guessing any capability.
struct ModelRoutes {
    channels: ChannelRegistry,
    ready: bool,
    independent: bool,
    max_body_bytes: usize,
    budget: Option<capacity::MemoryBudget>,
    degradation_allowed: bool,
}

#[cfg(test)]
impl ModelRoutes {
    fn for_test(channels: ChannelRegistry) -> Self {
        Self {
            channels,
            ready: true,
            independent: false,
            max_body_bytes: 1024 * 1024,
            budget: None,
            degradation_allowed: false,
        }
    }
}

pub struct AppState {
    models: OnceLock<ModelRoutes>,
    pub evidence: Arc<dyn EvidenceSink>,
    telemetry: Arc<telemetry::Telemetry>,
    pub api_key: Option<String>,
    /// Explicit OpenAI-compatible upstream for `GET /gateway/v1/models`.
    pub(crate) models_upstream: Option<models::ModelsUpstream>,
    /// 是否调 prepare 注入上下文（默认关）。
    pub injection: Injection,
    /// Responses 入口是否注入：默认跟随 injection，
    /// `PC_GATEWAY_INJECTION_RESPONSES=off` 可单独关闭。
    pub inject_responses: bool,
    /// 注入时同时请求代码证据：`PC_GATEWAY_INJECTION_CODE=on`（默认关）。
    pub inject_code: bool,
    /// Capture complete turns, asynchronously on independent routes (default off).
    pub sediment: bool,
    /// 默认内置固定指令，插入 Responses 和 Chat 请求；文件可覆盖，`PC_GATEWAY_STEERING=off` 可关闭。
    pub steering: Option<String>,
    /// 默认 Scope（启动时读一次，避免热路径读环境变量）。
    pub default_scope: String,
    /// 部署选择的目标绑定模式；`bound` 时 Core 是唯一目标来源。
    pub target_posture: TargetPosture,
    pub degrade: pc_gateway_core::DegradePolicy,
}

/// Deployment-selected destination policy, independent of the fixed Core identity.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TargetPosture {
    Bound,
    Compatible,
}

#[tokio::main]
async fn main() {
    let arguments: Vec<_> = std::env::args_os().skip(1).collect();
    if arguments.len() == 1 && (arguments[0] == "--version" || arguments[0] == "-V") {
        println!(
            "pc-gateway {} ({}; {})",
            option_env!("PC_GATEWAY_BUILD_VERSION").unwrap_or(env!("CARGO_PKG_VERSION")),
            option_env!("PC_GATEWAY_BUILD_COMMIT").unwrap_or("unknown"),
            option_env!("PC_GATEWAY_BUILD_TARGET").unwrap_or(std::env::consts::ARCH),
        );
        return;
    }
    if arguments.len() == 1 && (arguments[0] == "--help" || arguments[0] == "-h") {
        println!(
            "Usage: pc-gateway [--version | --help | subscription-status | login <copilot|qwen|kimi> <new-credential-file>]\n\
             subscription-status checks local credential files per channel without contacting providers.\n\
             With no arguments, run the Gateway using PC_GATEWAY_* environment variables.\n\
             Configuration: https://powercontext.oceanbase.io/en/docs/operate/deploy-server/"
        );
        return;
    }
    if arguments.len() == 1 && arguments[0] == "subscription-status" {
        std::process::exit(print_subscription_status().unwrap_or_else(|_| {
            eprintln!("Cannot check credentials. Check the Gateway subscription and channel configuration.");
            2
        }));
    }
    if !arguments.is_empty() {
        let result = match arguments.as_slice() {
            [command, provider, path] if command == "login" => {
                match provider
                    .to_str()
                    .and_then(|v| pc_gateway_auth::Subscription::parse(v).ok())
                {
                    Some(kind) => match pc_gateway_auth::SubscriptionAuth::new(kind, path.into()) {
                        Ok(auth) => tokio::select! {
                            result = auth.login_device(|uri, code| eprintln!("Open {uri}\nEnter code: {code}")) => result,
                            _ = tokio::signal::ctrl_c() => return,
                        },
                        Err(error) => Err(error),
                    },
                    None => Err(pc_gateway_auth::AuthError::Configuration),
                }
            }
            _ => Err(pc_gateway_auth::AuthError::Configuration),
        };
        if let Err(error) = result {
            eprintln!("{error}; usage: pc-gateway login <copilot|qwen|kimi> <new-credential-file>");
            std::process::exit(2);
        }
        return;
    }
    tracing_subscriber::fmt()
        .with_writer(std::io::stderr)
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env().unwrap_or_else(|_| "info".into()),
        )
        .init();

    let mut config = DeploymentConfig::load().unwrap_or_else(|reason| {
        eprintln!("{reason}");
        std::process::exit(2);
    });
    let core_link = config.core_link();
    if config.target_binding_required {
        core_link.validate_target_resolution_transport().unwrap_or_else(|_| {
            eprintln!("PC_GATEWAY_TARGET_BINDING=required requires Core over UDS, HTTPS or literal loopback HTTP");
            std::process::exit(2);
        });
    }
    if matches!(config.upstream_proxy, Some(Some(_))) {
        tracing::warn!("model HTTP requests use an explicitly configured trusted proxy; proxy traffic is outside the Core target binding");
    } else if config.upstream_proxy.is_none()
        && [
            "HTTP_PROXY",
            "http_proxy",
            "HTTPS_PROXY",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
        ]
        .iter()
        .any(|name| std::env::var_os(name).is_some_and(|value| !value.is_empty()))
    {
        tracing::warn!(
            "model HTTP requests inherit environment proxy configuration subject to bypass rules; trust configured proxies; set PC_GATEWAY_UPSTREAM_PROXY=direct to disable inheritance"
        );
    }
    let configured_body_limit = config.max_body_bytes;
    let max_body_bytes = configured_body_limit.unwrap_or(config::DEFAULT_MAX_BODY_BYTES);
    let fallback_body_bytes = if max_body_bytes == 0 {
        config::DEFAULT_MAX_BODY_BYTES
    } else {
        max_body_bytes
    };
    let proxy_state = proxy::ProxyState::from_config(config.proxy_socket(), fallback_body_bytes);

    // Named channels take precedence over the legacy single-provider layout.
    let configured_channels = config.channels.take();
    let custom_channels = configured_channels.is_some();
    let default_channel_setting = config.default_channel.clone();
    let legacy_subscription = if custom_channels {
        None
    } else {
        config.subscription.take()
    };
    let legacy_subscription_kind = legacy_subscription.as_ref().map(|auth| auth.kind());
    let subscription_models = if legacy_subscription.is_some() {
        channels::subscription_models_from_env().unwrap_or_else(|reason| {
            eprintln!("{reason}");
            std::process::exit(2);
        })
    } else {
        None
    };
    let has_claude = legacy_subscription_kind == Some(pc_gateway_auth::Subscription::Claude)
        || configured_channels.as_ref().is_some_and(|configs| {
            configs.iter().any(|config| {
                matches!(
                    config.subscription(),
                    Ok(Some(pc_gateway_auth::Subscription::Claude))
                )
            })
        });
    if let Some(kind) = legacy_subscription_kind {
        let valid = (!config.upstream_responses.is_empty() || !config.upstream_chat.is_empty())
            && (config.upstream_responses.is_empty()
                || kind.validate_target(&config.upstream_responses).is_ok())
            && (config.upstream_chat.is_empty()
                || kind.validate_target(&config.upstream_chat).is_ok());
        if !valid {
            eprintln!("subscription requires its approved upstream endpoints");
            std::process::exit(2);
        }
    }

    let target_posture = if config.target_binding_required {
        TargetPosture::Bound
    } else {
        TargetPosture::Compatible
    };

    // stdout is reserved for body-free evidence JSONL; operational tracing uses stderr.
    let evidence: Arc<dyn EvidenceSink> = if !config.evidence {
        tracing::info!("gateway evidence disabled; JSONL output is off");
        Arc::new(NoopEvidenceSink)
    } else {
        match JsonEvidenceSink::new(
            std::io::stdout(),
            std::num::NonZeroUsize::new(1024).unwrap(),
        ) {
            Ok(sink) => {
                let sink = Arc::new(sink);
                if evidence_diagnostics::start(&sink).is_err() {
                    tracing::error!(
                        "gateway evidence health reporter unavailable; evidence disabled"
                    );
                    Arc::new(NoopEvidenceSink)
                } else {
                    tracing::info!(
                        capacity = 1024,
                        "gateway evidence JSONL enabled on stdout; drop newest on overflow"
                    );
                    sink
                }
            }
            Err(_) => {
                tracing::error!("gateway evidence worker unavailable; evidence disabled");
                Arc::new(NoopEvidenceSink)
            }
        }
    };

    let (snapshot, readiness, discovery_task) = if max_body_bytes == 0 {
        (None, Readiness::disabled(), None)
    } else {
        match Readiness::start_recovering(core_link.clone(), target_posture, has_claude).await {
            Ok(startup) => startup,
            Err(reason) => {
                eprintln!("{}; model routes paused until restart", reason.code());
                (None, Readiness::StartupFailed(reason), None)
            }
        }
    };
    let capabilities = snapshot.as_ref().map(|snapshot| &snapshot.capabilities);
    // Upgrading Core alone must not migrate existing model routes. Required mode
    // confirms capability and identity and stays required for every admission.
    if target_posture == TargetPosture::Bound {
        if matches!(readiness, Readiness::StartupFailed(_)) {
            eprintln!("PC_GATEWAY_TARGET_BINDING=required needs Core target resolution and a confirmed enforced service identity; no model sends are permitted");
            std::process::exit(2);
        }
        tracing::info!(
            "Core-bound model sends required; ordinary PC_GATEWAY_UPSTREAM_URL* settings are ignored"
        );
    } else {
        tracing::warn!("compatible model routes use configured upstream URLs without Core target binding; configure Core and set PC_GATEWAY_TARGET_BINDING=required to enable binding");
    }
    let degrade = if config.target_binding_required
        && config.degrade == pc_gateway_core::DegradePolicy::PassthroughWithoutMemory
    {
        tracing::warn!("PC_GATEWAY_DEGRADE=passthrough is inactive in required target binding mode; sends pause if Core is unavailable");
        pc_gateway_core::DegradePolicy::Pause
    } else {
        config.degrade
    };
    let degradation_allowed = capabilities.is_some_and(|caps| !caps.enforcing);
    let sediment = config.sediment;
    let capture_batch = snapshot
        .as_ref()
        .and_then(|snapshot| snapshot.capture_batch);
    if sediment && snapshot.is_some() && capture_batch.is_none() {
        tracing::error!(
            "PC_GATEWAY_SEDIMENT=on, but Core does not offer batch Source capture; turns are not sedimented until Core is upgraded and the gateway restarted"
        );
    }
    if has_claude && !degradation_allowed && discovery_task.is_none() {
        eprintln!(
            "Claude CLI requires confirmed non-enforcing Core; internal sends cannot be observed"
        );
        std::process::exit(2);
    }
    let prefix_extraction_requested = config.prefix_extraction;
    let upstream_proxy = config.upstream_proxy.clone();
    let models_upstream = if !custom_channels
        && target_posture == TargetPosture::Compatible
        && legacy_subscription_kind.is_none()
        && max_body_bytes > 0
    {
        let builder = match &config.upstream_proxy {
            Some(Some(proxy)) => reqwest::Client::builder().no_proxy().proxy(proxy.clone()),
            Some(None) => reqwest::Client::builder().no_proxy(),
            None => reqwest::Client::builder(),
        };
        let models_client = builder
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .http1_only()
            .pool_max_idle_per_host(0)
            .timeout(Duration::from_secs(30))
            .build()
            .expect("models HTTP client build");
        models::ModelsUpstream::new(
            config
                .upstream_chat_explicit
                .then_some(config.upstream_chat.as_str()),
            config
                .upstream_responses_explicit
                .then_some(config.upstream_responses.as_str()),
            &config.upstream_chat_api_key,
            &config.upstream_responses_api_key,
            models_client,
        )
    } else {
        None
    };
    let mut channel_configs: Vec<(ChannelConfig, Option<pc_gateway_auth::SubscriptionAuth>)> =
        Vec::new();
    match configured_channels {
        Some(configs) => {
            for config in configs {
                let subscription = config.subscription_auth().unwrap_or_else(|reason| {
                    eprintln!("{reason}");
                    std::process::exit(2);
                });
                channel_configs.push((config, subscription));
            }
        }
        None => {
            let config = ChannelConfig {
                id: "default".into(),
                profile: Some(config.upstream_profile.clone()),
                responses_profile: Some(config.responses_profile.clone()),
                adapter: None,
                subscription: None,
                upstream_url_chat: Some(config.upstream_chat.clone()),
                upstream_url_responses: Some(config.upstream_responses.clone()),
                upstream_api_key: None,
                upstream_api_key_chat: (!config.upstream_chat_api_key.is_empty())
                    .then(|| config.upstream_chat_api_key.clone()),
                upstream_api_key_responses: (!config.upstream_responses_api_key.is_empty())
                    .then(|| config.upstream_responses_api_key.clone()),
                subscription_credentials: None,
                models: subscription_models,
                output_token_ceilings: Default::default(),
            };
            channel_configs.push((config, legacy_subscription));
        }
    }
    let has_codex = channel_configs.iter().any(|(_, subscription)| {
        subscription
            .as_ref()
            .is_some_and(|auth| auth.kind() == pc_gateway_auth::Subscription::Codex)
    });
    let codex_websocket = has_codex
        && default_on("PC_GATEWAY_CODEX_WEBSOCKET").unwrap_or_else(|reason| {
            eprintln!("{reason}");
            std::process::exit(2);
        });
    let exporter = otlp::Exporter::from_env().await;
    let logs = if !config.evidence {
        None
    } else {
        let logs = otlp::LogExporter::from_env().await;
        if logs.is_none() && std::env::var("PC_GATEWAY_OTLP_LOGS").as_deref() == Ok("on") {
            tracing::warn!("gateway OTLP evidence exporter unavailable");
        }
        logs
    };

    let context_disambiguation = config.context_disambiguation;
    let disambiguation_enabled = context_disambiguation
        && channel_configs
            .iter()
            .any(|(_, subscription)| subscription.is_none());
    let request_timeout = parse_timeout_seconds(
        "PC_GATEWAY_REQUEST_TIMEOUT_SECONDS",
        std::env::var_os("PC_GATEWAY_REQUEST_TIMEOUT_SECONDS").as_deref(),
        connection::DEFAULT_REQUEST_TIMEOUT_SECONDS,
    )
    .unwrap_or_else(|reason| {
        eprintln!("{reason}");
        std::process::exit(2);
    });
    let shutdown_drain = parse_timeout_seconds(
        "PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS",
        std::env::var_os("PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS").as_deref(),
        shutdown::DEFAULT_DRAIN_SECONDS,
    )
    .unwrap_or_else(|reason| {
        eprintln!("{reason}");
        std::process::exit(2);
    });
    let shutdown_exit = parse_timeout_seconds(
        "PC_GATEWAY_SHUTDOWN_EXIT_SECONDS",
        std::env::var_os("PC_GATEWAY_SHUTDOWN_EXIT_SECONDS").as_deref(),
        shutdown::DEFAULT_EXIT_SECONDS,
    )
    .unwrap_or_else(|reason| {
        eprintln!("{reason}");
        std::process::exit(2);
    });
    let shutdown_budgets = shutdown::ShutdownBudgets::new(shutdown_drain, shutdown_exit)
        .unwrap_or_else(|reason| {
            eprintln!("{reason}");
            std::process::exit(2);
        });
    let admission = pc_gateway_core::ModelAdmission::default();
    let shutdown = shutdown::Shutdown::install_with_budgets(admission.clone(), shutdown_budgets)
        .expect("install process shutdown watchdog before accepting requests");
    let target_binding_required = config.target_binding_required;
    let assembly_limit = config.assembly_limit;
    let max_attempts = config.max_attempts;
    let max_concurrent = config.max_concurrent;
    let state = Arc::new(AppState {
        models: OnceLock::new(),
        telemetry: Arc::new(
            telemetry::Telemetry::new(evidence.clone(), exporter.clone(), logs.clone())
                .with_context_disambiguation(disambiguation_enabled)
                .with_session_evidence(
                    std::env::var("PC_GATEWAY_SESSION_EVIDENCE").as_deref() == Ok("on")
                        && config.evidence,
                ),
        ),
        evidence,
        api_key: config.api_key,
        models_upstream,
        injection: config.injection,
        inject_code: config.inject_code,
        inject_responses: config.inject_responses,
        sediment,
        steering: config.steering,
        default_scope: config.default_scope.clone(),
        target_posture,
        degrade,
    });

    let route_admission = admission.clone();
    let configure = move |snapshot: crate::core_probe::CoreSnapshot| {
        let crate::core_probe::CoreSnapshot {
            identity,
            capabilities: caps,
            capture_batch,
        } = snapshot;
        let deployment = GatewayDeploymentIdentity::generate(identity.clone())
            .expect("Gateway deployment generation");
        let core_link = match identity {
            Some(identity) => core_link.clone().bind_identity(identity),
            None => core_link.clone(),
        }
        .with_target_resolution(target_posture == TargetPosture::Bound);
        let independent = !target_binding_required && caps.supports_independent();
        let budget = independent.then(capacity::MemoryBudget::detect);
        let model_body_bytes = match &budget {
            Some(budget) => {
                let memory_limit = budget.max_input_bytes();
                configured_body_limit.map_or(memory_limit, |limit| limit.min(memory_limit))
            }
            None => caps.input_payload_limit().unwrap_or(0).min(max_body_bytes),
        };
        if sediment && capture_batch.is_none() {
            tracing::error!("Core does not offer batch Source capture; sedimentation unavailable");
        }
        let degradation_allowed = !caps.enforcing;
        if !independent && degrade == pc_gateway_core::DegradePolicy::PassthroughWithoutMemory {
            if caps.enforcing {
                tracing::warn!("PC_GATEWAY_DEGRADE=passthrough is not in effect: Core protection is enforcing; model requests still require Core approval");
            } else {
                tracing::warn!("PC_GATEWAY_DEGRADE=passthrough permits memory-free fallback only when Core is unavailable; explicit Core denials remain blocked");
            }
        }

        let managed_prefixes = pc_gateway_core::PrefixBudget::default();
        let mut channels = Vec::new();
        for (config, subscription) in channel_configs {
            let kind = subscription.as_ref().map(|auth| auth.kind());
            if kind == Some(pc_gateway_auth::Subscription::Claude)
                && (target_binding_required || !degradation_allowed)
            {
                eprintln!(
                    "Claude CLI requires confirmed non-enforcing Core; its internal HTTP sends are not observable"
                );
                std::process::exit(2);
            }
            let (default_chat, default_responses) = kind
                .map(pc_gateway_auth::Subscription::default_targets)
                .unwrap_or(("http://127.0.0.1:9000/v1/chat/completions", ""));
            let upstream_chat = config
                .upstream_url_chat
                .clone()
                .unwrap_or_else(|| default_chat.into());
            let upstream_responses = config
                .upstream_url_responses
                .clone()
                .unwrap_or_else(|| default_responses.into());
            if let Some(kind) = kind {
                let valid = (!upstream_responses.is_empty() || !upstream_chat.is_empty())
                    && (upstream_responses.is_empty()
                        || kind.validate_target(&upstream_responses).is_ok())
                    && (upstream_chat.is_empty() || kind.validate_target(&upstream_chat).is_ok());
                if !valid {
                    eprintln!(
                        "channel {:?} requires its approved upstream endpoints",
                        config.id
                    );
                    std::process::exit(2);
                }
            }
            let prefix_extraction = prefix_extraction_requested
                && match kind {
                    None => true,
                    Some(pc_gateway_auth::Subscription::Codex) => degradation_allowed,
                    Some(_) => false,
                };
            let mut transport = channel_transport(kind, upstream_proxy.clone(), codex_websocket)
                .with_independent(independent);
            if let Some(budget) = &budget {
                transport = transport.with_response_budget(budget.shared.clone());
            }
            let mut executor = Executor::new(
                core_link.clone(),
                channels::native_transport(transport),
                max_attempts,
            )
            .with_model_admission(route_admission.clone())
            .with_deployment_identity(deployment.clone())
            .with_target_binding(target_binding_required)
            .with_core_enforcement(caps.enforcing)
            .with_independent(independent)
            .with_recall_limit(assembly_limit)
            .with_input_limit(model_body_bytes)
            .with_source_token_limit(pc_gateway_core::source_token_limit(
                caps.limits.atomic_memory_input_tokens,
            ))
            .with_capture_batch_limit(capture_batch)
            .with_context_disambiguation(context_disambiguation && kind.is_none());
            if let Some(budget) = &budget {
                executor = executor.with_memory_budget(budget.shared.clone());
            } else {
                executor = executor.with_prefix_budget(managed_prefixes.clone());
            }
            let api_key = config.upstream_api_key.clone();
            let upstream_chat_api_key = config
                .upstream_api_key_chat
                .clone()
                .or_else(|| api_key.clone())
                .unwrap_or_default();
            let upstream_responses_api_key = config
                .upstream_api_key_responses
                .clone()
                .or_else(|| api_key.clone())
                .unwrap_or_default();
            let profile = config.profile.clone().unwrap_or_else(|| config.id.clone());
            let responses_profile = config
                .responses_profile
                .clone()
                .unwrap_or_else(|| profile.clone());
            channels.push(Arc::new(channels::Channel {
                id: config.id.clone(),
                profile,
                responses_profile,
                namespace_conversations: custom_channels,
                upstream_chat,
                upstream_responses,
                upstream_chat_api_key,
                upstream_responses_api_key,
                subscription,
                #[cfg(test)]
                fixture_subscription: None,
                models: config.models.unwrap_or_default().0,
                output_token_ceilings: config.output_token_ceilings,
                prefix_extraction,
                executor: Arc::new(executor),
            }));
        }
        let default_channel = if custom_channels {
            default_channel_setting.clone()
        } else {
            Some("default".into())
        };
        let registry =
            channels::ChannelRegistry::new(channels, default_channel).unwrap_or_else(|reason| {
                eprintln!("{reason}");
                std::process::exit(2);
            });
        if prefix_extraction_requested && !registry.any_prefix_extraction() {
            tracing::warn!(
                "PC_GATEWAY_PREFIX_EXTRACTION=on is not in effect: with a subscription it needs codex and a Core confirmed as non-enforcing; turns use normal extraction"
            );
        }

        tracing::info!(independent, "Core capability discovery complete");
        let ready = model_body_bytes != 0
            && registry.iter().any(|channel| {
                (target_posture == TargetPosture::Bound && channel.subscription_kind().is_none())
                    || channel.chat_enabled()
                    || channel.responses_enabled()
            });
        ModelRoutes {
            channels: registry,
            ready,
            independent,
            max_body_bytes: model_body_bytes,
            budget,
            degradation_allowed,
        }
    };
    // The worker exists only while the process has never confirmed Core.
    // Success publishes all route dependencies together, then stops discovery.
    let recovery = if let Some(snapshot) = snapshot {
        let _ = state.models.set(configure(snapshot));
        None
    } else if let Readiness::Recovering(receiver) = readiness.clone() {
        Some({
            let state = state.clone();
            tokio::spawn(async move {
                if let Some(snapshot) = Readiness::recovered(receiver).await {
                    let _ = state.models.set(configure(snapshot));
                }
            })
        })
    } else {
        None
    };
    let router = router(state.clone(), proxy_state, readiness);

    // 中间件链：按序注册，前者为外层。新增功能 = 实现 GatewayMiddleware + 此处一行。
    let chain: Vec<std::sync::Arc<dyn middleware::GatewayMiddleware>> = vec![
        middleware::ResourceLimits::new(
            state.clone(),
            fallback_body_bytes,
            configured_body_limit == Some(0),
            max_concurrent,
        ),
        std::sync::Arc::new(middleware::RequestId),
    ];
    for mw in &chain {
        tracing::info!(middleware = mw.name(), "middleware enabled");
    }
    let app = middleware::apply_chain(router, chain);

    let listener = tokio::net::TcpListener::bind(config.listen)
        .await
        .unwrap_or_else(|error| {
            eprintln!("PC_GATEWAY_LISTEN could not be bound: {:?}", error.kind());
            std::process::exit(2);
        });
    let addr = listener.local_addr().expect("bound listener address");
    tracing::info!(%addr, "pc-gateway listening (port takeover mode)");
    let serving = connection::serve_with_request_timeout(
        listener,
        app,
        async {
            let deadlines = shutdown.signalled().await;
            admission.close();
            if let Some(discovery_task) = &discovery_task {
                discovery_task.abort();
            }
            deadlines
        },
        request_timeout,
    )
    .await;
    if let Some(worker) = recovery {
        worker.abort();
        let _ = worker.await;
    }
    let remaining_shutdown_budget = |cap: Duration| -> Duration {
        let available = match shutdown.deadlines() {
            Some(deadlines) => deadlines
                .exit()
                .saturating_duration_since(tokio::time::Instant::now())
                .saturating_sub(Duration::from_millis(250)),
            None => shutdown_budgets.exit.saturating_sub(shutdown_budgets.drain),
        };
        available.clamp(Duration::from_millis(100), cap)
    };
    if let Some(routes) = state.models.get() {
        let capture_drain_budget = remaining_shutdown_budget(Duration::from_secs(4));
        let _ = tokio::time::timeout(capture_drain_budget, async {
            let mut tasks = tokio::task::JoinSet::new();
            for channel in routes.channels.iter() {
                let executor = channel.executor.clone();
                tasks.spawn(async move { executor.drain_captures().await });
            }
            while tasks.join_next().await.is_some() {}
        })
        .await;
    }
    let otlp_shutdown_budget = remaining_shutdown_budget(otlp::SHUTDOWN_TIMEOUT);
    tokio::join!(
        async {
            if let Some(exporter) = exporter {
                exporter.shutdown_with_timeout(otlp_shutdown_budget).await;
            }
        },
        async {
            if let Some(logs) = logs {
                logs.shutdown_with_timeout(otlp_shutdown_budget).await;
            }
        },
    );
    if let Some(routes) = state.models.get() {
        let executors = routes.channels.iter().map(|c| &c.executor);
        let totals = executors.fold(
            pc_gateway_core::TurnCounterSnapshot::default(),
            |total, executor| {
                let next = executor.turn_counters();
                pc_gateway_core::TurnCounterSnapshot {
                    user_turn: total.user_turn + next.user_turn,
                    tool_continuation: total.tool_continuation + next.tool_continuation,
                    assistant_only: total.assistant_only + next.assistant_only,
                    empty: total.empty + next.empty,
                    skipped_prepare: total.skipped_prepare + next.skipped_prepare,
                }
            },
        );
        tracing::info!(
            user_turn = totals.user_turn,
            tool_continuation = totals.tool_continuation,
            assistant_only = totals.assistant_only,
            empty = totals.empty,
            skipped_prepare = totals.skipped_prepare,
            "gateway turn classification totals"
        );
    }
    serving.expect("serve");
}

fn router(state: Arc<AppState>, proxy_state: proxy::ProxyState, readiness: Readiness) -> Router {
    let mut routes = Router::new().route("/gateway/metrics", get(telemetry::scrape));
    if !proxy_state.forwards_to_core() {
        routes = routes.route("/metrics", get(telemetry::scrape));
    }
    routes
        .route("/healthz", get(healthz))
        .route(
            "/readyz",
            get(
                move |axum::extract::State((state, _)): axum::extract::State<
                    proxy::SharedProxy,
                >| async move {
                    readiness.response(state.models.get().map(|routes| routes.ready))
                },
            ),
        )
        .route(
            "/gateway/v1/chat/completions",
            post(ingress::chat_completions),
        )
        .route("/gateway/v1/responses", post(ingress::responses))
        .route("/gateway/v1/extract", post(ingress::extract))
        .route("/gateway/v1/models", get(models::list))
        .route("/v1/models", get(models::list))
        .route("/models", get(models::list))
        .fallback(proxy::fallback)
        .with_state((state, proxy_state))
}

async fn healthz(
    axum::extract::State((state, _)): axum::extract::State<proxy::SharedProxy>,
) -> axum::Json<serde_json::Value> {
    axum::Json(serde_json::json!({
        "status": "ok",
        "service": "pc-gateway",
        "model_ready": state.models.get().is_some_and(|routes| routes.ready),
        "last_recall_succeeded": state.telemetry.last_recall_succeeded(),
    }))
}

const MAX_TIMEOUT_SECONDS: u64 = 86_400;

fn parse_timeout_seconds(
    name: &str,
    raw: Option<&std::ffi::OsStr>,
    default_seconds: u64,
) -> Result<Duration, String> {
    let Some(raw) = raw else {
        return Ok(Duration::from_secs(default_seconds));
    };
    let Some(value) = raw.to_str() else {
        return Err(format!("{name} must be valid UTF-8"));
    };
    let seconds = value
        .parse::<u64>()
        .map_err(|_| format!("{name} must be an integer between 1 and {MAX_TIMEOUT_SECONDS}"))?;
    if !(1..=MAX_TIMEOUT_SECONDS).contains(&seconds) {
        return Err(format!(
            "{name} must be an integer between 1 and {MAX_TIMEOUT_SECONDS}"
        ));
    }
    Ok(Duration::from_secs(seconds))
}

/// Default-on feature switches reject misspellings instead of silently enabling a feature.
fn default_on(name: &str) -> Result<bool, String> {
    feature_switch(name, true)
}

fn feature_switch(name: &str, default: bool) -> Result<bool, String> {
    match std::env::var(name) {
        Ok(value) if value == "on" => Ok(true),
        Ok(value) if value == "off" => Ok(false),
        Err(std::env::VarError::NotPresent) => Ok(default),
        _ => Err(format!("{name} must be on or off")),
    }
}

fn channel_transport(
    kind: Option<pc_gateway_auth::Subscription>,
    upstream_proxy: Option<Option<reqwest::Proxy>>,
    codex_websocket: bool,
) -> GatewayTransport {
    let mut http_transport = ReqwestTransport::new(Duration::from_secs(120));
    if let Some(proxy) = upstream_proxy {
        http_transport = http_transport.with_proxy(proxy);
    }
    if kind == Some(pc_gateway_auth::Subscription::Codex) {
        http_transport = http_transport.with_codex_websocket(codex_websocket);
    }
    GatewayTransport::new(
        http_transport
            .with_subscription_responses_sse(matches!(
                kind,
                Some(pc_gateway_auth::Subscription::Codex | pc_gateway_auth::Subscription::Kimi)
            ))
            .with_codeassist_chat(kind == Some(pc_gateway_auth::Subscription::Gemini))
            .with_copilot_chat(kind == Some(pc_gateway_auth::Subscription::Copilot)),
    )
    .with_claude(
        (kind == Some(pc_gateway_auth::Subscription::Claude))
            .then(|| std::env::var_os("CLAUDE_CLI_EXECUTABLE").unwrap_or_else(|| "claude".into())),
    )
}

fn print_subscription_status() -> Result<i32, String> {
    use pc_gateway_auth::{CredentialStatus, SubscriptionAuth};
    use serde_json::json;

    let mut channels = Vec::new();
    let mut exit = 0;
    let mut check = |id: &str, auth: SubscriptionAuth| {
        let status = auth.credential_status();
        let action = match status {
            CredentialStatus::Missing => {
                Some("Complete login or check the configured credential file.")
            }
            CredentialStatus::Unreadable => {
                Some("Check the credential file, permissions and login.")
            }
            CredentialStatus::Available | CredentialStatus::CliManaged => None,
        };
        if action.is_some() {
            exit = 1;
        }
        channels.push(json!({
            "id": id, "subscription": auth.kind(), "credential_status": status, "action": action,
        }));
    };
    match channels::configs_from_env()? {
        Some(configs) => {
            for config in configs {
                if let Some(auth) = config.subscription_auth()? {
                    check(&config.id, auth);
                }
            }
        }
        None => {
            if let Some(auth) = config::subscription_auth_from_env()? {
                check("default", auth);
            }
        }
    }
    println!(
        "{}",
        json!({"provider_access": "unchecked", "channels": channels})
    );
    Ok(exit)
}

#[cfg(test)]
mod timeout_tests {
    use super::parse_timeout_seconds;
    use std::ffi::OsStr;
    #[cfg(unix)]
    use std::os::unix::ffi::OsStrExt;
    use std::time::Duration;

    #[test]
    fn timeout_seconds_parser_keeps_defaults_and_rejects_invalid_values() {
        assert_eq!(
            parse_timeout_seconds("PC_GATEWAY_REQUEST_TIMEOUT_SECONDS", None, 180).unwrap(),
            Duration::from_secs(180)
        );
        assert_eq!(
            parse_timeout_seconds(
                "PC_GATEWAY_REQUEST_TIMEOUT_SECONDS",
                Some(OsStr::new("4")),
                180,
            )
            .unwrap(),
            Duration::from_secs(4)
        );
        for invalid in ["", "0", "-1", "4.5", " 4", "4 ", "86401", "abc"] {
            assert!(
                parse_timeout_seconds(
                    "PC_GATEWAY_REQUEST_TIMEOUT_SECONDS",
                    Some(OsStr::new(invalid)),
                    180,
                )
                .is_err(),
                "{invalid:?} should be rejected"
            );
        }
        #[cfg(unix)]
        {
            let err = parse_timeout_seconds(
                "PC_GATEWAY_REQUEST_TIMEOUT_SECONDS",
                Some(OsStr::from_bytes(b"\xff")),
                180,
            )
            .unwrap_err();
            assert!(err.contains("PC_GATEWAY_REQUEST_TIMEOUT_SECONDS"), "{err}");
            assert!(err.contains("UTF-8"), "{err}");
        }
    }
}
