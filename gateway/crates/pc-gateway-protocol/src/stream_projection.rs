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

//! Projection of completed SSE events. Wire bytes are delivered independently.
//! Keep only the state needed to recover a terminal response and usage.

use crate::responses::ResponsesProjection;
use serde::de::{IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer};
use serde_json::{json, Value};
use std::borrow::Cow;
use std::collections::{hash_map::DefaultHasher, BTreeMap, BTreeSet};
use std::hash::{Hash, Hasher};
use std::io::Read;

/// Process-local branch identity. Never retain tool IDs in evidence.
pub fn tool_fingerprint(id: &str) -> u64 {
    let mut hasher = DefaultHasher::new();
    id.hash(&mut hasher);
    hasher.finish()
}

#[derive(Default)]
pub struct StreamProjection {
    responses: ResponsesProjection,
    response_ids: ResponseIds,
    chat: BTreeMap<u64, ChatChoice>,
    chat_header: Value,
    ended: bool,
    succeeded: bool,
    invalid: bool,
    done: bool,
    omitted: bool,
    retained: usize,
    usage: Option<Value>,
    terminal: Option<bool>,
    chat_tool: bool,
    requested_choices: u64,
    finished_secondary: BTreeSet<u64>,
    // Choice index -> last call in tool order. Keep this even when the
    // response is too large to retain for capture.
    secondary_tools: BTreeMap<u64, Option<(u64, u64)>>,
    sparse: OutputFacts,
    tool: Option<(u64, u64)>,
}

#[derive(Default)]
struct ChatChoice {
    text: String,
    audio_transcript: Option<String>,
    refusal: Option<String>,
    unreadable_text: bool,
    tools: BTreeMap<u64, Value>,
    function: Value,
    finish: Option<String>,
}

// Derived structs also accept positional arrays. Only objects are valid at
// these levels of a Chat event, including on the borrowed text path.
struct Object<T>(T);

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Object<T> {
    fn deserialize<D: Deserializer<'de>>(decoder: D) -> Result<Self, D::Error> {
        struct Fields<T>(std::marker::PhantomData<T>);
        impl<'de, T: Deserialize<'de>> Visitor<'de> for Fields<T> {
            type Value = T;
            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a JSON object")
            }
            fn visit_map<M: MapAccess<'de>>(self, map: M) -> Result<T, M::Error> {
                T::deserialize(serde::de::value::MapAccessDeserializer::new(map))
            }
        }
        decoder
            .deserialize_map(Fields(std::marker::PhantomData))
            .map(Object)
    }
}

// No ignored subtrees. Unknown fields, non-null usage, multiple choices,
// non-null role/refusal and terminal events all require the full projection.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TextEvent<'a> {
    #[serde(borrow)]
    choices: [Object<TextChoice<'a>>; 1],
    #[serde(rename = "id", borrow)]
    _id: Option<&'a str>,
    #[serde(rename = "object", borrow)]
    _object: Option<&'a str>,
    #[serde(rename = "model", borrow)]
    _model: Option<&'a str>,
    #[serde(rename = "created")]
    _created: Option<u64>,
    #[serde(rename = "system_fingerprint", borrow)]
    _fingerprint: Option<&'a str>,
    #[serde(rename = "service_tier", borrow)]
    _service_tier: Option<&'a str>,
    #[serde(rename = "usage")]
    _usage: Option<()>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TextChoice<'a> {
    index: u64,
    #[serde(borrow)]
    delta: Object<TextDelta<'a>>,
    #[serde(rename = "finish_reason")]
    _finish: Option<()>,
    #[serde(rename = "logprobs")]
    _logprobs: Option<()>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TextDelta<'a> {
    #[serde(borrow)]
    content: Cow<'a, str>,
    #[serde(rename = "role")]
    _role: Option<()>,
    #[serde(rename = "refusal")]
    _refusal: Option<()>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ResponsesTextDelta<'a> {
    #[serde(rename = "type", borrow)]
    kind: Option<&'a str>,
    #[serde(default)]
    output_index: u64,
    #[serde(default)]
    content_index: u64,
    #[serde(borrow)]
    delta: Cow<'a, str>,
    #[serde(rename = "item_id", borrow)]
    _item_id: Option<&'a str>,
    #[serde(rename = "sequence_number")]
    _sequence_number: Option<u64>,
    #[serde(rename = "obfuscation", borrow)]
    _obfuscation: Option<&'a str>,
    #[serde(rename = "logprobs")]
    _logprobs: Option<[(); 0]>,
}

fn function_delta(function: &mut Value, delta: &Value) -> Option<()> {
    if let Some(name) = delta.get("name").filter(|v| v.is_string()) {
        function["name"] = name.clone();
    }
    if let Some(arguments) = delta.get("arguments").filter(|v| !v.is_null()) {
        if function["arguments"].is_null() {
            function["arguments"] = "".into();
        }
        let Value::String(text) = &mut function["arguments"] else {
            return None;
        };
        text.push_str(arguments.as_str()?);
    }
    Some(())
}

impl ChatChoice {
    fn text_bytes(&self) -> usize {
        self.text.len()
            + self.audio_transcript.as_ref().map_or(0, String::len)
            + self.refusal.as_ref().map_or(0, String::len)
    }

    fn push(
        &mut self,
        choice: &Value,
        mut last_tool: Option<&mut Option<(u64, u64)>>,
    ) -> Option<()> {
        let delta = &choice["delta"];
        if let Some(part) = delta.get("content").filter(|value| !value.is_null()) {
            self.text.push_str(part.as_str()?);
        }
        // Only retain the transcript. An audio reply without one must remain
        // distinguishable from an ordinary text reply, even if it includes text.
        if !delta["audio"].is_null() {
            let transcript = self.audio_transcript.get_or_insert_default();
            match &delta["audio"]["transcript"] {
                Value::String(part) => transcript.push_str(part),
                Value::Null if delta["audio"].is_object() => {}
                _ => self.unreadable_text = true,
            }
        }
        match &delta["refusal"] {
            Value::String(part) => self.refusal.get_or_insert_default().push_str(part),
            Value::Null => {}
            _ => self.unreadable_text = true,
        }
        if let Some(tools) = delta.get("tool_calls").filter(|v| !v.is_null()) {
            for tool in tools.as_array()? {
                let index = tool.get("index")?.as_u64()?;
                if let (Some(slot), Some(id)) = (last_tool.as_deref_mut(), tool["id"].as_str()) {
                    remember_tool(slot, index, id);
                }
                let call = self.tools.entry(index).or_default();
                for key in ["id", "type"] {
                    if tool[key].is_string() {
                        call[key] = tool[key].clone();
                    }
                }
                function_delta(&mut call["function"], &tool["function"])?;
            }
        }
        if delta["function_call"].is_object() {
            function_delta(&mut self.function, &delta["function_call"])?;
        }
        match &choice["finish_reason"] {
            Value::Null => {}
            Value::String(reason) if valid_finish(reason) => self.finish = Some(reason.clone()),
            _ => return None,
        }
        Some(())
    }

    fn finish(self, index: u64) -> Option<Value> {
        let reason = self.finish?;
        if self.unreadable_text {
            return None;
        }
        let mut message = json!({"role":"assistant","content":self.text});
        if let Some(transcript) = self.audio_transcript {
            message["audio"]["transcript"] = Value::String(transcript);
        }
        if let Some(refusal) = self.refusal {
            message["refusal"] = Value::String(refusal);
        }
        if !self.tools.is_empty() {
            message["tool_calls"] = Value::Array(self.tools.into_values().collect());
        } else if reason == "tool_calls" {
            return None;
        }
        if !self.function.is_null() {
            message["function_call"] = self.function;
        } else if reason == "function_call" {
            return None;
        }
        Some(json!({"index":index,"message":message,"finish_reason":reason}))
    }
}

/// Recognized Chat choice finishes, shared by JSON replies and streamed deltas.
pub fn valid_finish(reason: &str) -> bool {
    matches!(
        reason,
        "stop" | "length" | "content_filter" | "tool_calls" | "function_call"
    )
}

#[derive(Default)]
struct ResponseIds {
    id: Option<String>,
    conversation: Option<String>,
}

fn bounded_id(id: &str) -> Option<String> {
    (!id.is_empty() && id.len() <= 256 && id.bytes().all(|b| b.is_ascii_graphic()))
        .then(|| id.to_owned())
}

impl StreamProjection {
    /// Only a successful, structurally complete Responses event proves ownership.
    pub fn response_ids(&self) -> (Option<&str>, Option<&str>) {
        if !self.completed() {
            return (None, None);
        }
        (
            self.response_ids.id.as_deref(),
            self.response_ids.conversation.as_deref(),
        )
    }

    /// Fingerprint of the last client tool call in a completed primary choice.
    pub fn tool_fingerprint(&self) -> Option<u64> {
        self.tool
            .filter(|_| self.terminal() == Some(false))
            .map(|(_, id)| id)
    }

    /// Each Chat choice can be continued separately. A tool without a
    /// provider ID uses the same anonymous branch as a single-choice reply.
    pub fn replay_tools(&self) -> Vec<Option<u64>> {
        if !self.completed() {
            return Vec::new();
        }
        let mut tools = Vec::new();
        let primary = self.tool_fingerprint();
        if self.chat_tool || primary.is_some() {
            tools.push(primary);
        }
        tools.extend(
            self.secondary_tools
                .values()
                .map(|tool| tool.map(|(_, id)| id)),
        );
        tools
    }

    pub fn retained_bytes(&self) -> usize {
        self.retained
    }

    pub fn usage(&self) -> Option<&Value> {
        self.usage.as_ref()
    }

    pub fn ended(&self) -> bool {
        self.ended && !self.invalid
    }

    pub fn completed(&self) -> bool {
        self.ended() && self.succeeded
    }

    /// A complete response can still require a tool. Capturing a text
    /// alternative now would record a second answer when the tool returns.
    pub fn terminal(&self) -> Option<bool> {
        self.terminal
            .filter(|_| self.completed())
            .map(|terminal| terminal && self.secondary_tools.is_empty())
    }

    /// Track only observed finishes. A client-supplied n must never size an allocation.
    pub fn expect_chat_choices(&mut self, n: u64) {
        self.requested_choices = n;
    }

    fn choice_finished(&self, index: u64) -> bool {
        if index == 0 {
            self.terminal.is_some()
        } else {
            self.finished_secondary.contains(&index)
        }
    }

    fn observe_choice(&mut self, index: u64, reason: Option<&str>, tool: bool) -> Option<()> {
        if self.ended {
            return None;
        }
        let expected = self.requested_choices.max(1);
        if tool || matches!(reason, Some("tool_calls" | "function_call")) {
            if index == 0 {
                self.chat_tool = true;
            } else if index < expected {
                self.secondary_tools.entry(index).or_default();
            }
        }
        if let Some(reason) = reason {
            if !valid_finish(reason) {
                return None;
            }
            if index == 0 {
                self.terminal = Some(reason == "stop" && !self.chat_tool);
            } else if index < expected {
                self.finished_secondary.insert(index);
            }
            // Only the primary choice supplies the capture, but delivery covers all n.
            self.ended =
                self.terminal.is_some() && self.finished_secondary.len() as u64 == expected - 1;
            self.succeeded = self.ended;
        }
        Some(())
    }

    fn finish_output(&mut self, output: OutputFacts) {
        let facts = if output.present { output } else { self.sparse };
        self.terminal = facts.terminal();
        self.tool = facts.tool;
    }

    pub fn invalidate(&mut self) {
        self.invalid = true;
    }

    // The provider supplied a terminal error. Let the client finish reading
    // the original SSE, but never turn preceding deltas into a model response.
    fn provider_error(&mut self) {
        self.ended = true;
        self.succeeded = false;
        self.omitted = true;
    }

    fn accepts_data(&mut self, name: &str, data: impl Read) -> bool {
        if self.done {
            self.invalidate();
        } else if name == "error" {
            // A named error can carry a final JSON usage snapshot or plain text.
            if let Some(usage) = Self::event_usage(data) {
                self.usage = Some(usage);
            }
            self.provider_error();
        } else {
            return true;
        }
        false
    }

    /// Read only the usage envelope of one complete SSE event, skipping model output.
    pub fn event_usage(data: impl Read) -> Option<Value> {
        #[derive(Deserialize)]
        struct Response {
            usage: Option<Value>,
        }
        #[derive(Deserialize)]
        struct Event {
            usage: Option<Value>,
            response: Option<Response>,
        }
        let event: Event = serde_json::from_reader(data).ok()?;
        event
            .usage
            .filter(Value::is_object)
            .or_else(|| event.response?.usage.filter(Value::is_object))
    }

    fn append_plain_text(&mut self, data: &[u8]) -> Option<()> {
        // The first event establishes the header, choice and retention charge.
        if self.chat.is_empty() || self.invalid || self.ended || self.responses.terminal.is_some() {
            return None;
        }
        let Object(TextEvent {
            choices: [Object(choice)],
            ..
        }) = serde_json::from_slice(data).ok()?;
        if self.choice_finished(choice.index) {
            return None;
        }
        let current = self.chat.get_mut(&choice.index)?;
        if !current.tools.is_empty() || !current.function.is_null() {
            return None;
        }
        let text = choice.delta.0.content.as_ref();
        current.text.push_str(text);
        self.retained = self.retained.saturating_add(text.len());
        Some(())
    }

    fn append_plain_responses_text(&mut self, name: &str, data: &[u8]) -> Option<()> {
        if !self.chat.is_empty() || self.invalid || self.ended || self.responses.terminal.is_some()
        {
            return None;
        }
        let Object(event) = serde_json::from_slice::<Object<ResponsesTextDelta<'_>>>(data).ok()?;
        let kind = event
            .kind
            .or_else(|| name.starts_with("response.").then_some(name))?;
        if kind != "response.output_text.delta"
            || event.output_index > 4096
            || event.content_index > 4096
        {
            return None;
        }
        let text = event.delta.as_ref();
        self.sparse.observe_event(
            "response.output_text.delta",
            None,
            None,
            event.output_index,
            None,
        );
        self.retained = self.retained.saturating_add(text.len());
        self.responses.push_text_delta(
            event.output_index as usize,
            event.content_index as usize,
            text,
        );
        Some(())
    }

    /// Accept one blank-line-terminated SSE event. A later cumulative usage
    /// replaces an earlier value. Never sum snapshots or infer missing usage.
    pub fn event(&mut self, name: &str, data: &[u8]) {
        if !self.accepts_data(name, data) {
            return;
        }
        if data == b"[DONE]" {
            self.done = true;
            return;
        }
        if self.omitted {
            self.metadata_only(name, data);
            return;
        }
        if data.len() <= *crate::json::SINGLE_PASS_BYTES.end()
            && (self.append_plain_text(data).is_some()
                || self.append_plain_responses_text(name, data).is_some())
        {
            return;
        }
        let Some(mut value) = crate::json::unambiguous_value(data).filter(Value::is_object) else {
            self.invalidate();
            return;
        };
        if let Some(usage) = value["usage"]
            .as_object()
            .or_else(|| value["response"]["usage"].as_object())
        {
            self.usage = Some(Value::Object(usage.clone()));
        }
        if self.invalid {
            return;
        }
        if value["type"] == "error" || !value["error"].is_null() {
            self.provider_error();
            return;
        }
        if !value["type"].is_string() && name.starts_with("response.") {
            value["type"] = name.into();
        }
        if self.apply(value, data.len()).is_none() {
            self.invalidate();
        }
    }

    fn apply(&mut self, value: Value, bytes: usize) -> Option<()> {
        if let Some(choices) = value.get("choices").and_then(Value::as_array) {
            if self.responses.terminal.is_some() {
                return None;
            }
            if self.chat_header.is_null() {
                self.chat_header = json!({"object":"chat.completion"});
                for key in [
                    "id",
                    "model",
                    "created",
                    "system_fingerprint",
                    "service_tier",
                ] {
                    if let Some(field) = value.get(key) {
                        self.chat_header[key] = field.clone();
                        self.retained = self
                            .retained
                            .saturating_add(field.as_str().map_or(8, str::len));
                    }
                }
            }
            for choice in choices {
                let index = choice.get("index").map(Value::as_u64).unwrap_or(Some(0))?;
                if self.choice_finished(index) {
                    // The final audio expiry can follow finish_reason. No further
                    // text, tool calls, or audio data are allowed for that choice.
                    if !choice["finish_reason"].is_null()
                        || !DeltaFacts::deserialize(&choice["delta"])
                            .ok()?
                            .expiry_only()
                    {
                        return None;
                    }
                    continue;
                }
                if !self.chat.contains_key(&index) {
                    self.retained = self
                        .retained
                        .saturating_add(std::mem::size_of::<ChatChoice>());
                }
                let delta = &choice["delta"];
                let tool = delta["tool_calls"]
                    .as_array()
                    .is_some_and(|calls| !calls.is_empty())
                    || !delta["function_call"].is_null();
                self.observe_choice(index, choice["finish_reason"].as_str(), tool)?;
                let last_tool = if index == 0 {
                    Some(&mut self.tool)
                } else {
                    self.secondary_tools.get_mut(&index)
                };
                let current = self.chat.entry(index).or_default();
                let before = current.text_bytes();
                current.push(choice, last_tool)?;
                let added = if tool || !current.tools.is_empty() || !current.function.is_null() {
                    bytes
                } else {
                    current.text_bytes() - before
                };
                self.retained = self.retained.saturating_add(added);
            }
        } else if !value["type"].is_null() {
            let kind = value["type"].as_str()?;
            if self.ended {
                return None;
            }
            self.sparse.observe_event(
                kind,
                value["item"]["type"].as_str(),
                value["item"]["role"].as_str(),
                value["output_index"].as_u64().unwrap_or_default(),
                item_call_id(&value["item"]),
            );
            match kind {
                "response.completed" | "response.incomplete" | "response.failed" => {
                    self.ended = true;
                    self.succeeded = kind == "response.completed"
                        && value["response"]["status"]
                            .as_str()
                            .is_none_or(|s| s == "completed");
                    if self.succeeded {
                        self.response_ids = ResponseIds {
                            id: value["response"]["id"].as_str().and_then(bounded_id),
                            conversation: value["response"]["conversation"]
                                .as_str()
                                .or_else(|| value["response"]["conversation"]["id"].as_str())
                                .and_then(bounded_id),
                        };
                    }
                    // Reconstructing text from deltas can hide pending tool calls
                    // that never supplied an output_item.done. Consult the wire
                    // output before ResponsesProjection fills an empty array.
                    let mut output = OutputFacts::default();
                    for (index, item) in value["response"]["output"].as_array()?.iter().enumerate()
                    {
                        output.observe(
                            item["type"].as_str(),
                            item["role"].as_str(),
                            index as u64,
                            item_call_id(item),
                        );
                    }
                    self.finish_output(output);
                    self.retained = if output.present {
                        bytes
                    } else {
                        self.retained.saturating_add(bytes)
                    };
                }
                "response.output_text.delta" => {
                    self.retained = self.retained.saturating_add(value["delta"].as_str()?.len());
                }
                "response.output_item.done" => self.retained = self.retained.saturating_add(bytes),
                _ => {}
            }
            self.responses.accept(value)?;
        } else if value.get("usage").is_none() {
            return None;
        }
        Some(())
    }

    /// Release optional capture storage while keeping terminal and usage tracking.
    pub fn omit_body(&mut self) {
        self.omitted = true;
        self.chat.clear();
        self.chat_header = Value::Null;
        self.responses = ResponsesProjection::default();
        self.retained = 0;
    }

    /// Preserve small protocol facts even when the event cannot be retained.
    /// Deserialization skips the large model text and output fields in the reader.
    pub fn metadata_only(&mut self, name: &str, mut input: impl Read) {
        self.omit_body();
        if !self.accepts_data(name, &mut input) {
            return;
        }
        let Ok(fields) = serde_json::from_reader::<_, EventFacts>(input) else {
            self.invalidate();
            return;
        };
        if let Some(usage) = fields
            .usage
            .or(fields.response.usage)
            .filter(Value::is_object)
        {
            self.usage = Some(usage);
        }
        if fields.kind.as_deref() == Some("error") || fields.error.is_some() {
            self.provider_error();
        } else if let Some(kind) = fields
            .kind
            .as_deref()
            .or_else(|| name.starts_with("response.").then_some(name))
        {
            if self.ended {
                self.invalidate();
                return;
            }
            self.sparse.observe_event(
                kind,
                fields.item.kind.as_deref(),
                fields.item.role.as_deref(),
                fields.output_index,
                fields.item.call_id(),
            );
            match kind {
                "response.completed" | "response.incomplete" | "response.failed" => {
                    let Some(output) = fields.response.output else {
                        self.invalidate();
                        return;
                    };
                    self.ended = true;
                    self.succeeded = kind == "response.completed"
                        && fields
                            .response
                            .status
                            .as_deref()
                            .is_none_or(|v| v == "completed");
                    if self.succeeded {
                        self.response_ids = ResponseIds {
                            id: fields.response.id,
                            conversation: fields.response.conversation,
                        };
                    }
                    self.finish_output(output);
                }
                _ => {}
            }
        } else {
            for choice in fields.choices {
                let delta = choice.delta.unwrap_or_default();
                if self.choice_finished(choice.index) {
                    if choice.finish_reason.is_some() || !delta.expiry_only() {
                        self.invalidate();
                    }
                    continue;
                }
                let tools = delta.tool_calls.unwrap_or_default();
                let tool = delta.function_call.is_some() || !tools.is_empty();
                if self
                    .observe_choice(choice.index, choice.finish_reason.as_deref(), tool)
                    .is_none()
                {
                    self.invalidate();
                    return;
                }
                let last_tool = if choice.index == 0 {
                    Some(&mut self.tool)
                } else {
                    self.secondary_tools.get_mut(&choice.index)
                };
                if let Some(slot) = last_tool {
                    for call in tools {
                        if let Some(id) = call.id {
                            remember_tool(slot, call.index, &id);
                        }
                    }
                }
            }
        }
    }

    pub fn into_response(self) -> Option<Vec<u8>> {
        if !self.ended() || self.omitted {
            return None;
        }
        let mut response = if let Some(response) = self.responses.terminal {
            response
        } else {
            let mut chat = self.chat_header;
            let choices = self
                .chat
                .into_iter()
                .map(|(index, c)| c.finish(index))
                .collect::<Option<Vec<_>>>()?;
            chat["choices"] = Value::Array(choices);
            chat
        };
        if let Some(usage) = self.usage {
            response["usage"] = usage;
        }
        serde_json::to_vec(&response).ok()
    }
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct EventFacts {
    #[serde(rename = "type")]
    kind: Option<String>,
    error: Option<IgnoredAny>,
    choices: Vec<ChoiceFacts>,
    item: ItemFacts,
    output_index: u64,
    usage: Option<Value>,
    response: ResponseFacts,
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct ChoiceFacts {
    index: u64,
    finish_reason: Option<String>,
    delta: Option<DeltaFacts>,
}

#[derive(Default, Deserialize)]
struct DeltaFacts {
    tool_calls: Option<Vec<ToolFacts>>,
    function_call: Option<IgnoredAny>,
    content: Option<IgnoredAny>,
    role: Option<IgnoredAny>,
    refusal: Option<IgnoredAny>,
    audio: Option<AudioFacts>,
}

impl DeltaFacts {
    fn expiry_only(&self) -> bool {
        self.audio.as_ref().is_some_and(|audio| {
            audio.expires_at.is_some()
                && audio.data.is_none()
                && audio.id.is_none()
                && audio.transcript.is_none()
        }) && self.content.is_none()
            && self.role.is_none()
            && self.refusal.is_none()
            && self.tool_calls.is_none()
            && self.function_call.is_none()
    }
}

#[derive(Deserialize)]
struct AudioFacts {
    expires_at: Option<u64>,
    id: Option<IgnoredAny>,
    data: Option<IgnoredAny>,
    transcript: Option<IgnoredAny>,
}

#[derive(Deserialize)]
struct ToolFacts {
    #[serde(default)]
    index: u64,
    id: Option<String>,
}

// Inspect only an ID string or the id field of a conversation object.
// Ignore arbitrary nested fields without retaining provider output in the metadata path.
fn optional_identity<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<String>, D::Error> {
    parse_identity(deserializer, true)
}

fn optional_flat_identity<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<String>, D::Error> {
    parse_identity(deserializer, false)
}

fn parse_identity<'de, D: Deserializer<'de>>(
    deserializer: D,
    accept_object: bool,
) -> Result<Option<String>, D::Error> {
    struct Identity(bool);

    impl<'de> Visitor<'de> for Identity {
        type Value = Option<String>;

        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("a provider identity")
        }

        fn visit_str<E: serde::de::Error>(self, value: &str) -> Result<Self::Value, E> {
            Ok(bounded_id(value))
        }

        fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
            let mut id = None;
            let mut seen = false;
            let mut duplicate = false;
            while let Some(key) = map.next_key::<String>()? {
                if self.0 && key == "id" {
                    duplicate |= std::mem::replace(&mut seen, true);
                    id = map.next_value::<IdentityString>()?.0;
                } else {
                    map.next_value::<IgnoredAny>()?;
                }
            }
            Ok(if duplicate { None } else { id })
        }

        fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
            while seq.next_element::<IgnoredAny>()?.is_some() {}
            Ok(None)
        }

        fn visit_unit<E: serde::de::Error>(self) -> Result<Self::Value, E> {
            Ok(None)
        }
        fn visit_bool<E: serde::de::Error>(self, _: bool) -> Result<Self::Value, E> {
            Ok(None)
        }
        fn visit_i64<E: serde::de::Error>(self, _: i64) -> Result<Self::Value, E> {
            Ok(None)
        }
        fn visit_u64<E: serde::de::Error>(self, _: u64) -> Result<Self::Value, E> {
            Ok(None)
        }
        fn visit_f64<E: serde::de::Error>(self, _: f64) -> Result<Self::Value, E> {
            Ok(None)
        }
    }

    struct IdentityString(Option<String>);
    impl<'de> Deserialize<'de> for IdentityString {
        fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
            d.deserialize_any(Identity(false)).map(Self)
        }
    }

    deserializer.deserialize_any(Identity(accept_object))
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct ResponseFacts {
    #[serde(deserialize_with = "optional_flat_identity")]
    id: Option<String>,
    #[serde(deserialize_with = "optional_identity")]
    conversation: Option<String>,
    status: Option<String>,
    usage: Option<Value>,
    output: Option<OutputFacts>,
}

#[derive(Default, Deserialize)]
struct ItemFacts {
    #[serde(rename = "type")]
    kind: Option<String>,
    role: Option<String>,
    call_id: Option<String>,
    id: Option<String>,
}

impl ItemFacts {
    fn call_id(&self) -> Option<&str> {
        self.call_id.as_deref().or(self.id.as_deref())
    }
}

fn item_call_id(item: &Value) -> Option<&str> {
    item["call_id"].as_str().or_else(|| item["id"].as_str())
}

// Match the last call in output order, even if SSE events arrive out of order.
fn remember_tool(tool: &mut Option<(u64, u64)>, index: u64, id: &str) {
    if tool.is_none_or(|(last, _)| index >= last) {
        *tool = Some((index, tool_fingerprint(id)));
    }
}

/// Retain only the facts needed for turn completion, even for a large output
/// array. A nonempty terminal output supersedes the sparse item/delta history.
#[derive(Default, Clone, Copy)]
struct OutputFacts {
    present: bool,
    assistant: bool,
    client_tool: bool,
    tool: Option<(u64, u64)>,
    unknown: bool,
}

impl OutputFacts {
    fn observe(&mut self, kind: Option<&str>, role: Option<&str>, index: u64, id: Option<&str>) {
        self.present = true;
        match kind {
            Some("message") | None if role == Some("assistant") => self.assistant = true,
            Some(
                "reasoning"
                | "mcp_list_tools"
                | "web_search_call"
                | "file_search_call"
                | "code_interpreter_call"
                | "image_generation_call"
                | "mcp_call",
            ) => {}
            Some(kind) if kind.ends_with("_call") || kind == "mcp_approval_request" => {
                self.client_tool = true;
                if let Some(id) = id {
                    remember_tool(&mut self.tool, index, id);
                }
            }
            _ => self.unknown = true,
        }
    }

    fn observe_event(
        &mut self,
        event: &str,
        kind: Option<&str>,
        role: Option<&str>,
        index: u64,
        id: Option<&str>,
    ) {
        match event {
            "response.output_item.done" => self.observe(kind, role, index, id),
            "response.output_item.added" if kind != Some("message") => {
                self.observe(kind, role, index, id)
            }
            "response.output_text.delta" => self.assistant = true,
            "response.function_call_arguments.delta"
            | "response.function_call_arguments.done"
            | "response.custom_tool_call_input.delta"
            | "response.custom_tool_call_input.done" => self.client_tool = true,
            _ => {}
        }
    }

    fn terminal(self) -> Option<bool> {
        if self.client_tool {
            Some(false)
        } else {
            (self.assistant && !self.unknown).then_some(true)
        }
    }
}

impl<'de> Deserialize<'de> for OutputFacts {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Items;
        impl<'de> Visitor<'de> for Items {
            type Value = OutputFacts;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("an array of output items")
            }

            fn visit_seq<A: SeqAccess<'de>>(self, mut items: A) -> Result<Self::Value, A::Error> {
                let mut facts = OutputFacts::default();
                let mut index = 0;
                while let Some(item) = items.next_element::<ItemFacts>()? {
                    facts.observe(
                        item.kind.as_deref(),
                        item.role.as_deref(),
                        index,
                        item.call_id(),
                    );
                    index += 1;
                }
                Ok(facts)
            }
        }
        deserializer.deserialize_seq(Items)
    }
}

#[cfg(test)]
mod identity_tests {
    use super::*;

    #[test]
    fn chat_text_preserves_header_unicode_usage_and_completion() {
        let mut stream = StreamProjection::default();
        stream.event(
            "",
            br#"{"id":"first","choices":[{"index":0,"delta":{"role":"assistant"}}]}"#,
        );
        let retained = stream.retained_bytes();
        stream.event("", r#"{"id":"later","model":"m","created":1,"choices":[{"index":0,"delta":{"content":"江河"},"finish_reason":null,"logprobs":null}],"usage":null}"#.as_bytes());
        assert_eq!(stream.retained_bytes() - retained, "江河".len());
        stream.event(
            "",
            br#"{"choices":[{"index":0,"delta":{"content":"\nnext"}}]}"#,
        );
        stream.event("", br#"{"choices":[{"index":0,"delta":{"content":"!"},"finish_reason":"stop"}],"usage":{"total_tokens":42}}"#);
        let result: Value = serde_json::from_slice(&stream.into_response().unwrap()).unwrap();
        assert_eq!(result["id"], "first");
        assert_eq!(result["choices"][0]["message"]["content"], "江河\nnext!");
        assert_eq!(result["usage"]["total_tokens"], 42);
    }

    #[test]
    fn chat_text_fast_path_handles_service_tier_escapes_and_null_fields() {
        let mut stream = StreamProjection::default();
        stream.event(
            "",
            br#"{"id":"cmpl-1","object":"chat.completion.chunk","created":1,"model":"gpt-4o","service_tier":"default","choices":[{"index":0,"delta":{"role":"assistant","content":""},"logprobs":null,"finish_reason":null}]}"#,
        );
        let before = stream.retained_bytes();
        stream.event(
            "",
            br#"{"id":"cmpl-1","object":"chat.completion.chunk","created":1,"model":"gpt-4o","service_tier":"default","system_fingerprint":"fp_1","choices":[{"index":0,"delta":{"content":"hi\n\"ok\"","role":null,"refusal":null},"logprobs":null,"finish_reason":null}],"usage":null}"#,
        );
        assert_eq!(stream.retained_bytes() - before, "hi\n\"ok\"".len());
        // Non-null refusal must still fall back to full projection and be preserved.
        stream.event(
            "",
            br#"{"id":"cmpl-1","service_tier":"default","choices":[{"index":0,"delta":{"refusal":"sorry"},"finish_reason":null}]}"#,
        );
        stream.event(
            "",
            br#"{"id":"cmpl-1","service_tier":"default","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}"#,
        );
        let result: Value = serde_json::from_slice(&stream.into_response().unwrap()).unwrap();
        assert_eq!(result["service_tier"], "default");
        assert_eq!(result["choices"][0]["message"]["content"], "hi\n\"ok\"");
        assert_eq!(result["choices"][0]["message"]["refusal"], "sorry");
    }

    #[test]
    fn responses_text_delta_fast_path_matches_projection_and_rejects_duplicates() {
        let mut stream = StreamProjection::default();
        stream.event(
            "response.output_text.delta",
            br#"{"type":"response.output_text.delta","sequence_number":1,"item_id":"msg_1","output_index":0,"content_index":0,"delta":"Hello","logprobs":[],"obfuscation":"xyz"}"#,
        );
        stream.event(
            "response.output_text.delta",
            br#"{"output_index":0,"content_index":0,"delta":"\nworld!"}"#,
        );
        assert_eq!(stream.retained_bytes(), "Hello\nworld!".len());
        stream.event(
            "response.completed",
            br#"{"type":"response.completed","response":{"id":"resp_1","status":"completed","output":[]}}"#,
        );
        let result: Value = serde_json::from_slice(&stream.into_response().unwrap()).unwrap();
        assert_eq!(result["output"][0]["content"][0]["text"], "Hello\nworld!");

        // Duplicate keys on the Responses fast path must invalidate the stream.
        let mut dup = StreamProjection::default();
        dup.event(
            "response.output_text.delta",
            br#"{"type":"response.output_text.delta","delta":"a","d\u0065lta":"b"}"#,
        );
        dup.event(
            "response.completed",
            br#"{"type":"response.completed","response":{"id":"resp_1","status":"completed","output":[]}}"#,
        );
        assert!(dup.into_response().is_none());
    }

    #[test]
    fn text_deltas_cannot_hide_duplicates_or_extend_a_finished_choice() {
        let text = br#"{"choices":[{"index":0,"delta":{"content":"ok"}}]}"#;
        let done = br#"{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}"#;
        for data in [
            &br#"{"choices":[{"index":0,"delta":{"content":"a","c\u006fntent":"b"}}]}"#[..],
            br#"{"choices":[{"index":0,"delta":{"content":"a"}}],"usage":null,"usage":null}"#,
            br#"{"choices":[{"index":0,"delta":{"content":"a"}}]} true"#,
        ] {
            let mut stream = StreamProjection::default();
            for event in [&text[..], data, &done[..]] {
                let mut padded = event.to_vec();
                padded.resize(256, b' ');
                stream.event("", &padded);
            }
            assert!(stream.into_response().is_none());
        }
        let mut stream = StreamProjection::default();
        for event in [&text[..], &done[..], &text[..]] {
            let mut padded = event.to_vec();
            padded.resize(256, b' ');
            stream.event("", &padded);
        }
        assert!(stream.into_response().is_none());
    }

    #[test]
    fn positional_arrays_are_not_chat_text_objects() {
        let mut stream = StreamProjection::default();
        stream.event(
            "",
            br#"{"choices":[{"index":0,"delta":{"content":"first"}}]}"#,
        );
        let mut padded = br#"{"choices":[{"index":0,"delta":["ignored"]}]}"#.to_vec();
        padded.resize(256, b' ');
        stream.event("", &padded);
        stream.event(
            "",
            br#"{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}"#,
        );
        let result: Value = serde_json::from_slice(&stream.into_response().unwrap()).unwrap();
        assert_eq!(result["choices"][0]["message"]["content"], "first");
    }

    #[test]
    fn completed_responses_keep_bounded_identities_without_retaining_output() {
        for sparse in [false, true] {
            let mut projection = StreamProjection::default();
            let event = br#"{"type":"response.completed","response":{"id":"resp-a","status":"completed","conversation":{"ignored":[1,2,3],"id":"conv-a"},"output":[]}}"#;
            if sparse {
                projection.metadata_only("response.completed", &event[..]);
            } else {
                projection.event("response.completed", event);
            }
            assert_eq!(projection.response_ids(), (Some("resp-a"), Some("conv-a")));
        }
    }

    #[test]
    fn incomplete_and_malformed_identities_do_not_create_ownership() {
        for sparse in [false, true] {
            for event in [
                &br#"{"type":"response.incomplete","response":{"id":"resp-a","conversation":"conv-a","output":[]}}"#[..],
                &br#"{"type":"response.completed","response":{"id":{"id":"wrong-shape"},"conversation":{"id":"one","id":"two"},"output":[]}}"#[..],
            ] {
                let mut projection = StreamProjection::default();
                if sparse {
                    projection.metadata_only("message", event);
                } else {
                    projection.event("message", event);
                }
                assert_eq!(projection.response_ids(), (None, None));
            }
        }
    }
}
