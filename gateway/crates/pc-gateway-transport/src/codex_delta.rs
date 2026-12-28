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

//! The upstream WebSocket's continuation baseline is the rendered request (including
//! steering and recall) followed by the ordered outputs actually produced on that socket.

use serde::Serialize;
use serde_json::{value::RawValue, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

type Fingerprint = [u8; 32];

// Only bound the continuation cache. A longer response still reaches the client.
const MAX_CACHED_OUTPUTS: usize = 256;
const MAX_RESPONSE_ID: usize = 512;

#[derive(PartialEq)]
struct OutputDigest {
    id: Option<Fingerprint>,
    turn: Option<Fingerprint>,
    item: Fingerprint,
    replay: Option<Fingerprint>,
}

pub(crate) struct Shape {
    settings: Fingerprint,
    input_count: usize,
    input: Fingerprint,
    output: Vec<OutputDigest>,
    invalid_output: bool,
}

pub(crate) struct Previous {
    id: String,
    shape: Shape,
}

#[derive(Serialize)]
struct Create<'a> {
    #[serde(rename = "type")]
    kind: &'static str,
    #[serde(flatten)]
    fields: BTreeMap<&'a str, &'a RawValue>,
    #[serde(skip_serializing_if = "Map::is_empty")]
    client_metadata: Map<String, Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    previous_response_id: Option<&'a str>,
    input: &'a [&'a RawValue],
}

/// Borrow rendered items so large historical images are not decoded or copied into
/// the socket pool. Only the new suffix is serialized on a successful continuation.
pub(crate) fn fields(payload: &[u8]) -> Option<BTreeMap<&str, &RawValue>> {
    let fields: BTreeMap<&str, &RawValue> = serde_json::from_slice(payload).ok()?;
    if fields.get("stream")?.get() != "true"
        || fields.get("background").is_some_and(|v| v.get() != "false")
        || [
            "type",
            "previous_response_id",
            "conversation",
            "generate",
            "stream_id",
        ]
        .iter()
        .any(|key| fields.contains_key(key))
    {
        return None;
    }
    Some(fields)
}

pub(crate) fn prepare(
    mut fields: BTreeMap<&str, &RawValue>,
    previous: Option<&Previous>,
    turn_state: Option<&str>,
) -> Option<(String, Shape, bool)> {
    let items: Vec<&RawValue> = serde_json::from_str(fields.remove("input")?.get()).ok()?;
    if items.iter().any(|item| !item.get().starts_with('{')) {
        return None;
    }
    let mut metadata: Map<String, Value> = match fields.remove("client_metadata") {
        Some(raw) => serde_json::from_str(raw.get()).ok()?,
        None => Map::new(),
    };
    metadata.remove("x-codex-turn-state");
    if let Some(state) = turn_state {
        metadata.insert("x-codex-turn-state".into(), Value::String(state.into()));
    }
    // Delivery options and per-request routing metadata do not change model context.
    let options = fields.remove("stream_options");
    let settings = fingerprint(&fields)?;
    // Take a snapshot at the old prefix boundary. One pass over the (possibly
    // multi-image) input suffices and the parked socket retains one digest.
    let previous = previous.filter(|p| p.shape.settings == settings);
    let prefix_len = previous.map_or(0, |p| p.shape.input_count).min(items.len());
    let (prefix, suffix) = items.split_at(prefix_len);
    let mut hasher = Sha256::new();
    hash_items(&mut hasher, prefix);
    let continuation = previous.and_then(|p| {
        if prefix.len() != p.shape.input_count
            || Fingerprint::from(hasher.clone().finalize()) != p.shape.input
        {
            return None;
        }
        Some((p.id.as_str(), p.shape.remaining(suffix)?))
    });
    hash_items(&mut hasher, suffix);
    let shape = Shape {
        settings,
        input_count: items.len(),
        input: hasher.finalize().into(),
        output: Vec::new(),
        invalid_output: false,
    };
    if let Some(raw) = options {
        fields.insert("stream_options", raw);
    }
    let mut frame = Create {
        kind: "response.create",
        fields,
        client_metadata: metadata,
        previous_response_id: None,
        input: &items,
    };
    if let Some((id, remaining)) = continuation {
        frame.previous_response_id = Some(id);
        frame.input = remaining;
    }
    Some((
        serde_json::to_string(&frame).ok()?,
        shape,
        frame.previous_response_id.is_some(),
    ))
}

fn hash_items(hasher: &mut Sha256, items: &[&RawValue]) {
    for item in items {
        hasher.update(item.get().len().to_be_bytes());
        hasher.update(item.get().as_bytes());
    }
}

impl Shape {
    fn remaining<'a>(&self, suffix: &'a [&'a RawValue]) -> Option<&'a [&'a RawValue]> {
        // A duplicate call or incomplete replay must never create an empty delta.
        if suffix.len() <= self.output.len() {
            return None;
        }
        let (replay, remaining) = suffix.split_at(self.output.len());
        for (expected, raw) in self.output.iter().zip(replay) {
            let actual = output_digest(serde_json::from_str(raw.get()).ok()?)?;
            if actual.item != expected.item
                || (actual.id.is_some() && actual.id != expected.id)
                || (actual.turn.is_some() && actual.turn != expected.turn)
                || (actual.replay.is_some() && actual.replay != expected.replay)
            {
                return None;
            }
        }
        Some(remaining)
    }

    pub(crate) fn observe(&mut self, event: &Value) {
        if self.invalid_output
            || self.output.len() >= MAX_CACHED_OUTPUTS
            || event
                .get("output_index")
                .is_some_and(|i| i.as_u64() != Some(self.output.len() as u64))
        {
            self.invalid_output = true;
        } else if let Some(item) = output_digest(event["item"].clone()) {
            self.output.push(item);
        } else {
            self.invalid_output = true;
        }
    }

    pub(crate) fn finish(mut self, response: &Value) -> Option<Previous> {
        let id = response["id"].as_str()?;
        if self.invalid_output
            || id.len() > MAX_RESPONSE_ID
            || id.trim().is_empty()
            || response.get("status").is_some_and(|s| s != "completed")
        {
            return None;
        }
        // Some providers omit the terminal output array after item.done. When both
        // forms carry items, require agreement before ever referencing the response.
        if let Some(output) = response.get("output") {
            let output = output.as_array()?;
            if output.len() > MAX_CACHED_OUTPUTS {
                return None;
            }
            if !output.is_empty() {
                let final_items = output
                    .iter()
                    .cloned()
                    .map(output_digest)
                    .collect::<Option<Vec<_>>>()?;
                if !self.output.is_empty() && self.output != final_items {
                    return None;
                }
                self.output = final_items;
            }
        }
        if self.output.is_empty() {
            return None;
        }
        Some(Previous {
            id: id.to_owned(),
            shape: self,
        })
    }
}

fn fingerprint(value: &impl Serialize) -> Option<Fingerprint> {
    let mut hasher = Sha256::new();
    serde_json::to_writer(&mut hasher, value).ok()?;
    Some(hasher.finalize().into())
}

/// Normalize only provider bookkeeping Codex may drop on the way back. Never
/// remove keys recursively from tool arguments, payloads or reasoning ciphertext.
fn output_digest(mut item: Value) -> Option<OutputDigest> {
    let obj = item.as_object_mut()?;
    let kind = obj.remove("type")?;
    let mut id = None;
    let mut turn = None;
    let mut replay = None;
    let kind = kind.as_str()?;
    if matches!(
        kind,
        "message"
            | "reasoning"
            | "function_call"
            | "custom_tool_call"
            | "web_search_call"
            | "local_shell_call"
            | "tool_search_call"
    ) {
        // Output IDs may be omitted by the CLI, but an explicitly different
        // binding must not be silently replaced by the cached one.
        if let Some(value) = obj.remove("id").filter(|v| !v.is_null()) {
            id = Some(Sha256::digest(value.as_str()?.as_bytes()).into());
        }
        // The subscription annotates tool calls with a turn ID that the CLI
        // may omit. Do not strip arbitrary metadata, especially tool bindings.
        if let Some(value) = obj
            .get("metadata")
            .and_then(Value::as_object)
            .filter(|m| m.len() == 1)
            .and_then(|m| m.get("turn_id")?.as_str())
        {
            turn = Some(Sha256::digest(value.as_bytes()).into());
            obj.remove("metadata");
        }
        let meta = "internal_chat_message_metadata_passthrough";
        if obj.get(meta).and_then(Value::as_object).is_some_and(|m| {
            !["executed_tool_calls", "tool_calls_complete", "cell_id"]
                .iter()
                .any(|key| m.contains_key(*key))
        }) {
            obj.remove(meta);
        }
        if obj.get("status").is_some_and(|s| s == "completed") {
            obj.remove("status");
        }
        obj.retain(|_, v| !v.is_null());
        if kind == "reasoning" {
            remove_empty_arrays(obj, ["summary", "content"]);
        }
        if kind == "message" {
            if let Some(parts) = obj.get_mut("content").and_then(Value::as_array_mut) {
                for block in parts.iter_mut().filter_map(Value::as_object_mut) {
                    if block.get("type").is_some_and(|t| t == "output_text") {
                        remove_empty_arrays(block, ["annotations", "logprobs"]);
                    }
                }
            }
        }
        // Custom Codex providers omit optional output replay ciphertext. Match
        // the clear item exactly and require any returned ciphertext to agree.
        let clear = match kind {
            "function_call" => obj.contains_key("arguments"),
            "message" => obj.contains_key("content"),
            "custom_tool_call" => obj.contains_key("input"),
            _ => false,
        };
        if clear {
            let content = obj.remove("encrypted_content");
            let args = if kind == "function_call" {
                obj.remove("encrypted_function_args")
            } else {
                None
            };
            if content.is_some() || args.is_some() {
                replay = Some(fingerprint(&(content, args))?);
            }
        }
    }
    Some(OutputDigest {
        id,
        turn,
        item: fingerprint(&(kind, obj))?,
        replay,
    })
}

fn remove_empty_arrays(obj: &mut Map<String, Value>, keys: [&str; 2]) {
    for key in keys {
        if obj
            .get(key)
            .is_some_and(|v| v.is_null() || v.as_array().is_some_and(Vec::is_empty))
        {
            obj.remove(key);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn request() -> Value {
        json!({
            "model":"m", "stream":true, "store":false, "tools":[{"name":"test"}],
            "input":[
                {"role":"developer","content":[{"type":"input_text","text":"S"}]},
                {"role":"user","content":[{"type":"input_image","image_url":"data:..."}]}
            ]
        })
    }

    fn create(body: &Value, prior: Option<&Previous>) -> (Value, Shape) {
        let (frame, shape, _) = prepare(
            fields(&serde_json::to_vec(body).unwrap()).unwrap(),
            prior,
            Some("state"),
        )
        .unwrap();
        (serde_json::from_str(&frame).unwrap(), shape)
    }

    #[test]
    fn only_send_new_items_after_matching_output_and_full_rendered_history() {
        let mut req = request();
        let (first, mut shape) = create(&req, None);
        assert_eq!(first["type"], "response.create");
        assert_eq!(first["input"], req["input"]);
        assert!(first.get("previous_response_id").is_none());

        let thought = json!({"type":"reasoning","encrypted_content":"secret"});
        let call = json!({"type":"function_call","name":"test","arguments":"{}","call_id":"c"});
        for (i, mut item) in [thought.clone(), call.clone()].into_iter().enumerate() {
            item["id"] = json!(format!("item_{i}"));
            item["status"] = json!("completed");
            if i == 1 {
                item["encrypted_function_args"] = json!(["optional-ciphertext"]);
                item["encrypted_content"] = json!("generated-call");
            }
            shape
                .observe(&json!({"type":"response.output_item.done","item":item,"output_index":i}));
        }
        let prior = shape.finish(&json!({"id":"r1"})).unwrap();
        let result = json!({"type":"function_call_output","call_id":"c","output":"ok"});
        req["input"]
            .as_array_mut()
            .unwrap()
            .extend([thought, call, result.clone()]);
        req["stream_options"] = json!({"include_obfuscation":false});
        let (sent, shape) = create(&req, Some(&prior));
        assert_eq!(sent["previous_response_id"], "r1");
        assert_eq!(sent["input"], json!([result]));
        assert_eq!(sent["tools"], req["tools"]);
        assert_eq!(sent["client_metadata"]["x-codex-turn-state"], "state");

        // The second delta is relative to the complete second request and its output.
        let message = json!({"type":"message","role":"assistant","content":[{"type":"output_text","text":"done"}]});
        let mut terminal = message.clone();
        terminal["content"][0]["annotations"] = json!([]);
        terminal["content"][0]["logprobs"] = json!([]);
        let next = shape
            .finish(&json!({"id":"r2","output":[terminal]}))
            .unwrap();
        let user = json!({"role":"user","content":"again"});
        req["input"]
            .as_array_mut()
            .unwrap()
            .extend([message, user.clone()]);
        let (sent, _) = create(&req, Some(&next));
        assert_eq!(sent["previous_response_id"], "r2");
        assert_eq!(sent["input"], json!([user]));

        req["input"][5]["content"][0]["annotations"] = json!([{"type":"changed"}]);
        assert!(create(&req, Some(&next))
            .0
            .get("previous_response_id")
            .is_none());
        let mut duplicate = req.clone();
        duplicate["input"].as_array_mut().unwrap().truncate(4);
        assert!(create(&duplicate, Some(&prior))
            .0
            .get("previous_response_id")
            .is_none());
        let mut changed = req.clone();
        changed["input"][3]["id"] = json!("different");
        assert!(create(&changed, Some(&prior))
            .0
            .get("previous_response_id")
            .is_none());
        let mut changed = req.clone();
        changed["input"][3]["encrypted_function_args"] = json!(["different"]);
        assert!(create(&changed, Some(&prior))
            .0
            .get("previous_response_id")
            .is_none());

        for (path, value) in [
            ("/model", json!("other")),
            ("/tools/0/name", json!("new")),
            ("/input/0/content/0/text", json!("changed steering")),
            ("/input/2/encrypted_content", json!("different")),
            ("/input/3/arguments", json!("{\"a\":1}")),
            ("/input/3/call_id", json!("new-id")),
        ] {
            let mut changed = req.clone();
            *changed.pointer_mut(path).unwrap() = value;
            let (sent, _) = create(&changed, Some(&prior));
            assert!(sent.get("previous_response_id").is_none(), "{path}");
            assert_eq!(sent["input"], changed["input"]);
        }
    }

    #[test]
    fn custom_provider_may_drop_telemetry_but_cannot_change_nested_tool_arguments() {
        let mut req = request();
        let (_, mut shape) = create(&req, None);
        let call = json!({"type":"tool_search_call","call_id":"key","execution":"client",
                         "arguments":{"id":"A","status":"completed","annotations":[]}});
        let mut upstream = call.clone();
        upstream["internal_chat_message_metadata_passthrough"] = json!({"content_token_count":10});
        shape.observe(&json!({"output_index":0,"item":upstream}));
        let prior = shape.finish(&json!({"id":"r","output":[]})).unwrap();
        req["input"].as_array_mut().unwrap().extend([
            call,
            json!({"type":"tool_search_output","call_id":"key","tools":[]}),
        ]);
        let (sent, _) = create(&req, Some(&prior));
        assert_eq!(sent["previous_response_id"], "r");
        req["input"][2]["arguments"]["id"] = json!("B");
        let (sent, _) = create(&req, Some(&prior));
        assert_eq!(sent["input"], req["input"]);
        assert!(sent.get("previous_response_id").is_none());
    }

    #[test]
    fn cli_can_omit_the_provider_turn_annotation_but_cannot_rebind_the_tool() {
        let mut req = request();
        let (_, mut shape) = create(&req, None);
        let call = json!({"type":"custom_tool_call","id":"item","call_id":"c","name":"read",
                          "input":"marker","status":"completed"});
        let mut upstream = call.clone();
        upstream["metadata"] = json!({"turn_id":"a"});
        upstream["internal_chat_message_metadata_passthrough"] =
            json!({"turn_id":"a","create_time":1});
        shape.observe(&json!({"output_index":0,"item":upstream}));
        let prior = shape
            .finish(&json!({"id":"r","output":[upstream]}))
            .unwrap();
        let result = json!({"type":"custom_tool_call_output","call_id":"c","output":"value"});
        req["input"]
            .as_array_mut()
            .unwrap()
            .extend([call, result.clone()]);
        let (sent, _) = create(&req, Some(&prior));
        assert_eq!(sent["previous_response_id"], "r");
        assert_eq!(sent["input"], json!([result]));

        for (key, changed) in [
            ("metadata", json!({"turn_id":"b"})),
            ("metadata", json!({"turn_id":"a", "extra":"x"})),
            ("input", json!("different")),
            ("call_id", json!("other")),
            (
                "internal_chat_message_metadata_passthrough",
                json!({"executed_tool_calls":[{"name":"other"}]}),
            ),
        ] {
            let mut edited = req.clone();
            edited["input"][2][key] = changed;
            let (sent, _) = create(&edited, Some(&prior));
            assert_eq!(sent["input"], edited["input"]);
            assert!(sent.get("previous_response_id").is_none());
        }
    }

    #[test]
    fn incomplete_or_inconsistent_output_cannot_be_referenced() {
        let req = request();
        for terminal in [
            json!({}),
            json!({"id":""}),
            json!({"id":"r","status":"failed"}),
            json!({"id":"r","output":[{"type":"message","content":"different"}]}),
        ] {
            let (_, mut shape) = create(&req, None);
            shape.observe(&json!({"type":"response.output_item.done","item":{"type":"message","content":"ok"}}));
            assert!(shape.finish(&terminal).is_none());
        }
        let (_, mut shape) = create(&req, None);
        shape.observe(
            &json!({"type":"response.output_item.done","output_index":1,"item":{"type":"message"}}),
        );
        assert!(shape.finish(&json!({"id":"r"})).is_none());
    }

    #[test]
    fn leave_external_conversations_and_non_streams_on_http() {
        for (key, value) in [
            ("previous_response_id", json!("r")),
            ("conversation", json!("c")),
            ("background", json!(true)),
            ("stream_id", json!("client")),
            ("stream", json!(false)),
            ("input", json!("not an array")),
        ] {
            let mut req = request();
            req[key] = value;
            assert!(fields(&serde_json::to_vec(&req).unwrap())
                .and_then(|fields| prepare(fields, None, None))
                .is_none());
        }
    }
}
