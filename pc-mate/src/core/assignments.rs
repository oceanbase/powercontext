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

//! What the executor and its workers report about the assignments that run
//! tickets.
//!
//! The port of `smallnest/superagent`'s `src/core/assignments.ts`.

use crate::core::ctx::Ctx;
use crate::core::errors::{CoreError, CoreResult};
use crate::core::ids::key;
use crate::core::model::{
    AssignmentReport, AssignmentState, Attention, FollowOutcome, ReportState, Ticket, TicketEndBy,
    TicketInput, TicketOutcome,
};

/// The note a worker that was interrupted by a host restart receives.
const RECOVERY_NOTE: &str = "The host restarted during this ticket. Inspect the current \
                             worktree, git history and GitHub state before continuing. Do not \
                             repeat an already completed external operation. Finish the original \
                             assignment and report its status.";

/// What an assignment reports.
#[derive(Debug, Clone)]
pub struct WorkerReport {
    pub state: ReportState,
    pub summary: String,
    /// An open question for a person. `None` keeps the current one, and an
    /// empty question clears it.
    pub question: Option<String>,
    /// The person's message whose request raised the question.
    pub asked_by: Option<String>,
    /// The person's question this report answers.
    pub answers: Option<String>,
}

impl Default for WorkerReport {
    fn default() -> Self {
        Self {
            state: ReportState::Ready,
            summary: String::new(),
            question: None,
            asked_by: None,
            answers: None,
        }
    }
}

/// Mark an assignment running and queue delivery of the waiting inputs.
pub fn started(ctx: &Ctx, ticket_id: &str, assignment_id: &str) -> CoreResult<()> {
    let mut ticket = ctx.require_ticket(ticket_id)?;
    let Some(assignment) = ticket
        .assignments
        .iter_mut()
        .find(|item| item.id == assignment_id)
    else {
        return Ok(());
    };
    if assignment.state == AssignmentState::Ended {
        return Ok(());
    }
    assignment.state = AssignmentState::Running;
    if assignment.started_at.is_none() {
        assignment.started_at = Some(ctx.now);
    }
    ticket.updated_at = ctx.now;
    let running = ticket
        .running_assignment()
        .cloned()
        .ok_or_else(|| CoreError::new("unknown_assignment"))?;
    let has_inputs = !ticket.undelivered.is_empty();
    ctx.repo.ticket_save(&ticket)?;
    if has_inputs && ticket.is_live() {
        ctx.executor.deliver(&ticket, &running);
    }
    Ok(())
}

/// Mark the inputs delivered on the ticket's running assignment.
pub fn delivered(
    ctx: &Ctx,
    ticket_id: &str,
    assignment_id: &str,
    input_ids: &[String],
) -> CoreResult<()> {
    let Some(mut ticket) = running(ctx, ticket_id, assignment_id)? else {
        return Ok(());
    };
    ticket.undelivered.retain(|id| !input_ids.contains(id));
    ticket.updated_at = ctx.now;
    if let Some(running) = ticket
        .assignments
        .iter_mut()
        .find(|item| item.id == assignment_id)
    {
        running.delivered_at = Some(ticket.updated_at);
    }
    for input in ticket.inputs.iter_mut() {
        let id = input.id().to_string();
        if !input_ids.contains(&id) {
            continue;
        }
        let TicketInput::Trigger {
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
        *delivered_to = Some(assignment_id.to_string());
    }
    ticket.delivery = None;
    ctx.repo.ticket_save(&ticket)
}

/// Record when the worker's session took the inputs into a step.
pub fn read(ctx: &Ctx, ticket_id: &str, input_ids: &[String]) -> CoreResult<()> {
    let mut ticket = ctx.require_ticket(ticket_id)?;
    if !ticket.is_live() {
        return Ok(());
    }
    for input in ticket.inputs.iter_mut() {
        let id = input.id().to_string();
        if !input_ids.contains(&id) {
            continue;
        }
        let TicketInput::Trigger { read_at, .. } = input else {
            continue;
        };
        if read_at.is_none() {
            *read_at = Some(Some(ctx.now));
        }
    }
    ctx.repo.ticket_save(&ticket)
}

/// Record that a turn of the worker ended.
pub fn turn_ended(ctx: &Ctx, ticket_id: &str, assignment_id: &str) -> CoreResult<()> {
    let Some(mut ticket) = running(ctx, ticket_id, assignment_id)? else {
        return Ok(());
    };
    if let Some(running) = ticket
        .assignments
        .iter_mut()
        .find(|item| item.id == assignment_id)
    {
        running.idle_at = Some(ctx.now);
    }
    ctx.repo.ticket_save(&ticket)
}

/// Record that delivering the inputs to the worker failed.
pub fn delivery_failed(
    ctx: &Ctx,
    ticket_id: &str,
    assignment_id: &str,
    error: &str,
) -> CoreResult<()> {
    let Some(mut ticket) = running(ctx, ticket_id, assignment_id)? else {
        return Ok(());
    };
    ticket.delivery = Some(crate::core::model::DeliveryFailure {
        error: error.chars().take(300).collect(),
        at: ctx.now,
    });
    ctx.repo.ticket_save(&ticket)
}

/// Handle a running assignment interrupted by a host restart.
pub fn interrupted(ctx: &Ctx, ticket_id: &str, assignment_id: &str) -> CoreResult<()> {
    let Some(mut ticket) = running(ctx, ticket_id, assignment_id)? else {
        return Ok(());
    };
    let Some(current) = ticket.running_assignment().cloned() else {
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
                ReportState::Waiting
                    | ReportState::Ready
                    | ReportState::Blocked
                    | ReportState::Failed
            );
            known && !busy
        })
        .unwrap_or(false);
    if !settled {
        restart(ctx, &mut ticket, &current, "host_restarted", RECOVERY_NOTE)?;
    } else if !ticket.undelivered.is_empty() {
        ctx.executor.deliver(&ticket, &current);
    }
    Ok(())
}

/// Record a worker status report on an open ticket's current assignment.
pub fn report(ctx: &Ctx, ticket_id: &str, report: &WorkerReport) -> CoreResult<Ticket> {
    let mut ticket = ctx.require_ticket(ticket_id)?;
    if !ticket.is_live() {
        return Err(CoreError::new("ticket_ended"));
    }
    if report.question.is_some() && report.answers.is_some() {
        return Err(CoreError::new("question_with_result"));
    }
    if report.asked_by.is_some() && report.question.is_none() {
        return Err(CoreError::new("asker_without_question"));
    }
    if let Some(asked_by) = report.asked_by.as_deref() {
        let person = person(ctx, &ticket, asked_by, true)?;
        if !person {
            return Err(CoreError::new("not_asker"));
        }
    }
    if let Some(answers) = report.answers.as_deref() {
        let person = person(ctx, &ticket, answers, false)?;
        if !person {
            return Err(CoreError::new("not_answerable"));
        }
    }
    let Some(assignment) = ticket
        .running_assignment()
        .cloned()
        .or_else(|| ticket.latest_assignment().cloned())
    else {
        return Err(CoreError::new("unknown_assignment"));
    };
    if assignment.state == AssignmentState::Ended {
        return Err(CoreError::new("assignment_ended"));
    }
    let at = ctx.now;
    let previous = ticket.attention.clone();
    let asked = match report.question.as_deref() {
        Some(question) => {
            let unchanged = previous
                .as_ref()
                .map(|item| item.question == question)
                .unwrap_or(false);
            if unchanged {
                previous.clone()
            } else {
                Some(Attention {
                    id: key(&["attention", ticket_id, question, &at.to_rfc3339()]),
                    question: question.to_string(),
                    trigger_id: report.asked_by.clone(),
                })
            }
        }
        None => previous.clone(),
    };
    let clears = report.question.as_deref() == Some("") || report.state == ReportState::Ready;
    let attention = if clears { None } else { asked };
    match &attention {
        Some(attention) => ticket.attention = Some(attention.clone()),
        None => ticket.attention = None,
    }
    // A replaced or cleared question withdraws the pending reply for the old one.
    if let Some(previous) = &previous {
        let current_id = attention
            .as_ref()
            .map(|item| item.id.clone())
            .unwrap_or_default();
        if previous.id != current_id {
            crate::core::replies::withdraw_attention(ctx, &previous.id);
        }
    }
    if let Some(current) = ticket
        .assignments
        .iter_mut()
        .find(|item| item.id == assignment.id)
    {
        current.report = Some(AssignmentReport {
            state: report.state,
            summary: report.summary.clone(),
            at,
        });
    }
    ticket.updated_at = at;
    if let Some(answers) = report.answers.as_deref() {
        if !ticket.answers.iter().any(|id| id == answers) {
            ticket.answers.push(answers.to_string());
        }
        ctx.take_up(&ticket.id, answers)?;
    }
    if matches!(report.state, ReportState::Blocked | ReportState::Failed) {
        let automatic: Vec<String> = ticket
            .inputs
            .iter()
            .filter(|input| input.is_automatic())
            .map(|input| input.id().to_string())
            .collect();
        ticket.undelivered.retain(|id| !automatic.contains(id));
    }
    ctx.repo.ticket_save(&ticket)?;

    // A ticket that follows threads ends with them: a ready report ends it only
    // once every thread it follows is done.
    let ready = if ticket.follows.is_empty() {
        Some(TicketOutcome::Completed)
    } else {
        crate::core::tickets::follows_done(&ticket).map(|closed| follow_outcome(closed.outcome))
    };
    let outcome = match report.state {
        ReportState::Dropped => Some(
            crate::core::tickets::follows_done(&ticket)
                .map(|closed| follow_outcome(closed.outcome))
                .unwrap_or(TicketOutcome::Dropped),
        ),
        ReportState::Ready => ready,
        _ => None,
    };
    if let Some(outcome) = outcome {
        crate::core::tickets::end(ctx, ticket_id, TicketEndBy::Executor, outcome, at, None)?;
    }
    ctx.require_ticket(ticket_id)
}

/// How a closed followed thread ends its ticket.
fn follow_outcome(outcome: FollowOutcome) -> TicketOutcome {
    match outcome {
        FollowOutcome::Merged => TicketOutcome::Merged,
        FollowOutcome::Closed => TicketOutcome::Closed,
    }
}

/// The ticket, while it is open and the assignment runs it.
fn running(ctx: &Ctx, ticket_id: &str, assignment_id: &str) -> CoreResult<Option<Ticket>> {
    let ticket = ctx.require_ticket(ticket_id)?;
    let matches = ticket
        .running_assignment()
        .map(|assignment| assignment.id == assignment_id)
        .unwrap_or(false);
    Ok(if ticket.is_live() && matches {
        Some(ticket)
    } else {
        None
    })
}

/// Whether a message a person wrote reached the ticket.
fn person(ctx: &Ctx, ticket: &Ticket, trigger_id: &str, need_channel: bool) -> CoreResult<bool> {
    let Some(trigger) = ctx.repo.trigger_get(trigger_id)? else {
        return Ok(false);
    };
    if !trigger.human {
        return Ok(false);
    }
    if need_channel && trigger.channel.message_id.is_none() && trigger.channel.number.is_none() {
        return Ok(false);
    }
    ctx.reaches(ticket, &trigger, false)
}

/// Replace a ticket's running assignment with a new one that receives `note`
/// first, and queue it for launch.
fn restart(
    ctx: &Ctx,
    ticket: &mut Ticket,
    running: &crate::core::model::Assignment,
    reason: &str,
    note: &str,
) -> CoreResult<()> {
    let at = ctx.now;
    let input = TicketInput::Text {
        id: key(&[
            "input",
            &ticket.id,
            "restart",
            &running.id,
            &at.to_rfc3339(),
        ]),
        text: note.to_string(),
        at,
    };
    let input_id = input.id().to_string();
    ticket.inputs.push(input);
    if let Some(current) = ticket
        .assignments
        .iter_mut()
        .find(|item| item.id == running.id)
    {
        current.state = AssignmentState::Ended;
        current.ended_at = Some(at);
        current.ended_reason = Some(reason.to_string());
    }
    requeue_untaken(ticket, running);
    let assignment = crate::core::tickets::new_assignment(ticket);
    ticket.undelivered.push(input_id);
    ticket.updated_at = at;
    ctx.repo.ticket_save(ticket)?;
    ctx.executor.stop(ticket, running, reason);
    ctx.executor.start(ticket, &assignment);
    Ok(())
}

/// Put back, ahead of what waits, the trigger inputs the replaced assignment
/// never took.
fn requeue_untaken(ticket: &mut Ticket, replaced: &crate::core::model::Assignment) {
    let mut untaken: Vec<String> = Vec::new();
    for input in &ticket.inputs {
        let TicketInput::Trigger {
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
        let waiting = !ticket.undelivered.contains(&input.id().to_string());
        if never_read && delivered_here && waiting {
            untaken.push(input.id().to_string());
        }
    }
    for id in untaken.into_iter().rev() {
        ticket.undelivered.insert(0, id);
    }
}
