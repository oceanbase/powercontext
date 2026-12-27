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
#![cfg(unix)]

use axum::{
    extract::Request,
    http::HeaderValue,
    middleware::{self, Next},
    response::Response,
    routing::{get, post},
    Json, Router,
};
use serde_json::{json, Value};
use std::{os::unix::fs::PermissionsExt, process::Stdio, time::Duration};

#[path = "support/gateway_process.rs"]
mod gateway_process;
use gateway_process::GatewayFiles;

#[tokio::test]
async fn enforcing_or_unknown_core_never_starts_a_model_cli() {
    for enforcing in [Some(true), None] {
        let directory = std::env::temp_dir().join(format!(
            "pc-cli-enforcement-{}-{}",
            std::process::id(),
            enforcing.is_some()
        ));
        std::fs::create_dir_all(&directory).unwrap();
        let marker = directory.join("started");
        let executable = directory.join("claude");
        std::fs::write(
            &executable,
            format!("#!/bin/sh\ntouch '{}'\n", marker.display()),
        )
        .unwrap();
        std::fs::set_permissions(&executable, std::fs::Permissions::from_mode(0o700)).unwrap();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let app=Router::new().route("/v1/capabilities",get(move ||async move {
            Json(if enforcing.is_some() {json!({"context_protection": {
                "check_versions":["powercontext.context-check.v1"],"payload_versions":["powercontext.model-json-payload.v1"],
                "reuse_versions":[],"reuse_families":[],"enforcing":true,
                "limits":{"payload_bytes":1048576,"binding_bytes":8192,"prepared_contexts":16,
                    "dependencies":256,"send_seconds":60,"correlate_seconds":300}
            }})} else {json!({})})
        }));
        let peer = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let mut command = tokio::process::Command::new(env!("CARGO_BIN_EXE_pc-gateway"));
        command
            .env_clear()
            .env("PC_GATEWAY_CORE_BASE", base)
            .env("PC_GATEWAY_LISTEN", "127.0.0.1:0")
            .env("PC_GATEWAY_SUBSCRIPTION", "claude")
            .env("PC_GATEWAY_API_KEY", "gateway-key")
            .env("PC_GATEWAY_CORE_TOKEN", "core-key")
            .env("CLAUDE_CLI_EXECUTABLE", &executable)
            .env("PC_GATEWAY_EVIDENCE", "off")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        let result = tokio::time::timeout(Duration::from_secs(5), command.output())
            .await
            .unwrap()
            .unwrap();
        peer.abort();
        assert_eq!(result.status.code(), Some(2));
        assert!(String::from_utf8(result.stderr)
            .unwrap()
            .contains("Claude CLI requires confirmed non-enforcing Core"));
        assert!(!marker.exists());
        std::fs::remove_dir_all(directory).unwrap();
    }
}

fn non_enforcing_capabilities() -> Value {
    json!({"context_protection": {
        "check_versions": ["powercontext.context-check.v1"],
        "payload_versions": ["powercontext.model-json-payload.v1"],
        "reuse_versions": [], "reuse_families": [], "enforcing": false,
        "limits": {"payload_bytes": 1048576, "binding_bytes": 8192,
            "prepared_contexts": 16, "dependencies": 256,
            "send_seconds": 60, "correlate_seconds": 300, "capture_batch_sources": 128}
    }})
}

async fn acknowledge_identity(request: Request, next: Next) -> Response {
    let expects_identity = request
        .headers()
        .contains_key("x-powercontext-expected-gateway-identity");
    let mut response = next.run(request).await;
    if expects_identity {
        response.headers_mut().insert(
            "x-powercontext-gateway-identity-bound",
            HeaderValue::from_static("true"),
        );
    }
    response
}

#[tokio::test]
async fn a_slow_non_enforcing_core_does_not_abort_claude_startup() {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}", listener.local_addr().unwrap());
    let app = Router::new()
        .route(
            "/v1/capabilities",
            get(|| async {
                tokio::time::sleep(Duration::from_millis(1500)).await;
                Json(non_enforcing_capabilities())
            }),
        )
        .route(
            "/v1/connection/identity",
            get(|| async {
                Json(json!({
                    "server_id": "synthetic-private-server",
                    "authentication": "authenticated",
                    "access_mode": "enforced",
                    "principal": {"type": "service", "id": "synthetic-service"}
                }))
            }),
        )
        .route(
            "/v1/server-info",
            get(|| async {
                Json(json!({
                    "server_id": "synthetic-private-server",
                    "feature_contracts": {"gateway.bound-execution": {
                        "version": {"major": 1, "minor": 0},
                        "operations": ["prepare_context", "check_context"]
                    }}
                }))
            }),
        )
        .route(
            "/v1/scope-bindings/resolve",
            post(|| async { Json(json!({"scope_id": "synthetic-scope"})) }),
        )
        .route(
            "/v1/access/check",
            post(|| async {
                Json(json!({
                    "allowed": true,
                    "decisions": [
                        {"allowed": true, "reason_code": "scope.read"},
                        {"allowed": true, "reason_code": "gateway.invoke"}
                    ]
                }))
            }),
        )
        .layer(middleware::from_fn(acknowledge_identity));
    let peer = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });

    let directory = std::env::temp_dir().join(format!("pc-claude-slow-{}", std::process::id()));
    std::fs::create_dir_all(&directory).unwrap();
    let executable = directory.join("claude");
    std::fs::write(&executable, "#!/bin/sh\n/bin/cat >/dev/null\n").unwrap();
    std::fs::set_permissions(&executable, std::fs::Permissions::from_mode(0o700)).unwrap();

    let files = GatewayFiles::new();
    let mut command = std::process::Command::new(env!("CARGO_BIN_EXE_pc-gateway"));
    command
        .env_clear()
        .env("PC_GATEWAY_CORE_BASE", &base)
        .env("PC_GATEWAY_CORE_TOKEN", "core-key")
        .env("PC_GATEWAY_API_KEY", "gateway-key")
        .env("PC_GATEWAY_SUBSCRIPTION", "claude")
        .env("CLAUDE_CLI_EXECUTABLE", &executable)
        .env("PC_GATEWAY_UPSTREAM_URL_CHAT", "claude-cli://execute")
        .env("PC_GATEWAY_UPSTREAM_URL_RESPONSES", "")
        .env("PC_GATEWAY_INJECTION", "off")
        .env("PC_GATEWAY_SEDIMENT", "off")
        .env("PC_GATEWAY_STEERING", "off")
        .env("PC_GATEWAY_EVIDENCE", "off")
        .stdout(Stdio::null());
    files.configure(&mut command);
    let mut child = command.spawn().unwrap();
    let address = tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            if let Some(address) = files.bound_address(&mut child) {
                return address;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .unwrap_or_else(|_| panic!("Gateway startup timed out:\n{}", files.read_log()));
    assert_ne!(address.port(), 0);
    assert!(child.try_wait().unwrap().is_none());

    child.kill().unwrap();
    child.wait().unwrap();
    peer.abort();
    std::fs::remove_dir_all(directory).unwrap();
}
