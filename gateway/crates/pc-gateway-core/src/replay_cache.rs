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
use pc_gateway_protocol::CanonicalRequest;
use pc_gateway_transport::LiveProgress;
use std::collections::hash_map::DefaultHasher;
use std::collections::{HashMap, HashSet, VecDeque};
use std::hash::{Hash, Hasher};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::sync::{watch, Mutex as AsyncMutex};
use tokio::time::Instant;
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
                self.cache.forget(scope, id, *anchor, None);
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
// At most 1 KiB of tool fingerprints per cached managed result.
const MAX_MANAGED_TOOL_IDS: usize = 128;
/// 单个准备结果的最长保留时间；复用绑定更早到期时以绑定为准。
pub(crate) const MAX_REPLAY_MS: u64 = 5 * 60 * 1000;
// Preserve only the turn key after expiry, under the same replay entry limits.
const MAX_RECOVERY_MS: u64 = 30 * 60 * 1000;
// Avoid repeatedly renewing a newly issued short proof.
const MIN_RENEW_AGE_MS: u64 = 60 * 1000;
// Allow for the managed HTTP timeout (120 s) plus a small margin for Core checks.
const RENEW_LEAD_MS: u64 = 125 * 1000;

/// 一次准备的结果。
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct PreparedBlock {
    // Only a verified byte-identical renewal shares this allocation. A fresh
    // preparation starts a new identity even if it returns the same text.
    pub block: Arc<str>,
    pub binding: String,
    pub rewritten_query: Option<String>,
}

#[derive(Clone, Copy)]
pub(crate) struct ManagedKey {
    user: u64,
    pub budget: u32,
    pub anchor: u64,
}

impl ManagedKey {
    pub fn initial(user: u64, budget: u32) -> Self {
        Self {
            user,
            budget,
            anchor: fingerprint((user, budget)),
        }
    }

    // Two branches can have the same budget but different recall results.
    fn fork(self, budget: u32) -> Self {
        static NEXT_BRANCH: AtomicU64 = AtomicU64::new(0);
        Self {
            user: self.user,
            budget,
            anchor: fingerprint((
                self.anchor,
                budget,
                NEXT_BRANCH.fetch_add(1, Ordering::Relaxed),
            )),
        }
    }
}

// Publish a narrower recovery only if its response actually releases tools.
pub(crate) struct ConstrainedRecovery {
    pub prepared: PreparedBlock,
    pub budget: u32,
    pub expires_ms: u64,
    pub stored_at: Instant,
}

// A branch can point to a released preparation or a content-free recovery marker.
struct ManagedBranch {
    key: ManagedKey,
    tools: VecDeque<u64>,
}

// Live delivery can precede both upstream EOF and Core's release check.
// Keep only in-flight streams here. They never grant replay on their own.
struct EarlyStream {
    scope: String,
    id: String,
    key: ManagedKey,
    progress: LiveProgress,
    finished: watch::Sender<()>,
}

pub(crate) struct PendingRelease<'a> {
    cache: &'a ReplayCache,
    progress: LiveProgress,
    released: bool,
}

impl PendingRelease<'_> {
    pub fn released(mut self) {
        self.released = true;
    }
}

impl Drop for PendingRelease<'_> {
    fn drop(&mut self) {
        let mut early = lock(&self.cache.early);
        let Some(index) = early
            .iter()
            .position(|stream| stream.progress.same_stream(&self.progress))
        else {
            return;
        };
        // Close the channel only after the branch is visible to both waiting
        // and later continuations, including on cancellation or transport error.
        let stream = early.swap_remove(index);
        if !self.released {
            self.cache.recover_early_tool(&stream);
        }
    }
}

struct Entry {
    scope_id: String,
    conversation_id: String,
    anchor: u64,
    /// `None` 表示 Core 返回空上下文：同样复用，不重复检索。
    prepared: Option<PreparedBlock>,
    expires_ms: u64,
    stored_at: Instant,
    // A previously admitted injection makes this turn eligible to reprepare.
    recoverable: bool,
    managed: Option<ManagedBranch>,
    pending: HashSet<Option<u64>>,
    omitted_model: Option<u64>,
}

impl Entry {
    fn remember_tools(&mut self, key: ManagedKey, tools: &[Option<u64>]) {
        let branch = self.managed.get_or_insert_with(|| ManagedBranch {
            key,
            tools: VecDeque::new(),
        });
        for &tool in tools.iter().flatten() {
            if branch.tools.contains(&tool) {
                continue;
            }
            if branch.tools.len() == MAX_MANAGED_TOOL_IDS {
                branch.tools.pop_front();
            }
            branch.tools.push_back(tool);
        }
    }

    fn recovery_marker(&self) -> bool {
        self.recoverable && self.prepared.is_none()
    }

    fn retain(&mut self, now_ms: u64, now: Instant) -> bool {
        if self.expires_ms == u64::MAX {
            return true; // Independent snapshots end with the turn.
        }
        let age = now.saturating_duration_since(self.stored_at);
        if self.expires_ms > now_ms && age < Duration::from_millis(MAX_REPLAY_MS) {
            return true;
        }
        self.prepared = None; // Drop text, binding and any rewritten query together.
        self.recoverable
            && now_ms < self.expires_ms.saturating_add(MAX_RECOVERY_MS)
            && age < Duration::from_millis(MAX_REPLAY_MS + MAX_RECOVERY_MS)
    }

    fn needs_renewal(&self, now_ms: u64) -> bool {
        let age_ms = self.stored_at.elapsed().as_millis() as u64;
        self.recoverable
            && age_ms >= MIN_RENEW_AGE_MS
            && (self.expires_ms <= now_ms.saturating_add(RENEW_LEAD_MS)
                || age_ms >= MAX_REPLAY_MS - RENEW_LEAD_MS)
    }
}

#[derive(Default)]
pub(crate) struct ReplayCache {
    active: Mutex<HashMap<TurnKey, ActiveTurn>>,
    early: Mutex<Vec<EarlyStream>>,
    preparing: Mutex<HashMap<TurnKey, watch::Sender<()>>>,
    entries: Mutex<VecDeque<Entry>>,
    has_omissions: AtomicBool,
}

pub(crate) enum ManagedPrepare<'a> {
    Replay(Option<PreparedBlock>),
    Leader(Preparation<'a>, Option<String>),
    Miss,
    Fallback,
}

/// Only the owner of a cold prepare holds this guard. Dropping it on cancellation
/// also wakes waiters, which recheck the cache and can take over preparation.
pub(crate) struct Preparation<'a> {
    cache: &'a ReplayCache,
    key: TurnKey,
    pub fallback: bool,
}

impl Drop for Preparation<'_> {
    fn drop(&mut self) {
        let signal = lock(&self.cache.preparing).remove(&self.key);
        if self.fallback {
            // Only current waiters share the decision to keep the old entry. A later
            // request can try again without a negative cache entry.
            if let Some(signal) = signal {
                let _ = signal.send(());
            }
        }
    }
}

/// 消息锚点：截至最后一条用户消息（含）的原始消息摘要；没有用户消息时为 `None`。
pub fn message_anchor(request: &CanonicalRequest) -> Option<u64> {
    let last_user = last_user_index(request)?;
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
    serde_json::to_writer(&mut digest, &request.messages[..=last_user]).ok()?;
    Some(digest.0.finish())
}

pub(crate) fn fingerprint(id: impl Hash) -> u64 {
    let mut digest = DefaultHasher::new();
    id.hash(&mut digest);
    digest.finish()
}

impl ReplayCache {
    // Upstream HTTP EOF can lag behind a locally flushed SSE answer. Retire
    // that generation before either the guidance or the memory lookup.
    fn retire_delivered(&self, active: &mut HashMap<TurnKey, ActiveTurn>, key: &TurnKey) {
        if active.get_mut(key).is_some_and(ActiveTurn::finished) {
            active.remove(key);
            self.forget(&key.0, &key.1, key.2, None);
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

    pub(crate) fn pending_release(
        &self,
        scope: &str,
        id: &str,
        key: ManagedKey,
        progress: LiveProgress,
    ) -> PendingRelease<'_> {
        lock(&self.early).push(EarlyStream {
            scope: scope.to_owned(),
            id: id.to_owned(),
            key,
            progress: progress.clone(),
            finished: watch::Sender::new(()),
        });
        PendingRelease {
            cache: self,
            progress,
            released: false,
        }
    }

    // The caller can already have a complete tool call when release fails.
    // A matching full-history result may prepare again, but must never inherit
    // the unreleased block, its proof, or a sibling's cached preparation.
    fn recover_early_tool(&self, stream: &EarlyStream) {
        let tools = stream.progress.replay_tools();
        if !tools.iter().any(Option::is_some) {
            return;
        }
        let mut entries = lock(&self.entries);
        let now = crate::executor::now_ms();
        if Self::lookup(
            &mut entries,
            &stream.scope,
            &stream.id,
            stream.key.anchor,
            now,
        )
        .is_none_or(|entry| !entry.recoverable)
        {
            return;
        }
        let key = stream.key.fork(stream.key.budget);
        let marker = Self::entry(
            &mut entries,
            &stream.scope,
            &stream.id,
            key.anchor,
            None,
            now,
        );
        marker.recoverable = true;
        marker.remember_tools(key, tools);
    }

    pub(crate) fn record_release(
        &self,
        (scope, id): (&str, &str),
        mut key: ManagedKey,
        parent: Option<u64>,
        sent_block: Option<&Arc<str>>,
        recovery: Option<ConstrainedRecovery>,
        tools: &[Option<u64>],
    ) {
        let mut entries = lock(&self.entries);
        let now_ms = crate::executor::now_ms();
        let Some(entry) = Self::lookup(&mut entries, scope, id, key.anchor, now_ms) else {
            return;
        };
        // A sibling may have renewed the proof while the provider was running.
        // Match the actual injection, never a replacement after invalidation.
        let entry = if let Some(recovery) = recovery {
            if !tools.iter().any(Option::is_some)
                || !sent_block.is_some_and(|sent| Arc::ptr_eq(sent, &recovery.prepared.block))
                || recovery.expires_ms <= now_ms
                || recovery.stored_at.elapsed() >= Duration::from_millis(MAX_REPLAY_MS)
            {
                return;
            }
            // A user request or a different recovery with exactly this budget
            // may already have its own result. Only these tools own this one.
            key = key.fork(recovery.budget);
            let branch = Self::entry(
                &mut entries,
                scope,
                id,
                key.anchor,
                Some(recovery.prepared),
                recovery.expires_ms,
            );
            branch.stored_at = recovery.stored_at;
            branch.recoverable = true;
            branch
        } else {
            match (&entry.prepared, sent_block) {
                (Some(current), Some(sent)) if Arc::ptr_eq(&current.block, sent) => entry,
                // A failed or empty recovery can still release another tool.
                // Keep its ID without restoring content or extending the marker.
                (None, None) => entry,
                // A sibling may have recovered while this call ran without
                // memory. Extend only the branch that still knows its parent.
                (Some(_), None)
                    if parent.is_some_and(|tool| {
                        entry
                            .managed
                            .as_ref()
                            .is_some_and(|m| m.tools.contains(&tool))
                    }) =>
                {
                    entry
                }
                _ => return,
            }
        };
        entry.remember_tools(key, tools);
    }

    pub(crate) async fn continuation_key(
        &self,
        scope: &str,
        id: &str,
        user: u64,
        parent: Option<u64>,
    ) -> Option<ManagedKey> {
        // A completed tool ID is visible before its bytes reach the client.
        // Wait only for that tool, outside the lock and under the caller's deadline.
        let mut pending = if let Some(tool) = parent {
            lock(&self.early)
                .iter()
                .filter(|stream| {
                    stream.scope == scope
                        && stream.id == id
                        && stream.key.user == user
                        && stream.progress.replay_tools().contains(&Some(tool))
                })
                .map(|stream| stream.finished.subscribe())
                .collect::<Vec<_>>()
        } else {
            Vec::new()
        };
        // If two parallel responses reused an ID, the first release alone
        // cannot disambiguate them.
        for finished in &mut pending {
            // The sender closes on every outcome. Only the lookup below can
            // grant replay or recovery for this particular tool.
            let _ = finished.changed().await;
        }
        let mut entries = lock(&self.entries);
        let now = Instant::now();
        let now_ms = crate::executor::now_ms();
        entries.retain_mut(|entry| entry.retain(now_ms, now));
        let mut candidates = entries
            .iter()
            .filter(|e| e.scope_id == scope && e.conversation_id == id)
            .filter_map(|e| e.managed.as_ref())
            .filter(|r| r.key.user == user);
        // When several results were released, only the actual tool call
        // identifies the right one. Never guess from today's available bytes.
        if let Some(tool) = parent {
            let mut matched = candidates.clone().filter(|r| r.tools.contains(&tool));
            if let Some(release) = matched.next() {
                return matched.next().is_none().then_some(release.key);
            }
            if !pending.is_empty() {
                return None;
            }
        }
        // Some protocols omit tool IDs. Fall back to a unique result only
        // if neither side can contradict that association.
        let only = candidates.next()?;
        (candidates.next().is_none() && (parent.is_none() || only.tools.is_empty()))
            .then_some(only.key)
    }

    pub(crate) async fn managed_prepare(
        &self,
        scope: &str,
        id: &str,
        anchor: u64,
        continuation_only: bool,
    ) -> ManagedPrepare<'_> {
        loop {
            let mut waiting = {
                let mut pending = lock(&self.preparing);
                let mut entries = lock(&self.entries);
                let now_ms = crate::executor::now_ms();
                let mut query = None;
                match Self::lookup(&mut entries, scope, id, anchor, now_ms) {
                    Some(entry) if !entry.recovery_marker() => {
                        if !continuation_only || !entry.needs_renewal(now_ms) {
                            return ManagedPrepare::Replay(entry.prepared.clone());
                        }
                        // Keep the original until a renewal succeeds or it expires.
                        // Cancellation must not change the next tool's recall query.
                        query = entry
                            .prepared
                            .as_ref()
                            .and_then(|p| p.rewritten_query.clone());
                    }
                    None if continuation_only => return ManagedPrepare::Miss,
                    _ => {}
                }
                let key = (scope.to_owned(), id.to_owned(), anchor);
                if let Some(signal) = pending.get(&key) {
                    signal.subscribe()
                } else {
                    pending.insert(key.clone(), watch::Sender::new(()));
                    return ManagedPrepare::Leader(
                        Preparation {
                            cache: self,
                            key,
                            fallback: false,
                        },
                        query,
                    );
                }
            };
            // Success and cancellation both close the channel. Never retain a
            // snapshot here: expiry and refresh still govern the replay lookup.
            if waiting.changed().await.is_ok() {
                return ManagedPrepare::Fallback;
            }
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
        Self::lookup(
            &mut lock(&self.entries),
            scope_id,
            conversation_id,
            anchor,
            now_ms,
        )
        .filter(|e| !e.recovery_marker())
        .map(|e| e.prepared.clone())
    }

    fn lookup<'a>(
        entries: &'a mut VecDeque<Entry>,
        scope_id: &str,
        conversation_id: &str,
        anchor: u64,
        now_ms: u64,
    ) -> Option<&'a mut Entry> {
        let now = Instant::now();
        entries.retain_mut(|e| e.retain(now_ms, now));
        entries.iter_mut().find(|e| {
            e.scope_id == scope_id && e.conversation_id == conversation_id && e.anchor == anchor
        })
    }

    // Only an actual, admitted injection can make a future tool call eligible.
    pub(crate) fn admit(&self, scope: &str, id: &str, anchor: u64, binding: &str) {
        if let Some(entry) = lock(&self.entries).iter_mut().find(|entry| {
            entry.scope_id == scope && entry.conversation_id == id && entry.anchor == anchor
        }) {
            entry.recoverable |= entry
                .prepared
                .as_ref()
                .is_some_and(|p| p.binding == binding);
        }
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

    // A delayed refresh verdict must not evict a sibling's newer binding.
    pub(crate) fn forget(
        &self,
        scope_id: &str,
        conversation_id: &str,
        anchor: u64,
        rejected_binding: Option<&str>,
    ) {
        lock(&self.entries).retain_mut(|e| {
            if e.scope_id != scope_id || e.conversation_id != conversation_id || e.anchor != anchor
            {
                return true;
            }
            let Some(binding) = rejected_binding else {
                return false;
            };
            if e.prepared
                .as_ref()
                .is_none_or(|block| block.binding != binding)
            {
                return true;
            }
            // Discard the rejected proof, bytes and rewrite. Already released
            // branches can still reprepare, even if Core rejected a renewed
            // proof on its very first check.
            e.prepared = None;
            e.recoverable = e.managed.is_some();
            e.recoverable
        });
    }

    /// 同一锚点保留先写入的值，只有唯一的受管续期请求能替换即将过期的结果或过期标记。
    /// 同一会话的不同锚点并存，上一回合迟到完成的准备不会挤掉当前回合。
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
        let mut managed = None;
        if let Some(index) = entries.iter().position(|e| {
            e.scope_id == scope_id && e.conversation_id == conversation_id && e.anchor == anchor
        }) {
            let current = &entries[index];
            if !current.recovery_marker() && !current.needs_renewal(crate::executor::now_ms()) {
                return &mut entries[index];
            }
            managed = entries.remove(index).and_then(|entry| entry.managed);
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
            stored_at: Instant::now(),
            recoverable: false,
            managed,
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

    #[tokio::test(start_paused = true)]
    async fn expiry_preserves_only_a_bounded_admitted_turn_key() {
        let cache = ReplayCache::default();
        let now = crate::executor::now_ms();
        let mut prepared = block("private").unwrap();
        prepared.rewritten_query = Some("rewrite".into());
        cache.put_if_absent("s", "c", 1, Some(prepared), now + 30_000);
        cache.admit("s", "c", 1, "b");
        cache.put_if_absent("s", "c", 2, None, now + 30_000);
        cache.put_if_absent("s", "c", 3, block("unapproved"), now + 30_000);
        assert!(matches!(
            cache.managed_prepare("s", "c", 1, true).await,
            ManagedPrepare::Replay(Some(_))
        ));
        assert_eq!(cache.get("s", "c", 1, now + 30_000), None);
        for anchor in [2, 3] {
            assert!(matches!(
                cache.managed_prepare("s", "c", anchor, true).await,
                ManagedPrepare::Miss
            ));
        }
        assert!(matches!(
            cache.managed_prepare("s", "c", 1, true).await,
            ManagedPrepare::Leader(_, None)
        ));
        assert_eq!(cache.get("s", "c", 1, now + 30_000 + MAX_RECOVERY_MS), None);
        assert!(matches!(
            cache.managed_prepare("s", "c", 1, true).await,
            ManagedPrepare::Miss
        ));
    }

    #[tokio::test(start_paused = true)]
    async fn a_short_binding_is_reused_for_the_first_minute_before_renewal() {
        let cache = ReplayCache::default();
        let expires = crate::executor::now_ms() + 120_000;
        cache.put_if_absent("s", "c", 1, block("initial"), expires);
        cache.admit("s", "c", 1, "b");

        tokio::time::advance(Duration::from_secs(59)).await;
        assert!(matches!(
            cache.managed_prepare("s", "c", 1, true).await,
            ManagedPrepare::Replay(Some(_))
        ));
        tokio::time::advance(Duration::from_secs(1)).await;
        assert!(matches!(
            cache.managed_prepare("s", "c", 1, true).await,
            ManagedPrepare::Leader(_, _)
        ));
    }

    #[tokio::test(start_paused = true)]
    async fn cancelled_renewal_keeps_the_rewrite_only_until_expiry() {
        let cache = ReplayCache::default();
        let mut prepared = block("private").unwrap();
        prepared.rewritten_query = Some("rewrite".into());
        cache.put_if_absent(
            "s",
            "c",
            1,
            Some(prepared),
            crate::executor::now_ms() + MAX_REPLAY_MS,
        );
        cache.admit("s", "c", 1, "b");
        tokio::time::advance(Duration::from_secs(241)).await;
        for _ in 0..2 {
            assert!(matches!(cache.managed_prepare("s", "c", 1, true).await,
                ManagedPrepare::Leader(_, Some(q)) if q == "rewrite"));
        }
        tokio::time::advance(Duration::from_secs(60)).await;
        assert!(matches!(
            cache.managed_prepare("s", "c", 1, true).await,
            ManagedPrepare::Leader(_, None)
        ));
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
