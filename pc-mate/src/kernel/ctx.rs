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

//! What every part of the kernel shares: the repositories, the contracts, and the clock.

use chrono::{DateTime, Utc};

use crate::kernel::contracts::{EvidenceScope, Gatekeeper, Mailbox, Operator, Reviewer, Storage};
use crate::kernel::entities::{
    thread_key, Conversation, ConversationRef, InboundDisposition, InboundEvent, WorkItem,
    WorkItemEndBy, WorkItemInput,
};
use crate::kernel::failure::{CoreError, CoreResult};
use crate::kernel::keys::key;

/// The shared state of one command.
pub struct Ctx<'a> {
    pub repo: &'a dyn Storage,
    pub policy: &'a dyn Gatekeeper,
    pub scope: &'a dyn EvidenceScope,
    pub reviewer: &'a dyn Reviewer,
    pub operator: &'a dyn Operator,
    pub mailbox: &'a dyn Mailbox,
    pub now: DateTime<Utc>,
}

impl Ctx<'_> {
    /// The stored thread, or an unsaved empty one.
    pub fn thread(&self, reference: &ConversationRef) -> CoreResult<Conversation> {
        let key = thread_key(reference);
        Ok(self
            .repo
            .thread_get(&key)?
            .unwrap_or_else(|| Conversation::new(reference.clone(), self.now)))
    }

    /// The stored thread by key.
    pub fn thread_by_key(&self, key: &str) -> CoreResult<Option<Conversation>> {
        self.repo.thread_get(key)
    }

    pub fn require_work_item(&self, work_item_id: &str) -> CoreResult<WorkItem> {
        self.repo
            .work_item_get(work_item_id)?
            .ok_or(CoreError::new("unknown_work_item"))
    }

    /// The work_items subscribed to a thread.
    pub fn work_items_on_thread(&self, thread: &Conversation) -> CoreResult<Vec<WorkItem>> {
        let mut work_items = Vec::new();
        for id in &thread.subscriptions {
            if let Some(work_item) = self.repo.work_item_get(id)? {
                work_items.push(work_item);
            }
        }
        Ok(work_items)
    }

    /// The trigger a work_item started from.
    pub fn source(&self, work_item: &WorkItem) -> CoreResult<Option<InboundEvent>> {
        self.repo.trigger_get(&work_item.origin.trigger_id)
    }

    /// Whether a trigger reached a work_item.
    pub fn reaches(
        &self,
        work_item: &WorkItem,
        trigger: &InboundEvent,
        context: bool,
    ) -> CoreResult<bool> {
        if work_item.origin.trigger_id == trigger.id {
            return Ok(true);
        }
        let input = work_item.inputs.iter().any(|input| {
            matches!(
                input,
                WorkItemInput::InboundEvent { trigger_id, .. } if trigger_id == &trigger.id
            )
        });
        let mut subscribed = false;
        for reference in &trigger.threads {
            let key = thread_key(reference);
            let Some(current) = self.repo.thread_get(&key)? else {
                continue;
            };
            let owns = current.subscriptions.iter().any(|id| id == &work_item.id);
            let only_context = current.context.iter().any(|id| id == &work_item.id);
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
                Ok(Some(current)) => !current.context.contains(&work_item.id),
                _ => true,
            }
        }))
    }

    /// The work_items whose worker decides a person's follow-up.
    ///
    /// A message a work_item's worker already holds is that work_item's business: the main session may
    /// only stop the work on it. A message that reached no work_item goes to the reviewer.
    pub fn owners(&self, trigger: &InboundEvent) -> CoreResult<Vec<String>> {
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
            .map(|handback| handback.work_item_id.clone())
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
            if let Some(judgement) = &thread.judging {
                if judgement.trigger_ids.contains(&trigger.id) {
                    return Ok(Vec::new());
                }
            }
        }
        let mut owners = Vec::new();
        for id in reached {
            let Some(work_item) = self.repo.work_item_get(&id)? else {
                continue;
            };
            let resumes = work_item
                .ended
                .as_ref()
                .map(|ended| ended.by != WorkItemEndBy::Human)
                .unwrap_or(true)
                // A finished work_item does not own the next message; only one that is still
                // waiting for an answer keeps the message for itself.
                && work_item.awaits_answer();
            let waiting = work_item.inputs.iter().any(|input| {
                matches!(
                    input,
                    WorkItemInput::InboundEvent { trigger_id, id, .. }
                        if trigger_id == &trigger.id && work_item.undelivered.contains(id)
                )
            });
            if work_item.is_live() || (resumes && waiting) {
                owners.push(id);
            }
        }
        Ok(owners)
    }

    /// Refuse a main-session routing of a follow-up a work_item's worker still decides.
    pub fn left_to_workers(&self, trigger: &InboundEvent) -> CoreResult<()> {
        let owners = self.owners(trigger)?;
        if owners.is_empty() {
            return Ok(());
        }
        Err(CoreError::new("worker_decides").with("work_items", owners.join(", ")))
    }

    /// Queue a trigger on its primary thread for the next judgement.
    pub fn queue_for_judgement(&self, trigger: &InboundEvent) -> CoreResult<bool> {
        let Some(reference) = trigger.threads.first() else {
            return Ok(false);
        };
        let mut thread = self.thread(reference)?;
        if thread.pending.contains(&trigger.id) {
            return Ok(false);
        }
        if let Some(judgement) = &thread.judging {
            if judgement.trigger_ids.contains(&trigger.id) {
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

    /// Record that a work_item's worker hands a trigger back as beyond the work_item.
    pub fn hand_back(
        &self,
        work_item_id: &str,
        trigger: &InboundEvent,
        reason: &str,
    ) -> CoreResult<bool> {
        let decided = self.owners(trigger)?.iter().any(|id| id == work_item_id);
        let mut disposition =
            self.repo
                .disposition_get(&trigger.id)?
                .unwrap_or_else(|| InboundDisposition {
                    at: self.now,
                    ..Default::default()
                });
        disposition
            .handbacks
            .push(crate::kernel::entities::ReturnHandoff {
                work_item_id: work_item_id.to_string(),
                reason: reason.to_string(),
                at: self.now,
            });
        self.repo.disposition_save(&trigger.id, &disposition)?;
        if decided && self.owners(trigger)?.is_empty() {
            return self.queue_for_judgement(trigger);
        }
        Ok(false)
    }

    /// Record that a work_item's worker took a person's message up.
    pub fn take_up(&self, work_item_id: &str, trigger_id: &str) -> CoreResult<()> {
        if let Some(mut disposition) = self.repo.disposition_get(trigger_id)? {
            if !disposition.acked.iter().any(|id| id == work_item_id) {
                disposition.acked.push(work_item_id.to_string());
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
