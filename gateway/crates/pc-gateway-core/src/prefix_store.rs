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

//! 记忆抽取复用的会话前缀（#2413）。
//!
//! 每个用户回合的终止响应放行后，网关在内存中保留这次发给上游的原始请求和响应输出，用一个随机句柄引用。
//! Core 抽取记忆时凭句柄请网关在这段前缀后追加抽取指令再发送，这样请求几乎全部命中服务商为 Agent 写下的
//! 前缀缓存。前缀只是临时的缓存线索：只在网关内存里，有上限，按时间过期；从不进入 Source 或证据。

use pc_gateway_transport::MemoryPool;
use std::collections::VecDeque;
use std::sync::{Arc, Mutex, MutexGuard};
use tokio::sync::{OwnedSemaphorePermit, Semaphore, TryAcquireError};

/// 保留的前缀数上限：超出后淘汰最早的。
const MAX_PREFIXES: usize = 64;
/// 保留的前缀总字节数上限：超出后淘汰最早的。一个前缀是整个请求体，只受网关的请求体上限约束，所以条数之外
/// 还要按字节封顶。
const MAX_PREFIX_BYTES: usize = 64 * 1024 * 1024;
/// 前缀保留时长：Core 的后台抽取通常在回合结束后几分钟内运行，服务商缓存也只保留这么久。
pub const PREFIX_TTL_MS: u64 = 30 * 60 * 1000;

/// 一个用户回合的前缀。
#[derive(Clone, Debug)]
pub struct PrefixEntry {
    pub scope_id: String,
    pub target_profile: String,
    pub conversation_id: String,
    /// 发给上游的原始请求体（终止响应对应的那次请求）。
    pub request_body: bytes::Bytes,
    /// 终止响应中可以重放的内容。
    pub response_output: PrefixOutput,
    /// 原请求里注入块的绑定与位置。抽取请求原样沿用，前缀里的注入块才能凭原绑定通过检查。
    pub prepared_contexts: Vec<pc_gateway_types::PreparedContextLocation>,
    /// 原请求带给上游的会话标识（[`UPSTREAM_SESSION_HEADER`]）。上游按它路由提示缓存，抽取请求带同一个值
    /// 才能命中这段前缀的缓存。
    pub session_id: Option<String>,
}

/// The terminal output and the wire protocol used to retain it.
#[derive(Clone, Debug)]
pub enum PrefixOutput {
    Chat(String),
    Responses(Vec<serde_json::Value>),
}

/// 上游用来把同一会话的请求路由到同一份提示缓存的请求头。
pub const UPSTREAM_SESSION_HEADER: &str = "session-id";

impl PrefixEntry {
    /// 请求体与响应输出的字节数。
    fn bytes(&self) -> usize {
        let output_bytes = match &self.response_output {
            PrefixOutput::Chat(text) => text.len(),
            PrefixOutput::Responses(items) => items.iter().map(|item| item.to_string().len()).sum(),
        };
        self.request_body.len() + output_bytes
    }
}

struct Kept {
    _memory: Option<OwnedSemaphorePermit>,
    handle: String,
    owner: Arc<()>,
    entry: Arc<PrefixEntry>,
    bytes: usize,
    expires_ms: u64,
}

/// Request intake and extraction share one KiB pool and its retained prefixes.
pub struct SharedMemoryBudget {
    permits: Arc<Semaphore>,
    pub(crate) prefixes: Arc<PrefixStore>,
}

impl SharedMemoryBudget {
    pub(crate) fn channel_prefixes(&self) -> PrefixStore {
        self.prefixes.for_channel()
    }

    pub fn new(permits: Arc<Semaphore>) -> Self {
        Self {
            prefixes: Arc::new(PrefixStore::with_budget(permits.clone())),
            permits,
        }
    }
}

impl std::fmt::Debug for SharedMemoryBudget {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SharedMemoryBudget")
            .field("permits", &self.permits)
            .finish_non_exhaustive()
    }
}

impl MemoryPool for SharedMemoryBudget {
    fn try_reserve(self: Arc<Self>, kib: u32) -> Result<OwnedSemaphorePermit, TryAcquireError> {
        let reserve = || self.permits.clone().try_acquire_many_owned(kib);
        match reserve() {
            Err(TryAcquireError::NoPermits) => {
                // Intake can fail before any prefix lookup or insertion. Only
                // take the cache lock under pressure, then retry locally once.
                drop(self.prefixes.prune_expired(crate::executor::now_ms()));
                reserve()
            }
            result => result,
        }
    }
}

/// One bounded retention store shared by managed channels.
#[derive(Clone, Default)]
pub struct PrefixBudget(Arc<PrefixStore>);

impl PrefixBudget {
    pub(crate) fn channel_prefixes(&self) -> PrefixStore {
        self.0.for_channel()
    }
}

#[derive(Default)]
pub struct PrefixStore {
    entries: Arc<Mutex<VecDeque<Kept>>>,
    owner: Arc<()>,
    budget: Option<Arc<Semaphore>>,
}

impl PrefixStore {
    fn for_channel(&self) -> Self {
        Self {
            entries: self.entries.clone(),
            budget: self.budget.clone(),
            owner: Arc::new(()),
        }
    }

    pub fn with_budget(budget: Arc<Semaphore>) -> Self {
        Self {
            budget: Some(budget),
            ..Self::default()
        }
    }

    pub fn forget_scope(&self, scope: &str) {
        lock(&self.entries).retain(|kept| kept.entry.scope_id != scope);
    }

    fn prune_expired(&self, now_ms: u64) -> MutexGuard<'_, VecDeque<Kept>> {
        let mut entries = lock(&self.entries);
        entries.retain(|kept| kept.expires_ms > now_ms);
        entries
    }

    /// 保存一个前缀，返回 128 位随机句柄。取不到随机数，或这一个前缀就超过总字节数上限时不保存：没有句柄的
    /// 回合走普通抽取。
    pub fn add(&self, entry: PrefixEntry, now_ms: u64) -> Option<String> {
        let bytes = entry.bytes();
        if bytes > MAX_PREFIX_BYTES {
            return None;
        }
        let mut random = [0u8; 16];
        getrandom::fill(&mut random).ok()?;
        let handle: String = random.iter().map(|b| format!("{b:02x}")).collect();
        let mut entries = self.prune_expired(now_ms);
        let mut total: usize = entries.iter().map(|kept| kept.bytes).sum();
        while entries.len() >= MAX_PREFIXES || total + bytes > MAX_PREFIX_BYTES {
            match entries.pop_front() {
                Some(evicted) => total -= evicted.bytes,
                None => break,
            }
        }
        let memory = if let Some(budget) = &self.budget {
            let units = u32::try_from(bytes.div_ceil(1024)).ok()?;
            // Leave room for fresh model traffic even with many retained prefixes.
            if bytes.saturating_add(total) / 1024 > budget.available_permits() / 2 {
                return None;
            }
            Some(budget.clone().try_acquire_many_owned(units).ok()?)
        } else {
            None
        };
        entries.push_back(Kept {
            _memory: memory,
            handle: handle.clone(),
            owner: self.owner.clone(),
            entry: Arc::new(entry),
            bytes,
            expires_ms: now_ms + PREFIX_TTL_MS,
        });
        Some(handle)
    }

    /// 句柄对应的前缀；句柄未知、已过期或属于其他执行器或 Scope 时为 `None`。
    pub fn get(&self, handle: &str, scope_id: &str, now_ms: u64) -> Option<Arc<PrefixEntry>> {
        self.prune_expired(now_ms)
            .iter()
            .find(|kept| {
                Arc::ptr_eq(&kept.owner, &self.owner)
                    && kept.handle == handle
                    && kept.entry.scope_id == scope_id
            })
            .map(|kept| kept.entry.clone())
    }
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn entry(scope: &str) -> PrefixEntry {
        PrefixEntry {
            scope_id: scope.into(),
            target_profile: "codex".into(),
            conversation_id: "codex-thread:a".into(),
            request_body: bytes::Bytes::from_static(b"{}"),
            response_output: PrefixOutput::Responses(Vec::new()),
            prepared_contexts: Vec::new(),
            session_id: None,
        }
    }

    #[test]
    fn handles_are_random_scoped_and_expire() {
        let store = PrefixStore::default();
        let first = store.add(entry("s"), 0).unwrap();
        let second = store.add(entry("s"), 0).unwrap();
        assert_ne!(first, second);
        assert_eq!(first.len(), 32);
        assert!(store.get(&first, "s", 1).is_some());
        assert!(
            store.get(&first, "other", 1).is_none(),
            "another Scope cannot use it"
        );
        assert!(store.get("unknown", "s", 1).is_none());
        assert!(store.get(&first, "s", PREFIX_TTL_MS).is_none(), "expired");
    }

    #[test]
    fn shared_memory_does_not_share_channel_prefix_identity() {
        let budget = SharedMemoryBudget::new(Arc::new(Semaphore::new(128)));
        let first = budget.channel_prefixes();
        let second = budget.channel_prefixes();
        let one = first.add(entry("same-scope"), 0).unwrap();
        let two = second.add(entry("same-scope"), 0).unwrap();
        assert!(first.get(&one, "same-scope", 1).is_some());
        assert!(second.get(&one, "same-scope", 1).is_none());
        assert!(first.get(&two, "same-scope", 1).is_none());
        let other = second.add(entry("other-scope"), 0).unwrap();
        first.forget_scope("same-scope");
        assert!(first.get(&one, "same-scope", 1).is_none());
        assert!(second.get(&two, "same-scope", 1).is_none());
        assert!(second.get(&other, "other-scope", 1).is_some());
    }

    #[test]
    fn memory_pressure_reclaims_expired_prefixes_without_extraction_traffic() {
        let permits = Arc::new(Semaphore::new(80));
        let pool = Arc::new(SharedMemoryBudget::new(permits.clone()));
        let now = crate::executor::now_ms();
        let live = pool.prefixes.add(entry("s"), now).unwrap();
        // A late insertion may expire before an earlier one.
        let expired = pool
            .prefixes
            .add(
                PrefixEntry {
                    request_body: bytes::Bytes::from(vec![0; 4 * 1024]),
                    ..entry("s")
                },
                now - PREFIX_TTL_MS - 60_000,
            )
            .unwrap();
        let queued = pool.clone().try_reserve(1).unwrap();
        assert_eq!(permits.available_permits(), 74);

        let request = pool.clone().try_reserve(78).unwrap();
        assert_eq!(permits.available_permits(), 0);
        assert!(pool.prefixes.get(&expired, "s", now).is_none());
        assert!(pool.prefixes.get(&live, "s", now).is_some());
        drop(request);
        assert!(matches!(
            pool.clone().try_reserve(79),
            Err(TryAcquireError::NoPermits)
        ));
        drop(queued);
        assert!(pool.try_reserve(79).is_ok());
    }

    #[test]
    fn the_store_is_bounded() {
        let store = PrefixStore::default();
        let oldest = store.add(entry("s"), 0).unwrap();
        for _ in 0..MAX_PREFIXES {
            store.add(entry("s"), 0);
        }
        assert!(store.get(&oldest, "s", 1).is_none());
    }

    #[test]
    fn the_budget_bounds_entries_across_owners() {
        let budget = PrefixBudget::default();
        let first = budget.channel_prefixes();
        let second = budget.channel_prefixes();
        let oldest = first.add(entry("s"), 0).unwrap();
        for _ in 1..MAX_PREFIXES {
            second.add(entry("s"), 0).unwrap();
        }
        assert!(first.get(&oldest, "s", 1).is_some());
        let newest = second.add(entry("s"), 0).unwrap();
        assert!(first.get(&oldest, "s", 1).is_none());
        assert!(second.get(&newest, "s", 1).is_some());
    }

    #[test]
    fn the_budget_bounds_bytes_across_owners() {
        let sized = |bytes: usize| PrefixEntry {
            request_body: bytes::Bytes::from(vec![b'x'; bytes]),
            ..entry("s")
        };
        let budget = PrefixBudget::default();
        let alpha = budget.channel_prefixes();
        let beta = budget.channel_prefixes();
        let first = alpha.add(sized(MAX_PREFIX_BYTES / 2), 0).unwrap();
        let second = beta.add(sized(MAX_PREFIX_BYTES / 2), 0).unwrap();
        assert!(alpha.get(&first, "s", 1).is_some(), "both fit the limit");
        let third = beta.add(sized(MAX_PREFIX_BYTES / 2), 0).unwrap();
        assert!(
            alpha.get(&first, "s", 1).is_none(),
            "the oldest is evicted for room"
        );
        assert!(beta.get(&second, "s", 1).is_some());
        assert!(beta.get(&third, "s", 1).is_some());
        assert!(
            alpha.add(sized(MAX_PREFIX_BYTES + 1), 0).is_none(),
            "a prefix over the limit is not kept"
        );
        assert!(beta.get(&third, "s", 1).is_some(), "and evicts nothing");
    }
}
