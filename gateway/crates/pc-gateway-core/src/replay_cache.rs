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

//! 会话内复用准备结果（RFC 2199：新用户消息最多触发一次准备，工具续写精确重放）。
//!
//! 状态按 Scope + 重放会话 ID 分区；没有会话 ID 的请求
//! 不读也不写这里，不会继承任何旧注入。会话内用"消息锚点"（截至最后一条用户消息的原始消息摘要）
//! 区分工具续写（锚点相同 → 重放同一内容与绑定）和新的用户消息（锚点变化 → 准备一次）。
//! 锚点只在同一重放会话内比较，不用作会话身份。

use crate::turn_message::last_user_index;
use crate::{ExecutionObservation, LocalDeliveryState};
use pc_gateway_protocol::{CanonicalMessage, CanonicalRequest, OutputProtocol, Role};
use pc_gateway_transport::LiveProgress;
use serde_json::Value;
use std::borrow::Cow;
use std::collections::hash_map::DefaultHasher;
use std::collections::{HashMap, HashSet, VecDeque};
use std::hash::{Hash, Hasher};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use tokio::sync::Mutex as AsyncMutex;
type TurnKey = (String, String, u64);

struct ActiveStream {
    progress: LiveProgress,
    observation: ExecutionObservation,
    parent: Option<u64>,
}

impl ActiveStream {
    fn delivered(&self) -> bool {
        self.observation.snapshot().local_delivery == LocalDeliveryState::Completed
    }
}

// Only preparation is serialized. Concurrent model requests share the snapshot
// until all have returned and no sibling is waiting for a tool continuation.
#[derive(Default)]
struct ActiveTurn {
    preparing: Arc<AsyncMutex<()>>,
    calls: usize,
    streams: Vec<ActiveStream>,
    answered: bool,
    forked: bool,
    pending: HashSet<Option<u64>>,
    // A client can consume a streamed tool call while its HTTP body is still open.
    consumed: HashSet<Option<u64>>,
}

impl ActiveTurn {
    fn finished(&mut self) -> bool {
        if self.calls != self.streams.len() {
            return false;
        }
        // A client can finish several tool steps before the first HTTP EOF.
        // Walk children before parents. Only a tool consumed by a completed
        // continuation can release its own parent here.
        for stream in self.streams.iter().rev() {
            // A completed stream can leave several choices waiting for tools.
            let answered = stream.progress.terminal_answer() && stream.delivered();
            let tools = stream.progress.replay_tools();
            if (!answered && tools.is_empty())
                || tools.iter().any(|tool| !self.consumed.contains(tool))
            {
                return false;
            }
            self.answered |= answered;
            if stream.parent.is_some() {
                self.consumed.insert(stream.parent);
                self.pending.remove(&stream.parent);
            }
        }
        self.answered && self.pending.is_empty()
    }
}

enum BranchCompletion {
    Answer,
    Tools(Vec<Option<u64>>),
}

pub(crate) struct ReplayBranch<'a> {
    cache: &'a ReplayCache,
    key: TurnKey,
    pub preparing: Arc<AsyncMutex<()>>,
    continuing: bool,
    completed: Option<BranchCompletion>,
    parent: Option<u64>,
    stream: Option<LiveProgress>,
}

impl ReplayBranch<'_> {
    pub fn finish(&mut self, terminal: bool, mut tools: Vec<Option<u64>>) {
        self.completed = Some(if terminal && tools.is_empty() {
            BranchCompletion::Answer
        } else {
            if tools.is_empty() {
                tools.push(None);
            }
            BranchCompletion::Tools(tools)
        });
    }
}

impl Drop for ReplayBranch<'_> {
    fn drop(&mut self) {
        let mut active = lock(&self.cache.active);
        let Some(turn) = active.get_mut(&self.key) else {
            return;
        };
        // A consumed parent may reach HTTP EOF after another turn has already
        // reused the same anchor. Its old registration no longer owns that key.
        if !Arc::ptr_eq(&turn.preparing, &self.preparing) {
            return;
        }
        if let Some(index) = self.stream.as_ref().and_then(|stream| {
            turn.streams
                .iter()
                .position(|s| s.progress.same_stream(stream))
        }) {
            // A transport error after the terminal flush prevents capture but
            // cannot undo the answer or discard tool choices the client saw.
            let stream = turn.streams.remove(index);
            if self.completed.is_none() && stream.delivered() {
                let answered = stream.progress.terminal_answer();
                let tools = stream.progress.replay_tools();
                if answered || !tools.is_empty() {
                    self.finish(answered, tools.to_vec());
                }
            }
        }
        if let Some(completion) = self.completed.take() {
            if self.continuing {
                if !turn.pending.remove(&self.parent) {
                    // A projection omitted under memory pressure may have no ID.
                    turn.pending.remove(&None);
                }
                if turn.calls > 1 {
                    turn.consumed.insert(self.parent);
                }
            }
            match completion {
                BranchCompletion::Answer => turn.answered = true,
                BranchCompletion::Tools(tools) => {
                    turn.pending.extend(
                        tools
                            .into_iter()
                            .filter(|tool| !turn.consumed.contains(tool)),
                    );
                }
            }
        }
        turn.calls -= 1;
        let finished = turn.finished();
        if turn.calls == 0 || finished {
            // Persist distinct forks with the bounded snapshot, not in the in-flight map.
            let (scope, id, anchor) = &self.key;
            if finished {
                self.cache.forget(scope, id, *anchor);
            } else if !turn.pending.is_empty() && (turn.forked || turn.pending.len() > 1) {
                // Guidance-only turns have no prepared entry until the first
                // omission. Save just the fork IDs across gaps in that case.
                // Linear tool loops still tolerate rewritten IDs.
                let mut entries = lock(&self.cache.entries);
                let entry = ReplayCache::entry(&mut entries, scope, id, *anchor, None, u64::MAX);
                entry.pending = std::mem::take(&mut turn.pending);
            }
            active.remove(&self.key);
        }
    }
}

/// 条目总上限与每个会话的锚点上限：超出后按写入顺序淘汰最旧的条目。
const MAX_ENTRIES: usize = 1024;
const MAX_ANCHORS_PER_CONVERSATION: usize = 8;
/// 单个准备结果的最长保留时间；复用绑定更早到期时以绑定为准。
pub(crate) const MAX_REPLAY_MS: u64 = 5 * 60 * 1000;

/// 一次准备的结果。
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct PreparedBlock {
    pub block: String,
    pub binding: String,
    pub rewritten_query: Option<String>,
}

struct Entry {
    scope_id: String,
    conversation_id: String,
    anchor: u64,
    /// `None` 表示 Core 返回空上下文：同样复用，不重复检索。
    prepared: Option<PreparedBlock>,
    expires_ms: u64,
    pending: HashSet<Option<u64>>,
    omitted_model: Option<u64>,
}

#[derive(Default)]
pub(crate) struct ReplayCache {
    active: Mutex<HashMap<TurnKey, ActiveTurn>>,
    entries: Mutex<VecDeque<Entry>>,
    has_omissions: AtomicBool,
}

/// 消息锚点：截至最后一条用户消息（含）的原始消息摘要；没有用户消息时为 `None`。
pub fn message_anchor(request: &CanonicalRequest) -> Option<u64> {
    let last_user = last_user_index(request)?;
    turn_anchor(request, last_user, OutputProtocol::OpenAiChat)
}

pub(crate) fn turn_anchor(
    request: &CanonicalRequest,
    last_user: usize,
    protocol: OutputProtocol,
) -> Option<u64> {
    // Stream the canonical representation into the digest. A second copy of
    // every data URI or tool result would be retained just to hash the prefix.
    struct Digest(DefaultHasher);
    impl std::io::Write for Digest {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0.write(bytes);
            Ok(bytes.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    let mut digest = Digest(DefaultHasher::new());
    write_turn_prefix(&mut digest, request, last_user, protocol).ok()?;
    Some(digest.0.finish())
}

fn fingerprint(id: &str) -> u64 {
    let mut digest = DefaultHasher::new();
    id.hash(&mut digest);
    digest.finish()
}

// Only identity serialization drops the optional native cache breakpoint.
pub(crate) fn write_turn_prefix(
    writer: impl std::io::Write,
    request: &CanonicalRequest,
    last_user: usize,
    protocol: OutputProtocol,
) -> serde_json::Result<()> {
    let messages = &request.messages[..=last_user];
    if protocol == OutputProtocol::AnthropicMessages {
        let normalized: Vec<_> = messages.iter().map(anthropic_anchor_message).collect();
        serde_json::to_writer(writer, &normalized)
    } else {
        serde_json::to_writer(writer, messages)
    }
}

fn anthropic_anchor_message(message: &CanonicalMessage) -> Cow<'_, CanonicalMessage> {
    if !matches!(message.role, Role::User | Role::Assistant)
        || !message.content.iter().any(is_anthropic_cache_breakpoint)
    {
        return Cow::Borrowed(message);
    }
    // A client may move an explicit cache breakpoint between requests. Leave
    // the native message and its checked outbound representation untouched.
    let mut normalized = message.clone();
    for part in &mut normalized.content {
        if is_anthropic_cache_breakpoint(part) {
            if let Some(block) = part.as_object_mut() {
                block.remove("cache_control");
            }
        }
    }
    Cow::Owned(normalized)
}

fn is_anthropic_cache_breakpoint(part: &Value) -> bool {
    if !matches!(
        part.get("type").and_then(Value::as_str),
        Some("text" | "image" | "document" | "tool_use" | "tool_result")
    ) {
        return false;
    }
    let Some(cache) = part.get("cache_control").and_then(Value::as_object) else {
        return false;
    };
    cache.get("type").and_then(Value::as_str) == Some("ephemeral")
        && (cache.len() == 1
            || (cache.len() == 2
                && matches!(cache.get("ttl").and_then(Value::as_str), Some("5m" | "1h"))))
}

impl ReplayCache {
    // Upstream HTTP EOF can lag behind a locally flushed SSE answer. Retire
    // that generation before either the guidance or the memory lookup.
    fn retire_delivered(&self, active: &mut HashMap<TurnKey, ActiveTurn>, key: &TurnKey) {
        if active.get_mut(key).is_some_and(ActiveTurn::finished) {
            active.remove(key);
            self.forget(&key.0, &key.1, key.2);
        }
    }

    pub(crate) fn omit_guidance(
        &self,
        scope: &str,
        id: &str,
        anchor: u64,
        model: &str,
        exceeds: bool,
    ) -> bool {
        if !exceeds && !self.has_omissions.load(Ordering::Acquire) {
            return false;
        }
        let model = fingerprint(model);
        let key = (scope.to_owned(), id.to_owned(), anchor);
        let mut active = lock(&self.active);
        self.retire_delivered(&mut active, &key);
        let mut entries = lock(&self.entries);
        if exceeds {
            let entry = Self::entry(&mut entries, scope, id, anchor, None, u64::MAX);
            entry.omitted_model = Some(model);
            self.has_omissions.store(true, Ordering::Release);
            return true;
        }
        let mut any_omitted = false;
        for entry in entries.iter().filter(|e| e.omitted_model.is_some()) {
            any_omitted = true;
            if entry.scope_id == scope
                && entry.conversation_id == id
                && entry.anchor == anchor
                && entry.omitted_model == Some(model)
            {
                return true;
            }
        }
        self.has_omissions.store(any_omitted, Ordering::Release);
        false
    }

    pub(crate) fn branch(
        &self,
        scope: &str,
        id: &str,
        anchor: u64,
        continuation: Option<&CanonicalRequest>,
        stream: Option<(LiveProgress, ExecutionObservation)>,
    ) -> ReplayBranch<'_> {
        let parent = continuation.and_then(crate::transcript::parent_tool);
        let key = (scope.to_owned(), id.to_owned(), anchor);
        let mut active = lock(&self.active);
        self.retire_delivered(&mut active, &key);
        let turn = active.entry(key.clone()).or_default();
        if turn.calls == 0 {
            if let Some(entry) = lock(&self.entries)
                .iter_mut()
                .find(|e| e.scope_id == scope && e.conversation_id == id && e.anchor == anchor)
            {
                turn.pending = std::mem::take(&mut entry.pending);
                turn.forked = !turn.pending.is_empty();
            }
        }
        turn.calls += 1;
        let stream = stream.map(|(progress, observation)| {
            turn.streams.push(ActiveStream {
                progress: progress.clone(),
                observation,
                parent,
            });
            progress
        });
        ReplayBranch {
            stream,
            cache: self,
            key,
            preparing: turn.preparing.clone(),
            continuing: continuation.is_some(),
            parent,
            completed: None,
        }
    }

    /// 同一会话、同一锚点、未过期的结果：`Some(None)` 表示已知为空，`None` 表示需要准备。
    pub(crate) fn get(
        &self,
        scope_id: &str,
        conversation_id: &str,
        anchor: u64,
        now_ms: u64,
    ) -> Option<Option<PreparedBlock>> {
        let mut entries = lock(&self.entries);
        entries.retain(|e| e.expires_ms > now_ms);
        entries
            .iter()
            .find(|e| {
                e.scope_id == scope_id && e.conversation_id == conversation_id && e.anchor == anchor
            })
            .map(|e| e.prepared.clone())
    }

    pub(crate) fn omit(&self, scope: &str, id: &str, anchor: u64) {
        if let Some(entry) = lock(&self.entries).iter_mut().find(|entry| {
            entry.scope_id == scope && entry.conversation_id == id && entry.anchor == anchor
        }) {
            entry.prepared = None;
        }
    }

    pub(crate) fn forget_scope(&self, scope: &str) {
        lock(&self.entries).retain(|e| e.scope_id != scope);
    }

    /// 丢弃一个锚点的结果，例如它的复用证明已不能通过 check；下一次请求重新准备。
    pub(crate) fn forget(&self, scope_id: &str, conversation_id: &str, anchor: u64) {
        lock(&self.entries).retain(|e| {
            !(e.scope_id == scope_id && e.conversation_id == conversation_id && e.anchor == anchor)
        });
    }

    /// 写入一个锚点的结果（put-if-absent）：已有同一锚点时保留先写入的值并返回它，保证同一锚点只有
    /// 一种注入内容。同一会话的不同锚点并存、不互相替换，上一回合迟到完成的准备不会挤掉当前回合。
    pub(crate) fn put_if_absent(
        &self,
        scope_id: &str,
        conversation_id: &str,
        anchor: u64,
        prepared: Option<PreparedBlock>,
        expires_ms: u64,
    ) -> Option<PreparedBlock> {
        Self::entry(
            &mut lock(&self.entries),
            scope_id,
            conversation_id,
            anchor,
            prepared,
            expires_ms,
        )
        .prepared
        .clone()
    }

    fn entry<'a>(
        entries: &'a mut VecDeque<Entry>,
        scope_id: &str,
        conversation_id: &str,
        anchor: u64,
        prepared: Option<PreparedBlock>,
        expires_ms: u64,
    ) -> &'a mut Entry {
        if let Some(index) = entries.iter().position(|e| {
            e.scope_id == scope_id && e.conversation_id == conversation_id && e.anchor == anchor
        }) {
            return &mut entries[index];
        }
        let same_conversation =
            |e: &Entry| e.scope_id == scope_id && e.conversation_id == conversation_id;
        if entries.iter().filter(|e| same_conversation(e)).count() >= MAX_ANCHORS_PER_CONVERSATION {
            if let Some(oldest) = entries.iter().position(same_conversation) {
                entries.remove(oldest);
            }
        }
        if entries.len() >= MAX_ENTRIES {
            entries.pop_front();
        }
        entries.push_back(Entry {
            scope_id: scope_id.into(),
            conversation_id: conversation_id.into(),
            anchor,
            prepared,
            expires_ms,
            pending: HashSet::new(),
            omitted_model: None,
        });
        entries.back_mut().expect("an entry was just inserted")
    }
}

fn lock<T>(m: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

#[cfg(test)]
mod tests {
    use super::*;
    use pc_gateway_protocol::parse_messages;
    use serde_json::json;

    #[test]
    fn native_messages_anchor_ignores_only_recognized_block_cache_metadata() {
        let (mut request, _) = parse_messages(
            &serde_json::to_vec(&json!({
                "model": "claude-test", "max_tokens": 64,
                "messages": [
                    {"role":"assistant","content":[{
                        "type":"thinking","thinking":"previous answer","signature":"fixture signature"
                    }]},
                    {"role":"user","content":[{"type":"text","text":"Look it up"}]}
                ]
            }))
            .unwrap(),
            None,
        )
        .unwrap();
        let native =
            |request: &CanonicalRequest| turn_anchor(request, 1, OutputProtocol::AnthropicMessages);
        let chat = |request: &CanonicalRequest| turn_anchor(request, 1, OutputProtocol::OpenAiChat);
        let prior = native(&request);
        let prior_chat = chat(&request);
        request.messages[1].content[0]["cache_control"] = json!({"type":"ephemeral","ttl":"1h"});
        assert_eq!(native(&request), prior);
        assert_ne!(chat(&request), prior_chat);

        request.messages[1].content[0]["text"] = json!("Look up something else");
        assert_ne!(
            native(&request),
            prior,
            "changed user text must change the anchor"
        );
        request.messages[1].content[0]["text"] = json!("Look it up");
        request.messages[0].content[0]["signature"] = json!("different fixture signature");
        assert_ne!(
            native(&request),
            prior,
            "opaque signatures remain part of history"
        );
        request.messages[0].content[0]["signature"] = json!("fixture signature");

        request.messages[1].content[0]["cache_control"]["future_field"] = json!(true);
        assert_ne!(
            native(&request),
            prior,
            "unknown metadata is not normalized"
        );
    }

    fn block(text: &str) -> Option<PreparedBlock> {
        Some(PreparedBlock {
            block: text.into(),
            binding: "b".into(),
            rewritten_query: None,
        })
    }

    #[test]
    fn entries_expire_and_are_bounded() {
        let cache = ReplayCache::default();
        cache.put_if_absent("s", "c", 1, block("x"), 100);
        assert_eq!(cache.get("s", "c", 1, 50), Some(block("x")));
        assert_eq!(cache.get("s", "c", 1, 100), None);
        for i in 0..=MAX_ENTRIES {
            cache.put_if_absent("s", &format!("c{i}"), 1, None, 1_000);
        }
        assert_eq!(
            cache.get("s", "c0", 1, 0),
            None,
            "the oldest entry is evicted"
        );
        assert_eq!(cache.get("s", &format!("c{MAX_ENTRIES}"), 1, 0), Some(None));
    }

    #[test]
    fn the_first_value_for_an_anchor_wins() {
        let cache = ReplayCache::default();
        assert_eq!(
            cache.put_if_absent("s", "c", 1, block("first"), 1_000),
            block("first")
        );
        assert_eq!(
            cache.put_if_absent("s", "c", 1, block("second"), 1_000),
            block("first")
        );
    }

    #[test]
    fn conversations_and_scopes_are_isolated() {
        let cache = ReplayCache::default();
        cache.put_if_absent("s", "a", 1, block("a"), 1_000);
        assert_eq!(cache.get("s", "b", 1, 0), None);
        assert_eq!(cache.get("other", "a", 1, 0), None);
    }

    #[test]
    fn anchors_of_one_conversation_coexist_within_a_bound() {
        let cache = ReplayCache::default();
        cache.put_if_absent("s", "c", 2, block("current"), 1_000);
        // A late completion for an earlier anchor must not replace the current one.
        cache.put_if_absent("s", "c", 1, block("late"), 1_000);
        assert_eq!(cache.get("s", "c", 2, 0), Some(block("current")));
        assert_eq!(cache.get("s", "c", 1, 0), Some(block("late")));
        for anchor in 10..(10 + MAX_ANCHORS_PER_CONVERSATION as u64) {
            cache.put_if_absent("s", "c", anchor, None, 1_000);
        }
        assert_eq!(
            cache.get("s", "c", 2, 0),
            None,
            "the conversation keeps its newest anchors"
        );
    }
}
