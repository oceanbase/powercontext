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

//! WorkItems: their lifecycle from an accept to their end, their subscriptions and their inputs.
//!
use chrono::{DateTime, Utc};

use crate::kernel::contracts::ReviewOutcome;
use crate::kernel::ctx::Ctx;
use crate::kernel::entities::{
    settled, thread_key, Authority, AuthorityEffect, Delegation, DelegationStage, DelegationState,
    InboundEvent, Watch, WatchClose, WatchOutcome, WorkItem, WorkItemEnd, WorkItemEndBy,
    WorkItemInput, WorkItemOutcome,
};
use crate::kernel::failure::{CoreError, CoreResult};
use crate::kernel::keys::key;

/// The status request a worker that waits receives.
const STATUS_REQUEST: &str = "Report the current work_item status. This is a status-only request: \
                              do not resume implementation or perform external actions.";

/// Create the work_item an accept decided.
pub fn create(
    ctx: &Ctx,
    id: &str,
    decision_id: &str,
    authority: Authority,
    trigger_ids: &[String],
    primary: Option<&str>,
    outcome: &ReviewOutcome,
) -> CoreResult<()> {
    let (title, acknowledgement, verdict, case_id) = match outcome {
        ReviewOutcome::Accept {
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
    let origin = crate::kernel::entities::WorkItemOrigin {
        trigger_id: origin_trigger.id.clone(),
        trigger_ids: trigger_ids.to_vec(),
    };
    let mut channels: Vec<crate::domain::Channel> = Vec::new();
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
    let mut work_item = WorkItem {
        id: id.to_string(),
        title,
        decision_id: decision_id.to_string(),
        authority,
        channels,
        ended: None,
        pending_question: None,
        delegations: Vec::new(),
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
        state: crate::domain::WorkItemState::Triaged,
        report: None,
        reply: None,
        followup_at: None,
        followups: 0,
        pull_request: None,
    };
    let delegation = new_delegation(&mut work_item);
    ctx.repo.work_item_save(&work_item)?;
    for trigger_id in trigger_ids {
        let Some(trigger) = ctx.repo.trigger_get(trigger_id)? else {
            continue;
        };
        for reference in &trigger.threads {
            subscribe(ctx, &work_item.id, reference)?;
        }
    }
    if let Some(text) = acknowledgement {
        if !text.trim().is_empty() {
            crate::kernel::responses::acknowledge_accepted(
                ctx,
                &work_item.id,
                &origin_trigger,
                &text,
            );
        }
    }
    ctx.operator.start(&work_item, &delegation);
    Ok(())
}

/// Subscribe an open work_item to a thread, and record it in the work_item's follows.
pub fn bind(
    ctx: &Ctx,
    work_item_id: &str,
    reference: &crate::kernel::entities::ConversationRef,
    own: bool,
) -> CoreResult<WorkItem> {
    let mut work_item = ctx.require_work_item(work_item_id)?;
    if !work_item.is_live() {
        return Err(CoreError::new("work_item_ended"));
    }
    subscribe(ctx, work_item_id, reference)?;
    let followed = thread_key(reference);
    match work_item
        .follows
        .iter_mut()
        .find(|follow| follow.thread == followed)
    {
        Some(follow) => {
            follow.own = follow.own || own;
            follow.closed = None;
        }
        None => work_item.follows.push(Watch {
            thread: followed,
            own,
            closed: None,
        }),
    }
    work_item.updated_at = ctx.now;
    ctx.repo.work_item_save(&work_item)?;
    Ok(work_item)
}

/// Record that a thread the open work_items follow closed.
pub fn thread_closed(
    ctx: &Ctx,
    reference: &crate::kernel::entities::ConversationRef,
    outcome: WatchOutcome,
    at: DateTime<Utc>,
) -> CoreResult<()> {
    let closed = thread_key(reference);
    for mut work_item in ctx.repo.work_item_list()? {
        if !work_item.is_live() {
            continue;
        }
        let Some(follow) = work_item
            .follows
            .iter_mut()
            .find(|follow| follow.thread == closed && follow.closed.is_none())
        else {
            continue;
        };
        follow.closed = Some(WatchClose { at, outcome });
        ctx.repo.work_item_save(&work_item)?;
        let Some(done) = follows_done(&work_item) else {
            continue;
        };
        if unfinished(ctx, &work_item, at) {
            continue;
        }
        let resumed = work_item
            .latest_delegation()
            .map(|delegation| delegation.created_at > at)
            .unwrap_or(false);
        let ended_at = if resumed { ctx.now } else { done.at };
        let work_item_outcome = match done.outcome {
            WatchOutcome::Merged => WorkItemOutcome::Merged,
            WatchOutcome::Closed => WorkItemOutcome::Closed,
        };
        end(
            ctx,
            &work_item.id,
            WorkItemEndBy::Operator,
            work_item_outcome,
            ended_at,
            None,
        )?;
    }
    Ok(())
}

/// How a work_item that follows threads is done with them.
pub fn follows_done(work_item: &WorkItem) -> Option<WatchClose> {
    let own: Vec<&Watch> = work_item
        .follows
        .iter()
        .filter(|follow| follow.own)
        .collect();
    let counted: Vec<&Watch> = if own.is_empty() {
        work_item.follows.iter().collect()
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

/// The trigger to attach to a work_item, once the work_item may take it.
pub fn attachable(ctx: &Ctx, work_item_id: &str, trigger_id: &str) -> CoreResult<InboundEvent> {
    let trigger = ctx
        .repo
        .trigger_get(trigger_id)?
        .ok_or_else(|| CoreError::new("unknown_trigger"))?;
    // A follow-up that reached a work_item goes elsewhere only once the workers that decide it hand
    // it back.
    ctx.left_to_workers(&trigger)?;
    let work_item = ctx.require_work_item(work_item_id)?;
    if work_item
        .ended
        .as_ref()
        .map(|ended| ended.by == WorkItemEndBy::Human)
        .unwrap_or(false)
    {
        return Err(CoreError::new("work_item_stopped"));
    }
    if !work_item.is_live() && !ctx.policy.revalidate(&work_item.authority) {
        return Err(CoreError::new("authority_revoked"));
    }
    Ok(trigger)
}

/// Subscribe a work_item to an attached trigger's threads and add the trigger as an input.
pub fn attach(
    ctx: &Ctx,
    work_item_id: &str,
    trigger: &InboundEvent,
    note: Option<&str>,
) -> CoreResult<()> {
    for reference in &trigger.threads {
        subscribe(ctx, work_item_id, reference)?;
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
        .map(|value| value.fanout.iter().any(|id| id == work_item_id))
        .unwrap_or(false);
    let followed = context.iter().any(|id| id == work_item_id);
    if let Some(mut disposition) = current {
        disposition.context = context
            .iter()
            .filter(|id| id.as_str() != work_item_id)
            .cloned()
            .collect();
        if !disposition.fanout.iter().any(|id| id == work_item_id) {
            disposition.fanout.push(work_item_id.to_string());
        }
        ctx.repo.disposition_save(&trigger.id, &disposition)?;
    }
    let mut work_item = ctx.require_work_item(work_item_id)?;
    let id = key(&["input", work_item_id, "trigger", &trigger.id]);
    let existing = work_item
        .inputs
        .iter()
        .find(|input| input.id() == id)
        .cloned();
    let build = |input_id: String| WorkItemInput::InboundEvent {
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
        Some(WorkItemInput::InboundEvent { .. }) => {
            if note.is_some() && work_item.undelivered.contains(&id) {
                if let Some(WorkItemInput::InboundEvent { note: slot, .. }) =
                    work_item.inputs.iter_mut().find(|input| input.id() == id)
                {
                    *slot = note.map(str::to_string);
                }
                work_item.updated_at = ctx.now;
                ctx.repo.work_item_save(&work_item)?;
            }
        }
        Some(_) => {
            add_input(ctx, &mut work_item, build(id))?;
        }
        None => {
            // A person sent it to the reviewer, or the work_item let it go before its worker took
            // it up, or the work_item had ended: the worker gets it again.
            if requeued || !already || followed || !work_item.is_live() {
                let attached = key(&[
                    "input",
                    work_item_id,
                    "trigger",
                    &trigger.id,
                    "attached",
                    &ctx.now.to_rfc3339(),
                ]);
                add_input(ctx, &mut work_item, build(attached))?;
            } else if let Some(note) = note {
                let noted = key(&["input", work_item_id, "trigger", &trigger.id, "note", note]);
                add_input(ctx, &mut work_item, build(noted))?;
            }
        }
    }
    Ok(())
}

/// Ask a running worker that waits for a status report.
pub fn request_status(ctx: &Ctx, work_item_id: &str) -> CoreResult<bool> {
    let mut work_item = ctx.require_work_item(work_item_id)?;
    let waiting = work_item
        .running_delegation()
        .and_then(|delegation| delegation.report.as_ref())
        .map(|report| report.state == crate::kernel::entities::RunState::Waiting)
        .unwrap_or(false);
    if !work_item.is_live() || !waiting {
        return Ok(false);
    }
    let id = format!(
        "status:{work_item_id}:{}",
        work_item.updated_at.to_rfc3339()
    );
    add_input(
        ctx,
        &mut work_item,
        WorkItemInput::Text {
            id,
            text: STATUS_REQUEST.to_string(),
            at: ctx.now,
        },
    )?;
    Ok(true)
}

/// Stop a work_item on behalf of a person, ending any active delegations.
pub fn stop(ctx: &Ctx, work_item_id: &str, reason: Option<&str>) -> CoreResult<WorkItem> {
    end(
        ctx,
        work_item_id,
        WorkItemEndBy::Human,
        WorkItemOutcome::Stopped,
        ctx.now,
        reason,
    )?;
    ctx.require_work_item(work_item_id)
}

/// End the stalled delegation of a retryable open work_item and start a new one.
pub fn retry(ctx: &Ctx, work_item_id: &str) -> CoreResult<WorkItem> {
    let mut work_item = ctx.require_work_item(work_item_id)?;
    let Some(latest) = work_item.latest_delegation().cloned() else {
        return Err(CoreError::new("not_retryable"));
    };
    if !work_item.can_retry() {
        return Err(CoreError::new("not_retryable"));
    }
    end_delegation(&mut work_item, &latest, "retried");
    requeue_untaken(&mut work_item, &latest);
    let delegation = new_delegation(&mut work_item);
    work_item.updated_at = ctx.now;
    ctx.repo.work_item_save(&work_item)?;
    ctx.operator.stop(&work_item, &latest, "retried");
    ctx.operator.start(&work_item, &delegation);
    Ok(work_item)
}

pub(crate) fn start_review_round(ctx: &Ctx, mut work_item: WorkItem) -> CoreResult<()> {
    if let Some(previous) = work_item.latest_delegation().cloned() {
        if previous.state != DelegationState::Ended {
            end_delegation(&mut work_item, &previous, "superseded_by_review_round");
            requeue_untaken(&mut work_item, &previous);
        }
    }
    let delegation = new_delegation(&mut work_item);
    work_item.updated_at = ctx.now;
    ctx.repo.work_item_save(&work_item)?;
    ctx.operator.start(&work_item, &delegation);
    Ok(())
}

/// Drop a work_item's subscription to a thread its worker found unrelated, and hand back the
/// person's messages there that the work_item decides.
pub fn mark_unrelated(ctx: &Ctx, work_item_id: &str, thread: &str, reason: &str) -> CoreResult<()> {
    let work_item = ctx.require_work_item(work_item_id)?;
    if let Some(source) = ctx.source(&work_item)? {
        let on_source = source
            .threads
            .iter()
            .any(|reference| thread_key(reference) == thread);
        if on_source {
            return Err(CoreError::new("source_thread"));
        }
    }
    if work_item
        .follows
        .iter()
        .any(|follow| follow.thread == thread)
    {
        return Err(CoreError::new("followed_thread"));
    }
    let subscribed = ctx
        .repo
        .thread_get(thread)?
        .map(|current| current.subscriptions.iter().any(|id| id == work_item_id))
        .unwrap_or(false);
    if !subscribed {
        return Err(CoreError::new("not_following"));
    }
    drop_subscriptions(ctx, thread, Some(work_item_id), Some(reason))?;
    for trigger in triggers_of(ctx, &work_item, None)? {
        let on_thread = trigger
            .threads
            .iter()
            .any(|reference| thread_key(reference) == thread);
        let decided = ctx.owners(&trigger)?.iter().any(|id| id == work_item_id);
        if on_thread && decided {
            ctx.hand_back(work_item_id, &trigger, reason)?;
        }
    }
    Ok(())
}

/// Tell each open work_item a policy change bears on how it does, oldest first.
pub fn policy_changed(
    ctx: &Ctx,
    from: &str,
    to: &str,
    effects: &[(String, AuthorityEffect)],
) -> CoreResult<()> {
    let mut work_items = ctx.repo.work_item_list()?;
    work_items.sort_by_key(|work_item| work_item.created_at);
    for work_item in work_items.iter_mut() {
        if !work_item.is_live() {
            continue;
        }
        let Some((_, effect)) = effects.iter().find(|(id, _)| id == &work_item.id) else {
            continue;
        };
        let id = key(&[
            "input",
            &work_item.id,
            "policy",
            from,
            to,
            &ctx.now.to_rfc3339(),
        ]);
        add_input(
            ctx,
            work_item,
            WorkItemInput::PolicyChanged {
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

/// Drop a thread's subscriptions, every work_item's or only one work_item's.
pub fn drop_subscriptions(
    ctx: &Ctx,
    thread: &str,
    work_item_id: Option<&str>,
    _reason: Option<&str>,
) -> CoreResult<bool> {
    let Some(mut current) = ctx.repo.thread_get(thread)? else {
        return Ok(false);
    };
    let dropped: Vec<String> = current
        .subscriptions
        .iter()
        .filter(|id| work_item_id.is_none_or(|wanted| wanted == *id))
        .cloned()
        .collect();
    if dropped.is_empty() {
        return Ok(false);
    }
    current.subscriptions.retain(|id| !dropped.contains(id));
    ctx.repo.thread_save(&current)?;
    for id in &dropped {
        let Some(mut work_item) = ctx.repo.work_item_get(id)? else {
            continue;
        };
        if !work_item
            .follows
            .iter()
            .any(|follow| follow.thread == thread)
        {
            continue;
        }
        work_item.follows.retain(|follow| follow.thread != thread);
        ctx.repo.work_item_save(&work_item)?;
    }
    Ok(true)
}

/// Add an input once and ask the operator to deliver it.
pub fn add_input(ctx: &Ctx, work_item: &mut WorkItem, input: WorkItemInput) -> CoreResult<()> {
    if work_item
        .inputs
        .iter()
        .any(|existing| existing.id() == input.id())
    {
        return Ok(());
    }
    let automatic = input.is_automatic();
    let id = input.id().to_string();
    work_item.inputs.push(input);
    work_item.updated_at = ctx.now;
    // Hold back automated inputs while the worker is waiting on a person.
    let held = work_item.is_live() && automatic && work_item.waits_for_person();
    if !held {
        work_item.undelivered.push(id);
    }
    ctx.repo.work_item_save(work_item)?;
    if !work_item.is_live() || held {
        return Ok(());
    }
    if let Some(running) = work_item.running_delegation().cloned() {
        ctx.operator.deliver(work_item, &running);
        return Ok(());
    }
    if let Some(latest) = work_item.latest_delegation().cloned() {
        if latest.state == DelegationState::Pending && !work_item.waits_for_person() {
            ctx.operator.start(work_item, &latest);
        }
    }
    Ok(())
}

/// Resume an ended work_item under its unchanged authority when a person's message waits for it.
pub fn wake(ctx: &Ctx, work_item_id: &str) -> CoreResult<()> {
    let Some(mut work_item) = ctx.repo.work_item_get(work_item_id)? else {
        return Ok(());
    };
    if work_item.is_live() {
        return Ok(());
    }
    if work_item
        .ended
        .as_ref()
        .map(|ended| ended.by == WorkItemEndBy::Human)
        .unwrap_or(false)
    {
        return Ok(());
    }
    if work_item.undelivered.is_empty() {
        return Ok(());
    }
    // A work_item that finished its work has nothing to continue. Only one that asked a question
    // is waiting for the answer that resumes it.
    if !work_item.awaits_answer() {
        return Ok(());
    }
    if ctx.policy.paused() {
        return Ok(());
    }
    if !ctx.policy.revalidate(&work_item.authority) {
        refuse(ctx, &mut work_item)?;
        return Ok(());
    }
    // Only a human's message resumes an ended work_item.
    let first = work_item
        .undelivered
        .iter()
        .filter_map(|id| work_item.inputs.iter().find(|input| input.id() == id))
        .find(|input| match input {
            WorkItemInput::InboundEvent { human, .. } => *human,
            _ => false,
        })
        .cloned();
    let Some(first) = first else {
        return Ok(());
    };
    let Some(trigger_id) = first.trigger_id().map(str::to_string) else {
        return Ok(());
    };
    work_item.ended = None;
    work_item.updated_at = ctx.now;
    let delegation = new_delegation(&mut work_item);
    // The resumed marker is delivered ahead of the waiting messages.
    let resumed = WorkItemInput::Resumed {
        id: key(&["input", &work_item.id, "resumed", &trigger_id]),
        trigger_id,
        at: ctx.now,
    };
    let resumed_id = resumed.id().to_string();
    work_item.inputs.push(resumed);
    work_item.undelivered.insert(0, resumed_id);
    ctx.repo.work_item_save(&work_item)?;
    ctx.operator.start(&work_item, &delegation);
    Ok(())
}

/// Give an open work_item's operator a fact as a note input.
pub fn note(ctx: &Ctx, work_item_id: &str, text: &str) -> CoreResult<WorkItem> {
    let mut work_item = ctx.require_work_item(work_item_id)?;
    if !work_item.is_live() {
        return Err(CoreError::new("work_item_ended"));
    }
    let id = key(&["input", work_item_id, "note", &ctx.now.to_rfc3339(), text]);
    add_input(
        ctx,
        &mut work_item,
        WorkItemInput::Note {
            id,
            text: text.to_string(),
            at: ctx.now,
        },
    )?;
    ctx.require_work_item(work_item_id)
}

/// Subscribe an open work_item to a thread its operator found related, for context.
pub fn follow_for_context(
    ctx: &Ctx,
    work_item_id: &str,
    reference: &crate::kernel::entities::ConversationRef,
) -> CoreResult<bool> {
    let work_item = ctx.require_work_item(work_item_id)?;
    if !work_item.is_live() {
        return Err(CoreError::new("work_item_ended"));
    }
    let mut thread = ctx.thread(reference)?;
    if thread.subscriptions.contains(&work_item_id.to_string()) {
        return Ok(false);
    }
    thread.subscriptions.push(work_item_id.to_string());
    if !thread.context.contains(&work_item_id.to_string()) {
        thread.context.push(work_item_id.to_string());
    }
    ctx.repo.thread_save(&thread)?;
    Ok(true)
}

/// End a work_item with its outcome.
pub fn end(
    ctx: &Ctx,
    work_item_id: &str,
    by: WorkItemEndBy,
    outcome: WorkItemOutcome,
    at: DateTime<Utc>,
    reason: Option<&str>,
) -> CoreResult<()> {
    let mut work_item = ctx.require_work_item(work_item_id)?;
    if !work_item.is_live() {
        return Ok(());
    }
    let stopping: Vec<Delegation> = work_item
        .delegations
        .iter()
        .filter(|delegation| delegation.state != DelegationState::Ended)
        .cloned()
        .collect();
    let until = work_item.read_until(true);
    let waiting = triggers_of(ctx, &work_item, Some(&work_item.undelivered.clone()))?;
    let left_ids: Vec<String> = work_item
        .inputs
        .iter()
        .filter(|input| {
            matches!(input, WorkItemInput::InboundEvent { .. })
                && (!read_before(input, until)
                    || work_item.undelivered.iter().any(|id| id == input.id()))
        })
        .map(|input| input.id().to_string())
        .collect();
    let left = untaken(ctx, &work_item, &left_ids)?;
    work_item.ended = Some(WorkItemEnd {
        at,
        by,
        outcome,
        reason: reason
            .filter(|value| *value != outcome.as_str())
            .map(str::to_string),
    });
    work_item.undelivered.clear();
    work_item.updated_at = ctx.now;
    work_item.pending_question = None;
    work_item.delivery = None;
    for delegation in work_item.delegations.iter_mut() {
        if delegation.state != DelegationState::Ended {
            delegation.state = DelegationState::Ended;
            delegation.ended_at = Some(at);
        }
    }
    ctx.repo.work_item_save(&work_item)?;
    let_go(ctx, work_item_id, &waiting, &left)?;
    for delegation in &stopping {
        ctx.operator
            .stop(&work_item, delegation, reason.unwrap_or(outcome.as_str()));
    }
    Ok(())
}

/// Add a pending delegation.
pub fn new_delegation(work_item: &mut WorkItem) -> Delegation {
    let delegation = Delegation {
        id: key(&[
            "delegation",
            &work_item.id,
            &work_item.delegations.len().to_string(),
        ]),
        state: DelegationState::Pending,
        created_at: Utc::now(),
        started_at: None,
        ended_at: None,
        ended_reason: None,
        report: None,
        delivered_at: None,
        idle_at: None,
        stage: None,
    };
    work_item.delegations.push(delegation.clone());
    work_item.delivery = None;
    delegation
}

/// End an delegation.
fn end_delegation(work_item: &mut WorkItem, delegation: &Delegation, reason: &str) {
    if let Some(current) = work_item
        .delegations
        .iter_mut()
        .find(|current| current.id == delegation.id)
    {
        current.state = DelegationState::Ended;
        current.ended_at = Some(Utc::now());
        current.ended_reason = Some(reason.to_string());
    }
}

/// Put back, ahead of what waits, the trigger inputs the replaced delegation never took.
fn requeue_untaken(work_item: &mut WorkItem, replaced: &Delegation) {
    let mut untaken: Vec<String> = Vec::new();
    for input in &work_item.inputs {
        if let WorkItemInput::InboundEvent {
            read_at,
            delivered_to,
            ..
        } = input
        {
            // A trigger the worker never read: never delivered, or delivered without a read.
            let never_read = matches!(read_at, None | Some(None));
            let delivered_here = delivered_to.as_deref() == Some(replaced.id.as_str());
            let waiting = !work_item.undelivered.contains(&input.id().to_string());
            if never_read && delivered_here && waiting {
                untaken.push(input.id().to_string());
            }
        }
    }
    for id in untaken.into_iter().rev() {
        work_item.undelivered.insert(0, id);
    }
}

/// The triggers of a work_item's trigger inputs.
fn triggers_of(
    ctx: &Ctx,
    work_item: &WorkItem,
    ids: Option<&[String]>,
) -> CoreResult<Vec<InboundEvent>> {
    let mut result = Vec::new();
    for input in &work_item.inputs {
        if !matches!(input, WorkItemInput::InboundEvent { .. }) {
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

/// Whether a work_item's worker read a trigger input before `until`.
fn read_before(input: &WorkItemInput, until: Option<DateTime<Utc>>) -> bool {
    let Some(until) = until else {
        return false;
    };
    let WorkItemInput::InboundEvent {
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

/// Whether a work_item's worker took a person's message up.
fn taken_up(ctx: &Ctx, work_item: &WorkItem, trigger: &InboundEvent) -> CoreResult<bool> {
    match ctx.repo.disposition_get(&trigger.id)? {
        Some(disposition) => Ok(disposition.acked.iter().any(|id| id == &work_item.id)),
        None => Ok(ctx.mailbox.status(&key(&["ack", &trigger.id])).is_some()),
    }
}

/// The person's messages among a work_item's inputs that it decides and its worker did not take up.
fn untaken(ctx: &Ctx, work_item: &WorkItem, ids: &[String]) -> CoreResult<Vec<InboundEvent>> {
    let mut result = Vec::new();
    for trigger in triggers_of(ctx, work_item, Some(ids))? {
        let decided = ctx.owners(&trigger)?.iter().any(|id| id == &work_item.id);
        if decided && !taken_up(ctx, work_item, &trigger)? {
            result.push(trigger);
        }
    }
    Ok(result)
}

/// Let go of the messages an ended work_item's worker never received, and of the person's messages it
/// decided but may not have taken up.
fn let_go(
    ctx: &Ctx,
    work_item_id: &str,
    waiting: &[InboundEvent],
    left: &[InboundEvent],
) -> CoreResult<()> {
    for trigger in waiting.iter().chain(left.iter()) {
        if let Some(mut disposition) = ctx.repo.disposition_get(&trigger.id)? {
            if disposition.fanout.iter().any(|id| id == work_item_id) {
                disposition.fanout.retain(|id| id != work_item_id);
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
                decision.kind == crate::kernel::entities::RulingKind::Stop
                    && decision.work_item_id.as_deref() == Some(work_item_id)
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
            ctx.queue_for_judgement(trigger)?;
        }
    }
    Ok(())
}

/// An ended work_item that cannot resume takes none of the messages that waited for it.
fn refuse(ctx: &Ctx, work_item: &mut WorkItem) -> CoreResult<()> {
    let waiting = triggers_of(ctx, work_item, Some(&work_item.undelivered.clone()))?;
    let left = untaken(ctx, work_item, &work_item.undelivered.clone())?;
    work_item.undelivered.clear();
    ctx.repo.work_item_save(work_item)?;
    let_go(ctx, &work_item.id, &waiting, &left)
}

/// Whether a work_item's work has not finished at a close.
fn unfinished(ctx: &Ctx, work_item: &WorkItem, at: DateTime<Utc>) -> bool {
    let until = work_item.read_until(false);
    let mut taken = false;
    for input in &work_item.inputs {
        if !matches!(input, WorkItemInput::InboundEvent { .. }) || read_before(input, until) {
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
            .any(|id| id == &work_item.id);
        if decided && taken_up(ctx, work_item, &trigger).unwrap_or(false) {
            taken = true;
            break;
        }
    }
    if taken {
        return true;
    }
    let Some(latest) = work_item.latest_delegation() else {
        return false;
    };
    if latest.created_at <= at {
        return false;
    }
    let report = latest.report.as_ref();
    let later = work_item.inputs.iter().any(|input| {
        !matches!(input, WorkItemInput::PolicyChanged { .. })
            && input.at() > report.map(|report| report.at).unwrap_or(at)
    });
    report.map(|report| report.state) != Some(crate::kernel::entities::RunState::Ready)
        || !work_item.undelivered.is_empty()
        || later
}

/// Subscribe a work_item to a thread.
pub fn subscribe(
    ctx: &Ctx,
    work_item_id: &str,
    reference: &crate::kernel::entities::ConversationRef,
) -> CoreResult<()> {
    let mut thread = ctx.thread(reference)?;
    if !thread.subscriptions.iter().any(|id| id == work_item_id) {
        thread.subscriptions.push(work_item_id.to_string());
    }
    thread.context.retain(|id| id != work_item_id);
    ctx.repo.thread_save(&thread)?;
    Ok(())
}

/// The stage an delegation runs.
pub fn stage_for(authority: &Authority, writable: bool) -> DelegationStage {
    if writable && authority.allows_write() {
        DelegationStage::Implement
    } else {
        DelegationStage::Assess
    }
}
