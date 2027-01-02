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

use serde_json::{json, Value};

/// Codex and Kimi share this Responses wire contract: only a complete terminal unit is releasable.
/// The returned JSON must go through before_release, never straight to the client.
pub fn buffered_subscription_response(bytes: &[u8]) -> Option<Vec<u8>> {
    std::str::from_utf8(bytes).ok()?;
    let bytes = bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(bytes);
    let mut projection = ResponsesProjection::default();
    for event in crate::sse::complete_events(bytes) {
        if event.data != "[DONE]" {
            projection.accept(crate::json::unambiguous_value(&event.data)?)?;
        }
    }
    serde_json::to_vec(&projection.terminal?).ok()
}

/// Accumulate the replayable output, never the event history. A complete terminal
/// output wins over item and text events, which are fallbacks for sparse providers.
#[derive(Default)]
pub(crate) struct ResponsesProjection {
    pub terminal: Option<Value>,
    items: std::collections::BTreeMap<usize, Value>,
    text: std::collections::BTreeMap<usize, std::collections::BTreeMap<usize, String>>,
    tool_delta_indices: std::collections::BTreeSet<usize>,
}

impl ResponsesProjection {
    pub(crate) fn push_text_delta(
        &mut self,
        output_index: usize,
        content_index: usize,
        delta: &str,
    ) {
        self.text
            .entry(output_index)
            .or_default()
            .entry(content_index)
            .or_default()
            .push_str(delta);
    }

    pub fn accept(&mut self, mut value: Value) -> Option<()> {
        let Self {
            terminal,
            items,
            text,
            tool_delta_indices,
        } = self;
        if terminal.is_some() {
            return None;
        }
        match value["type"].as_str() {
            Some("response.output_item.done") => {
                let item = value.get_mut("item").filter(|v| v.is_object())?.take();
                let index = match value.get("output_index") {
                    Some(index) => usize::try_from(index.as_u64()?).ok()?,
                    None => items.len(),
                };
                text.remove(&index);
                if index > 4096 || items.insert(index, item).is_some() {
                    return None;
                }
            }
            Some("response.output_text.delta") => {
                let index = value
                    .get("output_index")
                    .map(Value::as_u64)
                    .unwrap_or(Some(0))?;
                let part = value
                    .get("content_index")
                    .map(Value::as_u64)
                    .unwrap_or(Some(0))?;
                if index > 4096 || part > 4096 {
                    return None;
                }
                text.entry(index as usize)
                    .or_default()
                    .entry(part as usize)
                    .or_default()
                    .push_str(value.get("delta")?.as_str()?);
            }
            Some(
                "response.function_call_arguments.delta" | "response.custom_tool_call_input.delta",
            ) => {
                let index = usize::try_from(value.get("output_index")?.as_u64()?).ok()?;
                if index > 4096 {
                    return None;
                }
                tool_delta_indices.insert(index);
            }
            Some("response.completed" | "response.incomplete" | "response.failed") => {
                let mut response = value.get_mut("response")?.take();
                if response["output"].as_array()?.is_empty() {
                    for (index, parts) in std::mem::take(text) {
                        if let std::collections::btree_map::Entry::Vacant(slot) = items.entry(index)
                        {
                            let mut content = Vec::with_capacity(parts.len());
                            for (part, text) in parts {
                                if content.len() != part {
                                    return None;
                                }
                                let mut entry = json!({"type":"output_text","annotations":[]});
                                entry["text"] = Value::String(text);
                                content.push(entry);
                            }
                            let message = slot.insert(json!({
                                "id":format!("msg_{index}"),
                                "type":"message",
                                "role":"assistant",
                                "status":"completed"
                            }));
                            message["content"] = Value::Array(content);
                        }
                    }
                    // Argument deltas require their final item, not merely an empty terminal.
                    if tool_delta_indices.iter().any(|index| {
                        !items.get(index).is_some_and(|v| {
                            matches!(
                                v["type"].as_str(),
                                Some("function_call" | "custom_tool_call")
                            )
                        })
                    }) {
                        return None;
                    }
                    let output: Vec<Value> = std::mem::take(items)
                        .into_iter()
                        .enumerate()
                        .map(|(expected, (index, item))| (expected == index).then_some(item))
                        .collect::<Option<_>>()?;
                    response["output"] = Value::Array(output);
                }
                text.clear();
                items.clear();
                *terminal = Some(response);
            }
            Some("error") => return None,
            _ => {}
        }
        Some(())
    }
}
