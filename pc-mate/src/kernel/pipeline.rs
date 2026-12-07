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

//! The domain pipeline: the single entry point of the kernel.
//!
//! Callers receive role-scoped methods rather than the whole pipeline, so a source, a person and
//! the operator cannot reach for what is not theirs.

use chrono::{DateTime, Utc};

use crate::domain::InboundEvent;
use crate::kernel::contracts::{
    EvidenceScope, Gatekeeper, Mailbox, Operator, Reviewer, Storage, Suggestion,
};
use crate::kernel::ctx::Ctx;
use crate::kernel::delegations::DelegationReport;
use crate::kernel::entities::{ConversationRef, Ruling, WatchOutcome, WorkItem};
use crate::kernel::failure::{CoreError, CoreResult};
use crate::kernel::ingress::{self, ReceiveResult};
use crate::kernel::judgements;
use crate::kernel::responses::{self, Response, ResponseRequest};
use crate::kernel::workitems;

/// The pipeline, with the contracts it drives.
pub struct Pipeline<'a> {
    pub repo: &'a dyn Storage,
    pub policy: &'a dyn Gatekeeper,
    pub scope: &'a dyn EvidenceScope,
    pub reviewer: &'a dyn Reviewer,
    pub operator: &'a dyn Operator,
    pub mailbox: &'a dyn Mailbox,
    pub now: DateTime<Utc>,
}

impl<'a> Pipeline<'a> {
    /// The context every part shares.
    fn ctx(&self) -> Ctx<'_> {
        Ctx {
            repo: self.repo,
            policy: self.policy,
            scope: self.scope,
            reviewer: self.reviewer,
            operator: self.operator,
            mailbox: self.mailbox,
            now: self.now,
        }
    }

    // ---- Sources

    /// Take in a trigger: store it once, fan it out to the work_items that
    /// subscribe to its threads, and queue it for judgement.
    pub fn receive(&mut self, trigger: InboundEvent) -> CoreResult<ReceiveResult> {
        let ctx = self.ctx();
        ingress::receive(&ctx, trigger)
    }

    /// Make an open work_item follow one of its threads.
    pub fn bind_thread(
        &mut self,
        work_item_id: &str,
        thread: &ConversationRef,
        own: bool,
    ) -> CoreResult<WorkItem> {
        let ctx = self.ctx();
        workitems::bind(&ctx, work_item_id, thread, own)
    }

    /// Record that a thread closed.
    pub fn thread_closed(
        &mut self,
        thread: &ConversationRef,
        outcome: WatchOutcome,
        at: DateTime<Utc>,
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        workitems::thread_closed(&ctx, thread, outcome, at)
    }

    // ---- The clock

    /// Expire the judgements that ran out of time, start the judgements of
    /// the threads whose queued triggers waited long enough, and resume the
    /// ended work_items a person's message reached.
    ///
    /// `batch_window` is the quiet period a thread's messages wait before they
    /// are assessed together: consecutive messages about one problem are one
    /// assessment, not several.
    pub fn judge_due(&mut self, batch_window: chrono::Duration) -> CoreResult<()> {
        let now = self.now;
        let threads = self.repo.thread_list()?;
        for thread in &threads {
            if thread.judging.is_some() {
                let ctx = self.ctx();
                judgements::due(&ctx, thread)?;
            }
        }
        if self.policy.paused() {
            return Ok(());
        }
        let work_items = self.repo.work_item_list()?;
        for work_item in &work_items {
            if !work_item.is_live() && !work_item.undelivered.is_empty() {
                let ctx = self.ctx();
                workitems::wake(&ctx, &work_item.id)?;
            }
        }
        let threads = self.repo.thread_list()?;
        for thread in &threads {
            if thread.pending.is_empty() || thread.judging.is_some() {
                continue;
            }
            let waited = thread
                .pending_since
                .map(|since| now - since >= batch_window)
                .unwrap_or(false);
            if !waited {
                continue;
            }
            let ctx = self.ctx();
            judgements::start(&ctx, &thread.key)?;
        }
        Ok(())
    }

    // ---- The main session

    /// The candidate of the judgement that holds a trigger.
    pub fn candidate(&mut self, trigger_id: &str) -> CoreResult<Option<Suggestion>> {
        let ctx = self.ctx();
        judgements::candidate(&ctx, trigger_id)
    }

    /// The reviewer delivered an judgement's candidate to its session.
    pub fn candidate_delivered(&mut self, judgement_id: &str) -> CoreResult<()> {
        let ctx = self.ctx();
        judgements::delivered(&ctx, judgement_id)
    }

    /// Decide a trigger.
    pub fn decide(
        &mut self,
        trigger_id: &str,
        outcome: judgements::ReviewResult,
    ) -> CoreResult<Ruling> {
        let ctx = self.ctx();
        judgements::decide(&ctx, trigger_id, outcome)
    }

    /// Attach a trigger to a work_item that the message points at.
    pub fn attach(
        &mut self,
        work_item_id: &str,
        trigger_id: &str,
        note: Option<&str>,
    ) -> CoreResult<WorkItem> {
        let ctx = self.ctx();
        let trigger = workitems::attachable(&ctx, work_item_id, trigger_id)?;
        judgements::withdraw(&ctx, &trigger)?;
        workitems::attach(&ctx, work_item_id, &trigger, note)?;
        judgements::routed(&ctx, trigger_id, work_item_id)?;
        workitems::wake(&ctx, work_item_id)?;
        ctx.require_work_item(work_item_id)
    }

    /// Ask a running worker that waits for its status.
    pub fn request_status(&mut self, work_item_id: &str) -> CoreResult<bool> {
        let ctx = self.ctx();
        workitems::request_status(&ctx, work_item_id)
    }

    /// Queue a message for the channel its purpose names.
    pub fn reply(&mut self, request: &ResponseRequest) -> CoreResult<Response> {
        let ctx = self.ctx();
        responses::reply(&ctx, request)
    }

    // ---- People

    /// Queue a stored trigger for a fresh judgement.
    pub fn rejudge(&mut self, trigger_id: &str) -> CoreResult<bool> {
        let ctx = self.ctx();
        judgements::rejudge(&ctx, trigger_id)
    }

    /// Dismiss the problem an unavailable decision shows.
    pub fn dismiss(&mut self, decision_id: &str) -> CoreResult<Ruling> {
        let ctx = self.ctx();
        judgements::dismiss(&ctx, decision_id)
    }

    /// Drop every work_item's subscription to a thread.
    pub fn unsubscribe(&mut self, thread: &str) -> CoreResult<bool> {
        let ctx = self.ctx();
        workitems::drop_subscriptions(&ctx, thread, None, None)
    }

    /// A person stops a work_item.
    pub fn stop_work_item(
        &mut self,
        work_item_id: &str,
        reason: Option<&str>,
    ) -> CoreResult<WorkItem> {
        let ctx = self.ctx();
        workitems::stop(&ctx, work_item_id, reason)
    }

    /// A person retries a work_item whose worker reported failed or blocked.
    pub fn retry_work_item(&mut self, work_item_id: &str) -> CoreResult<WorkItem> {
        let ctx = self.ctx();
        workitems::retry(&ctx, work_item_id)
    }

    pub(crate) fn finish_work_item(
        &self,
        work_item_id: &str,
        outcome: crate::kernel::entities::WorkItemOutcome,
        reason: &str,
    ) -> CoreResult<()> {
        workitems::end(
            &self.ctx(),
            work_item_id,
            crate::kernel::entities::WorkItemEndBy::Operator,
            outcome,
            self.now,
            Some(reason),
        )
    }

    pub(crate) fn start_review_round(&self, work_item: WorkItem) -> CoreResult<()> {
        workitems::start_review_round(&self.ctx(), work_item)
    }

    // ---- The operator

    /// The operator's fact that an delegation runs.
    pub fn delegation_started(
        &mut self,
        work_item_id: &str,
        delegation_id: &str,
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::kernel::delegations::started(&ctx, work_item_id, delegation_id)
    }

    /// The operator's fact that the inputs reached the delegation.
    pub fn inputs_delivered(
        &mut self,
        work_item_id: &str,
        delegation_id: &str,
        input_ids: &[String],
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::kernel::delegations::delivered(&ctx, work_item_id, delegation_id, input_ids)
    }

    /// The operator's fact that the worker's session took the inputs into a step.
    pub fn inputs_read(&mut self, work_item_id: &str, input_ids: &[String]) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::kernel::delegations::read(&ctx, work_item_id, input_ids)
    }

    /// The operator's fact that a turn of the worker ended.
    pub fn turn_ended(&mut self, work_item_id: &str, delegation_id: &str) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::kernel::delegations::turn_ended(&ctx, work_item_id, delegation_id)
    }

    /// The operator's fact that delivering the inputs failed.
    pub fn delivery_failed(
        &mut self,
        work_item_id: &str,
        delegation_id: &str,
        error: &str,
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::kernel::delegations::delivery_failed(&ctx, work_item_id, delegation_id, error)
    }

    /// A worker's request to mark a thread unrelated.
    pub fn mark_unrelated(
        &mut self,
        work_item_id: &str,
        thread: &str,
        reason: &str,
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        workitems::mark_unrelated(&ctx, work_item_id, thread, reason)
    }

    /// An operator's subscription to a thread it found related, for context.
    pub fn follow_for_context(
        &mut self,
        work_item_id: &str,
        thread: &ConversationRef,
    ) -> CoreResult<bool> {
        let ctx = self.ctx();
        workitems::follow_for_context(&ctx, work_item_id, thread)
    }

    /// A fact the main session gives an open work_item.
    pub fn note(&mut self, work_item_id: &str, text: &str) -> CoreResult<WorkItem> {
        let ctx = self.ctx();
        workitems::note(&ctx, work_item_id, text)
    }

    /// An operator's hand-back of a message that reached its work_item but asks
    /// for more than it.
    pub fn handback(
        &mut self,
        work_item_id: &str,
        trigger_id: &str,
        reason: &str,
    ) -> CoreResult<bool> {
        let ctx = self.ctx();
        judgements::handback(&ctx, work_item_id, trigger_id, reason)
    }

    /// Record a report on an open work_item's current delegation.
    pub fn report(
        &mut self,
        work_item_id: &str,
        report: &DelegationReport,
    ) -> CoreResult<WorkItem> {
        let ctx = self.ctx();
        crate::kernel::delegations::report(&ctx, work_item_id, report)
    }

    /// Handle an delegation that was running when the host stopped.
    pub fn delegation_interrupted(
        &mut self,
        work_item_id: &str,
        delegation_id: &str,
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::kernel::delegations::interrupted(&ctx, work_item_id, delegation_id)
    }

    // ---- Settings

    /// The policy changed.
    pub fn policy_changed(
        &mut self,
        from: &str,
        to: &str,
        effects: &[(String, crate::kernel::entities::AuthorityEffect)],
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        workitems::policy_changed(&ctx, from, to, effects)
    }

    /// The error a caller should see when a work_item is unknown.
    pub fn unknown_work_item() -> CoreError {
        CoreError::new("unknown_work_item")
    }
}
