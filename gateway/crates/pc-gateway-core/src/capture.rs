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

//! Ordered, bounded Source submission. The queue never owns a model transport or retries inference.
use crate::executor::{now_ms, simple_digest, ManagedCall};
use crate::prefix_store::{PrefixEntry, PrefixOutput, PrefixStore};
use crate::transcript::{turn_transcript_limited, TurnProjection};
use crate::turn_message::last_user_index;
use crate::{GateClient, GateError};
use pc_gateway_protocol::{CanonicalRequest, Role};
use pc_gateway_transport::MemoryPool;
use pc_gateway_types::{CaptureContentSource, CaptureContentSourcesRequest};
use std::collections::{HashMap, VecDeque};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;
use tokio::sync::{Notify, Semaphore};

type Metadata = Vec<(&'static str, serde_json::Value)>;

pub(crate) fn batch(
    call: &ManagedCall,
    digest: String,
    transcript: TurnProjection,
    prefix: Option<Metadata>,
) -> CaptureContentSourcesRequest {
    // Use the entire ordered normalized batch, not only its first part, to
    // distinguish terminal captures without depending on provider metadata.
    let record_digest = simple_digest(
        &serde_json::to_string(&transcript.parts)
            .expect("serializing normalized string parts cannot fail"),
    );
    let source_id = format!("gw-turn-{digest}-{record_digest}");
    // 保留前缀供 Core 复用缓存抽取：句柄写在这一回合最后一段 Source 的元数据里。注入的准备块在
    // 前缀里、不在 Source 里，Core 的抽取指令说明标记内的内容不是证据。
    let count = transcript.parts.len();
    let coverage = transcript.coverage;
    let sources = transcript
        .parts
        .into_iter()
        .enumerate()
        .map(|(index, content)| {
            let mut metadata = serde_json::json!({
                "kind": "gateway_turn",
                "turn_digest": digest,
                "target_profile": call.target_profile,
                "powercontext_capture_coverage": coverage,
            });
            if count > 1 {
                metadata["turn"] = serde_json::json!({
                    "source_id": source_id,
                    "part": index + 1,
                    "parts": count,
                });
            }
            // 第一段使用完整记录标识；相同内容重复写入保持幂等，
            // 不同终止记录具有不同的批次 Source ID。
            let part_id = if index == 0 {
                source_id.clone()
            } else {
                format!("{source_id}-{}of{count}", index + 1)
            };
            if index + 1 == count {
                for (key, value) in prefix.iter().flatten() {
                    metadata[*key] = value.clone();
                }
            }
            CaptureContentSource {
                source_id: part_id,
                content,
                metadata: Some(metadata),
            }
        })
        .collect();
    CaptureContentSourcesRequest {
        scope_id: call.scope_id.clone(),
        sources,
    }
}

/// 保留一个回合的终止请求与响应输出，返回要写入 Source 元数据的句柄和前缀规模。只用于可信会话。
/// 规模取自终止响应的用量：输入部分在抽取时命中缓存，输出部分作为新输入计费，Core 据此判断复用前缀是否比
/// 普通抽取便宜。
pub(crate) fn keep_prefix(
    prefixes: &PrefixStore,
    call: &ManagedCall,
    pristine: &CanonicalRequest,
    sent: &bytes::Bytes,
    release_body: &str,
    list_key: &str,
) -> Option<Metadata> {
    if !call.capture_prefix {
        return None;
    }
    // Core's prefix extractors start at the last wire user message. If
    // that message is a reminder, use ordinary extraction from the
    // captured Source, whose boundary is the actual prompt.
    let prompt = last_user_index(pristine)?;
    let last_user = pristine
        .messages
        .iter()
        .rposition(|message| message.role == Role::User)?;
    if prompt != last_user {
        return None;
    }
    let conversation_id = call.conversation_id.clone()?;
    let response: serde_json::Value = serde_json::from_str(release_body).ok()?;
    let (response_output, input_field, output_field) = match list_key {
        "input" => (
            PrefixOutput::Responses(response.get("output")?.as_array()?.clone()),
            "input_tokens",
            "output_tokens",
        ),
        "messages" => {
            // Chat prefix replay can only reproduce an assistant content string.
            // Keep other visible channels in the Source for ordinary extraction.
            let [choice] = response.get("choices")?.as_array()?.as_slice() else {
                return None;
            };
            let message = choice.get("message")?;
            let text = message.get("content")?.as_str()?;
            if choice.get("finish_reason")?.as_str()? != "stop"
                || message.get("role")?.as_str()? != "assistant"
                || !message["audio"].is_null()
                || message["refusal"].as_str().is_some_and(|s| !s.is_empty())
                || text.trim().is_empty()
            {
                return None;
            }
            (
                PrefixOutput::Chat(text.to_owned()),
                "prompt_tokens",
                "completion_tokens",
            )
        }
        _ => return None,
    };
    let usage = response.get("usage");
    let tokens = |field: &str| usage.and_then(|u| u.get(field)).and_then(|v| v.as_u64());
    let handle = prefixes.add(
        PrefixEntry {
            scope_id: call.scope_id.clone(),
            target_profile: call.target_profile.clone(),
            conversation_id,
            request_body: sent.clone(),
            response_output,
            prepared_contexts: call.prepared_contexts.clone(),
            session_id: call
                .headers
                .iter()
                .find(|(name, _)| {
                    name.eq_ignore_ascii_case(crate::prefix_store::UPSTREAM_SESSION_HEADER)
                })
                .map(|(_, value)| value.clone()),
        },
        now_ms(),
    )?;
    let mut fields = vec![("prefix_handle", handle.into())];
    if let (Some(input), Some(output)) = (tokens(input_field), tokens(output_field)) {
        fields.push(("prefix_input_tokens", input.into()));
        fields.push(("prefix_output_tokens", output.into()));
    }
    Some(fields)
}

#[derive(Default, Clone, Copy, Debug)]
pub struct CaptureStats {
    pub queued: u64,
    pub started: u64,
    pub queue_wait_ms: u64,
    pub retry: u64,
    pub accepted: u64,
    pub skipped: u64,
    pub failed: u64,
    pub prefixes: u64,
    pub prefix_found: u64,
    pub prefix_missing: u64,
}

#[derive(Default)]
struct Counters(Mutex<CaptureStats>);

impl Counters {
    fn update<R>(&self, f: impl FnOnce(&mut CaptureStats) -> R) -> R {
        f(&mut self.0.lock().unwrap_or_else(|poison| poison.into_inner()))
    }
}

pub(crate) struct PendingTurn {
    pub call: ManagedCall,
    pub call_id: String,
    pub list_key: &'static str,
    pub sent: bytes::Bytes,
    pub output: bytes::Bytes,
    pub source_tokens: usize,
    pub batch_size: Option<usize>,
}

const QUEUE_CAPACITY: u32 = 128;

#[derive(Clone, PartialEq, Eq, Hash)]
enum Conversation {
    Host(String),
    History(String),
    Unknown,
}

type CaptureKey = (String, Conversation);

struct QueueState {
    slots: Arc<Semaphore>,
    turns: Mutex<HashMap<CaptureKey, VecDeque<Arc<Notify>>>>,
    max_chars: AtomicUsize,
    counters: Counters,
}

impl Default for QueueState {
    fn default() -> Self {
        Self {
            slots: Arc::new(Semaphore::new(QUEUE_CAPACITY as usize)),
            turns: Mutex::default(),
            max_chars: AtomicUsize::new(200_000),
            counters: Counters::default(),
        }
    }
}

// Reserve a position before a live terminal event becomes visible. Only the
// background worker waits for its turn, and only after a successful HTTP EOF.
pub(crate) struct CaptureOrder {
    state: Arc<QueueState>,
    key: CaptureKey,
    ready: OnceLock<Arc<Notify>>,
}

impl CaptureOrder {
    pub fn reserve(&self) -> &Arc<Notify> {
        self.ready.get_or_init(|| {
            let ready = Arc::new(Notify::new());
            let mut turns = self.state.turns.lock().unwrap_or_else(|p| p.into_inner());
            let queue = turns.entry(self.key.clone()).or_default();
            if queue.is_empty() {
                ready.notify_one();
            }
            queue.push_back(ready.clone());
            ready
        })
    }
}

impl Drop for CaptureOrder {
    fn drop(&mut self) {
        // A cancelled or incomplete stream can leave from the middle of the
        // queue. Its successors must still wait for any earlier turn.
        let Some(ready) = self.ready.get() else {
            return;
        };
        let mut turns = self.state.turns.lock().unwrap_or_else(|p| p.into_inner());
        let Some(queue) = turns.get_mut(&self.key) else {
            return;
        };
        if queue.front().is_some_and(|item| Arc::ptr_eq(item, ready)) {
            queue.pop_front();
            if let Some(next) = queue.front() {
                next.notify_one();
            } else {
                turns.remove(&self.key);
            }
        } else {
            queue.retain(|item| !Arc::ptr_eq(item, ready));
        }
    }
}

#[derive(Default)]
pub(crate) struct CaptureQueue {
    state: Arc<QueueState>,
    pub budget: Option<Arc<crate::SharedMemoryBudget>>,
}

impl CaptureQueue {
    pub fn snapshot(&self) -> CaptureStats {
        self.state.counters.update(|stats| *stats)
    }

    pub fn prefix_lookup(&self, found: bool) {
        self.state.counters.update(|s| {
            if found {
                s.prefix_found += 1
            } else {
                s.prefix_missing += 1
            }
        });
    }

    pub fn order(&self, call: &ManagedCall, history_id: Option<&str>) -> Arc<CaptureOrder> {
        // Derived identities are local to scheduling. They never authorize prefix reuse.
        let conversation = match (&call.conversation_id, history_id) {
            (Some(id), _) => Conversation::Host(id.clone()),
            (_, Some(id)) => Conversation::History(id.to_owned()),
            _ => Conversation::Unknown,
        };
        Arc::new(CaptureOrder {
            state: self.state.clone(),
            key: (call.scope_id.clone(), conversation),
            ready: OnceLock::new(),
        })
    }

    pub fn submit<G: GateClient + 'static>(
        &self,
        order: Arc<CaptureOrder>,
        turn: PendingTurn,
        gate: Arc<G>,
        prefixes: Arc<PrefixStore>,
    ) {
        // Allow space for the normalized input and the projection/serialization work, in KiB.
        let bytes = turn.sent.len().saturating_add(turn.output.len());
        let permit = if let Some(budget) = &self.budget {
            let units = bytes.saturating_mul(4).div_ceil(1024).max(1);
            let Some(permit) = u32::try_from(units)
                .ok()
                .and_then(|units| budget.clone().try_reserve(units).ok())
            else {
                self.state.counters.update(|s| s.skipped += 1);
                tracing::warn!("capture skipped: memory budget");
                return;
            };
            Some(permit)
        } else {
            None
        };
        let state = self.state.clone();
        let Ok(slot) = state.slots.clone().try_acquire_owned() else {
            self.skip();
            tracing::warn!("capture skipped: queue full");
            return;
        };
        // Buffered responses first become visible after submission.
        let ready = order.reserve().clone();
        state.counters.update(|s| s.queued += 1);
        let submitted = tokio::time::Instant::now();
        tokio::spawn(async move {
            let (_slot, _memory) = (slot, permit);
            ready.notified().await;
            state.counters.update(|stats| {
                stats.started += 1;
                stats.queue_wait_ms = stats.queue_wait_ms.saturating_add(
                    submitted
                        .elapsed()
                        .as_millis()
                        .try_into()
                        .unwrap_or(u64::MAX),
                );
            });
            let outcome = turn
                .store(gate.as_ref(), &prefixes, &state.counters, &state.max_chars)
                .await;
            state.counters.update(|s| match outcome {
                CaptureResult::Accepted => s.accepted += 1,
                CaptureResult::Skipped => s.skipped += 1,
                CaptureResult::Failed => s.failed += 1,
            });
            drop(order);
        });
    }

    pub fn skip(&self) {
        self.state.counters.update(|s| s.skipped += 1);
    }

    pub async fn drain(&self) {
        // Called after ingress has stopped. Each queued or active task holds one slot.
        let _all = self.state.slots.acquire_many(QUEUE_CAPACITY).await;
    }
}

enum CaptureResult {
    Accepted,
    Skipped,
    Failed,
}

const INITIAL_RETRY_DELAY: Duration = Duration::from_millis(250);

async fn wait_before_retry(delay: &mut Duration, stats: &Counters) {
    tokio::time::sleep(*delay).await;
    stats.update(|s| s.retry += 1);
    *delay = (*delay * 2).min(Duration::from_secs(10));
}

/// Keep this turn at the head of its conversation while retrying only the read.
/// Another conversation may discover the lower deployment limit during backoff.
async fn confirm_smaller_limit<G: GateClient>(
    gate: &G,
    shared_limit: &AtomicUsize,
    rejected_limit: usize,
    stats: &Counters,
) -> bool {
    let mut delay = INITIAL_RETRY_DELAY;
    while shared_limit.load(Ordering::Relaxed) >= rejected_limit {
        match gate.source_limits().await {
            Ok(limits) => {
                let Some(chars) = limits
                    .get("source_content_max_chars")
                    .and_then(|n| n.as_u64())
                    .and_then(|n| usize::try_from(n).ok())
                    .filter(|n| *n > 0 && *n < rejected_limit)
                else {
                    return false;
                };
                shared_limit.fetch_min(chars, Ordering::Relaxed);
                return true;
            }
            Err(GateError::GateUnavailable(_)) => {}
            Err(GateError::GateRejected(r))
                if matches!(r.status, 408 | 429 | 500 | 502 | 503 | 504) => {}
            Err(_) => return false,
        }
        wait_before_retry(&mut delay, stats).await;
    }
    true
}

impl PendingTurn {
    async fn store<G: GateClient>(
        &self,
        gate: &G,
        prefixes: &PrefixStore,
        stats: &Counters,
        shared_limit: &AtomicUsize,
    ) -> CaptureResult {
        let (Some(limit), Ok(output)) = (self.batch_size, std::str::from_utf8(&self.output)) else {
            return CaptureResult::Skipped;
        };
        let mut registered = None;
        loop {
            let max_chars = shared_limit.load(Ordering::Relaxed);
            let Some(transcript) = turn_transcript_limited(
                &self.call.request,
                output,
                "application/json",
                if self.list_key == pc_gateway_protocol::RESPONSES_LIST_KEY {
                    pc_gateway_protocol::OutputProtocol::OpenAiResponses
                } else {
                    pc_gateway_protocol::OutputProtocol::OpenAiChat
                },
                self.source_tokens,
                max_chars,
            ) else {
                return CaptureResult::Skipped;
            };
            if transcript.parts.len() > limit
                || transcript
                    .parts
                    .iter()
                    .any(|s| s.chars().count() > max_chars)
            {
                tracing::warn!("capture skipped: turn exceeds batch capacity");
                return CaptureResult::Skipped;
            }
            let prefix = registered.get_or_insert_with(|| {
                let metadata = keep_prefix(
                    prefixes,
                    &self.call,
                    &self.call.request,
                    &self.sent,
                    output,
                    self.list_key,
                );
                if metadata.is_some() {
                    stats.update(|s| s.prefixes += 1);
                }
                metadata
            });
            let request = batch(
                &self.call,
                simple_digest(&self.call_id),
                transcript,
                prefix.clone(),
            );
            if serde_json::to_vec(&request).map_or(true, |body| body.len() > 16 * 1024 * 1024) {
                tracing::warn!("capture skipped: batch body too large");
                return CaptureResult::Skipped;
            }
            let mut delay = INITIAL_RETRY_DELAY;
            let mut uncertain = false;
            loop {
                let Err(failure) = gate.capture_with_delivery(request.clone()).await else {
                    return CaptureResult::Accepted;
                };
                uncertain |= failure.may_have_committed;
                match failure.error {
                    // Re-split only after a definitive refusal, never after ambiguous handoff.
                    GateError::GateRejected(r)
                        if !uncertain && matches!(r.status, 400 | 413 | 422) =>
                    {
                        drop(request);
                        if confirm_smaller_limit(gate, shared_limit, max_chars, stats).await {
                            break;
                        }
                        tracing::warn!(status = r.status, "capture rejected");
                        return CaptureResult::Failed;
                    }
                    GateError::GateRejected(r)
                        if r.status < 500 && !matches!(r.status, 408 | 429) =>
                    {
                        tracing::warn!(status = r.status, "capture rejected");
                        return CaptureResult::Failed;
                    }
                    _ => {
                        // Includes a lost 202. Retry exactly this batch, including the same handle.
                        wait_before_retry(&mut delay, stats).await;
                    }
                }
            }
        }
    }
}
