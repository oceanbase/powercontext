// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! The contracts the kernel depends on.
//!
//! Sources, policies, reviewers, operators and channels are project-specific; the kernel only
//! knows these interfaces. Everything the kernel stores goes through [`Storage`], so one
//! implementation can keep the domain in memory for a test and another can keep it in SQLite
//! for a running service.

use std::time::Duration;

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

use crate::kernel::entities::{
    Authority, AuthorityLevel, ContactSlot, Conversation, Delegation, InboundDisposition,
    InboundEvent, Ruling, WorkItem,
};
use crate::kernel::failure::CoreError;

/// The result of the gate admitting a trigger.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GateDecision {
    /// The trigger is inadmissible; the reason code says why.
    Refused { reason: String },
    Admissible {
        strength: AuthorityLevel,
        basis: crate::kernel::entities::AuthorityBasis,
    },
}

/// Whether a source receives a trigger.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ScopeReading {
    /// The source listens. `observed` says it also receives messages not addressed to the agent,
    /// and `row` names the receiving scope the authority table uses.
    Listened { observed: bool, row: Option<String> },
    /// The source does not listen; the reason code says why.
    Refused { reason: String },
}

/// Whether a source receives a trigger, and what it observes.
pub trait EvidenceScope {
    fn scope(&self, source: &str, meta: &serde_json::Value) -> ScopeReading;
}

/// The rules that decide who may originate work.
pub trait Gatekeeper {
    /// A version that changes when the rules change, so a stale judgement can be detected.
    fn version(&self) -> String;
    /// Whether processing is paused; nothing expires while it is.
    fn paused(&self) -> bool;
    /// Who may originate work on a thread.
    fn gate(
        &self,
        trigger: &InboundEvent,
        thread: &Conversation,
        work_items: &[WorkItem],
        received: Option<ScopeReading>,
    ) -> GateDecision;
    /// Whether the current policy still holds a authority, for example before an ended work_item
    /// resumes.
    fn revalidate(&self, authority: &Authority) -> bool;
    /// Whether an inferred candidate may be accepted on the rules its assessment matched, acting
    /// in `scope`.
    fn admits_inferred(&self, rules: &[String], scope: &str) -> bool;
    /// How long an reviewer may take before an judgement is recorded as unavailable.
    fn judgement_timeout(&self) -> Duration;
}

/// What the reviewer receives: bounded facts, never authority.
#[derive(Debug, Clone)]
pub struct Suggestion {
    pub judgement_id: String,
    pub thread: Conversation,
    pub triggers: Vec<InboundEvent>,
    pub strength: AuthorityLevel,
    pub policy_version: String,
    /// Every work_item on the thread, including ended ones, for duplicate judgement.
    pub work_items: Vec<WorkItem>,
}

/// The verdict an assessment reaches.
#[derive(Debug, Clone)]
pub enum ReviewOutcome {
    Ignore {
        reason: String,
        audit: Option<serde_json::Value>,
    },
    Unavailable {
        reason: String,
        audit: Option<serde_json::Value>,
    },
    Accept {
        title: String,
        scope: String,
        reason: String,
        acknowledgement: Option<String>,
        rules: Vec<String>,
        audit: Option<serde_json::Value>,
        /// pc-mate's four-way intent analysis, kept with the work_item it accepts.
        verdict: Box<crate::domain::IntentVerdict>,
        /// The RFC 2919 case the work_item belongs to.
        case_id: String,
    },
    Stop {
        work_item_id: String,
        reason: String,
        audit: Option<serde_json::Value>,
    },
}

/// The semantic judgement. `request` queues the assessment; the outcome returns through the
/// pipeline's `decide`.
pub trait Reviewer {
    fn request(&self, candidate: &Suggestion);
    /// Called whenever an judgement ends, decided or not, so the reviewer drops what it kept.
    fn release(&self, _judgement_id: &str) {}
}

/// Executes delegations. Concurrency and workspace management are the operator's own concern.
pub trait Operator {
    /// Queue a pending delegation for launch.
    fn start(&self, work_item: &WorkItem, delegation: &Delegation);
    /// Queue delivery of the work_item's waiting inputs to its running delegation.
    fn deliver(&self, work_item: &WorkItem, delegation: &Delegation);
    /// End an delegation's work, such as cancelling its turn.
    fn stop(&self, work_item: &WorkItem, delegation: &Delegation, reason: &str);
}

/// A message for a channel.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DeliveryMessage {
    pub id: String,
    pub channel: crate::domain::Channel,
    pub text: String,
    pub kind: ResponseKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub work_item_id: Option<String>,
}

/// What a queued message is.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ResponseKind {
    Acknowledgement,
    Response,
    Notice,
}

/// Whether a queued message went out.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeliveryStatus {
    Pending,
    Sent,
    Dropped,
}

/// The messages queued for channels.
pub trait Mailbox {
    /// Queue a message idempotently: an id queued before keeps its first message.
    fn send(&self, message: DeliveryMessage);
    /// Whether a message was queued, and what became of it.
    fn status(&self, id: &str) -> Option<DeliveryStatus>;
    /// Withdraw a message that has not gone out.
    fn withdraw(&self, id: &str);
}

/// The durable state the kernel keeps.
pub trait Storage {
    fn trigger_get(&self, id: &str) -> Result<Option<InboundEvent>, CoreError>;
    fn trigger_save(&self, trigger: &InboundEvent) -> Result<(), CoreError>;
    fn disposition_get(&self, id: &str) -> Result<Option<InboundDisposition>, CoreError>;
    fn disposition_save(&self, id: &str, value: &InboundDisposition) -> Result<(), CoreError>;

    fn thread_get(&self, key: &str) -> Result<Option<Conversation>, CoreError>;
    fn thread_save(&self, thread: &Conversation) -> Result<(), CoreError>;
    fn thread_list(&self) -> Result<Vec<Conversation>, CoreError>;

    fn work_item_get(&self, id: &str) -> Result<Option<WorkItem>, CoreError>;
    fn work_item_save(&self, work_item: &WorkItem) -> Result<(), CoreError>;
    fn work_item_list(&self) -> Result<Vec<WorkItem>, CoreError>;

    fn decision_get(&self, id: &str) -> Result<Option<Ruling>, CoreError>;
    fn decision_save(&self, decision: &Ruling) -> Result<(), CoreError>;
    fn decision_by_thread(&self, key: &str) -> Result<Vec<Ruling>, CoreError>;
}

/// An in-memory repository, used by the kernel's own tests.
#[derive(Debug, Default)]
pub struct MemoryStorage {
    pub triggers: std::sync::Mutex<std::collections::BTreeMap<String, InboundEvent>>,
    pub dispositions: std::sync::Mutex<std::collections::BTreeMap<String, InboundDisposition>>,
    pub threads: std::sync::Mutex<std::collections::BTreeMap<String, Conversation>>,
    pub work_items: std::sync::Mutex<std::collections::BTreeMap<String, WorkItem>>,
    pub decisions: std::sync::Mutex<std::collections::BTreeMap<String, Ruling>>,
}

impl Storage for MemoryStorage {
    fn trigger_get(&self, id: &str) -> Result<Option<InboundEvent>, CoreError> {
        Ok(self
            .triggers
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?
            .get(id)
            .cloned())
    }

    fn trigger_save(&self, trigger: &InboundEvent) -> Result<(), CoreError> {
        if let Ok(mut triggers) = self.triggers.lock() {
            triggers.insert(trigger.id.clone(), trigger.clone());
        }
        Ok(())
    }

    fn disposition_get(&self, id: &str) -> Result<Option<InboundDisposition>, CoreError> {
        Ok(self
            .dispositions
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?
            .get(id)
            .cloned())
    }

    fn disposition_save(&self, id: &str, value: &InboundDisposition) -> Result<(), CoreError> {
        if let Ok(mut dispositions) = self.dispositions.lock() {
            dispositions.insert(id.to_string(), value.clone());
        }
        Ok(())
    }

    fn thread_get(&self, key: &str) -> Result<Option<Conversation>, CoreError> {
        Ok(self
            .threads
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?
            .get(key)
            .cloned())
    }

    fn thread_save(&self, thread: &Conversation) -> Result<(), CoreError> {
        if let Ok(mut threads) = self.threads.lock() {
            threads.insert(thread.key.clone(), thread.clone());
        }
        Ok(())
    }

    fn thread_list(&self) -> Result<Vec<Conversation>, CoreError> {
        let threads = self
            .threads
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?;
        Ok(threads.values().cloned().collect())
    }

    fn work_item_get(&self, id: &str) -> Result<Option<WorkItem>, CoreError> {
        Ok(self
            .work_items
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?
            .get(id)
            .cloned())
    }

    fn work_item_save(&self, work_item: &WorkItem) -> Result<(), CoreError> {
        if let Ok(mut work_items) = self.work_items.lock() {
            work_items.insert(work_item.id.clone(), work_item.clone());
        }
        Ok(())
    }

    fn work_item_list(&self) -> Result<Vec<WorkItem>, CoreError> {
        let work_items = self
            .work_items
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?;
        Ok(work_items.values().cloned().collect())
    }

    fn decision_get(&self, id: &str) -> Result<Option<Ruling>, CoreError> {
        Ok(self
            .decisions
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?
            .get(id)
            .cloned())
    }

    fn decision_save(&self, decision: &Ruling) -> Result<(), CoreError> {
        if let Ok(mut decisions) = self.decisions.lock() {
            decisions.insert(decision.id.clone(), decision.clone());
        }
        Ok(())
    }

    fn decision_by_thread(&self, key: &str) -> Result<Vec<Ruling>, CoreError> {
        let decisions = self
            .decisions
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?;
        Ok(decisions
            .values()
            .filter(|decision| decision.thread_key == key)
            .cloned()
            .collect())
    }
}

/// The name of an authority slot, for a policy that wants to report one.
pub fn slot_name(slot: ContactSlot) -> &'static str {
    slot.as_str()
}

/// The moment a command runs.
pub type Now = DateTime<Utc>;
