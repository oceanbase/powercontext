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

//! Optional content-scan checks against an explicitly selected enforcing Core.
//! Run explicitly with --ignored and PC_TEST_CORE_BASE supplied; controlled Core acceptance
//! is exercised separately by the managed real-Core recovery fixture.

use pc_gateway_core::{GateClient, HttpGateClient};
use pc_gateway_types::{CheckDecision, CheckPhase, ContextCheckRequest, ModelJsonPayload};
use std::collections::BTreeMap;

fn payload(body: &str) -> ModelJsonPayload {
    ModelJsonPayload::new(
        BTreeMap::from([("content-type".into(), "application/json".into())]),
        body.into(),
    )
}

async fn scope(base: &str, idempotency_key: &str) -> String {
    let response: serde_json::Value = reqwest::Client::new()
        .post(format!("{base}/v1/scopes"))
        .json(&serde_json::json!({
            "title": "Gateway content-scan acceptance",
            "summary": "disposable test scope",
            "idempotency_key": idempotency_key,
        }))
        .send()
        .await
        .expect("test Core reachable")
        .error_for_status()
        .expect("create scope")
        .json()
        .await
        .unwrap();
    response["scope_id"].as_str().expect("scope ID").to_owned()
}

#[tokio::test]
#[ignore = "requires an explicitly configured enforcing Core via PC_TEST_CORE_BASE"]
async fn live_input_and_output_scans_need_no_model_profile_or_prior_approval() {
    let base = std::env::var("PC_TEST_CORE_BASE").expect("explicit test Core URL");
    let scope_id = scope(&base, "live-gateway-content-scan").await;
    let client = HttpGateClient::new(&base);
    // Output can be inspected before any input scan: there is no cross-call authorization.
    let output = client.check(ContextCheckRequest::BeforeRelease {
        scope_id: scope_id.clone(), protocol: "openai-chat".into(),
        payload: payload(r#"{"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}"#),
        upstream_payload: None, completion: "complete".into(),
    }).await.expect("output content scan");
    assert_eq!(output.phase, CheckPhase::BeforeRelease);
    assert_eq!(
        output.decision,
        CheckDecision::Allow,
        "{:?}",
        output.reason_codes
    );
    assert!(output.coverage.complete);
    let input = client.check(ContextCheckRequest::BeforeSend {
        scope_id, protocol: "openai-chat".into(),
        payload: payload(r#"{"model":"gateway-configured-model","messages":[{"role":"user","content":"hello"}]}"#),
    }).await.expect("input content scan");
    assert_eq!(
        input.decision,
        CheckDecision::Allow,
        "{:?}",
        input.reason_codes
    );
    assert!(input.coverage.complete);
}

#[tokio::test]
#[ignore = "requires an explicitly configured enforcing Core via PC_TEST_CORE_BASE"]
async fn live_missing_protocol_is_rejected() {
    let base = std::env::var("PC_TEST_CORE_BASE").expect("explicit test Core URL");
    let scope_id = scope(&base, "live-gateway-missing-protocol").await;
    let response = reqwest::Client::new()
        .post(format!("{base}/v1/context/check"))
        .json(
            &serde_json::json!({"phase":"before_send","scope_id":scope_id,"payload":payload("{}")}),
        )
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 422);
}
