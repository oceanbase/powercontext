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

//! Tickets: their lifecycle from an accept to their end, their subscriptions and their inputs.
//!
//! The port of `smallnest/superagent`'s `src/core/tickets.ts`.

use chrono::{DateTime, Utc};

use crate::core::ctx::Ctx;
use crate::core::errors::{CoreError, CoreResult};
use crate::core::ids::key;
use crate::core::model::{
    settled, thread_key, Assignment, AssignmentStage, AssignmentState, Follow, FollowClose,
    FollowOutcome, Mandate, PolicyEffect, Ticket, TicketEnd, TicketEndBy, TicketInput,
    TicketOutcome, Trigger,
};
use crate::core::ports::AssessmentOutcome;

/// The status request a worker that waits receives.
const STATUS_REQUEST: &str = "Report the current ticket status. This is a status-only request: \
                              do not resume implementation or perform external actions.";

/// Create the ticket an accept decided.
pub fn create(
    ctx: &Ctx,
    id: &str,
    decision_id: &str,
    mandate: Mandate,
    trigger_ids: &[String],
    primary: Option<&str>,
    outcome: &AssessmentOutcome,
) -> CoreResult<()> {
    let (title, acknowledgement, verdict, case_id) = match outcome {
        AssessmentOutcome::Accept {
            title,
            acknowledgement,
            verdict,
            case_id,
            ..
        } => (
            title.clone(),
            acknowledgement.clone(),
            *verdict.clone(),
            case_id.clone(),
        ),
        _ => return Err(CoreError::new("not_an_accept")),
    };
    let origin_trigger = match primary.and_then(|id| ctx.repo.trigger_get(id).ok().flatten()) {
        Some(trigger) => Some(trigger),
        None => trigger_ids
            .last()
            .and_then(|id| ctx.repo.trigger_get(id).ok().flatten()),
    };
    let origin_trigger = origin_trigger.ok_or_else(|| CoreError::new("unknown_trigger"))?;
    let origin = crate::core::model::TicketOrigin {
        trigger_id: origin_trigger.id.clone(),
        trigger_ids: trigger_ids.to_vec(),
    };
    let mut channels: Vec<crate::model::Channel> = Vec::new();
    for trigger_id in trigger_ids {
        let Some(trigger) = ctx.repo.trigger_get(trigger_id)? else {
            continue;
        };
        let known = channels.iter().any(|channel| {
            channel.source == trigger.channel.source
                && channel.message_id == trigger.channel.message_id
                && channel.number == trigger.channel.number
                && channel.repository == trigger.channel.repository
        });
        if !known {
            channels.push(trigger.channel.clone());
        }
    }
    let mut ticket = Ticket {
        id: id.to_string(),
        title,
        decision_id: decision_id.to_string(),
        mandate,
        channels,
        ended: None,
        attention: None,
        assignments: Vec::new(),
        inputs: Vec::new(),
        undelivered: Vec::new(),
        follows: Vec::new(),
        answers: Vec::new(),
        created_at: ctx.now,
        updated_at: ctx.now,
        origin,
        execution: None,
        delivery: None,
        case_id,
        trigger: origin_trigger.clone(),
        verdict,
        state: crate::model::TicketState::Triaged,
        report: None,
        reply: None,
        followup_at: None,
    };
    let assignment = new_assignment(&mut ticket);
    ctx.repo.ticket_save(&ticket)?;
    for trigger_id in trigger_ids {
        let Some(trigger) = ctx.repo.trigger_get(trigger_id)? else {
            continue;
        };
        for reference in &trigger.threads {
            subscribe(ctx, &ticket.id, reference)?;
        }
    }
    if let Some(text) = acknowledgement {
        if !text.trim().is_empty() {
            crate::core::replies::acknowledge_accepted(ctx, &ticket.id, &origin_trigger, &text);
        }
    }
    ctx.executor.start(&ticket, &assignment);
    Ok(())
}

/// Subscribe an open ticket to a thread, and record it in the ticket's follows.
pub fn bind(
    ctx: &Ctx,
    ticket_id: &str,
    reference: &crate::core::model::ThreadRef,
    own: bool,
) -> CoreResult<Ticket> {
    let mut ticket = ctx.require_ticket(ticket_id)?;
    if !ticket.is_live() {
        return Err(CoreError::new("ticket_ended"));
    }
    subscribe(ctx, ticket_id, reference)?;
    let followed = thread_key(reference);
    match ticket
        .follows
        .iter_mut()
        .find(|follow| follow.thread == followed)
    {
        Some(follow) => {
            follow.own = follow.own || own;
            follow.closed = None;
        }
        None => ticket.follows.push(Follow {
            thread: followed,
            own,
            closed: None,
        }),
    }
    ticket.updated_at = ctx.now;
    ctx.repo.ticket_save(&ticket)?;
    Ok(ticket)
}

/// Record that a thread the open tickets follow closed.
pub fn thread_closed(
    ctx: &Ctx,
    reference: &crate::core::model::ThreadRef,
    outcome: FollowOutcome,
    at: DateTime<Utc>,
) -> CoreResult<()> {
    let closed = thread_key(reference);
    for mut ticket in ctx.repo.ticket_list()? {
        if !ticket.is_live() {
            continue;
        }
        let Some(follow) = ticket
            .follows
            .iter_mut()
            .find(|follow| follow.thread == closed && follow.closed.is_none())
        else {
            continue;
        };
        follow.closed = Some(FollowClose { at, outcome });
        ctx.repo.ticket_save(&ticket)?;
        let Some(done) = follows_done(&ticket) else {
            continue;
        };
        if unfinished(ctx, &ticket, at) {
            continue;
        }
        let resumed = ticket
            .latest_assignment()
            .map(|assignment| assignment.created_at > at)
            .unwrap_or(false);
        let ended_at = if resumed { ctx.now } else { done.at };
        let ticket_outcome = match done.outcome {
            FollowOutcome::Merged => TicketOutcome::Merged,
            FollowOutcome::Closed => TicketOutcome::Closed,
        };
        end(
            ctx,
            &ticket.id,
            TicketEndBy::Executor,
            ticket_outcome,
            ended_at,
            None,
        )?;
    }
    Ok(())
}

/// How a ticket that follows threads is done with them.
pub fn follows_done(ticket: &Ticket) -> Option<FollowClose> {
    let own: Vec<&Follow> = ticket.follows.iter().filter(|follow| follow.own).collect();
    let counted: Vec<&Follow> = if own.is_empty() {
        ticket.follows.iter().collect()
    } else {
        own
    };
    if counted.is_empty() {
        return None;
    }
    if counted.iter().any(|follow| follow.closed.is_none()) {
        return None;
    }
    counted
        .into_iter()
        .filter_map(|follow| follow.closed.clone())
        .max_by_key(|closed| closed.at)
}

/// The trigger to attach to a ticket, once the ticket may take it.
pub fn attachable(ctx: &Ctx, ticket_id: &str, trigger_id: &str) -> CoreResult<Trigger> {
    let trigger = ctx
        .repo
        .trigger_get(trigger_id)?
        .ok_or_else(|| CoreError::new("unknown_trigger"))?;
    // A follow-up that reached a ticket goes elsewhere only once the workers that decide it hand
    // it back.
    ctx.left_to_workers(&trigger)?;
    let ticket = ctx.require_ticket(ticket_id)?;
    if ticket
        .ended
        .as_ref()
        .map(|ended| ended.by == TicketEndBy::Human)
        .unwrap_or(false)
    {
        return Err(CoreError::new("ticket_stopped"));
    }
    if !ticket.is_live() && !ctx.policy.revalidate(&ticket.mandate) {
        return Err(CoreError::new("mandate_revoked"));
    }
    Ok(trigger)
}

/// Subscribe a ticket to an attached trigger's threads and add the trigger as an input.
pub fn attach(ctx: &Ctx, ticket_id: &str, trigger: &Trigger, note: Option<&str>) -> CoreResult<()> {
    for reference in &trigger.threads {
        subscribe(ctx, ticket_id, reference)?;
    }
    let current = ctx.repo.disposition_get(&trigger.id)?;
    let requeued = current
        .as_ref()
        .map(|value| value.requeued)
        .unwrap_or(false);
    let context = current
        .as_ref()
        .map(|value| value.context.clone())
        .unwrap_or_default();
    let already = current
        .as_ref()
        .map(|value| value.fanout.iter().any(|id| id == ticket_id))
        .unwrap_or(false);
    let followed = context.iter().any(|id| id == ticket_id);
    if let Some(mut disposition) = current {
        disposition.context = context
            .iter()
            .filter(|id| id.as_str() != ticket_id)
            .cloned()
            .collect();
        if !disposition.fanout.iter().any(|id| id == ticket_id) {
            disposition.fanout.push(ticket_id.to_string());
        }
        ctx.repo.disposition_save(&trigger.id, &disposition)?;
    }
    let mut ticket = ctx.require_ticket(ticket_id)?;
    let id = key(&["input", ticket_id, "trigger", &trigger.id]);
    let existing = ticket.inputs.iter().find(|input| input.id() == id).cloned();
    let build = |input_id: String| TicketInput::Trigger {
        id: input_id,
        trigger_id: trigger.id.clone(),
        at: ctx.now,
        note: note.map(str::to_string),
        human: trigger.human,
        context: false,
        read_at: None,
        delivered_to: None,
        delivered_at: None,
    };
    match existing {
        Some(TicketInput::Trigger { .. }) => {
            if note.is_some() && ticket.undelivered.contains(&id) {
                if let Some(TicketInput::Trigger { note: slot, .. }) =
                    ticket.inputs.iter_mut().find(|input| input.id() == id)
                {
                    *slot = note.map(str::to_string);
                }
                ticket.updated_at = ctx.now;
                ctx.repo.ticket_save(&ticket)?;
            }
        }
        Some(_) => {
            add_input(ctx, &mut ticket, build(id))?;
        }
        None => {
            // A person sent it to the evaluator, or the ticket let it go before its worker took
            // it up, or the ticket had ended: the worker gets it again.
            if requeued || !already || followed || !ticket.is_live() {
                let attached = key(&[
                    "input",
                    ticket_id,
                    "trigger",
                    &trigger.id,
                    "attached",
                    &ctx.now.to_rfc3339(),
                ]);
                add_input(ctx, &mut ticket, build(attached))?;
            } else if let Some(note) = note {
                let noted = key(&["input", ticket_id, "trigger", &trigger.id, "note", note]);
                add_input(ctx, &mut ticket, build(noted))?;
            }
        }
    }
    Ok(())
}

/// Ask a running worker that waits for a status report.
pub fn request_status(ctx: &Ctx, ticket_id: &str) -> CoreResult<bool> {
    let mut ticket = ctx.require_ticket(ticket_id)?;
    let waiting = ticket
        .running_assignment()
        .and_then(|assignment| assignment.report.as_ref())
        .map(|report| report.state == crate::core::model::ReportState::Waiting)
        .unwrap_or(false);
    if !ticket.is_live() || !waiting {
        return Ok(false);
    }
    let id = format!("status:{ticket_id}:{}", ticket.updated_at.to_rfc3339());
    add_input(
        ctx,
        &mut ticket,
        TicketInput::Text {
            id,
            text: STATUS_REQUEST.to_string(),
            at: ctx.now,
        },
    )?;
    Ok(true)
}

/// Stop a ticket on behalf of a person, ending any active assignments.
pub fn stop(ctx: &Ctx, ticket_id: &str, reason: Option<&str>) -> CoreResult<Ticket> {
    end(
        ctx,
        ticket_id,
        TicketEndBy::Human,
        TicketOutcome::Stopped,
        ctx.now,
        reason,
    )?;
    ctx.require_ticket(ticket_id)
}

/// End the stalled assignment of a retryable open ticket and start a new one.
pub fn retry(ctx: &Ctx, ticket_id: &str) -> CoreResult<Ticket> {
    let mut ticket = ctx.require_ticket(ticket_id)?;
    let Some(latest) = ticket.latest_assignment().cloned() else {
        return Err(CoreError::new("not_retryable"));
    };
    if !ticket.can_retry() {
        return Err(CoreError::new("not_retryable"));
    }
    end_assignment(&mut ticket, &latest, "retried");
    requeue_untaken(&mut ticket, &latest);
    let assignment = new_assignment(&mut ticket);
    ticket.updated_at = ctx.now;
    ctx.repo.ticket_save(&ticket)?;
    ctx.executor.stop(&ticket, &latest, "retried");
    ctx.executor.start(&ticket, &assignment);
    Ok(ticket)
}

/// Drop a ticket's subscription to a thread its worker found unrelated, and hand back the
/// person's messages there that the ticket decides.
pub fn mark_unrelated(ctx: &Ctx, ticket_id: &str, thread: &str, reason: &str) -> CoreResult<()> {
    let ticket = ctx.require_ticket(ticket_id)?;
    if let Some(source) = ctx.source(&ticket)? {
        let on_source = source
            .threads
            .iter()
            .any(|reference| thread_key(reference) == thread);
        if on_source {
            return Err(CoreError::new("source_thread"));
        }
    }
    if ticket.follows.iter().any(|follow| follow.thread == thread) {
        return Err(CoreError::new("followed_thread"));
    }
    let subscribed = ctx
        .repo
        .thread_get(thread)?
        .map(|current| current.subscriptions.iter().any(|id| id == ticket_id))
        .unwrap_or(false);
    if !subscribed {
        return Err(CoreError::new("not_following"));
    }
    drop_subscriptions(ctx, thread, Some(ticket_id), Some(reason))?;
    for trigger in triggers_of(ctx, &ticket, None)? {
        let on_thread = trigger
            .threads
            .iter()
            .any(|reference| thread_key(reference) == thread);
        let decided = ctx.owners(&trigger)?.iter().any(|id| id == ticket_id);
        if on_thread && decided {
            ctx.hand_back(ticket_id, &trigger, reason)?;
        }
    }
    Ok(())
}

/// Tell each open ticket a policy change bears on how it does, oldest first.
pub fn policy_changed(
    ctx: &Ctx,
    from: &str,
    to: &str,
    effects: &[(String, PolicyEffect)],
) -> CoreResult<()> {
    let mut tickets = ctx.repo.ticket_list()?;
    tickets.sort_by_key(|ticket| ticket.created_at);
    for ticket in tickets.iter_mut() {
        if !ticket.is_live() {
            continue;
        }
        let Some((_, effect)) = effects.iter().find(|(id, _)| id == &ticket.id) else {
            continue;
        };
        let id = key(&[
            "input",
            &ticket.id,
            "policy",
            from,
            to,
            &ctx.now.to_rfc3339(),
        ]);
        add_input(
            ctx,
            ticket,
            TicketInput::PolicyChanged {
                id,
                from: from.to_string(),
                to: to.to_string(),
                at: ctx.now,
                effect: Some(effect.clone()),
            },
        )?;
    }
    Ok(())
}

/// Drop a thread's subscriptions, every ticket's or only one ticket's.
pub fn drop_subscriptions(
    ctx: &Ctx,
    thread: &str,
    ticket_id: Option<&str>,
    _reason: Option<&str>,
) -> CoreResult<bool> {
    let Some(mut current) = ctx.repo.thread_get(thread)? else {
        return Ok(false);
    };
    let dropped: Vec<String> = current
        .subscriptions
        .iter()
        .filter(|id| ticket_id.is_none_or(|wanted| wanted == *id))
        .cloned()
        .collect();
    if dropped.is_empty() {
        return Ok(false);
    }
    current.subscriptions.retain(|id| !dropped.contains(id));
    ctx.repo.thread_save(&current)?;
    for id in &dropped {
        let Some(mut ticket) = ctx.repo.ticket_get(id)? else {
            continue;
        };
        if !ticket.follows.iter().any(|follow| follow.thread == thread) {
            continue;
        }
        ticket.follows.retain(|follow| follow.thread != thread);
        ctx.repo.ticket_save(&ticket)?;
    }
    Ok(true)
}

/// Add an input once and ask the executor to deliver it.
pub fn add_input(ctx: &Ctx, ticket: &mut Ticket, input: TicketInput) -> CoreResult<()> {
    if ticket
        .inputs
        .iter()
        .any(|existing| existing.id() == input.id())
    {
        return Ok(());
    }
    let automatic = input.is_automatic();
    let id = input.id().to_string();
    ticket.inputs.push(input);
    ticket.updated_at = ctx.now;
    // Hold back automated inputs while the worker is waiting on a person.
    let held = ticket.is_live() && automatic && ticket.waits_for_person();
    if !held {
        ticket.undelivered.push(id);
    }
    ctx.repo.ticket_save(ticket)?;
    if !ticket.is_live() || held {
        return Ok(());
    }
    if let Some(running) = ticket.running_assignment().cloned() {
        ctx.executor.deliver(ticket, &running);
        return Ok(());
    }
    if let Some(latest) = ticket.latest_assignment().cloned() {
        if latest.state == AssignmentState::Pending && !ticket.waits_for_person() {
            ctx.executor.start(ticket, &latest);
        }
    }
    Ok(())
}

/// Resume an ended ticket under its unchanged mandate when a person's message waits for it.
pub fn wake(ctx: &Ctx, ticket_id: &str) -> CoreResult<()> {
    let Some(mut ticket) = ctx.repo.ticket_get(ticket_id)? else {
        return Ok(());
    };
    if ticket.is_live() {
        return Ok(());
    }
    if ticket
        .ended
        .as_ref()
        .map(|ended| ended.by == TicketEndBy::Human)
        .unwrap_or(false)
    {
        return Ok(());
    }
    if ticket.undelivered.is_empty() {
        return Ok(());
    }
    if ctx.policy.paused() {
        return Ok(());
    }
    if !ctx.policy.revalidate(&ticket.mandate) {
        refuse(ctx, &mut ticket)?;
        return Ok(());
    }
    // Only a human's message resumes an ended ticket.
    let first = ticket
        .undelivered
        .iter()
        .filter_map(|id| ticket.inputs.iter().find(|input| input.id() == id))
        .find(|input| match input {
            TicketInput::Trigger { human, .. } => *human,
            _ => false,
        })
        .cloned();
    let Some(first) = first else {
        return Ok(());
    };
    let Some(trigger_id) = first.trigger_id().map(str::to_string) else {
        return Ok(());
    };
    ticket.ended = None;
    ticket.updated_at = ctx.now;
    let assignment = new_assignment(&mut ticket);
    // The resumed marker is delivered ahead of the waiting messages.
    let resumed = TicketInput::Resumed {
        id: key(&["input", &ticket.id, "resumed", &trigger_id]),
        trigger_id,
        at: ctx.now,
    };
    let resumed_id = resumed.id().to_string();
    ticket.inputs.push(resumed);
    ticket.undelivered.insert(0, resumed_id);
    ctx.repo.ticket_save(&ticket)?;
    ctx.executor.start(&ticket, &assignment);
    Ok(())
}

/// Give an open ticket's executor a fact as a note input.
pub fn note(ctx: &Ctx, ticket_id: &str, text: &str) -> CoreResult<Ticket> {
    let mut ticket = ctx.require_ticket(ticket_id)?;
    if !ticket.is_live() {
        return Err(CoreError::new("ticket_ended"));
    }
    let id = key(&["input", ticket_id, "note", &ctx.now.to_rfc3339(), text]);
    add_input(
        ctx,
        &mut ticket,
        TicketInput::Note {
            id,
            text: text.to_string(),
            at: ctx.now,
        },
    )?;
    ctx.require_ticket(ticket_id)
}

/// Subscribe an open ticket to a thread its executor found related, for context.
pub fn follow_for_context(
    ctx: &Ctx,
    ticket_id: &str,
    reference: &crate::core::model::ThreadRef,
) -> CoreResult<bool> {
    let ticket = ctx.require_ticket(ticket_id)?;
    if !ticket.is_live() {
        return Err(CoreError::new("ticket_ended"));
    }
    let mut thread = ctx.thread(reference)?;
    if thread.subscriptions.contains(&ticket_id.to_string()) {
        return Ok(false);
    }
    thread.subscriptions.push(ticket_id.to_string());
    if !thread.context.contains(&ticket_id.to_string()) {
        thread.context.push(ticket_id.to_string());
    }
    ctx.repo.thread_save(&thread)?;
    Ok(true)
}

/// End a ticket with its outcome.
pub fn end(
    ctx: &Ctx,
    ticket_id: &str,
    by: TicketEndBy,
    outcome: TicketOutcome,
    at: DateTime<Utc>,
    reason: Option<&str>,
) -> CoreResult<()> {
    let mut ticket = ctx.require_ticket(ticket_id)?;
    if !ticket.is_live() {
        return Ok(());
    }
    let stopping: Vec<Assignment> = ticket
        .assignments
        .iter()
        .filter(|assignment| assignment.state != AssignmentState::Ended)
        .cloned()
        .collect();
    let until = ticket.read_until(true);
    let waiting = triggers_of(ctx, &ticket, Some(&ticket.undelivered.clone()))?;
    let left_ids: Vec<String> = ticket
        .inputs
        .iter()
        .filter(|input| {
            matches!(input, TicketInput::Trigger { .. })
                && (!read_before(input, until)
                    || ticket.undelivered.iter().any(|id| id == input.id()))
        })
        .map(|input| input.id().to_string())
        .collect();
    let left = untaken(ctx, &ticket, &left_ids)?;
    ticket.ended = Some(TicketEnd {
        at,
        by,
        outcome,
        reason: reason
            .filter(|value| *value != outcome.as_str())
            .map(str::to_string),
    });
    ticket.undelivered.clear();
    ticket.updated_at = ctx.now;
    ticket.attention = None;
    ticket.delivery = None;
    for assignment in ticket.assignments.iter_mut() {
        if assignment.state != AssignmentState::Ended {
            assignment.state = AssignmentState::Ended;
            assignment.ended_at = Some(at);
        }
    }
    ctx.repo.ticket_save(&ticket)?;
    let_go(ctx, ticket_id, &waiting, &left)?;
    for assignment in &stopping {
        ctx.executor
            .stop(&ticket, assignment, reason.unwrap_or(outcome.as_str()));
    }
    Ok(())
}

/// Add a pending assignment.
pub fn new_assignment(ticket: &mut Ticket) -> Assignment {
    let assignment = Assignment {
        id: key(&[
            "assignment",
            &ticket.id,
            &ticket.assignments.len().to_string(),
        ]),
        state: AssignmentState::Pending,
        created_at: Utc::now(),
        started_at: None,
        ended_at: None,
        ended_reason: None,
        report: None,
        delivered_at: None,
        idle_at: None,
        stage: None,
    };
    ticket.assignments.push(assignment.clone());
    ticket.delivery = None;
    assignment
}

/// End an assignment.
fn end_assignment(ticket: &mut Ticket, assignment: &Assignment, reason: &str) {
    if let Some(current) = ticket
        .assignments
        .iter_mut()
        .find(|current| current.id == assignment.id)
    {
        current.state = AssignmentState::Ended;
        current.ended_at = Some(Utc::now());
        current.ended_reason = Some(reason.to_string());
    }
}

/// Put back, ahead of what waits, the trigger inputs the replaced assignment never took.
fn requeue_untaken(ticket: &mut Ticket, replaced: &Assignment) {
    let mut untaken: Vec<String> = Vec::new();
    for input in &ticket.inputs {
        if let TicketInput::Trigger {
            read_at,
            delivered_to,
            ..
        } = input
        {
            // A trigger the worker never read: never delivered, or delivered without a read.
            let never_read = matches!(read_at, None | Some(None));
            let delivered_here = delivered_to.as_deref() == Some(replaced.id.as_str());
            let waiting = !ticket.undelivered.contains(&input.id().to_string());
            if never_read && delivered_here && waiting {
                untaken.push(input.id().to_string());
            }
        }
    }
    for id in untaken.into_iter().rev() {
        ticket.undelivered.insert(0, id);
    }
}

/// The triggers of a ticket's trigger inputs.
fn triggers_of(ctx: &Ctx, ticket: &Ticket, ids: Option<&[String]>) -> CoreResult<Vec<Trigger>> {
    let mut result = Vec::new();
    for input in &ticket.inputs {
        if !matches!(input, TicketInput::Trigger { .. }) {
            continue;
        }
        if let Some(ids) = ids {
            if !ids.iter().any(|id| id == input.id()) {
                continue;
            }
        }
        let Some(trigger_id) = input.trigger_id() else {
            continue;
        };
        if let Some(trigger) = ctx.repo.trigger_get(trigger_id)? {
            result.push(trigger);
        }
    }
    Ok(result)
}

/// Whether a ticket's worker read a trigger input before `until`.
fn read_before(input: &TicketInput, until: Option<DateTime<Utc>>) -> bool {
    let Some(until) = until else {
        return false;
    };
    let TicketInput::Trigger {
        read_at,
        delivered_at,
        at,
        ..
    } = input
    else {
        return false;
    };
    match read_at {
        None => {
            let effective = delivered_at.filter(|value| *value > *at).unwrap_or(*at);
            effective <= until
        }
        Some(None) => false,
        Some(Some(value)) => *value < until,
    }
}

/// Whether a ticket's worker took a person's message up.
fn taken_up(ctx: &Ctx, ticket: &Ticket, trigger: &Trigger) -> CoreResult<bool> {
    match ctx.repo.disposition_get(&trigger.id)? {
        Some(disposition) => Ok(disposition.acked.iter().any(|id| id == &ticket.id)),
        None => Ok(ctx.outbox.status(&key(&["ack", &trigger.id])).is_some()),
    }
}

/// The person's messages among a ticket's inputs that it decides and its worker did not take up.
fn untaken(ctx: &Ctx, ticket: &Ticket, ids: &[String]) -> CoreResult<Vec<Trigger>> {
    let mut result = Vec::new();
    for trigger in triggers_of(ctx, ticket, Some(ids))? {
        let decided = ctx.owners(&trigger)?.iter().any(|id| id == &ticket.id);
        if decided && !taken_up(ctx, ticket, &trigger)? {
            result.push(trigger);
        }
    }
    Ok(result)
}

/// Let go of the messages an ended ticket's worker never received, and of the person's messages it
/// decided but may not have taken up.
fn let_go(ctx: &Ctx, ticket_id: &str, waiting: &[Trigger], left: &[Trigger]) -> CoreResult<()> {
    for trigger in waiting.iter().chain(left.iter()) {
        if let Some(mut disposition) = ctx.repo.disposition_get(&trigger.id)? {
            if disposition.fanout.iter().any(|id| id == ticket_id) {
                disposition.fanout.retain(|id| id != ticket_id);
                ctx.repo.disposition_save(&trigger.id, &disposition)?;
            }
        }
    }
    for trigger in left {
        let disposition = ctx.repo.disposition_get(&trigger.id)?;
        let decision = disposition
            .as_ref()
            .and_then(|value| value.decision_id.as_deref())
            .and_then(|id| ctx.repo.decision_get(id).ok().flatten());
        let stopped = match (decision.as_ref(), disposition.as_ref()) {
            (Some(decision), Some(disposition)) => {
                decision.kind == crate::core::model::DecisionKind::Stop
                    && decision.ticket_id.as_deref() == Some(ticket_id)
                    && disposition.handbacks.is_empty()
            }
            _ => false,
        };
        let decided = decision
            .as_ref()
            .map(|decision| settled(decision) || stopped)
            .unwrap_or(false);
        let acked = disposition
            .as_ref()
            .map(|value| !value.acked.is_empty())
            .unwrap_or(false);
        if ctx.owners(trigger)?.is_empty() && !acked && !decided {
            ctx.queue_for_eval(trigger)?;
        }
    }
    Ok(())
}

/// An ended ticket that cannot resume takes none of the messages that waited for it.
fn refuse(ctx: &Ctx, ticket: &mut Ticket) -> CoreResult<()> {
    let waiting = triggers_of(ctx, ticket, Some(&ticket.undelivered.clone()))?;
    let left = untaken(ctx, ticket, &ticket.undelivered.clone())?;
    ticket.undelivered.clear();
    ctx.repo.ticket_save(ticket)?;
    let_go(ctx, &ticket.id, &waiting, &left)
}

/// Whether a ticket's work has not finished at a close.
fn unfinished(ctx: &Ctx, ticket: &Ticket, at: DateTime<Utc>) -> bool {
    let until = ticket.read_until(false);
    let mut taken = false;
    for input in &ticket.inputs {
        if !matches!(input, TicketInput::Trigger { .. }) || read_before(input, until) {
            continue;
        }
        let Some(trigger_id) = input.trigger_id() else {
            continue;
        };
        let Some(trigger) = ctx.repo.trigger_get(trigger_id).ok().flatten() else {
            continue;
        };
        let decided = ctx
            .owners(&trigger)
            .unwrap_or_default()
            .iter()
            .any(|id| id == &ticket.id);
        if decided && taken_up(ctx, ticket, &trigger).unwrap_or(false) {
            taken = true;
            break;
        }
    }
    if taken {
        return true;
    }
    let Some(latest) = ticket.latest_assignment() else {
        return false;
    };
    if latest.created_at <= at {
        return false;
    }
    let report = latest.report.as_ref();
    let later = ticket.inputs.iter().any(|input| {
        !matches!(input, TicketInput::PolicyChanged { .. })
            && input.at() > report.map(|report| report.at).unwrap_or(at)
    });
    report.map(|report| report.state) != Some(crate::core::model::ReportState::Ready)
        || !ticket.undelivered.is_empty()
        || later
}

/// Subscribe a ticket to a thread.
pub fn subscribe(
    ctx: &Ctx,
    ticket_id: &str,
    reference: &crate::core::model::ThreadRef,
) -> CoreResult<()> {
    let mut thread = ctx.thread(reference)?;
    if !thread.subscriptions.iter().any(|id| id == ticket_id) {
        thread.subscriptions.push(ticket_id.to_string());
    }
    thread.context.retain(|id| id != ticket_id);
    ctx.repo.thread_save(&thread)?;
    Ok(())
}

/// The stage an assignment runs.
pub fn stage_for(mandate: &Mandate, writable: bool) -> AssignmentStage {
    if writable && mandate.allows_write() {
        AssignmentStage::Implement
    } else {
        AssignmentStage::Assess
    }
}
