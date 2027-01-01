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

// Adapted for independent Gateway routes from experimental commit b81c01f4f.

// The subscription endpoint is pinned. Exercise the production renderer, Executor and transport
// with synthetic upstream headers instead of sending a subscription credential to a test peer.
use super::*;
use axum::{routing::post, Router};
use futures_util::{SinkExt, StreamExt};
use pc_gateway_core::{DegradePolicy, Executor, HttpGateClient};
use pc_gateway_evidence::{BufferedEvidenceSink, EvidenceEvent};
use pc_gateway_protocol::{GatewayRenderer, SseFramer, SubscriptionProtocol, SubscriptionRenderer};
use pc_gateway_transport::{LiveOutput, ReqwestTransport};
use std::{num::NonZeroU32, sync::Mutex, time::Duration};
use tokio::net::TcpListener;
use tokio_tungstenite::{
    accept_hdr_async,
    tungstenite::{
        handshake::server::{Callback, ErrorResponse, Request as Upgrade, Response as Switching},
        Message,
    },
};

#[derive(Default)]
struct Core {
    queries: Mutex<Vec<String>>,
    checks: std::sync::atomic::AtomicUsize,
    captures: Mutex<Vec<Value>>,
}

async fn prepare(State(core): State<Arc<Core>>, Json(request): Json<Value>) -> Json<Value> {
    let mut queries = core.queries.lock().unwrap();
    queries.push(request["query"].as_str().unwrap().to_owned());
    assert_ne!(request["include_reuse"], true);
    let content = "Prepared memory";
    Json(json!({
        "schema":"powercontext.prepared-context.v1","status":"ready",
        "content":content,"content_bytes":content.len()
    }))
}

async fn check(State(core): State<Arc<Core>>) -> StatusCode {
    core.checks
        .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    StatusCode::BAD_REQUEST
}

async fn capture(State(core): State<Arc<Core>>, Json(body): Json<Value>) -> Json<Value> {
    core.captures.lock().unwrap().push(body);
    Json(json!({}))
}

struct RouteHandshake;

impl Callback for RouteHandshake {
    fn on_request(self, req: &Upgrade, mut res: Switching) -> Result<Switching, ErrorResponse> {
        assert_eq!(req.headers()["session-id"], "session-a");
        res.headers_mut()
            .insert("x-codex-turn-state", "route-a".parse().unwrap());
        Ok(res)
    }
}

async fn serve_provider(listener: TcpListener, replies: Vec<Value>) -> Vec<String> {
    let (tcp, _) = listener.accept().await.unwrap();
    let mut ws = accept_hdr_async(tcp, RouteHandshake).await.unwrap();
    let mut frames = Vec::new();
    for reply in replies {
        loop {
            let frame = ws.next().await.unwrap().unwrap();
            if frame.is_ping() {
                ws.flush().await.unwrap();
                continue;
            }
            frames.push(frame.to_text().unwrap().to_owned());
            break;
        }
        for event in [
            json!({"type":"response.output_item.done","output_index":0,"item":reply["output"][0]}),
            json!({"type":"response.completed","response":reply}),
        ] {
            ws.send(Message::text(event.to_string())).await.unwrap();
        }
    }
    frames
}

fn managed_call(target: &str, turn: &str, input: Value, output: LiveOutput) -> ManagedCall {
    let body = json!({
        "model":"test-model","input":input,"stream":true,"prompt_cache_key":"session-a",
        "client_metadata":{"thread_id":"thread-a","turn_id":turn,"x-codex-turn-state":"untrusted"}
    })
    .to_string();
    let (mut request, stream, metadata) = parse_request(
        body.as_bytes(),
        Format::Responses,
        Some("fixed steering"),
        true,
    )
    .unwrap();
    request.stream = stream;
    let mut headers = codex_task_headers(&HeaderMap::new(), metadata.as_ref());
    headers.extend([
        ("authorization".into(), "Bearer synthetic".into()),
        ("chatgpt-account-id".into(), "test-account".into()),
        ("session-id".into(), "session-a".into()),
    ]);
    ManagedCall {
        live: Some(output),
        epoch: None,
        target_protocol: "openai-responses".into(),
        target_url: target.into(),
        credential_target: Some(target.into()),
        scope_id: "test".into(),
        target_profile: "test".into(),
        request,
        headers,
        degrade_policy: DegradePolicy::Pause,
        inject_context: true,
        include_code: false,
        capture_prefix: true,
        conversation_id: Some("codex-thread:thread-a".into()),
        sediment: true,
        internal: false,
        prepared_contexts: vec![],
    }
}

#[tokio::test]
async fn codex_websocket_preserves_the_full_recall_prefix_capture_and_usage() {
    let core = Arc::new(Core::default());
    let router = Router::new()
        .route("/v1/context/prepare", post(prepare))
        .route("/v1/context/check", post(check))
        .route("/v1/sources/content/batch", post(capture))
        .with_state(core.clone());
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
    let provider = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let target = format!(
        "http://{}/backend-api/codex/responses",
        provider.local_addr().unwrap()
    );

    let user = json!({"type":"message","role":"user","status":"completed","content":[{"type":"input_text","text":"Find the beacon"},{"type":"input_image","image_url":"data:image/png;base64,AAAA"}]});
    let call = json!({"type":"function_call","call_id":"c1","name":"read","arguments":"{}"});
    let result = json!({"type":"function_call_output","call_id":"c1","output":"Beacon seven"});
    let answer = json!({"type":"message","role":"assistant","content":[{"type":"output_text","text":"Found it."}]});
    let follow_up = json!({"type":"message","role":"user","content":"Which beacon?"});
    let final_answer = json!({"type":"message","role":"assistant","content":[{"type":"output_text","text":"Seven."}]});
    // The CLI drops the provider's output ID and completion status on its next request.
    let mut provider_call = call.clone();
    provider_call["id"] = json!("fc1");
    provider_call["status"] = json!("completed");
    provider_call["metadata"] = json!({"turn_id":"turn-a"});
    let replies: Vec<_> = [&provider_call, &answer, &final_answer].into_iter().enumerate().map(|(i, item)| {
        json!({"id":format!("r{i}"),"status":"completed","object":"response","model":"test-model",
            "output":[item],"usage":{"input_tokens":5000+i, "output_tokens":33+i,
            "input_tokens_details":{"cached_tokens":1024*i}}})
    }).collect();
    let upstream = tokio::spawn(serve_provider(provider, replies.clone()));

    let executor = Executor::new(
        HttpGateClient::with_token(base, None),
        ReqwestTransport::new(Duration::from_secs(3))
            .with_proxy(None)
            .with_subscription_responses_sse(true)
            .with_independent(true)
            .with_codex_websocket(true),
        NonZeroU32::new(1).unwrap(),
    )
    .with_core_enforcement(false)
    .with_independent(true);
    let renderer = SubscriptionRenderer {
        inner: GatewayRenderer::Responses(Default::default()),
        subscription: Some(SubscriptionProtocol::Codex),
    };
    let evidence = Arc::new(BufferedEvidenceSink::new());
    let telemetry = Arc::new(crate::telemetry::Telemetry::new(
        evidence.clone(),
        None,
        None,
    ));

    for (i, input) in [
        json!([user]),
        json!([user, call, result]),
        json!([user, call, result, answer, follow_up]),
    ]
    .into_iter()
    .enumerate()
    {
        let (output, mut live) = LiveOutput::channel();
        let managed = managed_call(&target, "turn-a", input, output);
        let control =
            RequestControl::new(tokio::time::Instant::now() + Duration::from_secs(5), None);
        let meter = telemetry.call(
            evidence.clone(),
            &HeaderMap::new(),
            pc_gateway_evidence::ClientRoute::Responses,
            control.observation().call_id(),
        );
        let outcome = executor
            .run(control, managed, &renderer, meter.as_ref())
            .await;
        let ManagedOutcome::Released {
            status: 200, body, ..
        } = outcome
        else {
            panic!("turn {i} was not released: {outcome:?}");
        };
        assert_eq!(serde_json::from_slice::<Value>(&body).unwrap(), replies[i]);
        let mut framer = SseFramer::default();
        while let Some(chunk) = live.next().await {
            framer.push(&chunk);
        }
        assert!(live.complete());
        let events: Vec<Value> = framer
            .take_events()
            .iter()
            .map(|e| serde_json::from_slice(&e.data).unwrap())
            .collect();
        assert_eq!(events[0]["item"], replies[i]["output"][0]);
        assert_eq!(events.last().unwrap()["response"], replies[i]);
        executor.drain_captures().await;
        assert_eq!(core.captures.lock().unwrap().len(), i);
    }
    let uploads = upstream.await.unwrap();
    let frames: Vec<Value> = uploads
        .iter()
        .map(|s| serde_json::from_str(s).unwrap())
        .collect();
    server.abort();
    assert_eq!(core.checks.load(std::sync::atomic::Ordering::Relaxed), 0);
    assert_eq!(
        *core.queries.lock().unwrap(),
        ["Find the beacon", "Which beacon?"]
    );
    for frame in &frames {
        assert_eq!(frame["type"], "response.create");
        assert_eq!(frame["client_metadata"]["x-codex-turn-state"], "route-a");
        assert!(!frame.to_string().contains("untrusted"));
    }
    assert!(frames[0].get("previous_response_id").is_none());
    assert_eq!(frames[0]["input"][0]["role"], "developer");
    assert_eq!(frames[0].to_string().matches("fixed steering").count(), 1);
    let mut injected = user.clone();
    injected["content"][0]["text"] = json!("Find the beacon\n\nPrepared memory");
    assert_eq!(frames[0]["input"][1], injected);
    assert_eq!(frames[1]["previous_response_id"], "r0");
    assert_eq!(frames[1]["input"], json!([result]));
    // Keep the same socket and task. The client replayed its original history without
    // the first turn's recall, so this new question must upload the entire input.
    assert!(frames[2].get("previous_response_id").is_none());
    let fallback = frames[2]["input"].as_array().unwrap();
    assert_eq!(fallback.len(), 6);
    assert_eq!(fallback[0], frames[0]["input"][0]);
    assert_eq!(fallback[1], user);
    assert_eq!(fallback[2], call);
    assert_eq!(fallback[3], result);
    assert_eq!(fallback[4], answer);
    assert_eq!(fallback[5]["content"], "Which beacon?\n\nPrepared memory");
    let captured = core.captures.lock().unwrap();
    let source = &captured[0]["sources"][0];
    let content = source["content"].as_str().unwrap();
    assert!(content.contains("Find the beacon") && content.contains("Found it."));
    assert!(content.contains("Beacon seven"));
    assert!(!content.contains("fixed steering"));
    assert!(!content.contains("Prepared memory"));
    let metadata = &source["metadata"];
    assert_eq!(metadata["prefix_input_tokens"], 5001);
    assert_eq!(metadata["prefix_output_tokens"], 34);
    let prefix = executor
        .prefix(metadata["prefix_handle"].as_str().unwrap(), "test")
        .unwrap();
    // Extraction receives the complete logical prefix, never a socket-local reference.
    let full: Value = serde_json::from_slice(&prefix.request_body).unwrap();
    assert!(full.get("previous_response_id").is_none());
    assert_eq!(
        &full["input"].as_array().unwrap()[..2],
        frames[0]["input"].as_array().unwrap()
    );
    assert_eq!(full["input"][2], call);
    assert_eq!(full["input"][3], result);
    let PrefixOutput::Responses(items) = &prefix.response_output else {
        panic!("expected the Responses prefix");
    };
    assert_eq!(items, &[answer]);
    let calls = evidence.calls();
    assert_eq!(calls.len(), 3);
    let attempts: Vec<_> = evidence
        .events()
        .into_iter()
        .filter_map(|e| match e {
            EvidenceEvent::Attempt(a) => Some(a),
            _ => None,
        })
        .collect();
    assert_eq!(attempts.len(), 3);
    let mut socket_tag = None;
    for (i, (call, attempt)) in calls.iter().zip(attempts).enumerate() {
        let encoded = serde_json::to_value(&attempt).unwrap();
        let trace = &encoded["transport"];
        assert_eq!(trace["protocol"], "websocket");
        assert_eq!(trace["stage"], "complete");
        assert_eq!(trace["reused"], i != 0);
        assert_eq!(trace["incremental"], i == 1);
        assert_eq!(trace["upgrade_attempts"], u64::from(i == 0));
        assert!(trace.get("failure").is_none());
        let tag = trace["socket_tag"].as_u64().unwrap();
        assert_eq!(*socket_tag.get_or_insert(tag), tag);
        assert!(
            trace["write_completed_ms"].as_u64().unwrap()
                <= trace["first_event_ms"].as_u64().unwrap()
        );
        assert_eq!(attempt.http_status, None);
        assert_eq!(attempt.request_body_bytes, Some(uploads[i].len() as u64));
        assert_eq!(call.usage, attempt.usage);
        assert_eq!(call.usage.input.tokens, Some(5000 + i as u64));
        assert_eq!(call.usage.output.tokens, Some(33 + i as u64));
        assert_eq!(call.usage.cache_read.tokens, Some(1024 * i as u64));
    }
}
