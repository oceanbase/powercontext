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

//! What every part of the core shares: the repositories, the ports, and the clock.

use chrono::{DateTime, Utc};

use crate::core::errors::{CoreError, CoreResult};
use crate::core::ids::key;
use crate::core::model::{
    thread_key, Thread, ThreadRef, Ticket, TicketEndBy, TicketInput, Trigger, TriggerDisposition,
};
use crate::core::ports::{Assessor, Executor, Outbox, Policy, Repository, SourceScope};

/// The shared state of one command.
pub struct Ctx<'a> {
    pub repo: &'a mut dyn Repository,
    pub policy: &'a dyn Policy,
    pub scope: &'a dyn SourceScope,
    pub assessor: &'a dyn Assessor,
    pub executor: &'a dyn Executor,
    pub outbox: &'a dyn Outbox,
    pub now: DateTime<Utc>,
}

impl Ctx<'_> {
    /// The stored thread, or an unsaved empty one.
    pub fn thread(&self, reference: &ThreadRef) -> CoreResult<Thread> {
        let key = thread_key(reference);
        Ok(self
            .repo
            .thread_get(&key)?
            .unwrap_or_else(|| Thread::new(reference.clone(), self.now)))
    }

    /// The stored thread by key.
    pub fn thread_by_key(&self, key: &str) -> CoreResult<Option<Thread>> {
        self.repo.thread_get(key)
    }

    pub fn require_ticket(&self, ticket_id: &str) -> CoreResult<Ticket> {
        self.repo
            .ticket_get(ticket_id)?
            .ok_or(CoreError::new("unknown_ticket"))
    }

    /// The tickets subscribed to a thread.
    pub fn tickets_on_thread(&self, thread: &Thread) -> CoreResult<Vec<Ticket>> {
        let mut tickets = Vec::new();
        for id in &thread.subscriptions {
            if let Some(ticket) = self.repo.ticket_get(id)? {
                tickets.push(ticket);
            }
        }
        Ok(tickets)
    }

    /// The trigger a ticket started from.
    pub fn source(&self, ticket: &Ticket) -> CoreResult<Option<Trigger>> {
        self.repo.trigger_get(&ticket.origin.trigger_id)
    }

    /// Whether a trigger reached a ticket.
    pub fn reaches(&self, ticket: &Ticket, trigger: &Trigger, context: bool) -> CoreResult<bool> {
        if ticket.origin.trigger_id == trigger.id {
            return Ok(true);
        }
        let input = ticket.inputs.iter().any(|input| {
            matches!(
                input,
                TicketInput::Trigger { trigger_id, .. } if trigger_id == &trigger.id
            )
        });
        let mut subscribed = false;
        for reference in &trigger.threads {
            let key = thread_key(reference);
            let Some(current) = self.repo.thread_get(&key)? else {
                continue;
            };
            let owns = current.subscriptions.iter().any(|id| id == &ticket.id);
            let only_context = current.context.iter().any(|id| id == &ticket.id);
            if owns && (context || !only_context) {
                subscribed = true;
                break;
            }
        }
        if subscribed {
            return Ok(true);
        }
        if !input {
            return Ok(false);
        }
        Ok(trigger.threads.iter().all(|reference| {
            let key = thread_key(reference);
            match self.repo.thread_get(&key) {
                Ok(Some(current)) => !current.context.contains(&ticket.id),
                _ => true,
            }
        }))
    }

    /// The tickets whose worker decides a person's follow-up.
    ///
    /// A message a ticket's worker already holds is that ticket's business: the main session may
    /// only stop the work on it. A message that reached no ticket goes to the evaluator.
    pub fn owners(&self, trigger: &Trigger) -> CoreResult<Vec<String>> {
        if !trigger.human {
            return Ok(Vec::new());
        }
        let Some(disposition) = self.repo.disposition_get(&trigger.id)? else {
            return Ok(Vec::new());
        };
        if disposition.requeued {
            return Ok(Vec::new());
        }
        let returned: Vec<String> = disposition
            .handbacks
            .iter()
            .map(|handback| handback.ticket_id.clone())
            .collect();
        let reached: Vec<String> = disposition
            .fanout
            .iter()
            .filter(|id| !returned.contains(id) && !disposition.context.contains(id))
            .cloned()
            .collect();
        if reached.is_empty() {
            return Ok(Vec::new());
        }
        let primary = trigger.threads.first().map(thread_key).unwrap_or_default();
        if let Some(thread) = self.repo.thread_get(&primary)? {
            if let Some(evaluation) = &thread.evaluating {
                if evaluation.trigger_ids.contains(&trigger.id) {
                    return Ok(Vec::new());
                }
            }
        }
        let mut owners = Vec::new();
        for id in reached {
            let Some(ticket) = self.repo.ticket_get(&id)? else {
                continue;
            };
            let resumes = ticket
                .ended
                .as_ref()
                .map(|ended| ended.by != TicketEndBy::Human)
                .unwrap_or(true);
            let waiting = ticket.inputs.iter().any(|input| {
                matches!(
                    input,
                    TicketInput::Trigger { trigger_id, id, .. }
                        if trigger_id == &trigger.id && ticket.undelivered.contains(id)
                )
            });
            if ticket.is_live() || (resumes && waiting) {
                owners.push(id);
            }
        }
        Ok(owners)
    }

    /// Refuse a main-session routing of a follow-up a ticket's worker still decides.
    pub fn left_to_workers(&self, trigger: &Trigger) -> CoreResult<()> {
        let owners = self.owners(trigger)?;
        if owners.is_empty() {
            return Ok(());
        }
        Err(CoreError::new("worker_decides").with("tickets", owners.join(", ")))
    }

    /// Queue a trigger on its primary thread for the next evaluation.
    pub fn queue_for_eval(&self, trigger: &Trigger) -> CoreResult<bool> {
        let Some(reference) = trigger.threads.first() else {
            return Ok(false);
        };
        let mut thread = self.thread(reference)?;
        if thread.pending.contains(&trigger.id) {
            return Ok(false);
        }
        if let Some(evaluation) = &thread.evaluating {
            if evaluation.trigger_ids.contains(&trigger.id) {
                return Ok(false);
            }
        }
        thread.pending.push(trigger.id.clone());
        // The batch window starts with the oldest waiting message, so a burst stays together.
        if thread.pending_since.is_none() {
            thread.pending_since = Some(trigger.at);
        }
        self.repo.thread_save(&thread)?;
        Ok(true)
    }

    /// Record that a ticket's worker hands a trigger back as beyond the ticket.
    pub fn hand_back(&self, ticket_id: &str, trigger: &Trigger, reason: &str) -> CoreResult<bool> {
        let decided = self.owners(trigger)?.iter().any(|id| id == ticket_id);
        let mut disposition =
            self.repo
                .disposition_get(&trigger.id)?
                .unwrap_or_else(|| TriggerDisposition {
                    at: self.now,
                    ..Default::default()
                });
        disposition.handbacks.push(crate::core::model::Handback {
            ticket_id: ticket_id.to_string(),
            reason: reason.to_string(),
            at: self.now,
        });
        self.repo.disposition_save(&trigger.id, &disposition)?;
        if decided && self.owners(trigger)?.is_empty() {
            return self.queue_for_eval(trigger);
        }
        Ok(false)
    }

    /// Record that a ticket's worker took a person's message up.
    pub fn take_up(&self, ticket_id: &str, trigger_id: &str) -> CoreResult<()> {
        if let Some(mut disposition) = self.repo.disposition_get(trigger_id)? {
            if !disposition.acked.iter().any(|id| id == ticket_id) {
                disposition.acked.push(ticket_id.to_string());
                self.repo.disposition_save(trigger_id, &disposition)?;
            }
        }
        Ok(())
    }

    /// The id of an input, derived from its parts so a replay produces the same one.
    pub fn input_id(&self, parts: &[&str]) -> String {
        key(parts)
    }
}
