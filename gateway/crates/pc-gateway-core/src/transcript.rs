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

//! 一个用户回合的规范化记录，供网关在回合结束时沉淀。
//!
//! 回合从最后一条非独立宿主提醒的用户消息开始，到不再调用工具的响应（终止响应）结束。记录保留这一回合里的：
//! 用户文本、其后的其他消息、工具调用的全部参数字段、工具输出与错误、推理的可见摘要、无法识别的条目，以及助手
//! 文本；字段不截断，步骤不省略。独立的宿主提醒、推理密文、各类 ID、状态、用量等传输元数据不进入记录，二进制数据（截图、
//! 图片、文件）记为带字节数的占位文本。用户文本取自注入前的请求，不含准备结果。
//!
//! 一段 Source 同时受 Atomic Memory 的估算 token 上限和 Source 正文字符上限约束。超过时按顺序拆成几段，
//! 每段都是独立的 Source，整个回合在一个批次中提交。

use crate::capture_coverage::declaration;
use crate::turn_message::{is_reminder_only, last_user_index};
use pc_gateway_protocol::{
    tool_fingerprint, CanonicalMessage, CanonicalRequest, OutputProtocol, Role, SseFramer,
    StreamProjection,
};
use serde::Serialize;
use serde_json::{Map, Value};

/// 投影名称，见捕获覆盖声明契约。
pub(crate) const PROJECTION: &str = "gateway-turn-text.v2";
/// 一段 Source 的估算 token 上限。Source 正文在 Core 的输入里是转义后的 JSON 字符串，这里按转义后的文本估算；
/// 50,000 个 token 至多 200,000 个字符，不超过 Source 正文的契约上限。Core 生效的 Atomic Memory 输入上限更小时
/// 以它为准（见 [`source_token_limit`]）。
pub const MAX_SOURCE_TOKENS: usize = 50_000;
/// 段的外层（kind、part、parts、括号与分隔符）占用的估算 token 余量。
const PART_ENVELOPE_TOKENS: usize = 200;
/// CaptureContentSourcesRequest 最多接受 128 段。按最大的段号预留外层字符数。
const MAX_BATCH_PARTS: usize = 128;
const PART_ENVELOPE_CHARS: usize =
    r#"{"kind":"gateway_turn","part":128,"parts":128,"steps":[]}"#.len();

/// 一段 Source 的估算 token 上限：Core 生效的 Atomic Memory 输入上限与 [`MAX_SOURCE_TOKENS`] 中较小的一个。Core
/// 没有报告上限时用 [`MAX_SOURCE_TOKENS`]。结果不小于段外层余量的两倍，这样每段总能放进内容。
pub fn source_token_limit(core_input_tokens: Option<u64>) -> usize {
    core_input_tokens
        .map_or(MAX_SOURCE_TOKENS, |limit| {
            usize::try_from(limit).unwrap_or(MAX_SOURCE_TOKENS)
        })
        .clamp(2 * PART_ENVELOPE_TOKENS, MAX_SOURCE_TOKENS)
}
/// Core 的字符估算：ASCII 字符 4 个单位，其他字符 16 个单位，每 16 个单位一个 token（与
/// `character_token_estimator` 一致：ASCII 4 字符一个 token，非 ASCII 1 字符一个 token）。
const UNITS_PER_TOKEN: usize = 16;

/// 文本作为 JSON 字符串转义后在 Core 估算中的单位数。
fn units(text: &str) -> usize {
    serde_json::to_string(text)
        .unwrap_or_default()
        .chars()
        .map(|c| if c.is_ascii() { 4 } else { 16 })
        .sum()
}

#[derive(Debug, PartialEq, Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum Step {
    ToolCall {
        name: String,
        arguments: String,
    },
    ToolOutput {
        output: String,
    },
    Assistant {
        text: String,
    },
    /// 用户消息之后、非助手角色的消息（如 developer、system）。
    Message {
        role: String,
        text: String,
    },
    /// 推理的可见摘要；推理密文不进入记录。
    ReasoningSummary {
        text: String,
    },
    /// 无法识别类型的条目，去掉 ID、状态和二进制数据后原样记录。
    Item {
        item_type: String,
        content: String,
    },
}

#[derive(Debug, Serialize)]
struct Transcript {
    kind: &'static str,
    user: String,
    steps: Vec<Step>,
    assistant: String,
}

/// Anthropic sends tool results in user-role messages, so they cannot start a new turn alone.
pub(crate) fn turn_start(request: &CanonicalRequest, protocol: OutputProtocol) -> Option<usize> {
    if protocol != OutputProtocol::AnthropicMessages {
        return last_user_index(request);
    }
    request.messages.iter().rposition(is_anthropic_prompt)
}

/// Consecutive user messages form one Messages turn. Keep the final prompt as
/// the injection/replay anchor and look back only within its uninterrupted run.
pub(crate) fn anthropic_user_run(
    request: &CanonicalRequest,
    anchor: usize,
) -> impl Iterator<Item = &CanonicalMessage> {
    let prompts = &request.messages[..=anchor];
    let run_start = prompts
        .iter()
        .rposition(|message| message.role != Role::User)
        .map_or(0, |index| index + 1);
    prompts[run_start..]
        .iter()
        .skip_while(|message| !is_anthropic_prompt(message))
        .filter(|message| !is_reminder_only(&message.content))
}

fn is_anthropic_prompt(message: &CanonicalMessage) -> bool {
    message.role == Role::User
        && !is_reminder_only(&message.content)
        && message.content.iter().any(|part| !is_tool_result(part))
}

fn is_tool_result(part: &Value) -> bool {
    part.get("type").and_then(Value::as_str) == Some("tool_result")
}

/// A model step can request several tools in a single reply. Use the last
/// call in that step as its branch identity, independent of tool result order.
pub(crate) fn parent_tool(request: &CanonicalRequest) -> Option<u64> {
    let mut result = None;
    let prompt = last_user_index(request)?;
    for message in request.messages[prompt + 1..].iter().rev() {
        match message.role {
            Role::Assistant => {
                if let Some(calls) = &message.tool_calls {
                    return calls.last()?.get("id")?.as_str().map(tool_fingerprint);
                }
            }
            Role::Tool => {
                if let Some(id) = &message.tool_call_id {
                    result.get_or_insert_with(|| tool_fingerprint(id));
                } else if let [item] = message.content.as_slice() {
                    match classify(item) {
                        ItemKind::ClientCall => {
                            return item
                                .get("call_id")
                                .or_else(|| item.get("id"))?
                                .as_str()
                                .map(tool_fingerprint)
                        }
                        ItemKind::CallOutput => {
                            if let Some(id) = item
                                .get("call_id")
                                .or_else(|| item.get("approval_request_id"))
                                .and_then(Value::as_str)
                            {
                                result.get_or_insert_with(|| tool_fingerprint(id));
                            }
                        }
                        ItemKind::Message if item["role"] == "user" => break,
                        _ => {}
                    }
                }
            }
            _ => {}
        }
    }
    result
}

/// Inspect terminal metadata without making another full copy of text, images or tool arguments.
#[derive(Default)]
pub(crate) struct ResponseState {
    pub complete: bool,
    pub terminal: bool,
    pub tools: Vec<Option<u64>>,
}

pub(crate) fn requested_chat_choices(request: &CanonicalRequest) -> Option<u64> {
    request.passthrough_fields.as_ref()?.get("n")?.as_u64()
}

#[derive(serde::Deserialize)]
struct ChatChoice<M> {
    index: Option<u64>,
    finish_reason: Option<String>,
    message: Option<M>,
}

impl<M> ChatChoice<M> {
    fn tool_finish(&self) -> bool {
        matches!(
            self.finish_reason.as_deref(),
            Some("tool_calls" | "function_call")
        )
    }

    fn complete(&self) -> bool {
        self.message.is_some()
            && self
                .finish_reason
                .as_deref()
                .is_some_and(pc_gateway_protocol::valid_chat_finish)
    }
}

/// Sort only the parsed choices, never the provider's wire response. The
/// requested count is untrusted and must not determine allocation size.
fn ordered_choices<M>(
    mut choices: Vec<ChatChoice<M>>,
    expected: u64,
) -> Option<Vec<ChatChoice<M>>> {
    if choices.len() as u64 != expected.max(1) {
        return None;
    }
    if choices.len() == 1 {
        // Some compatible providers omit the index when only one answer exists.
        return (choices[0].index.unwrap_or(0) == 0).then_some(choices);
    }
    choices.sort_unstable_by_key(|choice| choice.index);
    for (index, choice) in choices.iter().enumerate() {
        if choice.index != Some(index as u64) || !choice.complete() {
            return None;
        }
    }
    Some(choices)
}

pub(crate) fn response_state(bytes: &[u8], list_key: &str, expected: u64) -> ResponseState {
    #[derive(serde::Deserialize)]
    struct Response {
        status: Option<String>,
        output: Option<Vec<Item>>,
        choices: Option<Vec<ChatChoice<Message>>>,
    }
    #[derive(serde::Deserialize)]
    struct Item {
        #[serde(rename = "type")]
        kind: Option<String>,
        role: Option<String>,
        id: Option<String>,
        call_id: Option<String>,
    }
    #[derive(serde::Deserialize)]
    struct Tool {
        id: Option<String>,
    }
    #[derive(serde::Deserialize)]
    struct Message {
        tool_calls: Option<Vec<Tool>>,
        function_call: Option<serde::de::IgnoredAny>,
    }
    let Ok(response) = serde_json::from_slice::<Response>(bytes) else {
        return ResponseState::default();
    };
    if list_key == pc_gateway_protocol::RESPONSES_LIST_KEY {
        let complete = response.status.as_deref().is_none_or(|s| s == "completed")
            && response
                .output
                .as_ref()
                .is_some_and(|items| !items.is_empty());
        let terminal = complete
            && response.output.as_ref().is_some_and(|items| {
                items
                    .iter()
                    .any(|item| item.role.as_deref() == Some("assistant"))
                    && items.iter().all(|item| {
                        matches!(
                            classify_type(item.kind.as_deref().unwrap_or("message")),
                            ItemKind::Message
                                | ItemKind::Reasoning
                                | ItemKind::HostedCall
                                | ItemKind::Ignored
                        )
                    })
            });
        let tool = response.output.as_ref().and_then(|items| {
            let item = items.iter().rev().find(|item| {
                classify_type(item.kind.as_deref().unwrap_or("message")) == ItemKind::ClientCall
            })?;
            item.call_id
                .as_deref()
                .or(item.id.as_deref())
                .map(tool_fingerprint)
        });
        ResponseState {
            complete,
            terminal,
            tools: tool.map_or_else(Vec::new, |id| vec![Some(id)]),
        }
    } else {
        let Some(choices) = response
            .choices
            .and_then(|choices| ordered_choices(choices, expected))
        else {
            return ResponseState::default();
        };
        // Match parent_tool: one branch per choice, keyed by its last call.
        let mut tools = Vec::new();
        for choice in &choices {
            if let Some(message) = &choice.message {
                let last = message.tool_calls.as_ref().and_then(|calls| calls.last());
                if last.is_some() || message.function_call.is_some() || choice.tool_finish() {
                    tools.push(
                        last.and_then(|call| call.id.as_deref())
                            .map(tool_fingerprint),
                    );
                }
            }
        }
        let primary = &choices[0];
        ResponseState {
            complete: primary.complete(),
            terminal: primary.message.is_some()
                && primary.finish_reason.as_deref() == Some("stop")
                && tools.is_empty(),
            tools,
        }
    }
}

/// 回合的记录：放得下时是一段，否则按顺序拆成几段；以及投影的覆盖声明。
#[derive(Debug, PartialEq)]
pub(crate) struct TurnProjection {
    pub parts: Vec<String>,
    pub coverage: Value,
}

/// 响应是回合的终止响应时，返回该回合的规范化记录。响应仍需客户端执行工具、含有无法识别的条目或无法解析时
/// 返回 `None`：宁可不沉淀，也不把工具循环的中间响应当成回合结束。`source_tokens` 是一段 Source 的估算 token 上限。
pub(crate) fn turn_transcript(
    request: &CanonicalRequest,
    response: &str,
    content_type: &str,
    protocol: OutputProtocol,
    source_tokens: usize,
) -> Option<TurnProjection> {
    turn_transcript_limited(
        request,
        response,
        content_type,
        protocol,
        source_tokens,
        4 * MAX_SOURCE_TOKENS,
    )
}

/// Core 按 Source 正文的 Unicode 字符数校验长度，另按正文作为 JSON 字符串转义后的内容估算 token。
pub(crate) fn turn_transcript_limited(
    request: &CanonicalRequest,
    response: &str,
    content_type: &str,
    protocol: OutputProtocol,
    source_tokens: usize,
    max_chars: usize,
) -> Option<TurnProjection> {
    let mime = content_type.split(';').next()?.trim();
    let (final_steps, assistant) = if protocol == OutputProtocol::AnthropicMessages {
        anthropic_final(&serde_json::from_str(response).ok()?)?
    } else if protocol == OutputProtocol::OpenAiResponses {
        responses_final(&serde_json::from_str(response).ok()?)?
    } else {
        let expected = requested_chat_choices(request).unwrap_or(1);
        let text = if mime.eq_ignore_ascii_case("text/event-stream") {
            chat_stream_final_text(response, expected)?
        } else {
            chat_final_text(response.as_bytes(), expected)?
        };
        (Vec::new(), text)
    };
    let start = turn_start(request, protocol)?;
    let initial = &request.messages[start].content;
    let (user, mut steps) = if protocol == OutputProtocol::AnthropicMessages {
        let (results, prompt): (Vec<_>, Vec<_>) = anthropic_user_run(request, start)
            .flat_map(|message| &message.content)
            .partition(|part| is_tool_result(part));
        let prompt: Vec<_> = prompt.into_iter().map(anthropic_content).collect();
        (
            parts_text(&prompt),
            results
                .into_iter()
                .filter_map(|part| anthropic_step(part, Role::User))
                .collect(),
        )
    } else {
        (parts_text(initial), Vec::new())
    };
    steps.extend(
        request.messages[start + 1..]
            .iter()
            .filter(|m| {
                m.role != Role::User
                    || (protocol == OutputProtocol::AnthropicMessages
                        && !is_reminder_only(&m.content))
            })
            .flat_map(|m| match protocol {
                OutputProtocol::OpenAiChat => chat_steps(m),
                OutputProtocol::OpenAiResponses => m.content.iter().flat_map(item_steps).collect(),
                OutputProtocol::AnthropicMessages => m
                    .content
                    .iter()
                    .filter_map(|part| anthropic_step(part, m.role))
                    .collect(),
            }),
    );
    steps.extend(final_steps);
    let transcript = Transcript {
        kind: "gateway_turn",
        user,
        steps,
        assistant,
    };
    Some(TurnProjection {
        parts: split(&transcript, source_tokens, max_chars)?,
        coverage: declaration(PROJECTION, &[]),
    })
}

/// 整条记录放得下时原样返回一段。否则拆成按顺序编号的几段，每段的估算规模都不超过 `source_tokens`：每段是
/// `{"kind": "gateway_turn", "part": i, "parts": n, "steps": [...]}`，用户文本作为第一段的第一个步骤（`user`），
/// 助手文本作为最后一段的最后一个步骤；单个步骤放不下时，它最长的文本字段拆成连续的几个同类步骤，后续部分带
/// `"continued": true`，断点优先落在换行处。
fn split(transcript: &Transcript, source_tokens: usize, max_chars: usize) -> Option<Vec<String>> {
    let budget = source_tokens.saturating_mul(UNITS_PER_TOKEN);
    let whole = serde_json::to_string(transcript).ok()?;
    let chars = whole.chars().count();
    if chars <= max_chars && units(&whole) <= budget {
        return Some(vec![whole]);
    }
    // 分段只会增加外层开销。极小的字符限制不应让单次请求产生大量无法提交的小段。
    if chars > max_chars.saturating_mul(MAX_BATCH_PARTS) {
        return None;
    }
    let budget = budget.checked_sub(PART_ENVELOPE_TOKENS * UNITS_PER_TOKEN)?;
    let char_budget = max_chars.checked_sub(PART_ENVELOPE_CHARS)?;
    let mut entries = vec![serde_json::json!({"type": "user", "text": transcript.user})];
    for step in &transcript.steps {
        entries.push(serde_json::to_value(step).ok()?);
    }
    entries.push(serde_json::json!({"type": "assistant", "text": transcript.assistant}));
    let mut groups: Vec<Vec<Value>> = vec![Vec::new()];
    let mut used = 0;
    let mut used_chars = 0;
    for entry in entries {
        for piece in fit(entry, budget, char_budget)? {
            let json = piece.to_string();
            let size = units(&json) + 4;
            let chars = json.chars().count();
            if (used + size > budget || used_chars + chars > char_budget)
                && !groups.last()?.is_empty()
            {
                if groups.len() == MAX_BATCH_PARTS {
                    return None;
                }
                groups.push(Vec::new());
                used = 0;
                used_chars = 0;
            }
            used += size;
            used_chars += chars + 1; // 下一步之前的逗号。
            groups.last_mut()?.push(piece);
        }
    }
    let count = groups.len();
    groups
        .into_iter()
        .enumerate()
        .map(|(index, steps)| {
            serde_json::to_string(&serde_json::json!({
                "kind": "gateway_turn",
                "part": index + 1,
                "parts": count,
                "steps": steps,
            }))
            .ok()
        })
        .collect()
}

/// 把一个放不下的步骤按其最长的字符串字段拆成连续的几个步骤，每个的估算单位数都不超过 `budget`。断点落在
/// 最后一个换行之后；只有一行自身就放不下时才在行内断开。
fn fit(mut entry: Value, budget: usize, char_budget: usize) -> Option<Vec<Value>> {
    let json = entry.to_string();
    if json.chars().count() <= char_budget && units(&json) < budget {
        return Some(vec![entry]);
    }
    let key = entry
        .as_object()?
        .iter()
        .filter(|(key, _)| *key != "type")
        .filter_map(|(key, value)| Some((key, value.as_str()?.len())))
        .max_by_key(|(_, len)| *len)?
        .0
        .clone();
    // 只复制空壳，避免每次截取小段都复制整条长文本。
    let Value::String(text) = std::mem::replace(&mut entry[&key], Value::from("")) else {
        return None;
    };
    entry["continued"] = Value::from(true);
    let shell = entry.to_string();
    let room = budget.checked_sub(units(&shell))?;
    let char_room = char_budget.checked_sub(shell.chars().count())?;
    let mut pieces = Vec::new();
    let mut remaining = text.as_str();
    while !remaining.is_empty() {
        if pieces.len() == MAX_BATCH_PARTS {
            return None;
        }
        let (mut used, mut chars, mut end, mut line) = (0, 0, 0, 0);
        for (offset, c) in remaining.char_indices() {
            // 字符数按步骤 JSON 的一次转义计算，token 单位数还需计入外层 Source 字符串的转义。
            let (width, cost) = match c {
                '"' | '\\' => (2, 16),
                '\n' | '\r' | '\t' | '\u{08}' | '\u{0c}' => (2, 12),
                '\0'..='\u{1f}' => (6, 28),
                c if c.is_ascii() => (1, 4),
                _ => (1, 16),
            };
            if used + cost > room || chars + width > char_room {
                if line > 0 {
                    end = line;
                }
                break;
            }
            used += cost;
            chars += width;
            end = offset + c.len_utf8();
            if c == '\n' {
                line = end;
            }
        }
        if end == 0 {
            return None;
        }
        let mut piece = entry.clone();
        if pieces.is_empty() {
            piece.as_object_mut()?.remove("continued");
        }
        piece[&key] = Value::from(&remaining[..end]);
        remaining = &remaining[end..];
        pieces.push(piece);
    }
    (!pieces.is_empty()).then_some(pieces)
}

/// Capture the primary answer only after all choices are free of client tools.
fn chat_final_text(response: &[u8], expected: u64) -> Option<String> {
    #[derive(serde::Deserialize)]
    struct Chat {
        choices: Vec<ChatChoice<Value>>,
    }
    let chat = serde_json::from_slice::<Chat>(response).ok()?;
    let choices = ordered_choices(chat.choices, expected)?;
    let choice = choices.first()?;
    let message = choice.message.as_ref()?;
    if !message.is_object()
        || choice
            .finish_reason
            .as_deref()
            .is_some_and(|reason| reason != "stop")
        || choices
            .iter()
            .any(|c| c.tool_finish() || c.message.as_ref().is_some_and(chat_has_tool_call))
    {
        return None;
    }
    chat_message_text(message)
}

/// Preserve each visible channel without promoting audio or refusals to
/// ordinary Chat content. A missing transcript would make the Source partial.
fn chat_message_text(message: &Value) -> Option<String> {
    let mut text = content_text(message.get("content"));
    let mut append = |part: &str| {
        if !part.is_empty() {
            if !text.is_empty() {
                text.push('\n');
            }
            text.push_str(part);
        }
    };
    if !message["audio"].is_null() {
        let transcript = message["audio"]["transcript"].as_str()?;
        if transcript.trim().is_empty() {
            return None;
        }
        append(transcript);
    }
    if !message["refusal"].is_null() {
        append(message["refusal"].as_str()?);
    }
    Some(text)
}

fn anthropic_final(response: &Value) -> Option<(Vec<Step>, String)> {
    if response.get("type")?.as_str()? != "message"
        || !matches!(
            response.get("stop_reason")?.as_str()?,
            "end_turn" | "stop_sequence" | "refusal"
        )
    {
        return None;
    }
    let blocks = response.get("content")?.as_array()?;
    let assistant: String = blocks.iter().filter_map(anthropic_text).collect();
    let steps = blocks
        .iter()
        .filter(|block| anthropic_text(block).is_none())
        .filter_map(|part| anthropic_step(part, Role::Assistant))
        .collect();
    Some((steps, assistant))
}

fn anthropic_text(block: &Value) -> Option<&str> {
    if block.get("type")?.as_str()? != "text" {
        return None;
    }
    block.get("text")?.as_str()
}

fn anthropic_step(block: &Value, role: Role) -> Option<Step> {
    if let Some(text) = block.as_str().or_else(|| anthropic_text(block)) {
        let text = text.into();
        return Some(if role == Role::Assistant {
            Step::Assistant { text }
        } else {
            Step::Message {
                role: role_name(&role),
                text,
            }
        });
    }
    let kind = block.get("type")?.as_str()?;
    match kind {
        "thinking" | "redacted_thinking" => None,
        "tool_use" | "server_tool_use" | "mcp_tool_use" => Some(Step::ToolCall {
            name: block.get("name")?.as_str()?.into(),
            arguments: without_binary(block.get("input")?).to_string(),
        }),
        "tool_result" => {
            let mut fields = keep_keys(block, &["content", "is_error"]);
            if let Some(Value::Array(content)) = fields.get_mut("content") {
                *content = content.iter().map(anthropic_content).collect();
            }
            Some(Step::ToolOutput {
                output: fields_text(&fields),
            })
        }
        _ => Some(Step::Item {
            item_type: kind.into(),
            content: anthropic_content(&drop_keys(
                block,
                &["type", "id", "tool_use_id", "cache_control"],
            ))
            .to_string(),
        }),
    }
}

// Anthropic binary sources contain bare base64 instead of a data URL, and nest
// inside tool results (for example a PDF web_fetch_tool_result under `content.source`).
fn anthropic_content(block: &Value) -> Value {
    let mut projected = without_binary(block);
    scrub_binary_sources(&mut projected);
    projected
}

fn scrub_binary_sources(value: &mut Value) {
    match value {
        Value::Object(fields) => {
            for (key, field) in fields {
                if key == "source" {
                    scrub_base64_source(field);
                }
                scrub_binary_sources(field);
            }
        }
        Value::Array(items) => items.iter_mut().for_each(scrub_binary_sources),
        _ => {}
    }
}

fn scrub_base64_source(source: &mut Value) {
    if source.get("type").and_then(Value::as_str) == Some("base64") {
        if let Some(length) = source.get("data").and_then(Value::as_str).map(str::len) {
            source["data"] = format!("[base64 data omitted: {length} bytes]").into();
        }
    }
}

fn chat_has_tool_call(message: &Value) -> bool {
    let calls = message.get("tool_calls").and_then(Value::as_array);
    calls.is_some_and(|calls| !calls.is_empty())
        || message
            .get("function_call")
            .is_some_and(|call| !call.is_null())
}

/// Project the primary choice of an approved Chat stream once it has a terminal finish reason.
fn chat_stream_final_text(response: &str, expected: u64) -> Option<String> {
    let response = response.strip_prefix('\u{feff}').unwrap_or(response);
    let mut framer = SseFramer::default();
    let mut projection = StreamProjection::default();
    projection.expect_chat_choices(expected);
    for line in response.split_inclusive('\n') {
        if !matches!(line, "\n" | "\r\n") {
            framer.push(line.as_bytes());
            continue;
        }
        // Use the same completed-event projection as independent Chat delivery.
        for event in framer.finish() {
            projection.event(event.event.as_deref().unwrap_or_default(), &event.data);
        }
    }
    chat_final_text(&projection.into_response()?, expected)
}

/// Responses 条目按语义分类。
#[derive(Debug, PartialEq)]
enum ItemKind {
    Message,
    /// 推理条目：密文不进入记录，可见摘要记为步骤；不影响回合是否结束。
    Reasoning,
    /// MCP 工具清单：不进入记录，也不影响回合是否结束。
    Ignored,
    /// 服务商在同一响应内执行完毕的内置工具，结果随条目返回，客户端不需要再发请求。
    HostedCall,
    /// 需要客户端执行的工具调用（`*_call`、MCP 审批请求）。
    ClientCall,
    /// 客户端回传的工具结果（`*_call_output`、MCP 审批答复）。
    CallOutput,
    Unknown,
}

const HOSTED_CALLS: &[&str] = &[
    "web_search_call",
    "file_search_call",
    "code_interpreter_call",
    "image_generation_call",
    "mcp_call",
];

fn classify(item: &Value) -> ItemKind {
    classify_type(
        item.get("type")
            .and_then(Value::as_str)
            .unwrap_or("message"),
    )
}

fn classify_type(kind: &str) -> ItemKind {
    match kind {
        "message" => ItemKind::Message,
        "reasoning" => ItemKind::Reasoning,
        "mcp_list_tools" => ItemKind::Ignored,
        kind if HOSTED_CALLS.contains(&kind) => ItemKind::HostedCall,
        kind if kind.ends_with("_call_output") || kind == "mcp_approval_response" => {
            ItemKind::CallOutput
        }
        kind if kind.ends_with("_call") || kind == "mcp_approval_request" => ItemKind::ClientCall,
        _ => ItemKind::Unknown,
    }
}

/// Responses 终止响应：output 只含助手消息、推理、可忽略的条目和已在响应内完成的内置工具。
/// 需要客户端执行的调用或无法识别的条目都表示回合尚未结束。
fn responses_final(response: &Value) -> Option<(Vec<Step>, String)> {
    if matches!(
        response.get("status").and_then(Value::as_str),
        Some("queued" | "in_progress")
    ) {
        return None;
    }
    let output = response.get("output")?.as_array()?;
    let mut steps = Vec::new();
    let mut texts = Vec::new();
    for item in output {
        match classify(item) {
            ItemKind::Message => texts.extend(assistant_text(item)),
            ItemKind::Reasoning | ItemKind::Ignored | ItemKind::HostedCall => {
                steps.extend(item_steps(item))
            }
            ItemKind::ClientCall | ItemKind::CallOutput | ItemKind::Unknown => return None,
        }
    }
    Some((steps, texts.join("\n")))
}

fn assistant_text(item: &Value) -> Option<String> {
    (item.get("role").and_then(Value::as_str) == Some("assistant"))
        .then(|| content_text(item.get("content")))
}

fn chat_steps(message: &CanonicalMessage) -> Vec<Step> {
    match message.role {
        Role::Assistant => {
            let mut steps = Vec::new();
            let text = parts_text(&message.content);
            if !text.is_empty() {
                steps.push(Step::Assistant { text });
            }
            for call in message.tool_calls.iter().flatten() {
                let function = call.get("function");
                let named = function
                    .and_then(|value| value.get("name"))
                    .and_then(Value::as_str);
                let arguments = function.and_then(|value| value.get("arguments"));
                // 标准函数调用记名称与参数字符串；其他形态的调用整体记录。
                let (name, arguments) = match (named, arguments.and_then(Value::as_str)) {
                    (Some(name), Some(arguments)) => (name.to_owned(), arguments.to_owned()),
                    _ => (
                        named
                            .or_else(|| call.get("type").and_then(Value::as_str))
                            .unwrap_or_default()
                            .to_owned(),
                        without_binary(&drop_keys(call, &["id"])).to_string(),
                    ),
                };
                steps.push(Step::ToolCall { name, arguments });
            }
            steps
        }
        Role::Tool => vec![Step::ToolOutput {
            output: parts_text(&message.content),
        }],
        Role::User => Vec::new(),
        _ => {
            let text = parts_text(&message.content);
            (!text.is_empty())
                .then(|| Step::Message {
                    role: role_name(&message.role),
                    text,
                })
                .into_iter()
                .collect()
        }
    }
}

fn role_name(role: &Role) -> String {
    serde_json::to_value(role)
        .ok()
        .and_then(|value| value.as_str().map(str::to_owned))
        .unwrap_or_default()
}

/// 调用条目里不属于参数的字段：标识、状态、名称和随条目返回的结果。
const CALL_METADATA: &[&str] = &["id", "call_id", "status", "type", "name"];
/// 内置工具随条目返回的结果字段。
const CALL_RESULTS: &[&str] = &["output", "outputs", "results", "error"];

/// 一个 Responses 条目在记录中的步骤。工具调用取名称（没有名称时用条目类型）和全部参数字段：只有一个参数字段时
/// 记它的文本，否则记这些字段组成的 JSON 对象；内置工具随条目返回的结果与错误作为工具输出。条目 ID、`call_id`、
/// 状态等字段不进入记录。
fn item_steps(item: &Value) -> Vec<Step> {
    match classify(item) {
        ItemKind::Message => {
            let role = item
                .get("role")
                .and_then(Value::as_str)
                .unwrap_or("assistant");
            let text = content_text(item.get("content"));
            if text.is_empty() {
                Vec::new()
            } else if role == "assistant" {
                vec![Step::Assistant { text }]
            } else {
                vec![Step::Message {
                    role: role.to_owned(),
                    text,
                }]
            }
        }
        ItemKind::Reasoning => {
            let text = item
                .get("summary")
                .and_then(Value::as_array)
                .map(|parts| parts_text(parts))
                .unwrap_or_default();
            (!text.is_empty())
                .then_some(Step::ReasoningSummary { text })
                .into_iter()
                .collect()
        }
        ItemKind::ClientCall | ItemKind::HostedCall => {
            let name = item
                .get("name")
                .and_then(Value::as_str)
                .or_else(|| item.get("type").and_then(Value::as_str))
                .unwrap_or_default()
                .to_owned();
            let mut excluded: Vec<&str> =
                CALL_METADATA.iter().chain(CALL_RESULTS).copied().collect();
            let mut results = keep_keys(item, CALL_RESULTS);
            if let (Some("image_generation_call"), Some(data)) =
                (item["type"].as_str(), item["result"].as_str())
            {
                excluded.push("result");
                results["result"] = omitted_data("image", data).into();
            }
            let mut steps = vec![Step::ToolCall {
                name,
                arguments: fields_text(&drop_keys(item, &excluded)),
            }];
            if results.as_object().is_some_and(|fields| !fields.is_empty()) {
                steps.push(Step::ToolOutput {
                    output: fields_text(&results),
                });
            }
            steps
        }
        ItemKind::CallOutput => vec![Step::ToolOutput {
            output: fields_text(&drop_keys(item, &["id", "call_id", "status", "type"])),
        }],
        ItemKind::Ignored => Vec::new(),
        ItemKind::Unknown => vec![Step::Item {
            item_type: item
                .get("type")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_owned(),
            content: without_binary(&drop_keys(item, &["id", "status", "type"])).to_string(),
        }],
    }
}

/// 一组字段的文本：只有一个非空字段时记它的文本，否则记整个对象（二进制数据换成占位文本）。
fn fields_text(fields: &Value) -> String {
    let present: Vec<&Value> = fields
        .as_object()
        .map(|map| map.values().filter(|value| !value.is_null()).collect())
        .unwrap_or_default();
    match present.as_slice() {
        [] => String::new(),
        [value] => value_text(value),
        _ => without_binary(fields).to_string(),
    }
}

fn drop_keys(item: &Value, keys: &[&str]) -> Value {
    let fields: Map<String, Value> = item
        .as_object()
        .map(|map| {
            map.iter()
                .filter(|(key, _)| !keys.contains(&key.as_str()))
                .map(|(key, value)| (key.clone(), value.clone()))
                .collect()
        })
        .unwrap_or_default();
    Value::Object(fields)
}

fn keep_keys(item: &Value, keys: &[&str]) -> Value {
    let fields: Map<String, Value> = item
        .as_object()
        .map(|map| {
            map.iter()
                .filter(|(key, value)| keys.contains(&key.as_str()) && !value.is_null())
                .map(|(key, value)| (key.clone(), value.clone()))
                .collect()
        })
        .unwrap_or_default();
    Value::Object(fields)
}

/// 字段的可读文本：字符串原样，内容块数组取其文本；其余结构序列化为 JSON，其中的 `data:` URL
/// （截图、图片等二进制内容）替换为占位文本。
fn value_text(value: &Value) -> String {
    match value {
        Value::String(text) if text.starts_with("data:") => binary_placeholder(text),
        Value::String(text) => text.clone(),
        Value::Array(parts) if !parts_text(parts).is_empty() => parts_text(parts),
        other => without_binary(other).to_string(),
    }
}

fn without_binary(value: &Value) -> Value {
    match value {
        Value::String(text) if text.starts_with("data:") => Value::from(binary_placeholder(text)),
        Value::Array(items) => Value::Array(items.iter().map(without_binary).collect()),
        Value::Object(map) => Value::Object(
            map.iter()
                .map(|(key, value)| (key.clone(), without_binary(value)))
                .collect(),
        ),
        other => other.clone(),
    }
}

fn binary_placeholder(data_url: &str) -> String {
    let media = data_url
        .strip_prefix("data:")
        .and_then(|rest| rest.split([';', ',']).next())
        .filter(|media| !media.is_empty())
        .unwrap_or("binary");
    omitted_data(media, data_url)
}

/// Count bytes of the omitted wire value, including any encoding.
fn omitted_data(media: &str, data: &str) -> String {
    format!("[{media} data omitted: {} bytes]", data.len())
}

/// 字符串或内容块数组中的文本。
fn content_text(content: Option<&Value>) -> String {
    match content {
        Some(Value::String(text)) => text.clone(),
        Some(Value::Array(parts)) => parts_text(parts),
        _ => String::new(),
    }
}

/// 内容块的文本。图片、文件等非文本块记为占位文本：有 URL 或文件名时带上，内联数据只记字节数；其余的块记为
/// 它的 JSON。
fn parts_text(parts: &[Value]) -> String {
    let texts: Vec<String> = parts
        .iter()
        .filter_map(|part| match part {
            Value::String(text) => Some(text.clone()),
            _ => match part.get("type").and_then(Value::as_str) {
                Some("text" | "input_text" | "output_text" | "summary_text") => {
                    part.get("text").and_then(Value::as_str).map(str::to_owned)
                }
                Some("input_audio") => {
                    let mut captured = without_binary(part);
                    if let Some(data) = part["input_audio"]["data"].as_str() {
                        captured["input_audio"]["data"] = omitted_data("audio", data).into();
                    }
                    Some(captured.to_string())
                }
                Some(kind) => Some(match first_text(part, &["image_url", "file_url", "url"]) {
                    Some(url) if url.starts_with("data:") => binary_placeholder(&url),
                    Some(url) => format!("[{kind}: {url}]"),
                    None => match first_text(part, &["filename", "file_id"]) {
                        Some(name) => format!("[{kind}: {name}]"),
                        // 没有文本、URL 或文件名的块原样记录，其中的可见文本（如代码解释器的日志）不丢失。
                        None => without_binary(part).to_string(),
                    },
                }),
                None => None,
            },
        })
        .collect();
    texts.join("\n")
}

fn first_text(part: &Value, keys: &[&str]) -> Option<String> {
    keys.iter().find_map(|key| match part.get(*key) {
        Some(Value::String(text)) => Some(text.clone()),
        Some(Value::Object(inner)) => inner.get("url").and_then(Value::as_str).map(str::to_owned),
        _ => None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn chat_turn(outputs: &[String]) -> CanonicalRequest {
        let message = |role, content: Vec<Value>, tool_calls| CanonicalMessage {
            role,
            content,
            content_null: false,
            tool_calls,
            extra_fields: Default::default(),
            tool_call_id: None,
        };
        let mut messages = vec![message(Role::User, vec![Value::from("task")], None)];
        for output in outputs {
            messages.push(message(
                Role::Assistant,
                Vec::new(),
                Some(vec![
                    serde_json::json!({"function": {"name": "read", "arguments": "{}"}}),
                ]),
            ));
            messages.push(message(
                Role::Tool,
                vec![Value::from(output.as_str())],
                None,
            ));
        }
        serde_json::from_value(serde_json::json!({
            "model": "m",
            "messages": messages,
            "output_limits": {"max_output_tokens": null}
        }))
        .unwrap()
    }

    fn item(value: Value) -> CanonicalMessage {
        CanonicalMessage {
            role: Role::Tool,
            content: vec![value],
            content_null: false,
            tool_calls: None,
            extra_fields: Default::default(),
            tool_call_id: None,
        }
    }

    const FINAL: &str = r#"{"choices":[{"message":{"role":"assistant","content":"done"}}]}"#;
    const RESPONSES_FINAL: &str = r#"{"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"done"}]}]}"#;

    fn single(projection: &TurnProjection) -> Value {
        assert_eq!(projection.parts.len(), 1);
        serde_json::from_str(&projection.parts[0]).unwrap()
    }

    #[test]
    fn chat_audio_needs_a_transcript_for_complete_capture_in_both_formats() {
        let request = chat_turn(&[]);
        for transcript in [Some("spoken answer"), None, Some(" ")] {
            let message = serde_json::json!({
                "role":"assistant", "content":null,
                "audio":{"data":"YWJj","id":"audio-1","transcript":transcript}
            });
            let json = serde_json::json!({"choices":[{
                "index":0, "message":message, "finish_reason":"stop"
            }]});
            let chunk = serde_json::json!({"choices":[{
                "index":0, "delta":message, "finish_reason":"stop"
            }]});
            let stream = format!("data: {chunk}\n\ndata: [DONE]\n\n");
            for (body, mime) in [
                (json.to_string(), "application/json"),
                (stream, "text/event-stream"),
            ] {
                let captured = turn_transcript(
                    &request,
                    &body,
                    mime,
                    OutputProtocol::OpenAiChat,
                    MAX_SOURCE_TOKENS,
                );
                if transcript == Some("spoken answer") {
                    assert_eq!(single(&captured.unwrap())["assistant"], "spoken answer");
                } else {
                    assert!(captured.is_none());
                }
            }
        }
    }

    #[test]
    fn captured_chat_audio_keeps_the_format_and_omits_the_encoded_data() {
        let mut request = chat_turn(&[]);
        request.messages[0].content = vec![
            serde_json::json!({"type": "text", "text": "Transcribe VE9LRU4="}),
            serde_json::json!({"type": "input_audio", "input_audio": {"format": "wav", "data": "UklGRg=="}}),
        ];
        let transcript = single(
            &turn_transcript(
                &request,
                FINAL,
                "application/json",
                OutputProtocol::OpenAiChat,
                MAX_SOURCE_TOKENS,
            )
            .unwrap(),
        );
        let (prompt, part) = transcript["user"]
            .as_str()
            .unwrap()
            .split_once('\n')
            .unwrap();
        assert_eq!(prompt, "Transcribe VE9LRU4=");
        assert_eq!(
            serde_json::from_str::<Value>(part).unwrap(),
            serde_json::json!({"type": "input_audio", "input_audio": {
                "format": "wav", "data": "[audio data omitted: 8 bytes]"
            }})
        );
        assert_eq!(transcript["assistant"], "done");
    }

    #[test]
    fn captured_generated_image_keeps_the_call_and_omits_the_encoded_result() {
        let response = serde_json::json!({"output": [
            {"type": "image_generation_call", "status": "completed", "revised_prompt": "one pixel",
             "result": "iVBORw0KGgo="},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}
        ]});
        let transcript = single(
            &turn_transcript(
                &chat_turn(&[]),
                &response.to_string(),
                "application/json",
                OutputProtocol::OpenAiResponses,
                MAX_SOURCE_TOKENS,
            )
            .unwrap(),
        );
        assert_eq!(
            transcript["steps"],
            serde_json::json!([
                {"type": "tool_call", "name": "image_generation_call", "arguments": "one pixel"},
                {"type": "tool_output", "output": "[image data omitted: 12 bytes]"}
            ])
        );
        assert_eq!(transcript["assistant"], "done");
    }

    #[test]
    fn a_turn_is_recorded_in_full_and_declares_the_complete_projection() {
        let long = "文".repeat(10_000);
        let projection = turn_transcript(
            &chat_turn(std::slice::from_ref(&long)),
            FINAL,
            "application/json",
            OutputProtocol::OpenAiChat,
            MAX_SOURCE_TOKENS,
        )
        .unwrap();
        let transcript = single(&projection);
        assert_eq!(transcript["user"], "task");
        assert_eq!(
            transcript["steps"][1]["output"], long,
            "no field is truncated"
        );
        assert_eq!(transcript["assistant"], "done");
        assert_eq!(
            projection.coverage,
            serde_json::json!({
                "schema": "powercontext.capture-coverage.v1", "projection": "gateway-turn-text.v2",
                "unit": "gateway_turn_projection", "status": "complete", "reasons": []
            })
        );
    }

    #[test]
    fn a_part_follows_a_lower_core_input_limit() {
        assert_eq!(source_token_limit(None), MAX_SOURCE_TOKENS);
        assert_eq!(source_token_limit(Some(64_000)), MAX_SOURCE_TOKENS);
        assert_eq!(source_token_limit(Some(24_000)), 24_000);
        let outputs: Vec<String> = (0..4).map(|_| "x".repeat(60_000)).collect();
        let request = chat_turn(&outputs);
        // 这个回合约 60,000 个 token：上限 50,000 时两段，上限 24,000 时每段不超过 24,000。
        let at = |limit| {
            turn_transcript(
                &request,
                FINAL,
                "application/json",
                OutputProtocol::OpenAiChat,
                source_token_limit(limit),
            )
            .unwrap()
            .parts
        };
        assert_eq!(at(None).len(), 2);
        let parts = at(Some(24_000));
        assert!(parts.len() >= 3);
        assert!(parts
            .iter()
            .all(|part| units(part) <= 24_000 * UNITS_PER_TOKEN));
    }

    #[test]
    fn a_short_turn_uses_the_exact_character_limit_before_reserving_space_for_parts() {
        let mut request = chat_turn(&[]);
        request.messages[0].content = vec![Value::from("中文🌏")];
        let project = |chars| {
            turn_transcript_limited(
                &request,
                FINAL,
                "application/json",
                OutputProtocol::OpenAiChat,
                MAX_SOURCE_TOKENS,
                chars,
            )
        };
        let whole = project(512).unwrap();
        assert_eq!(single(&whole)["user"], "中文🌏");
        let chars = whole.parts[0].chars().count();
        assert!(chars < whole.parts[0].len());
        assert_eq!(project(chars), Some(whole));
        assert!(project(chars - 1).is_none());
    }

    #[test]
    fn a_small_source_fits_both_limits_without_losing_escaped_or_non_ascii_text() {
        let output = format!(
            "{}\n{}{}",
            "x".repeat(1_200),
            "中文🌏".repeat(600),
            "\"\\\t\r\n\u{08}\u{0c}\u{01}".repeat(130)
        );
        let request = chat_turn(std::slice::from_ref(&output));
        for tokens in [400, MAX_SOURCE_TOKENS] {
            let projection = turn_transcript_limited(
                &request,
                FINAL,
                "application/json",
                OutputProtocol::OpenAiChat,
                tokens,
                512,
            )
            .unwrap();
            let count = projection.parts.len();
            assert!(count > 1);
            let mut restored = String::new();
            for (index, part) in projection.parts.iter().enumerate() {
                assert!(part.chars().count() <= 512);
                assert!(units(part) <= tokens * UNITS_PER_TOKEN);
                let part: Value = serde_json::from_str(part).unwrap();
                assert_eq!(part["part"], index + 1);
                assert_eq!(part["parts"], count);
                for step in part["steps"].as_array().unwrap() {
                    if step["type"] == "tool_output" {
                        assert_eq!(step["continued"] == true, !restored.is_empty());
                        restored.push_str(step["output"].as_str().unwrap());
                    }
                }
            }
            assert_eq!(restored, output);
        }
    }

    #[test]
    fn impossible_char_or_batch_limits_skip_the_entire_turn() {
        let request = chat_turn(&["x".repeat(60_000)]);
        for chars in [0, 1, 104, 512] {
            assert!(turn_transcript_limited(
                &request,
                FINAL,
                "application/json",
                OutputProtocol::OpenAiChat,
                MAX_SOURCE_TOKENS,
                chars
            )
            .is_none());
        }
        let request = chat_turn(&["\0".repeat(8)]);
        assert!(turn_transcript_limited(
            &request,
            FINAL,
            "application/json",
            OutputProtocol::OpenAiChat,
            MAX_SOURCE_TOKENS,
            104
        )
        .is_none());
    }

    #[test]
    fn an_oversized_turn_is_split_in_order_without_losing_anything() {
        let outputs: Vec<String> = (0..12)
            .map(|i| format!("{i:02}{}", "x".repeat(30_000)))
            .collect();
        let mut request = chat_turn(&outputs);
        // 一个单独就放不下的工具输出，拆成连续的几个步骤。
        request.messages.push(request.messages[1].clone());
        request.messages.push(request.messages[2].clone());
        let huge = "y\n".repeat(MAX_SOURCE_TOKENS * 3);
        request.messages.last_mut().unwrap().content = vec![Value::from(huge.as_str())];
        let projection = turn_transcript(
            &request,
            FINAL,
            "application/json",
            OutputProtocol::OpenAiChat,
            MAX_SOURCE_TOKENS,
        )
        .unwrap();
        let count = projection.parts.len();
        assert!(count > 2);
        let mut entries = Vec::new();
        for (index, part) in projection.parts.iter().enumerate() {
            assert!(
                units(part) <= MAX_SOURCE_TOKENS * UNITS_PER_TOKEN,
                "each part fits the Source size limit"
            );
            let part: Value = serde_json::from_str(part).unwrap();
            assert_eq!(part["kind"], "gateway_turn");
            assert_eq!(part["part"], index + 1);
            assert_eq!(part["parts"], count);
            entries.extend(part["steps"].as_array().unwrap().clone());
        }
        assert_eq!(
            entries.first().unwrap(),
            &serde_json::json!({"type": "user", "text": "task"})
        );
        assert_eq!(
            entries.last().unwrap(),
            &serde_json::json!({"type": "assistant", "text": "done"})
        );
        let outputs: Vec<&str> = entries
            .iter()
            .filter(|entry| entry["type"] == "tool_output")
            .map(|entry| entry["output"].as_str().unwrap())
            .collect();
        for (i, output) in outputs.iter().take(12).enumerate() {
            assert!(output.starts_with(&format!("{i:02}")));
        }
        assert_eq!(
            outputs[12..].concat(),
            huge,
            "the oversized output is kept whole, in order"
        );
        assert!(
            outputs[12..].iter().all(|piece| piece.ends_with('\n')),
            "an oversized output is cut at line breaks"
        );
        assert!(entries
            .iter()
            .filter(|entry| entry["type"] == "tool_output")
            .skip(13)
            .all(|entry| entry["continued"] == true));
    }

    #[test]
    fn responses_items_keep_every_field_the_model_read() {
        let mut request = chat_turn(&[]);
        request.messages.extend([
            item(serde_json::json!({"type": "message", "role": "developer",
                "content": [{"type": "input_text", "text": "Run tests before finishing."}]})),
            item(serde_json::json!({"type": "reasoning", "encrypted_content": "gAAAA",
                "summary": [{"type": "summary_text", "text": "Checking the loader."}]})),
            item(serde_json::json!({"type": "apply_patch_call", "id": "ap_1", "call_id": "call_1", "status": "completed",
                "operation": {"type": "update_file", "path": "a.py", "diff": "@@\n-old\n+new"}})),
            item(serde_json::json!({"type": "apply_patch_call_output", "call_id": "call_1", "output": "patched"})),
            item(serde_json::json!({"type": "computer_call_output", "call_id": "call_2",
                "output": {"type": "computer_screenshot", "image_url": "data:image/png;base64,AAAA"}})),
            item(serde_json::json!({"type": "function_call_output", "call_id": "call_3",
                "output": [{"type": "input_image", "image_url": "https://example.com/a.png"}]})),
            item(serde_json::json!({"type": "mcp_approval_response", "approval_request_id": "r1",
                "approve": false, "reason": "too risky"})),
            item(serde_json::json!({"type": "frobnicate", "id": "f_1", "data": "visible payload"})),
        ]);
        let response = serde_json::json!({"output": [
            {"type": "mcp_call", "id": "mcp_1", "name": "search_docs", "server_label": "docs",
             "arguments": "{\"q\":\"loader\"}", "error": "server timed out"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}
        ]})
        .to_string();
        let projection = turn_transcript(
            &request,
            &response,
            "application/json",
            OutputProtocol::OpenAiResponses,
            MAX_SOURCE_TOKENS,
        )
        .unwrap();
        let transcript = single(&projection);
        assert_eq!(
            transcript["steps"],
            serde_json::json!([
                {"type": "message", "role": "developer", "text": "Run tests before finishing."},
                {"type": "reasoning_summary", "text": "Checking the loader."},
                {"type": "tool_call", "name": "apply_patch_call",
                 "arguments": "{\"diff\":\"@@\\n-old\\n+new\",\"path\":\"a.py\",\"type\":\"update_file\"}"},
                {"type": "tool_output", "output": "patched"},
                {"type": "tool_output",
                 "output": "{\"image_url\":\"[image/png data omitted: 26 bytes]\",\"type\":\"computer_screenshot\"}"},
                {"type": "tool_output", "output": "[input_image: https://example.com/a.png]"},
                {"type": "tool_output", "output": "{\"approval_request_id\":\"r1\",\"approve\":false,\"reason\":\"too risky\"}"},
                {"type": "item", "item_type": "frobnicate", "content": "{\"data\":\"visible payload\"}"},
                {"type": "tool_call", "name": "search_docs",
                 "arguments": "{\"arguments\":\"{\\\"q\\\":\\\"loader\\\"}\",\"server_label\":\"docs\"}"},
                {"type": "tool_output", "output": "server timed out"}
            ])
        );
        assert_eq!(projection.coverage["status"], "complete");
        for absent in ["call_1", "ap_1", "mcp_1", "f_1", "base64", "gAAAA"] {
            assert!(!projection.parts[0].contains(absent), "{absent}");
        }
    }

    #[test]
    fn a_single_argument_field_is_recorded_as_its_text() {
        let mut request = chat_turn(&[]);
        request.messages.extend([
            item(serde_json::json!({"type": "function_call", "call_id": "c", "name": "run", "arguments": "{\"cmd\":\"ls\"}"})),
            item(serde_json::json!({"type": "custom_tool_call", "call_id": "d", "name": "exec", "input": "ls -la"})),
            item(serde_json::json!({"type": "computer_call", "call_id": "e", "action": {"type": "screenshot"}})),
        ]);
        let transcript = single(
            &turn_transcript(
                &request,
                RESPONSES_FINAL,
                "application/json",
                OutputProtocol::OpenAiResponses,
                MAX_SOURCE_TOKENS,
            )
            .unwrap(),
        );
        assert_eq!(
            transcript["steps"],
            serde_json::json!([
                {"type": "tool_call", "name": "run", "arguments": "{\"cmd\":\"ls\"}"},
                {"type": "tool_call", "name": "exec", "arguments": "ls -la"},
                {"type": "tool_call", "name": "computer_call", "arguments": "{\"type\":\"screenshot\"}"}
            ])
        );
    }

    #[test]
    fn hosted_tool_output_blocks_keep_their_text() {
        let mut request = chat_turn(&[]);
        request.messages.push(item(serde_json::json!({
            "type": "code_interpreter_call", "id": "ci_1", "code": "print(total)", "container_id": "c1",
            "outputs": [
                {"type": "logs", "logs": "Verified account total: 12345.67 USD"},
                {"type": "image", "url": "https://example.com/plot.png"}
            ]
        })));
        let projection = turn_transcript(
            &request,
            RESPONSES_FINAL,
            "application/json",
            OutputProtocol::OpenAiResponses,
            MAX_SOURCE_TOKENS,
        )
        .unwrap();
        let transcript = single(&projection);
        assert_eq!(
            transcript["steps"][1],
            serde_json::json!({"type": "tool_output", "output":
                "{\"logs\":\"Verified account total: 12345.67 USD\",\"type\":\"logs\"}\n[image: https://example.com/plot.png]"})
        );
        assert_eq!(projection.coverage["status"], "complete");
    }

    #[test]
    fn anthropic_capture_requires_a_non_truncated_response() {
        let request = chat_turn(&[]);
        for (stop_reason, is_complete) in [
            ("end_turn", true),
            ("stop_sequence", true),
            ("refusal", true),
            ("max_tokens", false),
            ("model_context_window_exceeded", false),
        ] {
            let response = serde_json::json!({
                "type": "message",
                "stop_reason": stop_reason,
                "content": [{"type": "text", "text": "example reply"}],
            });
            let captured = turn_transcript(
                &request,
                &response.to_string(),
                "application/json",
                OutputProtocol::AnthropicMessages,
                MAX_SOURCE_TOKENS,
            );
            if is_complete {
                assert_eq!(single(&captured.unwrap())["assistant"], "example reply");
            } else {
                assert!(captured.is_none(), "unexpected capture for {stop_reason}");
            }
        }
    }

    #[test]
    fn document_content_projection_keeps_text_and_minimizes_image_data() {
        let document = serde_json::json!({
            "type":"document",
            "source":{"type":"content", "content":[
                {"type":"text", "text":"diagram caption"},
                {"type":"image", "source":{"type":"base64", "media_type":"image/png", "data":"YQ=="}}
            ]}
        });
        let projected = anthropic_content(&document);
        let parts = &projected["source"]["content"];
        assert_eq!(parts[0]["text"], "diagram caption");
        assert_eq!(parts[1]["source"]["data"], "[base64 data omitted: 4 bytes]");
        assert_eq!(document["source"]["content"][1]["source"]["data"], "YQ==");
    }

    #[test]
    fn nested_anthropic_binary_sources_are_scrubbed() {
        let block = serde_json::json!({
            "type": "web_fetch_tool_result", "tool_use_id": "srv_1",
            "content": {"type": "web_fetch_result", "url": "https://example.com/a.pdf",
                "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0"}}
        });
        let projected = anthropic_content(&block);
        assert_eq!(
            projected["content"]["source"]["data"],
            serde_json::json!("[base64 data omitted: 7 bytes]")
        );
        assert_eq!(
            projected["content"]["source"]["media_type"],
            serde_json::json!("application/pdf")
        );
    }

    #[test]
    fn chat_calls_of_other_shapes_are_recorded_whole() {
        let mut request = chat_turn(&["done".into()]);
        request.messages[1].tool_calls = Some(vec![
            serde_json::json!({"type": "custom", "id": "x1", "custom": {"name": "exec", "input": "list files"}}),
        ]);
        let transcript = single(
            &turn_transcript(
                &request,
                FINAL,
                "application/json",
                OutputProtocol::OpenAiChat,
                MAX_SOURCE_TOKENS,
            )
            .unwrap(),
        );
        assert_eq!(
            transcript["steps"][0],
            serde_json::json!({"type": "tool_call", "name": "custom",
                "arguments": "{\"custom\":{\"input\":\"list files\",\"name\":\"exec\"},\"type\":\"custom\"}"})
        );
    }

    #[test]
    fn client_and_unknown_items_keep_a_responses_turn_open() {
        let request = chat_turn(&[]);
        for item in [
            r#"{"type":"computer_call","call_id":"c","action":{"type":"screenshot"}}"#,
            r#"{"type":"local_shell_call","call_id":"c","action":{"command":["ls"]}}"#,
            r#"{"type":"mcp_approval_request","name":"delete","server_label":"s","arguments":"{}"}"#,
            r#"{"type":"frobnicate"}"#,
        ] {
            let response = format!(r#"{{"output":[{item}]}}"#);
            assert_eq!(
                turn_transcript(
                    &request,
                    &response,
                    "application/json",
                    OutputProtocol::OpenAiResponses,
                    MAX_SOURCE_TOKENS
                ),
                None,
                "{item}"
            );
        }
        let legacy = r#"{"choices":[{"message":{"role":"assistant","content":null,
            "function_call":{"name":"read","arguments":"{}"}}}]}"#;
        assert_eq!(
            turn_transcript(
                &request,
                legacy,
                "application/json",
                OutputProtocol::OpenAiChat,
                MAX_SOURCE_TOKENS
            ),
            None
        );
    }

    #[test]
    fn a_text_alternative_to_a_tool_call_is_not_a_completed_transcript() {
        let mut request = chat_turn(&[]);
        request
            .passthrough_fields
            .get_or_insert_default()
            .insert("n".into(), Value::from(2));
        let text = serde_json::json!({"role":"assistant","content":"alternative"});
        let tool = serde_json::json!({"role":"assistant","tool_calls":[
            {"index":0,"type":"function","id":"b","function":{"name":"read","arguments":"{}"}}
        ]});
        for (key, mime) in [
            ("message", "application/json"),
            ("delta", "text/event-stream"),
        ] {
            let project = |second: &Value, reason: &str| {
                let choices = serde_json::json!({"choices":[
                    {"index":1,(key):second,"finish_reason":reason},
                    {"index":0,(key):text,"finish_reason":"stop"}
                ]});
                let body = if key == "delta" {
                    format!("data: {choices}\n\ndata: [DONE]\n\n")
                } else {
                    choices.to_string()
                };
                turn_transcript(
                    &request,
                    &body,
                    mime,
                    OutputProtocol::OpenAiChat,
                    MAX_SOURCE_TOKENS,
                )
            };
            assert!(project(&text, "stop").is_some());
            assert!(project(&tool, "tool_calls").is_none());
            assert!(project(&tool, "stop").is_none());
        }
    }

    #[test]
    fn a_tool_calling_or_unparsable_response_is_not_terminal() {
        let request = chat_turn(&[]);
        let calling = r#"{"choices":[{"message":{"role":"assistant","content":null,
            "tool_calls":[{"function":{"name":"read","arguments":"{}"}}]}}]}"#;
        assert_eq!(
            turn_transcript(
                &request,
                calling,
                "application/json",
                OutputProtocol::OpenAiChat,
                MAX_SOURCE_TOKENS
            ),
            None
        );
        assert_eq!(
            turn_transcript(
                &request,
                "not json",
                "application/json",
                OutputProtocol::OpenAiChat,
                MAX_SOURCE_TOKENS
            ),
            None
        );
        let responses_calling =
            r#"{"output":[{"type":"custom_tool_call","name":"exec","input":"ls"}]}"#;
        assert_eq!(
            turn_transcript(
                &request,
                responses_calling,
                "application/json",
                OutputProtocol::OpenAiResponses,
                MAX_SOURCE_TOKENS
            ),
            None
        );
    }
}
