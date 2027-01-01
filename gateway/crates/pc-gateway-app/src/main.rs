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
//! 姿态启动失败）、PC_GATEWAY_UPSTREAM_PROXY（=direct 或显式代理地址）。
//!
//! 默认 compatible 保留现有配置。只有显式设置 TARGET_BINDING=required 才请求
//! Core 解析目标并验证 enforced service 身份；任何探测失败都会拒绝启动。

mod authentication;
mod cache;
mod capacity;
mod channels;
mod codex_task_outcome_guidance;
mod connection;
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
mod shutdown;
mod steering;
mod telemetry;

use crate::channels::{ChannelConfig, ChannelRegistry};
use crate::link::CoreLink;
use axum::routing::{get, post};
use axum::Router;
use pc_gateway_core::Executor;
use pc_gateway_evidence::{EvidenceSink, JsonEvidenceSink, NoopEvidenceSink};
use pc_gateway_transport::{GatewayTransport, ReqwestTransport};
use std::net::SocketAddr;
use std::num::NonZeroU32;
use std::sync::{Arc, OnceLock};
use std::time::Duration;

/// Published as one immutable snapshot, once per process. A failed discovery
/// leaves non-model routes available without guessing any capability.
struct ModelRoutes {
    channels: ChannelRegistry,
    independent: bool,
    max_body_bytes: usize,
    budget: capacity::MemoryBudget,
    degradation_allowed: bool,
}

#[cfg(test)]
impl ModelRoutes {
    fn for_test(channels: ChannelRegistry) -> Self {
        Self {
            channels,
            independent: false,
            max_body_bytes: 1024 * 1024,
            budget: capacity::MemoryBudget::detect(false),
            degradation_allowed: false,
        }
    }
}

pub struct AppState {
    models: OnceLock<ModelRoutes>,
    pub evidence: Arc<dyn EvidenceSink>,
    telemetry: Arc<telemetry::Telemetry>,
    pub api_key: Option<String>,
    pub epochs: Option<pc_gateway_core::EpochClient>,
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
            "Usage: pc-gateway [--version | --help | cache [--json] | subscription-status | login <copilot|qwen|kimi> <new-credential-file>]\n\
             With no arguments, run the Gateway using PC_GATEWAY_* environment variables.\n\
             cache reads local replay and upstream cache usage from PC_GATEWAY_LISTEN.\n\
             subscription-status checks local credential files per channel without contacting providers.\n\
             Configuration: https://powercontext.oceanbase.io/en/docs/operate/deploy-server/"
        );
        return;
    }
    if arguments.len() == 1 && arguments[0] == "subscription-status" {
        std::process::exit(print_subscription_status().unwrap_or_else(|_| {
            // Channel parser errors can contain arbitrary configuration values.
            eprintln!("Cannot check credentials. Check the Gateway subscription and channel configuration.");
            2
        }));
    }
    if let [command, rest @ ..] = arguments.as_slice() {
        if command == "cache" {
            let json = match rest {
                [] => false,
                [option] if option == "--json" => true,
                _ => {
                    eprintln!("Usage: pc-gateway cache [--json]");
                    std::process::exit(2);
                }
            };
            if let Err(error) = cache::show(json).await {
                eprintln!("{error}");
                std::process::exit(1);
            }
            return;
        }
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

    let (addr, selected_key) = authentication::load().unwrap_or_else(|reason| {
        eprintln!("{reason}");
        std::process::exit(2);
    });
    let api_key = gateway_credentials(
        addr,
        selected_key,
        std::env::var("PC_GATEWAY_CORE_TOKEN").ok(),
    )
    .unwrap_or_else(|reason| {
        eprintln!("{reason}");
        std::process::exit(2);
    });
    let binding_setting = std::env::var("PC_GATEWAY_TARGET_BINDING");
    let target_binding_required = match binding_setting.as_deref() {
        Ok("required") => true,
        Ok("compatible") | Err(std::env::VarError::NotPresent) => false,
        _ => {
            eprintln!("PC_GATEWAY_TARGET_BINDING must be compatible or required");
            std::process::exit(2);
        }
    };
    if api_key
        .as_deref()
        .is_some_and(|key| std::env::var("PC_GATEWAY_CORE_TOKEN").ok().as_deref() == Some(key))
    {
        if target_binding_required {
            eprintln!("PC_GATEWAY_API_KEY must differ from PC_GATEWAY_CORE_TOKEN in required mode");
            std::process::exit(2);
        }
        tracing::warn!(
            "compatible mode shares Gateway and Core credentials; configure separate credentials before enabling required target binding"
        );
    }
    let upstream_proxy = match std::env::var("PC_GATEWAY_UPSTREAM_PROXY") {
        Ok(value) if value.trim().eq_ignore_ascii_case("direct") => Some(None),
        Ok(value) => match reqwest::Url::parse(value.trim())
            .ok()
            .filter(|url| matches!(url.scheme(), "http" | "https") && url.host().is_some())
            .and_then(|url| reqwest::Proxy::all(url).ok())
        {
            Some(proxy) => Some(Some(proxy)),
            _ => {
                eprintln!("PC_GATEWAY_UPSTREAM_PROXY must be direct or an HTTP/HTTPS proxy URL");
                std::process::exit(2);
            }
        },
        Err(std::env::VarError::NotPresent) => None,
        Err(_) => {
            eprintln!("PC_GATEWAY_UPSTREAM_PROXY must be direct or an HTTP/HTTPS proxy URL");
            std::process::exit(2);
        }
    };
    if api_key.is_none() {
        tracing::warn!(
            "loopback model routes have no Gateway API key; local processes may invoke them"
        );
    }
    if matches!(upstream_proxy, Some(Some(_))) {
        tracing::warn!(
            "model HTTP requests use an explicitly configured trusted proxy; proxy traffic is outside the Core target binding"
        );
    } else if upstream_proxy.is_none()
        && [
            "HTTP_PROXY",
            "http_proxy",
            "HTTPS_PROXY",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
        ]
        .iter()
        .any(|name| std::env::var_os(name).is_some_and(|v| !v.is_empty()))
    {
        tracing::warn!(
            "model HTTP requests inherit environment proxy configuration subject to bypass rules; trust configured proxies; set PC_GATEWAY_UPSTREAM_PROXY=direct to disable inheritance"
        );
    }
    let core_link = CoreLink::from_env();
    let epochs = match std::env::var("PC_GATEWAY_STATE_TOKEN") {
        Ok(token) => {
            if api_key.is_none() {
                eprintln!("PC_GATEWAY_STATE_TOKEN requires PC_GATEWAY_API_KEY");
                std::process::exit(2);
            }
            match &core_link {
                CoreLink::Uds(client) => Some(
                    pc_gateway_core::EpochClient::start(client.clone(), token)
                        .await
                        .unwrap_or_else(|_| {
                            eprintln!("Gateway epoch state is unavailable");
                            std::process::exit(2);
                        }),
                ),
                CoreLink::Http(_) => {
                    eprintln!("PC_GATEWAY_STATE_TOKEN requires Core over UDS");
                    std::process::exit(2);
                }
            }
        }
        Err(_) => None,
    };
    if target_binding_required {
        core_link.validate_target_resolution_transport().unwrap_or_else(|_| {
            eprintln!("PC_GATEWAY_TARGET_BINDING=required requires Core over UDS, HTTPS or literal loopback HTTP");
            std::process::exit(2);
        });
    }
    let proxy_state = proxy::ProxyState::from_env();
    let configured_channels = channels::configs_from_env().unwrap_or_else(|reason| {
        eprintln!("{reason}");
        std::process::exit(2);
    });
    // Preserve the former single-provider environment layout as one channel.
    let legacy_subscription = if configured_channels.is_some() {
        None
    } else {
        subscription_from_env().unwrap_or_else(|reason| {
            eprintln!("{reason}");
            std::process::exit(2);
        })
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
    // Claude cannot satisfy required binding regardless of Core discovery.
    if target_binding_required
        && (legacy_subscription_kind == Some(pc_gateway_auth::Subscription::Claude)
            || configured_channels.as_ref().is_some_and(|configs| {
                configs.iter().any(|config| {
                    matches!(
                        config.subscription(),
                        Ok(Some(pc_gateway_auth::Subscription::Claude))
                    )
                })
            }))
    {
        eprintln!("Claude CLI has unobservable internal sends and cannot use PC_GATEWAY_TARGET_BINDING=required");
        std::process::exit(2);
    }
    let (legacy_default_chat, legacy_default_responses) = legacy_subscription_kind
        .map(pc_gateway_auth::Subscription::default_targets)
        .unwrap_or(("http://127.0.0.1:9000/v1/chat/completions", ""));
    let legacy_explicit_chat = std::env::var("PC_GATEWAY_UPSTREAM_URL_CHAT")
        .or_else(|_| std::env::var("PC_GATEWAY_UPSTREAM_URL"))
        .ok();
    let legacy_explicit_responses = std::env::var("PC_GATEWAY_UPSTREAM_URL_RESPONSES").ok();
    let legacy_upstream_chat = legacy_explicit_chat
        .clone()
        .unwrap_or_else(|| legacy_default_chat.into());
    let legacy_upstream_responses = legacy_explicit_responses
        .clone()
        .unwrap_or_else(|| legacy_default_responses.into());
    if let Some(kind) = legacy_subscription_kind {
        let valid = (!legacy_upstream_responses.is_empty() || !legacy_upstream_chat.is_empty())
            && (legacy_upstream_responses.is_empty()
                || kind.validate_target(&legacy_upstream_responses).is_ok())
            && (legacy_upstream_chat.is_empty()
                || kind.validate_target(&legacy_upstream_chat).is_ok());
        if !valid {
            eprintln!("subscription requires its approved upstream endpoints");
            std::process::exit(2);
        }
    }

    let max_attempts: u32 = std::env::var("PC_GATEWAY_MAX_ATTEMPTS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(2);
    let configured_limit = std::env::var("PC_GATEWAY_MAX_BODY_BYTES")
        .ok()
        .and_then(|v| v.parse::<usize>().ok());
    let max_body_bytes = configured_limit.unwrap_or(16 * 1024 * 1024);
    let max_concurrent: usize = std::env::var("PC_GATEWAY_MAX_CONCURRENT")
        .ok()
        .and_then(|v| v.parse().ok())
        .filter(|v| *v > 0)
        .unwrap_or(64);
    let degrade = if matches!(
        std::env::var("PC_GATEWAY_DEGRADE").as_deref(),
        Ok("passthrough")
    ) {
        if target_binding_required {
            tracing::warn!(
                "PC_GATEWAY_DEGRADE=passthrough is inactive in required target binding mode; sends pause if Core is unavailable"
            );
            pc_gateway_core::DegradePolicy::Pause
        } else {
            pc_gateway_core::DegradePolicy::PassthroughWithoutMemory
        }
    } else {
        pc_gateway_core::DegradePolicy::Pause
    };

    let steering_enabled = default_on("PC_GATEWAY_STEERING").unwrap_or_else(|reason| {
        eprintln!("{reason}");
        std::process::exit(2);
    });
    let prefix_extraction_requested =
        default_on("PC_GATEWAY_PREFIX_EXTRACTION").unwrap_or_else(|reason| {
            eprintln!("{reason}");
            std::process::exit(2);
        }) && epochs.is_none();
    let context_disambiguation = feature_switch("PC_GATEWAY_CONTEXT_DISAMBIGUATION", false)
        .unwrap_or_else(|reason| {
            eprintln!("{reason}");
            std::process::exit(2);
        });
    // 显式关闭时不读取指令文件；开启时文件优先于内置文本，配置无效则拒绝启动。
    let steering = match if steering_enabled {
        steering::load(std::env::var("PC_GATEWAY_STEERING_FILE").ok().as_deref())
    } else {
        Ok(None)
    } {
        Ok(steering) => steering,
        Err(reason) => {
            tracing::error!("PC_GATEWAY_STEERING_FILE: {reason}");
            std::process::exit(2);
        }
    };

    // stdout is reserved for body-free evidence JSONL; operational tracing uses stderr.
    let evidence: Arc<dyn EvidenceSink> =
        if matches!(std::env::var("PC_GATEWAY_EVIDENCE").as_deref(), Ok("off")) {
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

    // Give a healthy Core a chance to publish the complete model contract
    // before listening. A slow probe continues in the background so that
    // liveness, metrics and the UDS proxy do not inherit the network timeout.
    // Required target resolution and Claude retain their startup checks.
    let has_claude = legacy_subscription_kind == Some(pc_gateway_auth::Subscription::Claude)
        || configured_channels.as_ref().is_some_and(|configs| {
            configs.iter().any(|config| {
                matches!(
                    config.subscription(),
                    Ok(Some(pc_gateway_auth::Subscription::Claude))
                )
            })
        });
    let mut discovery = Box::pin(resolve_core_capabilities(core_link.clone()));
    let initial = if target_binding_required || has_claude {
        Some(discovery.as_mut().await)
    } else {
        tokio::time::timeout(Duration::from_secs(1), discovery.as_mut())
            .await
            .ok()
    };
    let pending = initial.is_none().then_some(discovery);
    let capabilities = match initial {
        Some(Ok(caps)) => Some(caps),
        Some(Err(reason)) => {
            tracing::warn!("{reason}; model routes paused pending capability discovery");
            None
        }
        None => None,
    };
    // Upgrading Core alone must not migrate existing model routes. Required mode
    // confirms capability and identity and stays required for every admission.
    let target_posture = if target_binding_required {
        if resolve_target_binding(core_link.clone(), capabilities.as_ref()).await
            != TargetBinding::Confirmed
        {
            eprintln!(
                "PC_GATEWAY_TARGET_BINDING=required needs Core target resolution and a confirmed enforced service identity; no model sends are permitted"
            );
            std::process::exit(2);
        }
        tracing::info!(
            "Core-bound model sends required; ordinary PC_GATEWAY_UPSTREAM_URL* settings are ignored"
        );
        TargetPosture::Bound
    } else {
        tracing::warn!(
            "compatible model routes use configured upstream URLs without Core target binding; configure Core and set PC_GATEWAY_TARGET_BINDING=required to enable binding"
        );
        TargetPosture::Compatible
    };
    let sediment = matches!(std::env::var("PC_GATEWAY_SEDIMENT").as_deref(), Ok("on"));
    if has_claude && capabilities.as_ref().is_none_or(|caps| caps.enforcing) {
        eprintln!(
            "Claude CLI requires confirmed non-enforcing Core; internal sends cannot be observed"
        );
        std::process::exit(2);
    }
    let core_link = core_link.with_target_resolution(target_posture == TargetPosture::Bound);
    let custom_channels = configured_channels.is_some();
    let upstream_chat_api_key = std::env::var("PC_GATEWAY_UPSTREAM_API_KEY_CHAT")
        .or_else(|_| std::env::var("PC_GATEWAY_UPSTREAM_API_KEY"))
        .ok();
    let upstream_responses_api_key = std::env::var("PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES")
        .or_else(|_| std::env::var("PC_GATEWAY_UPSTREAM_API_KEY"))
        .ok();
    // Discovery has no selected channel. Keep the legacy explicit-upstream
    // behavior, but never proxy with a legacy credential in named-channel mode.
    let models_client = {
        let builder = match &upstream_proxy {
            Some(Some(proxy)) => reqwest::Client::builder().no_proxy().proxy(proxy.clone()),
            Some(None) => reqwest::Client::builder().no_proxy(),
            None => reqwest::Client::builder(),
        };
        builder
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .http1_only()
            .pool_max_idle_per_host(0)
            .timeout(Duration::from_secs(30))
            .build()
            .expect("models HTTP client build")
    };
    let models_upstream =
        (!custom_channels && !target_binding_required && legacy_subscription_kind.is_none())
            .then(|| {
                models::ModelsUpstream::new(
                    legacy_explicit_chat.as_deref(),
                    legacy_explicit_responses.as_deref(),
                    upstream_chat_api_key.as_deref().unwrap_or_default(),
                    upstream_responses_api_key.as_deref().unwrap_or_default(),
                    models_client,
                )
            })
            .flatten();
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
                profile: Some(
                    std::env::var("PC_GATEWAY_UPSTREAM_PROFILE")
                        .unwrap_or_else(|_| "default".into()),
                ),
                responses_profile: std::env::var("PC_GATEWAY_UPSTREAM_PROFILE_RESPONSES")
                    .ok()
                    .filter(|profile| !profile.is_empty()),
                adapter: None,
                subscription: None,
                upstream_url_chat: Some(legacy_upstream_chat),
                upstream_url_responses: Some(legacy_upstream_responses),
                upstream_api_key: None,
                upstream_api_key_chat: upstream_chat_api_key,
                upstream_api_key_responses: upstream_responses_api_key,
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
    let logs = if std::env::var("PC_GATEWAY_EVIDENCE").as_deref() == Ok("off") {
        None
    } else {
        let logs = otlp::LogExporter::from_env().await;
        if logs.is_none() && std::env::var("PC_GATEWAY_OTLP_LOGS").as_deref() == Ok("on") {
            tracing::warn!("gateway OTLP evidence exporter unavailable");
        }
        logs
    };

    let disambiguation_enabled = context_disambiguation
        && channel_configs
            .iter()
            .any(|(_, subscription)| subscription.is_none());
    let upstream_timeout = parse_timeout_seconds(
        "PC_GATEWAY_UPSTREAM_TIMEOUT_SECONDS",
        std::env::var_os("PC_GATEWAY_UPSTREAM_TIMEOUT_SECONDS").as_deref(),
        120,
    )
    .unwrap_or_else(|reason| {
        eprintln!("{reason}");
        std::process::exit(2);
    });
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
    let state = Arc::new(AppState {
        models: OnceLock::new(),
        telemetry: Arc::new(
            telemetry::Telemetry::new(evidence.clone(), exporter.clone(), logs.clone())
                .with_context_disambiguation(disambiguation_enabled && epochs.is_none())
                .with_session_evidence(
                    std::env::var("PC_GATEWAY_SESSION_EVIDENCE").as_deref() == Ok("on")
                        && std::env::var("PC_GATEWAY_EVIDENCE").as_deref() != Ok("off"),
                ),
        ),
        evidence,
        api_key,
        epochs: epochs.clone(),
        models_upstream,
        injection: injection_mode(
            std::env::var("PC_GATEWAY_INJECTION").ok().as_deref(),
            std::env::var("PC_GATEWAY_CORE_UDS").is_ok(),
        ),
        inject_code: matches!(
            std::env::var("PC_GATEWAY_INJECTION_CODE").as_deref(),
            Ok("on")
        ),
        inject_responses: !matches!(
            std::env::var("PC_GATEWAY_INJECTION_RESPONSES").as_deref(),
            Ok("off")
        ),
        sediment,
        steering,
        default_scope: std::env::var("PC_GATEWAY_DEFAULT_SCOPE")
            .unwrap_or_else(|_| "gateway:default".into()),
        target_posture,
        degrade,
    });

    let discovery_link = core_link.clone();
    let configure = move |caps: pc_gateway_types::ContextProtectionCapabilities| {
        let independent = !target_binding_required && caps.supports_independent();
        let budget = capacity::MemoryBudget::detect(independent);
        let model_body_bytes = if independent {
            configured_limit.unwrap_or_else(|| budget.max_input_bytes())
        } else {
            caps.input_payload_limit().unwrap_or(0).min(max_body_bytes)
        };
        let capture_batch = caps
            .limits
            .capture_batch_sources
            .and_then(|limit| usize::try_from(limit).ok());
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
            let mut transport = channel_transport(
                kind,
                upstream_proxy.clone(),
                codex_websocket,
                upstream_timeout,
            )
            .with_independent(independent);
            // Managed responses keep their fixed before_release ceiling.
            if independent {
                transport = transport.with_response_budget(budget.shared.clone());
            }
            let executor = Executor::new(
                core_link.clone(),
                channels::native_transport(transport),
                NonZeroU32::new(max_attempts).unwrap_or(NonZeroU32::MIN),
            )
            .with_model_admission(admission.clone())
            .with_target_binding(target_binding_required)
            .with_core_enforcement(caps.enforcing)
            .with_independent(independent)
            .with_input_limit(model_body_bytes)
            .with_check_request_limit(
                caps.limits
                    .check_request_bytes
                    .and_then(|n| usize::try_from(n).ok())
                    .unwrap_or(usize::MAX),
            )
            .with_memory_budget(budget.shared.clone())
            .with_source_token_limit(pc_gateway_core::source_token_limit(
                caps.limits.atomic_memory_input_tokens,
            ))
            .with_capture_batch_limit(capture_batch)
            .with_context_disambiguation(context_disambiguation && kind.is_none());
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
            std::env::var("PC_GATEWAY_DEFAULT_CHANNEL").ok()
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
        ModelRoutes {
            channels: registry,
            independent,
            max_body_bytes: model_body_bytes,
            budget,
            degradation_allowed,
        }
    };
    // The worker exists only while the process has never confirmed Core.
    // Success publishes all route dependencies together, then stops discovery.
    let recovery = if let Some(caps) = capabilities {
        let _ = state.models.set(configure(caps));
        None
    } else {
        let state = state.clone();
        Some(tokio::spawn(async move {
            if let Some(pending) = pending {
                if let Ok(caps) = pending.await {
                    let _ = state.models.set(configure(caps));
                    return;
                }
            }
            let mut delay = Duration::from_millis(250);
            loop {
                tokio::time::sleep(delay).await;
                if let Ok(caps) = resolve_core_capabilities(discovery_link.clone()).await {
                    let _ = state.models.set(configure(caps));
                    break;
                }
                delay = (delay * 2).min(Duration::from_secs(15));
            }
        }))
    };
    let router = router(state.clone(), proxy_state);

    // 中间件链：按序注册，前者为外层。新增功能 = 实现 GatewayMiddleware + 此处一行。
    let chain: Vec<std::sync::Arc<dyn middleware::GatewayMiddleware>> = vec![
        middleware::ResourceLimits::new(state.clone(), max_body_bytes, max_concurrent),
        std::sync::Arc::new(middleware::RequestId),
    ];
    for mw in &chain {
        tracing::info!(middleware = mw.name(), "middleware enabled");
    }
    let app = middleware::apply_chain(router, chain);

    let listener = tokio::net::TcpListener::bind(addr).await.expect("bind");
    let addr = listener.local_addr().expect("bound listener address");
    tracing::info!(%addr, "pc-gateway listening (port takeover mode)");
    let serving = connection::serve_with_request_timeout(
        listener,
        app,
        shutdown.signalled(),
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
    if let Some(epochs) = &state.epochs {
        let budget = remaining_shutdown_budget(Duration::from_secs(4));
        let _ = tokio::time::timeout(budget, epochs.drain()).await;
    }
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

fn gateway_credentials(
    addr: SocketAddr,
    api_key: Option<String>,
    core_token: Option<String>,
) -> Result<Option<String>, &'static str> {
    // v1.6.0 没有 PC_GATEWAY_CORE_TOKEN：允许缺失（不带认证头），存在时才校验。
    let core_token = core_token.filter(|token| !token.trim().is_empty());
    if let Some(token) = &core_token {
        if reqwest::header::HeaderValue::from_str(&format!("Bearer {token}")).is_err() {
            return Err("PC_GATEWAY_CORE_TOKEN must be safe for an Authorization header");
        }
    }
    let api_key = api_key.filter(|key| !key.trim().is_empty());
    match api_key {
        Some(key) => Ok(Some(key)),
        // Loopback listeners may stay unauthenticated; non-loopback never may.
        None if addr.ip().is_loopback() => Ok(None),
        None => Err("PC_GATEWAY_API_KEY is required for non-loopback listeners"),
    }
}

/// Deployment-selected mode, fixed for the lifetime of the process.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TargetPosture {
    /// Core 解析批准目标，每次发送都以 Core 批准端点为准。
    Bound,
    /// Existing URL/profile configuration and permitted degradation remain in effect.
    Compatible,
}

/// 启动期确认 Core 能否解析批准目标：
/// 1. capabilities 广告 `powercontext.context-target.v1`；
/// 2. 网关身份是 enforced 模式下的 service principal。
///
/// Required mode accepts only Confirmed. Unsupported capability, unauthorized
/// identity and uncertain discovery all reject startup without legacy fallback.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum TargetBinding {
    Confirmed,
    Unavailable,
    Unverified,
}

async fn resolve_target_binding(
    link: link::CoreLink,
    caps: Option<&pc_gateway_types::ContextProtectionCapabilities>,
) -> TargetBinding {
    use pc_gateway_core::GateClient;
    let advertised = caps.is_some_and(|caps| {
        caps.check_versions
            .iter()
            .any(|version| version == "powercontext.context-target.v1")
    });
    if !advertised {
        return TargetBinding::Unavailable;
    }
    match tokio::time::timeout(Duration::from_secs(10), link.access_principal()).await {
        Ok(result) => classify_access_probe(result),
        Err(_) => {
            tracing::warn!("Core access principal probe timed out");
            TargetBinding::Unverified
        }
    }
}

/// 把一次 `/v1/access/me` 探测结果映射成绑定三态。
///
/// Core 广告了能力之后，只有「探测成功且确认是 enforced 模式下的 service 身份」才能
/// 进 bound；404 表示端点不存在（旧 Core），属于确认不支持；其余失败（超时、5xx、
/// 401/403、解码错误）都只是未确认，不能当作不支持。
fn classify_access_probe(
    result: Result<serde_json::Value, pc_gateway_core::GateError>,
) -> TargetBinding {
    use pc_gateway_core::GateError;
    let value = match result {
        Ok(value) => value,
        Err(GateError::GateRejected(rejection)) if rejection.status == 404 => {
            tracing::warn!("Core access principal endpoint is not available (HTTP 404)");
            return TargetBinding::Unavailable;
        }
        Err(GateError::GateUnavailable(_)) => {
            tracing::warn!("Core access principal probe unavailable");
            return TargetBinding::Unverified;
        }
        Err(GateError::GateRejected(rejection)) => {
            tracing::warn!(
                "Core access principal probe rejected (HTTP {})",
                rejection.status
            );
            return TargetBinding::Unverified;
        }
        Err(GateError::Malformed(_)) => {
            tracing::warn!("Core access principal probe malformed");
            return TargetBinding::Unverified;
        }
    };
    let service = value
        .get("principal")
        .and_then(|principal| principal.get("type"))
        .and_then(|kind| kind.as_str())
        == Some("service");
    let enforced = value.get("mode").and_then(|mode| mode.as_str()) == Some("enforced");
    if !service || !enforced {
        tracing::warn!(
            service = service,
            enforced = enforced,
            "Core resolves approved targets, but this gateway identity cannot use them"
        );
        return TargetBinding::Unavailable;
    }
    TargetBinding::Confirmed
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
    upstream_timeout: Duration,
) -> GatewayTransport {
    let mut http_transport = ReqwestTransport::new(upstream_timeout);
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

fn subscription_from_env(
) -> Result<Option<pc_gateway_auth::SubscriptionAuth>, pc_gateway_auth::AuthError> {
    let value = match std::env::var("PC_GATEWAY_SUBSCRIPTION") {
        Ok(value) => value,
        Err(std::env::VarError::NotPresent) => return Ok(None),
        Err(_) => return Err(pc_gateway_auth::AuthError::Configuration),
    };
    let kind = pc_gateway_auth::Subscription::parse(&value)?;
    if kind == pc_gateway_auth::Subscription::Claude {
        return pc_gateway_auth::SubscriptionAuth::new(kind, "cli-managed".into()).map(Some);
    }
    let path = std::env::var_os("PC_GATEWAY_SUBSCRIPTION_CREDENTIALS")
        .ok_or(pc_gateway_auth::AuthError::Configuration)?;
    pc_gateway_auth::SubscriptionAuth::new(kind, path.into()).map(Some)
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
            if let Some(auth) = subscription_from_env().map_err(|error| error.to_string())? {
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

fn router(state: Arc<AppState>, proxy_state: proxy::ProxyState) -> Router {
    let mut routes = Router::new().route("/gateway/metrics", get(telemetry::scrape));
    if !proxy_state.forwards_to_core() {
        routes = routes.route("/metrics", get(telemetry::scrape));
    }
    routes
        .route("/healthz", get(healthz))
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

/// Unknown responses keep model routes paused. Invalid wire contracts cannot
/// opt into independent model routing, even with an otherwise recognized flag.
async fn resolve_core_capabilities(
    link: link::CoreLink,
) -> Result<pc_gateway_types::ContextProtectionCapabilities, &'static str> {
    use pc_gateway_core::{GateClient, GateError};
    let caps = tokio::time::timeout(Duration::from_secs(10), link.capabilities())
        .await
        .map_err(|_| "Core capabilities query timed out")?
        .map_err(|error| match error {
            GateError::GateUnavailable(_) => "Core capabilities transport unavailable",
            GateError::GateRejected(_) => "Core capabilities query rejected",
            GateError::Malformed(_) => "Core capabilities response malformed",
        })?;
    let caps: pc_gateway_types::ContextProtectionCapabilities = serde_json::from_value(
        caps.get("context_protection")
            .ok_or("Core context_protection capability missing")?
            .clone(),
    )
    .map_err(|_| "Core context_protection DTO incomplete or invalid")?;
    if caps.enforcing
        && caps
            .check_versions
            .iter()
            .any(|v| v == "powercontext.gateway-independent.v1")
    {
        return Err("Core advertised contradictory model capabilities");
    }
    if caps.limits.payload_bytes == 0 {
        return Err("Core input capacity must be positive");
    }
    caps.input_payload_limit()
        .ok_or("Core check/payload versions incompatible")?;
    Ok(caps)
}

async fn healthz(
    axum::extract::State((state, _)): axum::extract::State<proxy::SharedProxy>,
) -> axum::Json<serde_json::Value> {
    let routes = state.models.get();
    axum::Json(serde_json::json!({
        "status": "ok",
        "service": "pc-gateway",
        "model_ready": routes.is_some_and(|route| route.max_body_bytes != 0),
        "last_recall_succeeded": state.telemetry.last_recall_succeeded(),
    }))
}

/// 注入范围。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Injection {
    Off,
    /// 只注入有显式或推导会话 ID 的请求，按回合精确重放准备结果。
    ConversationsOnly,
    /// 不要求会话 ID：每个请求都可注入；用户回合准备，同一回合的后续请求复用该块。
    All,
}

/// `PC_GATEWAY_INJECTION`：`on` 不要求会话 ID 即注入，`conversations` 只注入有显式或推导会话 ID 的请求，`off` 关闭。
/// 未设置时，同机组合部署（经 UDS 连接已配置的 Core）默认按 `conversations` 处理，不会让工具循环的每一步都重新准备；
/// 独立部署默认关闭，可显式设置 `conversations` 获得与组合部署相同的注入范围。
/// 取值精确匹配；其他取值按关闭处理并告警，拼写错误不会意外开启注入。
fn injection_mode(setting: Option<&str>, combined: bool) -> Injection {
    match setting {
        Some("on") => Injection::All,
        Some("conversations") => Injection::ConversationsOnly,
        Some("off") => Injection::Off,
        None if combined => Injection::ConversationsOnly,
        None => Injection::Off,
        Some(_) => {
            tracing::warn!(
                "PC_GATEWAY_INJECTION must be on, conversations or off; injection disabled"
            );
            Injection::Off
        }
    }
}

#[cfg(test)]
mod injection_default_tests {
    use super::{gateway_credentials, injection_mode, Injection};

    #[test]
    fn legacy_credentials_keep_optional_and_shared_token_support() {
        let loopback: std::net::SocketAddr = "127.0.0.1:9000".parse().unwrap();
        let public: std::net::SocketAddr = "0.0.0.0:9000".parse().unwrap();
        // Loopback listeners may skip the client key; non-loopback never may.
        assert_eq!(
            gateway_credentials(loopback, None, Some("core".into())),
            Ok(None)
        );
        assert!(gateway_credentials(public, None, Some("core".into())).is_err());
        // v1.6.0 没有 PC_GATEWAY_CORE_TOKEN：缺失时允许启动（不带认证头）。
        assert_eq!(
            gateway_credentials(loopback, Some("gateway".into()), None),
            Ok(Some("gateway".into()))
        );
        // An empty key counts as absent.
        assert_eq!(
            gateway_credentials(loopback, Some(String::new()), Some("core".into())),
            Ok(None)
        );
        assert_eq!(
            gateway_credentials(loopback, Some("same".into()), Some("same".into())),
            Ok(Some("same".into()))
        );
        assert_eq!(
            gateway_credentials(loopback, Some("gateway".into()), Some("core".into())),
            Ok(Some("gateway".into()))
        );
    }

    #[test]
    fn core_token_preserves_header_safe_formats_and_rejects_header_injection() {
        let loopback: std::net::SocketAddr = "127.0.0.1:9000".parse().unwrap();
        for token in ["legacy:core-token", "core key"] {
            assert!(
                gateway_credentials(loopback, Some("gateway".into()), Some(token.into())).is_ok()
            );
        }
        for token in ["core\r\nx-powercontext-resolve-target: true", "core\0key"] {
            assert!(
                gateway_credentials(loopback, Some("gateway".into()), Some(token.into())).is_err()
            );
        }
    }

    #[test]
    fn combined_deployments_inject_conversations_unless_set() {
        assert_eq!(injection_mode(None, true), Injection::ConversationsOnly);
        assert_eq!(injection_mode(Some("on"), true), Injection::All);
        assert_eq!(injection_mode(Some("off"), true), Injection::Off);
    }

    #[test]
    fn standalone_deployments_inject_only_when_turned_on() {
        assert_eq!(injection_mode(None, false), Injection::Off);
        assert_eq!(injection_mode(Some("on"), false), Injection::All);
        assert_eq!(injection_mode(Some("off"), false), Injection::Off);
    }

    #[test]
    fn conversations_value_selects_conversation_injection_in_any_deployment() {
        assert_eq!(
            injection_mode(Some("conversations"), true),
            Injection::ConversationsOnly
        );
        assert_eq!(
            injection_mode(Some("conversations"), false),
            Injection::ConversationsOnly
        );
    }

    #[test]
    fn timeout_seconds_parser_keeps_defaults_and_rejects_invalid_values() {
        use super::parse_timeout_seconds;
        use std::ffi::OsStr;
        #[cfg(unix)]
        use std::os::unix::ffi::OsStrExt;
        use std::time::Duration;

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

    #[test]
    fn unknown_values_never_enable_injection() {
        for combined in [true, false] {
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
                    injection_mode(Some(value), combined),
                    Injection::Off,
                    "{value:?} combined={combined}"
                );
            }
        }
    }
}

#[cfg(test)]
mod target_binding_tests {
    use super::{classify_access_probe, TargetBinding};
    use pc_gateway_core::GateError;
    use serde_json::json;

    fn principal(kind: &str, mode: &str) -> serde_json::Value {
        json!({
            "principal": {"type": kind, "id": "svc"},
            "mode": mode,
            "resource_kinds": [],
            "provider_capabilities": [],
            "artifact_families": [],
        })
    }

    #[test]
    fn confirmed_service_identity_enables_binding() {
        assert_eq!(
            classify_access_probe(Ok(principal("service", "enforced"))),
            TargetBinding::Confirmed
        );
    }

    #[test]
    fn non_service_or_disabled_identity_is_a_confirmed_absence() {
        assert_eq!(
            classify_access_probe(Ok(principal("user", "enforced"))),
            TargetBinding::Unavailable
        );
        assert_eq!(
            classify_access_probe(Ok(principal("service", "disabled"))),
            TargetBinding::Unavailable
        );
    }

    #[test]
    fn missing_access_endpoint_is_a_confirmed_absence() {
        assert_eq!(
            classify_access_probe(Err(GateError::GateRejected(404.into()))),
            TargetBinding::Unavailable
        );
    }

    #[test]
    fn failed_discovery_of_an_advertised_capability_is_unverified() {
        for error in [
            GateError::GateRejected(401.into()),
            GateError::GateRejected(403.into()),
            GateError::GateRejected(503.into()),
            GateError::GateUnavailable("Core RPC transport failed".into()),
            GateError::Malformed("decode access principal".into()),
        ] {
            assert_eq!(classify_access_probe(Err(error)), TargetBinding::Unverified);
        }
    }
}
