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

//! What the operator and its workers report about the delegations that run
//! work_items.
//!
use crate::kernel::ctx::Ctx;
use crate::kernel::entities::{
    DelegationState, DelegationSummary, PendingQuestion, RunState, WatchOutcome, WorkItem,
    WorkItemEndBy, WorkItemInput, WorkItemOutcome,
};
use crate::kernel::failure::{CoreError, CoreResult};
use crate::kernel::keys::key;

/// The note a worker that was interrupted by a host restart receives.
const RECOVERY_NOTE: &str = "The host restarted during this work_item. Inspect the current \
                             worktree, git history and GitHub state before continuing. Do not \
                             repeat an already completed external operation. Finish the original \
                             delegation and report its status.";

/// What an delegation reports.
#[derive(Debug, Clone)]
pub struct DelegationReport {
    pub state: RunState,
    pub summary: String,
    /// The answer as the person receives it: the whole text, bounded. The summary is what the
    /// record keeps, and a summary alone drops the evidence that follows the opening sentence.
    /// `None` falls back to the summary.
    pub reply_text: Option<String>,
    /// An open question for a person. `None` keeps the current one, and an
    /// empty question clears it.
    pub question: Option<String>,
    /// The person's message whose request raised the question.
    pub asked_by: Option<String>,
    /// The person's question this report answers.
    pub answers: Option<String>,
}

impl Default for DelegationReport {
    fn default() -> Self {
        Self {
            state: RunState::Ready,
            summary: String::new(),
            reply_text: None,
            question: None,
            asked_by: None,
            answers: None,
        }
    }
}

/// Mark an delegation running and queue delivery of the waiting inputs.
pub fn started(ctx: &Ctx, work_item_id: &str, delegation_id: &str) -> CoreResult<()> {
    let mut work_item = ctx.require_work_item(work_item_id)?;
    let Some(delegation) = work_item
        .delegations
        .iter_mut()
        .find(|item| item.id == delegation_id)
    else {
        return Ok(());
    };
    if delegation.state == DelegationState::Ended {
        return Ok(());
    }
    delegation.state = DelegationState::Running;
    if delegation.started_at.is_none() {
        delegation.started_at = Some(ctx.now);
    }
    work_item.updated_at = ctx.now;
    let running = work_item
        .running_delegation()
        .cloned()
        .ok_or_else(|| CoreError::new("unknown_delegation"))?;
    let has_inputs = !work_item.undelivered.is_empty();
    ctx.repo.work_item_save(&work_item)?;
    if has_inputs && work_item.is_live() {
        ctx.operator.deliver(&work_item, &running);
    }
    Ok(())
}

/// Mark the inputs delivered on the work_item's running delegation.
pub fn delivered(
    ctx: &Ctx,
    work_item_id: &str,
    delegation_id: &str,
    input_ids: &[String],
) -> CoreResult<()> {
    let Some(mut work_item) = running(ctx, work_item_id, delegation_id)? else {
        return Ok(());
    };
    work_item.undelivered.retain(|id| !input_ids.contains(id));
    work_item.updated_at = ctx.now;
    if let Some(running) = work_item
        .delegations
        .iter_mut()
        .find(|item| item.id == delegation_id)
    {
        running.delivered_at = Some(work_item.updated_at);
    }
    for input in work_item.inputs.iter_mut() {
        let id = input.id().to_string();
        if !input_ids.contains(&id) {
            continue;
        }
        let WorkItemInput::InboundEvent {
            read_at,
            delivered_to,
            ..
        } = input
        else {
            continue;
        };
        if read_at.is_none() {
            *read_at = Some(None);
        }
        *delivered_to = Some(delegation_id.to_string());
    }
    work_item.delivery = None;
    ctx.repo.work_item_save(&work_item)
}

/// Record when the worker's session took the inputs into a step.
pub fn read(ctx: &Ctx, work_item_id: &str, input_ids: &[String]) -> CoreResult<()> {
    let mut work_item = ctx.require_work_item(work_item_id)?;
    if !work_item.is_live() {
        return Ok(());
    }
    for input in work_item.inputs.iter_mut() {
        let id = input.id().to_string();
        if !input_ids.contains(&id) {
            continue;
        }
        let WorkItemInput::InboundEvent { read_at, .. } = input else {
            continue;
        };
        if read_at.is_none() {
            *read_at = Some(Some(ctx.now));
        }
    }
    ctx.repo.work_item_save(&work_item)
}

/// Record that a turn of the worker ended.
pub fn turn_ended(ctx: &Ctx, work_item_id: &str, delegation_id: &str) -> CoreResult<()> {
    let Some(mut work_item) = running(ctx, work_item_id, delegation_id)? else {
        return Ok(());
    };
    if let Some(running) = work_item
        .delegations
        .iter_mut()
        .find(|item| item.id == delegation_id)
    {
        running.idle_at = Some(ctx.now);
    }
    ctx.repo.work_item_save(&work_item)
}

/// Record that delivering the inputs to the worker failed.
pub fn delivery_failed(
    ctx: &Ctx,
    work_item_id: &str,
    delegation_id: &str,
    error: &str,
) -> CoreResult<()> {
    let Some(mut work_item) = running(ctx, work_item_id, delegation_id)? else {
        return Ok(());
    };
    work_item.delivery = Some(crate::kernel::entities::SendFailure {
        error: error.chars().take(300).collect(),
        at: ctx.now,
    });
    ctx.repo.work_item_save(&work_item)
}

/// Handle a running delegation interrupted by a host restart.
pub fn interrupted(ctx: &Ctx, work_item_id: &str, delegation_id: &str) -> CoreResult<()> {
    let Some(mut work_item) = running(ctx, work_item_id, delegation_id)? else {
        return Ok(());
    };
    let Some(current) = work_item.running_delegation().cloned() else {
        return Ok(());
    };
    let report = current.report.as_ref();
    let busy = current
        .delivered_at
        .zip(report.map(|report| report.at))
        .map(|(delivered, at)| delivered >= at)
        .unwrap_or(false);
    let settled = report
        .map(|report| {
            let known = matches!(
                report.state,
                RunState::Waiting | RunState::Ready | RunState::Blocked | RunState::Failed
            );
            known && !busy
        })
        .unwrap_or(false);
    if !settled {
        restart(
            ctx,
            &mut work_item,
            &current,
            "host_restarted",
            RECOVERY_NOTE,
        )?;
    } else if !work_item.undelivered.is_empty() {
        ctx.operator.deliver(&work_item, &current);
    }
    Ok(())
}

/// Record a worker status report on an open work_item's current delegation.
pub fn report(ctx: &Ctx, work_item_id: &str, report: &DelegationReport) -> CoreResult<WorkItem> {
    let mut work_item = ctx.require_work_item(work_item_id)?;
    if !work_item.is_live() {
        return Err(CoreError::new("work_item_ended"));
    }
    if report.question.is_some() && report.answers.is_some() {
        return Err(CoreError::new("question_with_result"));
    }
    if report.asked_by.is_some() && report.question.is_none() {
        return Err(CoreError::new("asker_without_question"));
    }
    if let Some(asked_by) = report.asked_by.as_deref() {
        let person = person(ctx, &work_item, asked_by, true)?;
        if !person {
            return Err(CoreError::new("not_asker"));
        }
    }
    if let Some(answers) = report.answers.as_deref() {
        let person = person(ctx, &work_item, answers, false)?;
        if !person {
            return Err(CoreError::new("not_answerable"));
        }
    }
    let Some(delegation) = work_item
        .running_delegation()
        .cloned()
        .or_else(|| work_item.latest_delegation().cloned())
    else {
        return Err(CoreError::new("unknown_delegation"));
    };
    if delegation.state == DelegationState::Ended {
        return Err(CoreError::new("delegation_ended"));
    }
    let at = ctx.now;
    let previous = work_item.pending_question.clone();
    let asked = match report.question.as_deref() {
        Some(question) => {
            let unchanged = previous
                .as_ref()
                .map(|item| item.question == question)
                .unwrap_or(false);
            if unchanged {
                previous.clone()
            } else {
                Some(PendingQuestion {
                    id: key(&["pending_question", work_item_id, question, &at.to_rfc3339()]),
                    question: question.to_string(),
                    trigger_id: report.asked_by.clone(),
                })
            }
        }
        None => previous.clone(),
    };
    let clears = report.question.as_deref() == Some("") || report.state == RunState::Ready;
    let pending_question = if clears { None } else { asked };
    match &pending_question {
        Some(pending_question) => work_item.pending_question = Some(pending_question.clone()),
        None => work_item.pending_question = None,
    }
    // A replaced or cleared question withdraws the pending reply for the old one.
    if let Some(previous) = &previous {
        let current_id = pending_question
            .as_ref()
            .map(|item| item.id.clone())
            .unwrap_or_default();
        if previous.id != current_id {
            crate::kernel::responses::withdraw_pending_question(ctx, &previous.id);
        }
    }
    if let Some(current) = work_item
        .delegations
        .iter_mut()
        .find(|item| item.id == delegation.id)
    {
        current.report = Some(DelegationSummary {
            state: report.state,
            summary: report.summary.clone(),
            at,
        });
    }
    work_item.updated_at = at;
    if let Some(answers) = report.answers.as_deref() {
        if !work_item.answers.iter().any(|id| id == answers) {
            work_item.answers.push(answers.to_string());
        }
        ctx.take_up(&work_item.id, answers)?;
    }
    if matches!(report.state, RunState::Blocked | RunState::Failed) {
        let automatic: Vec<String> = work_item
            .inputs
            .iter()
            .filter(|input| input.is_automatic())
            .map(|input| input.id().to_string())
            .collect();
        work_item.undelivered.retain(|id| !automatic.contains(id));
    }
    ctx.repo.work_item_save(&work_item)?;

    // A work_item that follows threads ends with them: a ready report ends it only
    // once every thread it follows is done.
    let ready = if work_item.follows.is_empty() {
        Some(WorkItemOutcome::Completed)
    } else {
        crate::kernel::workitems::follows_done(&work_item)
            .map(|closed| follow_outcome(closed.outcome))
    };
    let outcome = match report.state {
        RunState::Dropped => Some(
            crate::kernel::workitems::follows_done(&work_item)
                .map(|closed| follow_outcome(closed.outcome))
                .unwrap_or(WorkItemOutcome::Dropped),
        ),
        RunState::Ready => ready,
        // A failed run with no pull request to re-round and no question to answer would otherwise
        // stay live and swallow every later message. End it so the conversation can be assessed
        // again; the supervisor sends the failure notice after this.
        RunState::Failed if work_item.pull_request.is_none() => Some(WorkItemOutcome::Dropped),
        RunState::Blocked
            if work_item.pull_request.is_none() && work_item.pending_question.is_none() =>
        {
            Some(WorkItemOutcome::Dropped)
        }
        _ => None,
    };
    if let Some(outcome) = outcome {
        crate::kernel::workitems::end(
            ctx,
            work_item_id,
            WorkItemEndBy::Operator,
            outcome,
            at,
            None,
        )?;
    }
    ctx.require_work_item(work_item_id)
}

/// How a closed followed thread ends its work_item.
fn follow_outcome(outcome: WatchOutcome) -> WorkItemOutcome {
    match outcome {
        WatchOutcome::Merged => WorkItemOutcome::Merged,
        WatchOutcome::Closed => WorkItemOutcome::Closed,
    }
}

/// The work_item, while it is open and the delegation runs it.
fn running(ctx: &Ctx, work_item_id: &str, delegation_id: &str) -> CoreResult<Option<WorkItem>> {
    let work_item = ctx.require_work_item(work_item_id)?;
    let matches = work_item
        .running_delegation()
        .map(|delegation| delegation.id == delegation_id)
        .unwrap_or(false);
    Ok(if work_item.is_live() && matches {
        Some(work_item)
    } else {
        None
    })
}

/// Whether a message a person wrote reached the work_item.
fn person(
    ctx: &Ctx,
    work_item: &WorkItem,
    trigger_id: &str,
    need_channel: bool,
) -> CoreResult<bool> {
    let Some(trigger) = ctx.repo.trigger_get(trigger_id)? else {
        return Ok(false);
    };
    if !trigger.human {
        return Ok(false);
    }
    if need_channel && trigger.channel.message_id.is_none() && trigger.channel.number.is_none() {
        return Ok(false);
    }
    ctx.reaches(work_item, &trigger, false)
}

/// Replace a work_item's running delegation with a new one that receives `note`
/// first, and queue it for launch.
fn restart(
    ctx: &Ctx,
    work_item: &mut WorkItem,
    running: &crate::kernel::entities::Delegation,
    reason: &str,
    note: &str,
) -> CoreResult<()> {
    let at = ctx.now;
    let input = WorkItemInput::Text {
        id: key(&[
            "input",
            &work_item.id,
            "restart",
            &running.id,
            &at.to_rfc3339(),
        ]),
        text: note.to_string(),
        at,
    };
    let input_id = input.id().to_string();
    work_item.inputs.push(input);
    if let Some(current) = work_item
        .delegations
        .iter_mut()
        .find(|item| item.id == running.id)
    {
        current.state = DelegationState::Ended;
        current.ended_at = Some(at);
        current.ended_reason = Some(reason.to_string());
    }
    requeue_untaken(work_item, running);
    let delegation = crate::kernel::workitems::new_delegation(work_item);
    work_item.undelivered.push(input_id);
    work_item.updated_at = at;
    ctx.repo.work_item_save(work_item)?;
    ctx.operator.stop(work_item, running, reason);
    ctx.operator.start(work_item, &delegation);
    Ok(())
}

/// Put back, ahead of what waits, the trigger inputs the replaced delegation
/// never took.
fn requeue_untaken(work_item: &mut WorkItem, replaced: &crate::kernel::entities::Delegation) {
    let mut untaken: Vec<String> = Vec::new();
    for input in &work_item.inputs {
        let WorkItemInput::InboundEvent {
            read_at,
            delivered_to,
            ..
        } = input
        else {
            continue;
        };
        // A trigger the worker never read: never delivered, or delivered without a read.
        let never_read = matches!(read_at, None | Some(None));
        let delivered_here = delivered_to.as_deref() == Some(replaced.id.as_str());
        let waiting = !work_item.undelivered.contains(&input.id().to_string());
        if never_read && delivered_here && waiting {
            untaken.push(input.id().to_string());
        }
    }
    for id in untaken.into_iter().rev() {
        work_item.undelivered.insert(0, id);
    }
}
