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

//! The ports the core depends on.
//!
//! Sources, policies, assessors, executors and channels are project-specific; the core only
//! knows these interfaces. Everything the core stores goes through [`Repository`], so one
//! implementation can keep the domain in memory for a test and another can keep it in SQLite
//! for a running service.

use std::time::Duration;

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

use crate::core::errors::CoreError;
use crate::core::model::{
    AdmissionCell, Assignment, Decision, Mandate, Strength, Thread, Ticket, Trigger,
    TriggerDisposition,
};

/// The result of the gate admitting a trigger.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GateResult {
    /// The trigger is inadmissible; the reason code says why.
    Refused { reason: String },
    Admissible {
        strength: Strength,
        basis: crate::core::model::MandateBasis,
    },
}

/// Whether a source receives a trigger.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ScopeResult {
    /// The source listens. `observed` says it also receives messages not addressed to the agent,
    /// and `row` names the receiving scope the admission table uses.
    Listened { observed: bool, row: Option<String> },
    /// The source does not listen; the reason code says why.
    Refused { reason: String },
}

/// Whether a source receives a trigger, and what it observes.
pub trait SourceScope {
    fn scope(&self, source: &str, meta: &serde_json::Value) -> ScopeResult;
}

/// The rules that decide who may originate work.
pub trait Policy {
    /// A version that changes when the rules change, so a stale evaluation can be detected.
    fn version(&self) -> String;
    /// Whether processing is paused; nothing expires while it is.
    fn paused(&self) -> bool;
    /// Who may originate work on a thread.
    fn gate(
        &self,
        trigger: &Trigger,
        thread: &Thread,
        tickets: &[Ticket],
        received: Option<ScopeResult>,
    ) -> GateResult;
    /// Whether the current policy still holds a mandate, for example before an ended ticket
    /// resumes.
    fn revalidate(&self, mandate: &Mandate) -> bool;
    /// Whether an inferred candidate may be accepted on the rules its assessment matched.
    fn admits_inferred(&self, rules: &[String]) -> bool;
    /// How long an assessor may take before an evaluation is recorded as unavailable.
    fn eval_timeout(&self) -> Duration;
}

/// What the assessor receives: bounded facts, never authority.
#[derive(Debug, Clone)]
pub struct Candidate {
    pub eval_id: String,
    pub thread: Thread,
    pub triggers: Vec<Trigger>,
    pub strength: Strength,
    pub policy_version: String,
    /// Every ticket on the thread, including ended ones, for duplicate judgement.
    pub tickets: Vec<Ticket>,
}

/// The verdict an assessment reaches.
#[derive(Debug, Clone)]
pub enum AssessmentOutcome {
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
        /// pc-mate's four-way intent analysis, kept with the ticket it accepts.
        verdict: Box<crate::model::TriageVerdict>,
        /// The RFC 2919 case the ticket belongs to.
        case_id: String,
    },
    Stop {
        ticket_id: String,
        reason: String,
        audit: Option<serde_json::Value>,
    },
}

/// The semantic judgement. `request` queues the assessment; the outcome returns through the
/// engine's `decide`.
pub trait Assessor {
    fn request(&self, candidate: &Candidate);
    /// Called whenever an evaluation ends, decided or not, so the assessor drops what it kept.
    fn release(&self, _eval_id: &str) {}
}

/// Executes assignments. Concurrency and workspace management are the executor's own concern.
pub trait Executor {
    /// Queue a pending assignment for launch.
    fn start(&self, ticket: &Ticket, assignment: &Assignment);
    /// Queue delivery of the ticket's waiting inputs to its running assignment.
    fn deliver(&self, ticket: &Ticket, assignment: &Assignment);
    /// End an assignment's work, such as cancelling its turn.
    fn stop(&self, ticket: &Ticket, assignment: &Assignment, reason: &str);
}

/// A message for a channel.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OutboundMessage {
    pub id: String,
    pub channel: crate::model::Channel,
    pub text: String,
    pub kind: ReplyKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ticket_id: Option<String>,
}

/// What a queued message is.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReplyKind {
    Acknowledgement,
    Reply,
    Notice,
}

/// Whether a queued message went out.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReplyStatus {
    Pending,
    Sent,
    Dropped,
}

/// The messages queued for channels.
pub trait Outbox {
    /// Queue a message idempotently: an id queued before keeps its first message.
    fn send(&self, message: OutboundMessage);
    /// Whether a message was queued, and what became of it.
    fn status(&self, id: &str) -> Option<ReplyStatus>;
    /// Withdraw a message that has not gone out.
    fn withdraw(&self, id: &str);
}

/// The durable state the core keeps.
pub trait Repository {
    fn trigger_get(&self, id: &str) -> Result<Option<Trigger>, CoreError>;
    fn trigger_save(&self, trigger: &Trigger) -> Result<(), CoreError>;
    fn disposition_get(&self, id: &str) -> Result<Option<TriggerDisposition>, CoreError>;
    fn disposition_save(&self, id: &str, value: &TriggerDisposition) -> Result<(), CoreError>;

    fn thread_get(&self, key: &str) -> Result<Option<Thread>, CoreError>;
    fn thread_save(&self, thread: &Thread) -> Result<(), CoreError>;
    fn thread_list(&self) -> Result<Vec<Thread>, CoreError>;

    fn ticket_get(&self, id: &str) -> Result<Option<Ticket>, CoreError>;
    fn ticket_save(&self, ticket: &Ticket) -> Result<(), CoreError>;
    fn ticket_list(&self) -> Result<Vec<Ticket>, CoreError>;

    fn decision_get(&self, id: &str) -> Result<Option<Decision>, CoreError>;
    fn decision_save(&self, decision: &Decision) -> Result<(), CoreError>;
    fn decision_by_thread(&self, key: &str) -> Result<Vec<Decision>, CoreError>;
}

/// An in-memory repository, used by the core's own tests.
#[derive(Debug, Default)]
pub struct MemoryRepository {
    pub triggers: std::sync::Mutex<std::collections::BTreeMap<String, Trigger>>,
    pub dispositions: std::sync::Mutex<std::collections::BTreeMap<String, TriggerDisposition>>,
    pub threads: std::sync::Mutex<std::collections::BTreeMap<String, Thread>>,
    pub tickets: std::sync::Mutex<std::collections::BTreeMap<String, Ticket>>,
    pub decisions: std::sync::Mutex<std::collections::BTreeMap<String, Decision>>,
}

impl Repository for MemoryRepository {
    fn trigger_get(&self, id: &str) -> Result<Option<Trigger>, CoreError> {
        Ok(self
            .triggers
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?
            .get(id)
            .cloned())
    }

    fn trigger_save(&self, trigger: &Trigger) -> Result<(), CoreError> {
        if let Ok(mut triggers) = self.triggers.lock() {
            triggers.insert(trigger.id.clone(), trigger.clone());
        }
        Ok(())
    }

    fn disposition_get(&self, id: &str) -> Result<Option<TriggerDisposition>, CoreError> {
        Ok(self
            .dispositions
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?
            .get(id)
            .cloned())
    }

    fn disposition_save(&self, id: &str, value: &TriggerDisposition) -> Result<(), CoreError> {
        if let Ok(mut dispositions) = self.dispositions.lock() {
            dispositions.insert(id.to_string(), value.clone());
        }
        Ok(())
    }

    fn thread_get(&self, key: &str) -> Result<Option<Thread>, CoreError> {
        Ok(self
            .threads
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?
            .get(key)
            .cloned())
    }

    fn thread_save(&self, thread: &Thread) -> Result<(), CoreError> {
        if let Ok(mut threads) = self.threads.lock() {
            threads.insert(thread.key.clone(), thread.clone());
        }
        Ok(())
    }

    fn thread_list(&self) -> Result<Vec<Thread>, CoreError> {
        let threads = self
            .threads
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?;
        Ok(threads.values().cloned().collect())
    }

    fn ticket_get(&self, id: &str) -> Result<Option<Ticket>, CoreError> {
        Ok(self
            .tickets
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?
            .get(id)
            .cloned())
    }

    fn ticket_save(&self, ticket: &Ticket) -> Result<(), CoreError> {
        if let Ok(mut tickets) = self.tickets.lock() {
            tickets.insert(ticket.id.clone(), ticket.clone());
        }
        Ok(())
    }

    fn ticket_list(&self) -> Result<Vec<Ticket>, CoreError> {
        let tickets = self
            .tickets
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?;
        Ok(tickets.values().cloned().collect())
    }

    fn decision_get(&self, id: &str) -> Result<Option<Decision>, CoreError> {
        Ok(self
            .decisions
            .lock()
            .map_err(|_| CoreError::new("repository_lock"))?
            .get(id)
            .cloned())
    }

    fn decision_save(&self, decision: &Decision) -> Result<(), CoreError> {
        if let Ok(mut decisions) = self.decisions.lock() {
            decisions.insert(decision.id.clone(), decision.clone());
        }
        Ok(())
    }

    fn decision_by_thread(&self, key: &str) -> Result<Vec<Decision>, CoreError> {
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

/// The name of an admission cell, for a policy that wants to report one.
pub fn cell_name(cell: AdmissionCell) -> &'static str {
    cell.as_str()
}

/// The moment a command runs.
pub type Now = DateTime<Utc>;
