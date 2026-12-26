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

//! UDS 连接池正确性回归：keep-alive 连接上的连续响应必须逐次正确解析。
//! 覆盖三个场景：content-length 精确、chunked（含 trailer）、content-length 超读截断。

use base64::{engine::general_purpose::STANDARD, Engine as _};
use pc_gateway_core::{CoreDiscovery, GateClient, GateError, HttpGateClient, UdsGateClient};
use pc_gateway_types::{
    CaptureContentSource, CaptureContentSourcesRequest, ContextCheckRequest,
    ExpectedGatewayIdentity, GatewayPrincipal, ModelJsonPayload, PrepareContextRequest,
};
use serde_json::{json, Value};
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

trait Socket: AsyncRead + AsyncWrite + Unpin + Send {}
impl<T: AsyncRead + AsyncWrite + Unpin + Send> Socket for T {}

async fn request(stream: &mut (impl AsyncRead + Unpin + ?Sized)) -> Vec<u8> {
    let mut head = Vec::new();
    while !head.ends_with(b"\r\n\r\n") {
        head.push(stream.read_u8().await.unwrap());
    }
    let length: usize = String::from_utf8_lossy(&head)
        .lines()
        .find_map(|line| {
            line.to_ascii_lowercase()
                .strip_prefix("content-length: ")
                .map(str::to_owned)
        })
        .map(|s| s.parse().unwrap())
        .unwrap_or(0);
    let mut body = vec![0; length];
    stream.read_exact(&mut body).await.unwrap();
    head.extend(body);
    head
}

fn batch() -> CaptureContentSourcesRequest {
    CaptureContentSourcesRequest {
        scope_id: "scope".into(),
        sources: vec![CaptureContentSource {
            source_id: "stable-source".into(),
            content: "准确正文".into(),
            metadata: Some(json!({"nested": {"key": ["value", 1]}, "other": true})),
        }],
    }
}

async fn invoke(client: &impl GateClient, operation: &str) -> Result<Value, GateError> {
    match operation {
        "capabilities" => client.capabilities().await,
        "check" => client
            .check(ContextCheckRequest::BeforeSend {
                scope_id: "scope".into(),
                target_profile: "model".into(),
                payload: ModelJsonPayload::new(Default::default(), "{}".into()),
                prepared_contexts: vec![],
            })
            .await
            .map(|v| serde_json::to_value(v).unwrap()),
        "capture" => client.capture(batch()).await,
        "prepare" => client
            .prepare(PrepareContextRequest {
                scope_id: "scope".into(),
                query: "hello".into(),
                max_bytes: 1024,
                include_reuse: false,
                include_code: false,
                assembly: None,
            })
            .await
            .map(|v| serde_json::to_value(v).unwrap()),
        _ => unreachable!(),
    }
}

#[tokio::test]
async fn capture_distinguishes_refusal_from_a_lost_ack_followed_by_rejection() {
    let path = std::env::temp_dir().join(format!("pc-rpc-ack-{}.sock", std::process::id()));
    let _ = std::fs::remove_file(&path);
    let socket = tokio::net::TcpSocket::new_v4().unwrap();
    socket.bind("127.0.0.1:0".parse().unwrap()).unwrap();
    let http = HttpGateClient::with_token(format!("http://{}", socket.local_addr().unwrap()), None);
    let uds = UdsGateClient::with_token(&path, None);
    // Both endpoints are unavailable before any bytes can be handed off.
    for failure in [
        http.capture_with_delivery(batch()).await.unwrap_err(),
        uds.capture_with_delivery(batch()).await.unwrap_err(),
    ] {
        assert!(matches!(failure.error, GateError::GateUnavailable(_)));
        assert!(!failure.may_have_committed);
    }

    let tcp = socket.listen(8).unwrap();
    let unix = tokio::net::UnixListener::bind(&path).unwrap();
    for is_uds in [false, true] {
        let accept = || async {
            if is_uds {
                Box::new(unix.accept().await.unwrap().0) as Box<dyn Socket>
            } else {
                Box::new(tcp.accept().await.unwrap().0) as Box<dyn Socket>
            }
        };
        for lost_ack in [false, true] {
            let server = async {
                let mut stream = accept().await;
                let original = request(&mut stream).await;
                if lost_ack {
                    stream
                        .write_all(b"HTTP/1.1 202 Accepted\r\nContent-Length: 2\r\n\r\n{")
                        .await
                        .unwrap();
                    drop(stream);
                    stream = accept().await;
                    assert_eq!(request(&mut stream).await, original);
                }
                stream.write_all(b"HTTP/1.1 422 Rejected\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}").await.unwrap();
            };
            let client = async {
                if is_uds {
                    uds.capture_with_delivery(batch()).await
                } else {
                    http.capture_with_delivery(batch()).await
                }
            };
            let ((), result) = tokio::time::timeout(Duration::from_secs(3), async {
                tokio::join!(server, client)
            })
            .await
            .unwrap();
            let failure = result.unwrap_err();
            assert!(matches!(failure.error, GateError::GateRejected(r) if r.status == 422));
            assert_eq!(failure.may_have_committed, lost_ack);
        }
    }
    std::fs::remove_file(path).unwrap();
}

async fn scenario(uds: bool, operation: &str, failure: &[u8], retry: bool) {
    let result = scenario_with_response(uds, operation, &[failure], retry).await;
    if retry {
        let result = result.unwrap();
        if operation == "check" {
            assert_eq!(result["binding"], "received-binding");
        } else {
            assert_eq!(result["journal_position"], 7);
        }
    } else if operation == "resolve-scope" {
        assert!(matches!(result, Err(GateError::Malformed(_))));
    } else {
        assert!(result.is_err());
    }
}

async fn scenario_with_response(
    uds: bool,
    operation: &str,
    fragments: &[&[u8]],
    retry: bool,
) -> Result<Value, GateError> {
    static NEXT_SOCKET: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
    let socket_id = NEXT_SOCKET.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let socket_path = std::env::temp_dir().join(format!(
        "pc-rpc-{}-{operation}-{socket_id}.sock",
        std::process::id()
    ));
    let _ = std::fs::remove_file(&socket_path);
    let unix = if uds {
        Some(tokio::net::UnixListener::bind(&socket_path).unwrap())
    } else {
        None
    };
    let tcp = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}", tcp.local_addr().unwrap());
    let fragments: Vec<_> = fragments.iter().map(|fragment| fragment.to_vec()).collect();
    let operation_owned = operation.to_owned();
    let server = tokio::spawn(async move {
        let accept = || async {
            if let Some(unix) = &unix {
                Box::new(unix.accept().await.unwrap().0) as Box<dyn Socket>
            } else {
                Box::new(tcp.accept().await.unwrap().0) as Box<dyn Socket>
            }
        };
        let mut first = accept().await;
        let original = request(&mut first).await;
        for (index, fragment) in fragments.iter().enumerate() {
            if index > 0 {
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
            if first.write_all(fragment).await.is_err() {
                break;
            }
        }
        let _ = first.shutdown().await;
        drop(first);
        if !retry {
            assert!(
                tokio::time::timeout(Duration::from_millis(100), accept())
                    .await
                    .is_err(),
                "{operation_owned} must not replay"
            );
            return;
        }
        let mut second = accept().await;
        let repeated = request(&mut second).await;
        assert_eq!(
            original, repeated,
            "recovery must replay identical bytes including full metadata"
        );
        let body = if operation_owned == "check" {
            json!({"schema":"powercontext.context-check.v1", "phase":"before_send", "decision":"allow",
                "reason_codes":[], "coverage":{"profile":"test", "complete":true},
                "policy_version":"test", "binding":"received-binding", "valid_until":"2999-01-01T00:00:00Z"})
        } else { json!({"record":"original", "journal_position":7}) }.to_string();
        second
            .write_all(
                format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                )
                .as_bytes(),
            )
            .await
            .unwrap();
        second.shutdown().await.unwrap();
        assert!(
            tokio::time::timeout(Duration::from_millis(100), accept())
                .await
                .is_err(),
            "at most one retry"
        );
    });
    let result = match (uds, operation) {
        (true, "resolve-scope") => {
            UdsGateClient::with_token(&socket_path, None)
                .discover(CoreDiscovery::ResolveScope("scope"))
                .await
        }
        (false, "resolve-scope") => {
            HttpGateClient::with_token(base, None)
                .discover(CoreDiscovery::ResolveScope("scope"))
                .await
        }
        (true, _) => invoke(&UdsGateClient::with_token(&socket_path, None), operation).await,
        (false, _) => invoke(&HttpGateClient::with_token(base, None), operation).await,
    };
    tokio::time::timeout(Duration::from_secs(3), server)
        .await
        .unwrap()
        .unwrap();
    if uds {
        std::fs::remove_file(socket_path).unwrap();
    }
    result
}

fn header_value(request: &[u8], name: &str) -> Option<String> {
    let text = String::from_utf8_lossy(request);
    let head = text.split("\r\n\r\n").next()?;
    head.lines().find_map(|line| {
        let (key, value) = line.split_once(':')?;
        key.eq_ignore_ascii_case(name)
            .then(|| value.trim().to_owned())
    })
}

async fn identity_discovery_scenario(
    uds: bool,
    status_line: &str,
    confirmation: Option<&str>,
    body: &str,
) -> Result<Value, GateError> {
    static NEXT_SOCKET: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
    let socket_id = NEXT_SOCKET.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let socket_path = std::env::temp_dir().join(format!(
        "pc-rpc-identity-{}-{socket_id}.sock",
        std::process::id()
    ));
    let _ = std::fs::remove_file(&socket_path);
    let unix = if uds {
        Some(tokio::net::UnixListener::bind(&socket_path).unwrap())
    } else {
        None
    };
    let tcp = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}", tcp.local_addr().unwrap());
    let identity = ExpectedGatewayIdentity {
        server_id: "synthetic-core".into(),
        principal: GatewayPrincipal {
            kind: "service".into(),
            id: "synthetic-service".into(),
        },
    };
    let encoded = STANDARD.encode(serde_json::to_vec(&identity).unwrap());
    let status_line = status_line.to_owned();
    let confirmation = confirmation.map(str::to_owned);
    let body = body.to_owned();
    let server = tokio::spawn(async move {
        let accept = || async {
            if let Some(unix) = &unix {
                Box::new(unix.accept().await.unwrap().0) as Box<dyn Socket>
            } else {
                Box::new(tcp.accept().await.unwrap().0) as Box<dyn Socket>
            }
        };
        let mut stream = accept().await;
        let request = request(&mut stream).await;
        assert_eq!(
            header_value(&request, "x-powercontext-expected-gateway-identity"),
            Some(encoded),
            "discovery request must carry the bound identity"
        );
        let mut response = format!(
            "HTTP/1.1 {status_line}\r\nContent-Length: {}\r\n",
            body.len()
        );
        if let Some(confirmation) = confirmation {
            response.push_str(&format!(
                "x-powercontext-gateway-identity-bound: {confirmation}\r\n"
            ));
        }
        response.push_str("Connection: close\r\n\r\n");
        response.push_str(&body);
        stream.write_all(response.as_bytes()).await.unwrap();
        stream.shutdown().await.unwrap();
    });
    let result = if uds {
        UdsGateClient::with_token(&socket_path, None)
            .bind_identity(identity)
            .discover(CoreDiscovery::ServerInfo)
            .await
    } else {
        HttpGateClient::with_token(base, None)
            .bind_identity(identity)
            .discover(CoreDiscovery::ServerInfo)
            .await
    };
    tokio::time::timeout(Duration::from_secs(3), server)
        .await
        .unwrap()
        .unwrap();
    if uds {
        std::fs::remove_file(socket_path).unwrap();
    }
    result
}

#[tokio::test]
async fn readonly_and_exact_capture_recover_from_response_loss_over_http_and_uds() {
    for uds in [false, true] {
        for operation in ["capabilities", "check", "capture"] {
            scenario(uds, operation, b"", true).await;
            scenario(
                uds,
                operation,
                b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{",
                true,
            )
            .await;
        }
    }
}

#[tokio::test]
async fn discovery_identity_binding_is_enforced_over_http_and_uds() {
    for uds in [false, true] {
        let result = identity_discovery_scenario(
            uds,
            "200 OK",
            Some("true"),
            r#"{"server_id":"synthetic-core"}"#,
        )
        .await;
        assert!(result.is_ok(), "{result:?}");

        let result =
            identity_discovery_scenario(uds, "200 OK", None, r#"{"server_id":"synthetic-core"}"#)
                .await;
        assert!(matches!(result, Err(GateError::Malformed(_))), "{result:?}");

        let result = identity_discovery_scenario(
            uds,
            "200 OK",
            Some("mismatch"),
            r#"{"server_id":"synthetic-core"}"#,
        )
        .await;
        assert!(matches!(result, Err(GateError::Malformed(_))), "{result:?}");

        let result = identity_discovery_scenario(uds, "403 Forbidden", Some("mismatch"), "").await;
        assert!(
            matches!(result, Err(GateError::GatewayIdentityMismatch)),
            "{result:?}"
        );

        let result = identity_discovery_scenario(uds, "403 Forbidden", None, "").await;
        assert!(
            matches!(result, Err(GateError::GateRejected(ref rejection)) if rejection.status == 403),
            "{result:?}"
        );
    }
}

#[tokio::test]
async fn prepare_handoff_rejections_and_malformed_json_are_never_replayed() {
    for uds in [false, true] {
        scenario(uds, "prepare", b"", false).await;
        scenario(uds, "capabilities", b"NOT HTTP\r\n\r\n", false).await;
        for operation in ["capabilities", "check", "capture", "prepare"] {
            for status in [401, 409, 422] {
                scenario(
                    uds,
                    operation,
                    format!("HTTP/1.1 {status} Rejected\r\nContent-Length: 100\r\n\r\n").as_bytes(),
                    false,
                )
                .await;
            }
            scenario(
                uds,
                operation,
                b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\nx",
                false,
            )
            .await;
        }
    }
}

#[tokio::test]
async fn incomplete_scope_resolution_rejection_is_not_replayed() {
    for uds in [false, true] {
        scenario(
            uds,
            "resolve-scope",
            b"HTTP/1.1 404 Not Found\r\nContent-Length: 100\r\n\r\n{",
            false,
        )
        .await;
    }
}

#[tokio::test]
async fn scope_resolution_distinguishes_a_complete_close_delimited_rejection() {
    for uds in [false, true] {
        let headers = b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n";
        for (code, missing) in [("scope_not_found", true), ("not_found", false)] {
            let body = json!({"error": {"code": code}}).to_string();
            let fragments: &[&[u8]] = &[headers, body.as_bytes()];
            let result = scenario_with_response(uds, "resolve-scope", fragments, false).await;
            if missing {
                assert!(
                    matches!(result, Err(GateError::GateRejected(ref rejection)) if rejection.status == 404),
                    "{result:?}"
                );
            } else {
                assert!(matches!(result, Err(GateError::Malformed(_))), "{result:?}");
            }
        }
    }
}

#[tokio::test]
async fn oversized_scope_resolution_rejection_is_not_accepted_or_replayed() {
    let body =
        json!({"error": {"code": "scope_not_found", "message": "x".repeat(64 * 1024)}}).to_string();
    let fixed = format!(
        "HTTP/1.1 404 Not Found\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    );
    let mut chunked = "HTTP/1.1 404 Not Found\r\nTransfer-Encoding: chunked\r\n\r\n".to_owned();
    for chunk in body.as_bytes().chunks(4096) {
        use std::fmt::Write as _;
        write!(
            &mut chunked,
            "{:x}\r\n{}\r\n",
            chunk.len(),
            std::str::from_utf8(chunk).unwrap()
        )
        .unwrap();
    }
    chunked.push_str("0\r\n\r\n");
    for uds in [false, true] {
        for response in [&fixed, &chunked] {
            scenario(uds, "resolve-scope", response.as_bytes(), false).await;
        }
    }
}

#[tokio::test]
async fn retry_waits_consume_original_deadline_and_cancellation_then_release_connections() {
    use pc_gateway_core::{LifecycleStopReason, RequestControl};
    for uds in [false, true] {
        for cancel in [false, true] {
            let path = std::env::temp_dir().join(format!(
                "pc-rpc-stop-{}-{uds}-{cancel}.sock",
                std::process::id()
            ));
            let _ = std::fs::remove_file(&path);
            let unix = if uds {
                Some(tokio::net::UnixListener::bind(&path).unwrap())
            } else {
                None
            };
            let tcp = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let base = format!("http://{}", tcp.local_addr().unwrap());
            let control = RequestControl::new(
                tokio::time::Instant::now() + Duration::from_millis(100),
                None,
            );
            let cancellation = control.cancellation();
            let server = tokio::spawn(async move {
                let accept = || async {
                    if let Some(unix) = &unix {
                        Box::new(unix.accept().await.unwrap().0) as Box<dyn Socket>
                    } else {
                        Box::new(tcp.accept().await.unwrap().0) as Box<dyn Socket>
                    }
                };
                let mut first = accept().await;
                request(&mut first).await;
                drop(first);
                let mut retry = accept().await;
                request(&mut retry).await;
                retry
                    .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 999999\r\n\r\n")
                    .await
                    .unwrap();
                if cancel {
                    cancellation.cancel();
                }
                while retry.write_all(b"x").await.is_ok() {
                    tokio::time::sleep(Duration::from_millis(5)).await;
                }
                let mut recovered = accept().await;
                request(&mut recovered).await;
                recovered
                    .write_all(
                        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}",
                    )
                    .await
                    .unwrap();
            });
            let began = tokio::time::Instant::now();
            let lifecycle = control.lifecycle();
            if uds {
                let client = UdsGateClient::with_token(&path, None);
                assert_eq!(
                    lifecycle.run(client.capabilities()).await.unwrap_err(),
                    if cancel {
                        LifecycleStopReason::RequestCancelled
                    } else {
                        LifecycleStopReason::DeadlineExceeded
                    }
                );
                assert_eq!(
                    tokio::time::timeout(Duration::from_secs(2), client.capabilities())
                        .await
                        .unwrap()
                        .unwrap(),
                    json!({})
                );
            } else {
                let client = HttpGateClient::with_token(base, None);
                assert_eq!(
                    lifecycle.run(client.capabilities()).await.unwrap_err(),
                    if cancel {
                        LifecycleStopReason::RequestCancelled
                    } else {
                        LifecycleStopReason::DeadlineExceeded
                    }
                );
                assert_eq!(
                    tokio::time::timeout(Duration::from_secs(2), client.capabilities())
                        .await
                        .unwrap()
                        .unwrap(),
                    json!({})
                );
            }
            assert!(began.elapsed() < Duration::from_secs(2));
            server.await.unwrap();
            if uds {
                std::fs::remove_file(path).unwrap();
            }
        }
    }
}

#[tokio::test]
async fn malformed_chunk_framing_is_never_replayed() {
    for uds in [false, true] {
        for framing in [&b"Z\r\n"[..], &b"1\r\nx!\n"[..]] {
            let mut response = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n".to_vec();
            response.extend_from_slice(framing);
            scenario(uds, "capabilities", &response, false).await;
        }
    }
}
