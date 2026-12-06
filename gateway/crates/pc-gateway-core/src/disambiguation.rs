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

use pc_gateway_protocol::{CanonicalMessage, CanonicalRequest, Role, RESPONSES_LIST_KEY};
use serde::Deserialize;
use serde_json::{json, Value};

const AUXILIARY_MAX_OUTPUT_TOKENS: u32 = 512;

const INSTRUCTION: &str = concat!(
    "You are a memory recall assistant. Read the conversation above to understand the latest user request. ",
    "Your job is to decide whether to retrieve persistent memory and, if needed, produce a search query.\n\n",
    "1. Decide whether recall is needed.\n",
    "Recall when the current task needs specific information from past interactions, such as a decision, fact, or preference, ",
    "and the conversation does not already provide it. The agent can check current facts like file locations or command results directly. ",
    r#"If recall is unnecessary, return {"recall":false,"query":null}."#,
    "\n\n",
    "2. If recall is needed, check whether the latest user message can work as a standalone search query for the information needed. ",
    "If it can, use it as written. Otherwise, use the earlier conversation to resolve references and write one self-contained query about the current task. ",
    "Keep the user's meaning, preserve who said or observed each fact, and omit unrelated details from earlier tasks. ",
    "Avoid guessing the missing information or the participants in a prior agreement.\n\n",
    r#"Return only a JSON object, either {"recall":true,"query":"search query"} or {"recall":false,"query":null}."#,
);

pub(crate) enum RecallDecision {
    Search(String),
    Skip,
}

pub(crate) fn references_provider_history(request: &CanonicalRequest, list_key: &str) -> bool {
    if request.previous_response_id.is_some() || request.conversation.is_some() {
        return true;
    }
    list_key == RESPONSES_LIST_KEY
        && request.messages.iter().any(|message| {
            // Ingress preserves native Responses items as single Tool content objects.
            if message.role != Role::Tool {
                return false;
            }
            let [Value::Object(item)] = message.content.as_slice() else {
                return false;
            };
            if !item.get("id").is_some_and(Value::is_string) {
                return false;
            }
            match item.get("type") {
                Some(Value::String(kind)) => kind == "item_reference",
                // The discriminator is optional and nullable; full messages can also have IDs.
                None | Some(Value::Null) => {
                    item.keys().all(|key| matches!(key.as_str(), "id" | "type"))
                }
                _ => false,
            }
        })
}

pub(crate) fn auxiliary_request(request: &CanonicalRequest, list_key: &str) -> CanonicalRequest {
    let mut request = request.clone();
    request.messages.push(CanonicalMessage {
        role: Role::User,
        content: vec![json!(INSTRUCTION)],
        content_null: false,
        tool_calls: None,
        tool_call_id: None,
        extra_fields: Default::default(),
    });
    request.stream = false;
    // Chat can request a JSON object while the gateway still validates the decision.
    request.response_format = (list_key == "messages").then(|| json!({"type": "json_object"}));
    // Raising a caller's limit can make Core withhold an otherwise admissible request.
    request.output_limits.max_output_tokens = Some(
        request
            .output_limits
            .max_output_tokens
            .unwrap_or(AUXILIARY_MAX_OUTPUT_TOKENS)
            .min(AUXILIARY_MAX_OUTPUT_TOKENS),
    );
    if list_key == "messages" && request.token_limit_field.is_none() {
        request.token_limit_field = Some("max_completion_tokens".into());
    }
    if list_key == "input" {
        request.store = Some(false);
    }
    if !request.tools.is_empty() || request.tool_choice.is_some() {
        request.tool_choice = Some(json!("none"));
    }
    if let Some(fields) = request.passthrough_fields.as_mut() {
        for field in [
            "n",
            "stop",
            "stream_options",
            "background",
            "parallel_tool_calls",
        ] {
            fields.remove(field);
        }
        if fields.contains_key("functions") {
            fields.insert("function_call".into(), json!("none"));
        } else {
            fields.remove("function_call");
        }
        if let Some(store) = fields.get_mut("store") {
            *store = json!(false);
        }
    }
    request
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DecisionOutput {
    recall: bool,
    query: Value,
}

pub(crate) fn parse_decision(body: &[u8], list_key: &str) -> Option<RecallDecision> {
    let response: Value = serde_json::from_slice(body).ok()?;
    let text = if list_key == "messages" {
        let [choice] = response.get("choices")?.as_array()?.as_slice() else {
            return None;
        };
        let message = choice.get("message")?;
        if choice["finish_reason"] != "stop"
            || message["role"] != "assistant"
            || !message["refusal"].is_null()
            || !message["function_call"].is_null()
            || !(message["tool_calls"].is_null()
                || message["tool_calls"].as_array().is_some_and(Vec::is_empty))
        {
            return None;
        }
        message.get("content")?.as_str()?.to_owned()
    } else {
        if response["status"] != "completed" {
            return None;
        }
        let mut messages = response
            .get("output")?
            .as_array()?
            .iter()
            .filter(|item| item["type"] != "reasoning");
        let item = messages.next()?;
        if messages.next().is_some()
            || item["type"] != "message"
            || item["role"] != "assistant"
            || item["status"] != "completed"
        {
            return None;
        }
        let mut text = String::new();
        for part in item.get("content")?.as_array()? {
            if part["type"] != "output_text" {
                return None;
            }
            text.push_str(part.get("text")?.as_str()?);
        }
        text
    };
    let decision: DecisionOutput = serde_json::from_str(&text).ok()?;
    match (decision.recall, decision.query) {
        (true, Value::String(query)) => {
            let query = query.trim();
            (!query.is_empty() && query.chars().count() <= 8192)
                .then(|| RecallDecision::Search(query.to_owned()))
        }
        (false, Value::Null) => Some(RecallDecision::Skip),
        _ => None,
    }
}
