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

use pc_gateway_transport::{AdmittedSend, ReqwestTransport, Transport};
use std::{process::Command, time::Duration};
use tokio::net::TcpListener;

fn run_probe(mode: &str) {
    // Environment variables are process-wide; run the probe in isolation so other
    // transport tests can execute concurrently without inheriting its proxy.
    let result = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "proxy_probe_child", "--nocapture"])
        .env("PC_GATEWAY_PROXY_PROBE", mode)
        .env_remove("HTTP_PROXY")
        .env_remove("http_proxy")
        .env_remove("HTTPS_PROXY")
        .env_remove("https_proxy")
        .env_remove("ALL_PROXY")
        .env_remove("all_proxy")
        .env_remove("NO_PROXY")
        .env_remove("no_proxy")
        .env_remove("PC_GATEWAY_UPSTREAM_PROXY")
        .output()
        .unwrap();
    assert!(
        result.status.success(),
        "{}{}",
        String::from_utf8_lossy(&result.stdout),
        String::from_utf8_lossy(&result.stderr)
    );
}

/// v1.6.0 语义：未显式配置出口代理时继承环境代理（HTTP_PROXY/HTTPS_PROXY/ALL_PROXY）。
/// 这是平滑升级的一部分——靠代理出网的部署升级后必须继续可用。
#[test]
fn ambient_http_proxy_is_inherited_by_default() {
    run_probe("ambient");
}

/// `PC_GATEWAY_UPSTREAM_PROXY=direct` 保留 #2630 的硬化：环境代理是未批准目的地，
/// 不得接收模型字节与 provider 凭据。
#[test]
fn direct_mode_never_uses_an_ambient_proxy() {
    run_probe("direct");
}

#[test]
fn proxy_probe_child() {
    let Some(mode) = std::env::var_os("PC_GATEWAY_PROXY_PROBE") else {
        return;
    };
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    runtime.block_on(async {
        let proxy = TcpListener::bind("127.0.0.1:0").await.unwrap();
        // The destination is deliberately non-resolvable: only a proxy can receive it.
        std::env::set_var(
            "HTTP_PROXY",
            format!("http://{}", proxy.local_addr().unwrap()),
        );
        if mode == "direct" {
            std::env::set_var("PC_GATEWAY_UPSTREAM_PROXY", "direct");
        }
        let transport = match mode.to_str().unwrap() {
            "direct" => ReqwestTransport::new(Duration::from_secs(2)).with_proxy(None),
            "explicit" => {
                let proxy_url = format!("http://{}", proxy.local_addr().unwrap());
                // A named proxy takes precedence over an unusable ambient proxy.
                std::env::set_var("HTTP_PROXY", "http://127.0.0.1:1");
                ReqwestTransport::new(Duration::from_secs(2))
                    .with_proxy(Some(reqwest::Proxy::all(proxy_url).unwrap()))
            }
            _ => ReqwestTransport::new(Duration::from_secs(2)),
        };
        let send = AdmittedSend {
            live: None,
            binding: "approved-binding".into(),
            payload: bytes::Bytes::from_static(br#"{"model":"approved","messages":[]}"#),
            target_url: "http://approved-model.invalid/v1/chat/completions".into(),
            headers: vec![("authorization".into(), "Bearer private-provider-key".into())],
            stream: false,
        };
        if mode == "direct" {
            let sending = transport.send(send);
            tokio::pin!(sending);
            tokio::select! {
                biased;
                accepted = proxy.accept() => {
                    let _ = accepted.unwrap();
                    panic!("ambient proxy received the send in direct mode");
                }
                _ = &mut sending => {}
                _ = tokio::time::sleep(Duration::from_secs(3)) => {
                    panic!("model send did not finish within its transport deadline");
                }
            }
            assert!(
                tokio::time::timeout(Duration::from_millis(100), proxy.accept())
                    .await
                    .is_err(),
                "ambient proxy received a model connection after the send completed"
            );
        } else {
            let sending = transport.send(send);
            tokio::pin!(sending);
            tokio::select! {
                biased;
                accepted = proxy.accept() => {
                    let _ = accepted.unwrap();
                }
                _ = &mut sending => {
                    panic!("send bypassed the ambient proxy that v1.6.0 inherits");
                }
                _ = tokio::time::sleep(Duration::from_secs(3)) => {
                    panic!("model send did not finish within its transport deadline");
                }
            }
        }
    });
}

#[test]
fn explicit_proxy_takes_precedence_over_environment_proxy() {
    run_probe("explicit");
}
