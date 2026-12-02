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

//! The domain engine: the single entry point of the core.
//!
//! The port of `smallnest/superagent`'s `src/core/engine.ts`. Callers receive
//! role-scoped methods rather than the whole engine, so a source, a person and
//! the executor cannot reach for what is not theirs.

use chrono::{DateTime, Utc};

use crate::core::assignments::WorkerReport;
use crate::core::ctx::Ctx;
use crate::core::errors::{CoreError, CoreResult};
use crate::core::evals;
use crate::core::intake::{self, ReceiveResult};
use crate::core::model::{Decision, FollowOutcome, ThreadRef, Ticket};
use crate::core::ports::{Assessor, Candidate, Executor, Outbox, Policy, Repository, SourceScope};
use crate::core::replies::{self, Reply, ReplyRequest};
use crate::core::tickets;
use crate::model::Trigger;

/// The engine, with the ports it drives.
pub struct Engine<'a> {
    pub repo: &'a mut dyn Repository,
    pub policy: &'a dyn Policy,
    pub scope: &'a dyn SourceScope,
    pub assessor: &'a dyn Assessor,
    pub executor: &'a dyn Executor,
    pub outbox: &'a dyn Outbox,
    pub now: DateTime<Utc>,
}

impl<'a> Engine<'a> {
    /// The context every part shares.
    fn ctx(&mut self) -> Ctx<'_> {
        Ctx {
            repo: self.repo,
            policy: self.policy,
            scope: self.scope,
            assessor: self.assessor,
            executor: self.executor,
            outbox: self.outbox,
            now: self.now,
        }
    }

    // ---- Sources

    /// Take in a trigger: store it once, fan it out to the tickets that
    /// subscribe to its threads, and queue it for evaluation.
    pub fn receive(&mut self, trigger: Trigger) -> CoreResult<ReceiveResult> {
        let ctx = self.ctx();
        intake::receive(&ctx, trigger)
    }

    /// Make an open ticket follow one of its threads.
    pub fn bind_thread(
        &mut self,
        ticket_id: &str,
        thread: &ThreadRef,
        own: bool,
    ) -> CoreResult<Ticket> {
        let ctx = self.ctx();
        tickets::bind(&ctx, ticket_id, thread, own)
    }

    /// Record that a thread closed.
    pub fn thread_closed(
        &mut self,
        thread: &ThreadRef,
        outcome: FollowOutcome,
        at: DateTime<Utc>,
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        tickets::thread_closed(&ctx, thread, outcome, at)
    }

    // ---- The clock

    /// Expire the evaluations that ran out of time, start the evaluations of
    /// the threads whose queued triggers waited long enough, and resume the
    /// ended tickets a person's message reached.
    ///
    /// `batch_window` is the quiet period a thread's messages wait before they
    /// are assessed together: consecutive messages about one problem are one
    /// assessment, not several.
    pub fn evaluate_due(&mut self, batch_window: chrono::Duration) -> CoreResult<()> {
        let now = self.now;
        let threads = self.repo.thread_list()?;
        for thread in &threads {
            if thread.evaluating.is_some() {
                let ctx = self.ctx();
                evals::due(&ctx, thread)?;
            }
        }
        if self.policy.paused() {
            return Ok(());
        }
        let tickets = self.repo.ticket_list()?;
        for ticket in &tickets {
            if !ticket.is_live() && !ticket.undelivered.is_empty() {
                let ctx = self.ctx();
                tickets::wake(&ctx, &ticket.id)?;
            }
        }
        let threads = self.repo.thread_list()?;
        for thread in &threads {
            if thread.pending.is_empty() || thread.evaluating.is_some() {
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
            evals::start(&ctx, &thread.key)?;
        }
        Ok(())
    }

    // ---- The main session

    /// The candidate of the evaluation that holds a trigger.
    pub fn candidate(&mut self, trigger_id: &str) -> CoreResult<Option<Candidate>> {
        let ctx = self.ctx();
        evals::candidate(&ctx, trigger_id)
    }

    /// The assessor delivered an evaluation's candidate to its session.
    pub fn candidate_delivered(&mut self, eval_id: &str) -> CoreResult<()> {
        let ctx = self.ctx();
        evals::delivered(&ctx, eval_id)
    }

    /// Decide a trigger.
    pub fn decide(&mut self, trigger_id: &str, outcome: evals::Outcome) -> CoreResult<Decision> {
        let ctx = self.ctx();
        evals::decide(&ctx, trigger_id, outcome)
    }

    /// Attach a trigger to a ticket that the message points at.
    pub fn attach(
        &mut self,
        ticket_id: &str,
        trigger_id: &str,
        note: Option<&str>,
    ) -> CoreResult<Ticket> {
        let ctx = self.ctx();
        let trigger = tickets::attachable(&ctx, ticket_id, trigger_id)?;
        evals::withdraw(&ctx, &trigger)?;
        tickets::attach(&ctx, ticket_id, &trigger, note)?;
        evals::routed(&ctx, trigger_id, ticket_id)?;
        tickets::wake(&ctx, ticket_id)?;
        ctx.require_ticket(ticket_id)
    }

    /// Ask a running worker that waits for its status.
    pub fn request_status(&mut self, ticket_id: &str) -> CoreResult<bool> {
        let ctx = self.ctx();
        tickets::request_status(&ctx, ticket_id)
    }

    /// Queue a message for the channel its purpose names.
    pub fn reply(&mut self, request: &ReplyRequest) -> CoreResult<Reply> {
        let ctx = self.ctx();
        replies::reply(&ctx, request)
    }

    // ---- People

    /// Queue a stored trigger for a fresh evaluation.
    pub fn reevaluate(&mut self, trigger_id: &str) -> CoreResult<bool> {
        let ctx = self.ctx();
        evals::reevaluate(&ctx, trigger_id)
    }

    /// Dismiss the problem an unavailable decision shows.
    pub fn dismiss(&mut self, decision_id: &str) -> CoreResult<Decision> {
        let ctx = self.ctx();
        evals::dismiss(&ctx, decision_id)
    }

    /// Drop every ticket's subscription to a thread.
    pub fn unsubscribe(&mut self, thread: &str) -> CoreResult<bool> {
        let ctx = self.ctx();
        tickets::drop_subscriptions(&ctx, thread, None, None)
    }

    /// A person stops a ticket.
    pub fn stop_ticket(&mut self, ticket_id: &str, reason: Option<&str>) -> CoreResult<Ticket> {
        let ctx = self.ctx();
        tickets::stop(&ctx, ticket_id, reason)
    }

    /// A person retries a ticket whose worker reported failed or blocked.
    pub fn retry_ticket(&mut self, ticket_id: &str) -> CoreResult<Ticket> {
        let ctx = self.ctx();
        tickets::retry(&ctx, ticket_id)
    }

    // ---- The executor

    /// The executor's fact that an assignment runs.
    pub fn assignment_started(&mut self, ticket_id: &str, assignment_id: &str) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::core::assignments::started(&ctx, ticket_id, assignment_id)
    }

    /// The executor's fact that the inputs reached the assignment.
    pub fn inputs_delivered(
        &mut self,
        ticket_id: &str,
        assignment_id: &str,
        input_ids: &[String],
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::core::assignments::delivered(&ctx, ticket_id, assignment_id, input_ids)
    }

    /// The executor's fact that the worker's session took the inputs into a step.
    pub fn inputs_read(&mut self, ticket_id: &str, input_ids: &[String]) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::core::assignments::read(&ctx, ticket_id, input_ids)
    }

    /// The executor's fact that a turn of the worker ended.
    pub fn turn_ended(&mut self, ticket_id: &str, assignment_id: &str) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::core::assignments::turn_ended(&ctx, ticket_id, assignment_id)
    }

    /// The executor's fact that delivering the inputs failed.
    pub fn delivery_failed(
        &mut self,
        ticket_id: &str,
        assignment_id: &str,
        error: &str,
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::core::assignments::delivery_failed(&ctx, ticket_id, assignment_id, error)
    }

    /// A worker's request to mark a thread unrelated.
    pub fn mark_unrelated(
        &mut self,
        ticket_id: &str,
        thread: &str,
        reason: &str,
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        tickets::mark_unrelated(&ctx, ticket_id, thread, reason)
    }

    /// An executor's subscription to a thread it found related, for context.
    pub fn follow_for_context(&mut self, ticket_id: &str, thread: &ThreadRef) -> CoreResult<bool> {
        let ctx = self.ctx();
        tickets::follow_for_context(&ctx, ticket_id, thread)
    }

    /// A fact the main session gives an open ticket.
    pub fn note(&mut self, ticket_id: &str, text: &str) -> CoreResult<Ticket> {
        let ctx = self.ctx();
        tickets::note(&ctx, ticket_id, text)
    }

    /// An executor's hand-back of a message that reached its ticket but asks
    /// for more than it.
    pub fn handback(
        &mut self,
        ticket_id: &str,
        trigger_id: &str,
        reason: &str,
    ) -> CoreResult<bool> {
        let ctx = self.ctx();
        evals::handback(&ctx, ticket_id, trigger_id, reason)
    }

    /// Record a report on an open ticket's current assignment.
    pub fn report(&mut self, ticket_id: &str, report: &WorkerReport) -> CoreResult<Ticket> {
        let ctx = self.ctx();
        crate::core::assignments::report(&ctx, ticket_id, report)
    }

    /// Handle an assignment that was running when the host stopped.
    pub fn assignment_interrupted(
        &mut self,
        ticket_id: &str,
        assignment_id: &str,
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        crate::core::assignments::interrupted(&ctx, ticket_id, assignment_id)
    }

    // ---- Settings

    /// The policy changed.
    pub fn policy_changed(
        &mut self,
        from: &str,
        to: &str,
        effects: &[(String, crate::core::model::PolicyEffect)],
    ) -> CoreResult<()> {
        let ctx = self.ctx();
        tickets::policy_changed(&ctx, from, to, effects)
    }

    /// The error a caller should see when a ticket is unknown.
    pub fn unknown_ticket() -> CoreError {
        CoreError::new("unknown_ticket")
    }
}
