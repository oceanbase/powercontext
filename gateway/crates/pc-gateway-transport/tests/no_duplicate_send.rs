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

//! 回归测试（PR #2307 review P1-1）：
//! 对端读完整 POST body 后关闭连接 —— reqwest 报 is_request() 类错误。
//! 断言：body 只被上游收到一次（绝不重复计费发送），
//! 且结果归为 Indeterminate 而非可重试的 NotSent。

use pc_gateway_transport::{
    AdmittedSend, NotSentReason, ReqwestTransport, SendIndeterminateReason, SendOutcome, Transport,
};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use tokio::io::AsyncReadExt;
use tokio::net::TcpListener;

#[tokio::test]
async fn closing_during_tls_handshake_is_distinct_from_refusing_tcp() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let transport = ReqwestTransport::new(std::time::Duration::from_secs(5)).with_proxy(None);
    let send = AdmittedSend {
        live: None,
        binding: String::new(),
        payload: "{}".into(),
        target_url: format!("https://{addr}/v1/chat/completions"),
        headers: vec![],
        stream: false,
    };
    let peer = async move {
        let (mut socket, _) = listener.accept().await.unwrap();
        let mut header = [0; 5];
        socket.read_exact(&mut header).await.unwrap();
        assert_eq!(header[0], 22); // TLS handshake record
        let mut hello = vec![0; u16::from_be_bytes([header[3], header[4]]) as usize];
        socket.read_exact(&mut hello).await.unwrap();
        assert_eq!(hello[0], 1); // ClientHello
    };
    let (closed, ()) = tokio::join!(transport.send(send.clone()), peer);
    assert!(
        matches!(closed, SendOutcome::NotSent(NotSentReason::TlsHandshake)),
        "{closed:?}"
    );

    // The listener is now gone. A positive TCP refusal must stay retryable.
    let refused = transport.send(send).await;
    assert!(
        matches!(refused, SendOutcome::NotSent(NotSentReason::ConnectRefused)),
        "{refused:?}"
    );
}

#[tokio::test]
async fn upstream_closing_after_full_body_is_indeterminate_and_not_resent() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let bodies = Arc::new(AtomicUsize::new(0));
    let connections = Arc::new(AtomicUsize::new(0));

    let b = bodies.clone();
    let c = connections.clone();
    tokio::spawn(async move {
        // 接受至多 2 条连接：若网关错误地重试，第二条也会收到 body。
        for _ in 0..2 {
            let (mut sock, _) = match listener.accept().await {
                Ok(x) => x,
                Err(_) => return,
            };
            c.fetch_add(1, Ordering::SeqCst);
            let mut buf = Vec::new();
            let mut chunk = [0u8; 4096];
            // 读到完整请求（头 + Content-Length 声明的 body）
            loop {
                let n = sock.read(&mut chunk).await.unwrap_or(0);
                if n == 0 {
                    break;
                }
                buf.extend_from_slice(&chunk[..n]);
                if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                    let head = String::from_utf8_lossy(&buf[..pos]).to_ascii_lowercase();
                    let len: usize = head
                        .lines()
                        .find_map(|l| l.strip_prefix("content-length: "))
                        .and_then(|v| v.trim().parse().ok())
                        .unwrap_or(0);
                    if buf.len() >= pos + 4 + len {
                        break;
                    }
                }
            }
            // 完整收到一条带 body 的 POST → 计数
            if buf.starts_with(b"POST") {
                b.fetch_add(1, Ordering::SeqCst);
            }
            // 读完即关闭，不回任何响应（review 描述的复现场景）
            drop(sock);
        }
    });

    let transport = ReqwestTransport::default();
    let send = AdmittedSend {
        live: None,
        binding: "b".into(),
        payload: bytes::Bytes::from_static(br#"{"model":"m","messages":[]}"#),
        target_url: format!("http://127.0.0.1:{port}/v1/chat/completions"),
        headers: vec![],
        stream: false,
    };

    let outcome = transport.send(send).await;
    assert!(matches!(
        outcome,
        SendOutcome::Indeterminate(SendIndeterminateReason::LostAfterHandoff)
    ));

    tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    assert_eq!(
        bodies.load(Ordering::SeqCst),
        1,
        "上游必须只收到一次 body（修复前是 2 次，重复计费）"
    );
}
