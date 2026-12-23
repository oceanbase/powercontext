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

use pc_gateway_protocol::{
    CanonicalMessage, CanonicalRequest, OpenAiChatRenderer, OutputLimits, Role, WireRenderer,
};

fn request() -> CanonicalRequest {
    CanonicalRequest {
        model: "m".into(),
        messages: vec![CanonicalMessage {
            role: Role::User,
            content: vec![serde_json::json!("hi")],
            content_null: false,
            tool_calls: None,
            extra_fields: Default::default(),
            tool_call_id: None,
        }],
        tools: vec![],
        instructions: None,
        native_cache_fields: None,
        output_limits: OutputLimits {
            max_output_tokens: Some(16),
        },
        stream: false,
        response_format: None,
        tool_choice: None,
        store: None,
        previous_response_id: None,
        conversation: None,
        passthrough_fields: None,
        token_limit_field: None,
    }
}

#[test]
fn renders_deterministic_base_body() {
    let p = OpenAiChatRenderer.render(&request(), None).unwrap();
    let v: serde_json::Value = serde_json::from_slice(&p.bytes).unwrap();
    assert_eq!(v["model"], "m");
    assert_eq!(v["stream"], false);
    assert_eq!(v["max_tokens"], 16);
    // 缓存前缀保真：不注入请求 ID/时间戳类字段。
    assert!(v.get("request_id").is_none());
    assert!(v.get("timestamp").is_none());
}

#[test]
fn merges_only_approved_cache_plan_fields() {
    let plan = serde_json::json!({"cache_control": {"type": "ephemeral"}});
    let p = OpenAiChatRenderer.render(&request(), Some(&plan)).unwrap();
    let v: serde_json::Value = serde_json::from_slice(&p.bytes).unwrap();
    assert_eq!(v["cache_control"]["type"], "ephemeral");
    assert_eq!(v["model"], "m", "基础字段不被计划覆盖");
}

#[test]
fn non_object_plan_rejected() {
    let plan = serde_json::json!(["not", "an", "object"]);
    let err = OpenAiChatRenderer
        .render(&request(), Some(&plan))
        .unwrap_err();
    assert!(matches!(
        err,
        pc_gateway_protocol::RenderError::InvalidRenderPlan { .. }
    ));
}

#[test]
fn stream_flag_reaches_wire_format() {
    let mut req = request();
    req.stream = true;
    let p = OpenAiChatRenderer.render(&req, None).unwrap();
    let v: serde_json::Value = serde_json::from_slice(&p.bytes).unwrap();
    assert_eq!(v["stream"], true, "stream 标志必须原样到达线格式");
}

#[test]
fn tool_call_metadata_round_trip_preserved() {
    // PR #2307 review P2：assistant 的 tool_calls 与 tool 消息的 tool_call_id
    // 必须原样到达线格式，content:null 必须保持 null（不得变空数组）。
    let req = CanonicalRequest {
        model: "m".into(),
        messages: vec![
            CanonicalMessage {
                role: Role::User,
                content: vec![serde_json::json!("天气如何？")],
                content_null: false,
                tool_calls: None,
                extra_fields: Default::default(),
                tool_call_id: None,
            },
            CanonicalMessage {
                role: Role::Assistant,
                content: vec![], // 原始 content: null
                content_null: true,
                tool_calls: Some(vec![serde_json::json!({
                    "id": "call_1", "type": "function",
                    "function": {"name": "get_weather", "arguments": "{\"city\":\"北京\"}"}
                })]),
                extra_fields: Default::default(),
                tool_call_id: None,
            },
            CanonicalMessage {
                role: Role::Tool,
                content: vec![serde_json::json!("sunny")],
                content_null: false,
                tool_calls: None,
                extra_fields: Default::default(),
                tool_call_id: Some("call_1".into()),
            },
        ],
        tools: vec![],
        instructions: None,
        native_cache_fields: None,
        output_limits: OutputLimits {
            max_output_tokens: Some(16),
        },
        stream: false,
        response_format: None,
        tool_choice: None,
        store: None,
        previous_response_id: None,
        conversation: None,
        passthrough_fields: None,
        token_limit_field: None,
    };
    let p = OpenAiChatRenderer.render(&req, None).unwrap();
    let v: serde_json::Value = serde_json::from_slice(&p.bytes).unwrap();
    let msgs = v["messages"].as_array().unwrap();

    assert_eq!(msgs.len(), 3);
    // assistant：content 为 null + tool_calls 完整
    assert!(
        msgs[1]["content"].is_null(),
        "content:null 必须保持 null，实际: {}",
        msgs[1]["content"]
    );
    let tc = msgs[1]["tool_calls"].as_array().unwrap();
    assert_eq!(tc[0]["id"], "call_1");
    assert_eq!(tc[0]["function"]["name"], "get_weather");
    // tool：配对 id 保留
    assert_eq!(msgs[2]["tool_call_id"], "call_1");
    assert_eq!(msgs[2]["content"], "sunny");
    // 普通消息不受影响
    assert_eq!(msgs[0]["content"], "天气如何？");
}

#[test]
fn omitted_token_limit_not_emitted() {
    // P2 review：客户端没传 max_tokens → 字段不出现在线格式（不截断到 1024）。
    let req = CanonicalRequest {
        model: "m".into(),
        messages: vec![CanonicalMessage {
            role: Role::User,
            content: vec![serde_json::json!("hi")],
            content_null: false,
            tool_calls: None,
            extra_fields: Default::default(),
            tool_call_id: None,
        }],
        tools: vec![],
        instructions: None,
        native_cache_fields: None,
        output_limits: OutputLimits {
            max_output_tokens: None,
        },
        stream: false,
        response_format: None,
        tool_choice: None,
        store: None,
        previous_response_id: None,
        conversation: None,
        passthrough_fields: None,
        token_limit_field: None,
    };
    let p = OpenAiChatRenderer.render(&req, None).unwrap();
    let v: serde_json::Value = serde_json::from_slice(&p.bytes).unwrap();
    assert!(
        v.get("max_tokens").is_none(),
        "未传 max_tokens 时不得出现在 wire body"
    );
}

#[test]
fn explicit_token_limit_still_emitted() {
    let req = CanonicalRequest {
        model: "m".into(),
        messages: vec![CanonicalMessage {
            role: Role::User,
            content: vec![serde_json::json!("hi")],
            content_null: false,
            tool_calls: None,
            extra_fields: Default::default(),
            tool_call_id: None,
        }],
        tools: vec![],
        instructions: None,
        native_cache_fields: None,
        output_limits: OutputLimits {
            max_output_tokens: Some(64),
        },
        stream: false,
        response_format: None,
        tool_choice: None,
        store: None,
        previous_response_id: None,
        conversation: None,
        passthrough_fields: None,
        token_limit_field: None,
    };
    let p = OpenAiChatRenderer.render(&req, None).unwrap();
    let v: serde_json::Value = serde_json::from_slice(&p.bytes).unwrap();
    assert_eq!(v["max_tokens"], 64, "显式传的 64 必须到达 wire body");
}

#[test]
fn max_completion_tokens_field_name_preserved() {
    // P2 review：客户端发 max_completion_tokens:16 → 线格式必须输出
    // "max_completion_tokens"（不是 "max_tokens"）—— o-series 只认前者。
    let req = CanonicalRequest {
        model: "o3".into(),
        messages: vec![CanonicalMessage {
            role: Role::User,
            content: vec![serde_json::json!("hi")],
            content_null: false,
            tool_calls: None,
            extra_fields: Default::default(),
            tool_call_id: None,
        }],
        tools: vec![],
        instructions: None,
        native_cache_fields: None,
        output_limits: OutputLimits {
            max_output_tokens: Some(16),
        },
        stream: false,
        response_format: None,
        tool_choice: None,
        store: None,
        previous_response_id: None,
        conversation: None,
        passthrough_fields: None,
        token_limit_field: Some("max_completion_tokens".into()),
    };
    let p = OpenAiChatRenderer.render(&req, None).unwrap();
    let v: serde_json::Value = serde_json::from_slice(&p.bytes).unwrap();
    assert_eq!(
        v["max_completion_tokens"], 16,
        "必须输出 max_completion_tokens"
    );
    assert!(
        v.get("max_tokens").is_none(),
        "不得出现 max_tokens（o-series 不认）"
    );
}

#[test]
fn max_tokens_field_name_preserved() {
    // 客户端发 max_tokens:32 → 线格式输出 "max_tokens"（不是 max_completion_tokens）。
    let req = CanonicalRequest {
        model: "m".into(),
        messages: vec![CanonicalMessage {
            role: Role::User,
            content: vec![serde_json::json!("hi")],
            content_null: false,
            tool_calls: None,
            extra_fields: Default::default(),
            tool_call_id: None,
        }],
        tools: vec![],
        instructions: None,
        native_cache_fields: None,
        output_limits: OutputLimits {
            max_output_tokens: Some(32),
        },
        stream: false,
        response_format: None,
        tool_choice: None,
        store: None,
        previous_response_id: None,
        conversation: None,
        passthrough_fields: None,
        token_limit_field: Some("max_tokens".into()),
    };
    let p = OpenAiChatRenderer.render(&req, None).unwrap();
    let v: serde_json::Value = serde_json::from_slice(&p.bytes).unwrap();
    assert_eq!(v["max_tokens"], 32, "必须输出 max_tokens");
    assert!(v.get("max_completion_tokens").is_none());
}

#[test]
fn complex_history_wire_bytes_are_stable() {
    let mut extra_fields = serde_json::Map::new();
    extra_fields.insert("name".into(), serde_json::json!("operator"));
    extra_fields.insert("metadata".into(), serde_json::json!({"source": "client"}));
    let mut passthrough_fields = serde_json::Map::new();
    passthrough_fields.insert("reasoning".into(), serde_json::json!({"effort": "low"}));

    let request = CanonicalRequest {
        model: "gpt-test".into(),
        messages: vec![
            CanonicalMessage {
                role: Role::User,
                content: vec![serde_json::json!("first")],
                content_null: false,
                tool_calls: None,
                extra_fields,
                tool_call_id: None,
            },
            CanonicalMessage {
                role: Role::Assistant,
                content: Vec::new(),
                content_null: true,
                tool_calls: Some(vec![serde_json::json!({
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"}
                })]),
                extra_fields: Default::default(),
                tool_call_id: None,
            },
            CanonicalMessage {
                role: Role::Tool,
                content: vec![serde_json::json!("result")],
                content_null: false,
                tool_calls: None,
                extra_fields: Default::default(),
                tool_call_id: Some("call-1".into()),
            },
            // The final typed part models an injected context block at a stable
            // client-owned history location.
            CanonicalMessage {
                role: Role::User,
                content: vec![serde_json::json!({
                    "type": "text",
                    "text": "[context]"
                })],
                content_null: false,
                tool_calls: None,
                extra_fields: Default::default(),
                tool_call_id: None,
            },
        ],
        tools: vec![serde_json::json!({
            "type": "function",
            "function": {"name": "lookup", "parameters": {"type": "object"}}
        })],
        instructions: None,
        native_cache_fields: Some(serde_json::json!({"prompt_cache_key": "native"})),
        output_limits: OutputLimits {
            max_output_tokens: Some(32),
        },
        stream: true,
        response_format: Some(serde_json::json!({"type": "json_object"})),
        tool_choice: Some(serde_json::json!({"type": "function", "function": {"name": "lookup"}})),
        store: Some(true),
        previous_response_id: Some("resp-1".into()),
        conversation: None,
        passthrough_fields: Some(passthrough_fields),
        token_limit_field: Some("max_completion_tokens".into()),
    };
    let plan = serde_json::json!({"cache_control": {"type": "ephemeral"}});
    let payload = OpenAiChatRenderer.render(&request, Some(&plan)).unwrap();
    let expected = serde_json::json!({
        "cache_control": {"type": "ephemeral"},
        "max_completion_tokens": 32,
        "messages": [
            {
                "content": "first",
                "metadata": {"source": "client"},
                "name": "operator",
                "role": "user"
            },
            {
                "content": null,
                "role": "assistant",
                "tool_calls": [{
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"}
                }]
            },
            {"content": "result", "role": "tool", "tool_call_id": "call-1"},
            {"content": [{"type": "text", "text": "[context]"}], "role": "user"}
        ],
        "model": "gpt-test",
        "previous_response_id": "resp-1",
        "prompt_cache_key": "native",
        "reasoning": {"effort": "low"},
        "response_format": {"type": "json_object"},
        "store": true,
        "stream": true,
        "tool_choice": {"type": "function", "function": {"name": "lookup"}},
        "tools": [{
            "type": "function",
            "function": {"name": "lookup", "parameters": {"type": "object"}}
        }]
    });
    assert_eq!(
        payload.bytes.as_ref(),
        serde_json::to_vec(&expected).unwrap().as_slice(),
        "the optimized renderer must preserve the exact Chat wire bytes"
    );
}
