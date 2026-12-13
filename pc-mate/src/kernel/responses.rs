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

//! The pipeline's messages to channels, each by the rule that allows it.
//!
use crate::kernel::contracts::{DeliveryMessage, DeliveryStatus, ResponseKind};
use crate::kernel::ctx::Ctx;
use crate::kernel::entities::{RunState, WorkItem, WorkItemOutcome};
use crate::kernel::failure::{CoreError, CoreResult};
use crate::kernel::keys::key;

/// What a message is for.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ResponsePurpose {
    /// The operator acknowledges a person's request it works on.
    Acknowledgement,
    /// The answer to a person's question.
    Answer,
    /// A work_item's question for a person.
    PendingQuestion,
    /// The result of a finished work_item.
    Result,
    /// A notice that belongs to no one question.
    Notice,
}

/// A request to queue a message.
#[derive(Debug, Clone)]
pub struct ResponseRequest {
    pub purpose: ResponsePurpose,
    pub work_item_id: Option<String>,
    pub trigger_id: Option<String>,
    /// The question an pending_question reply answers; it must match the work_item's open question.
    pub question: Option<String>,
    pub text: String,
}

/// A queued message.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Response {
    pub id: String,
    pub status: DeliveryStatus,
    /// Whether an earlier request had queued it already.
    pub reused: bool,
}

/// Queue a message for the channel its purpose names.
pub fn reply(ctx: &Ctx, request: &ResponseRequest) -> CoreResult<Response> {
    match request.purpose {
        ResponsePurpose::Acknowledgement => acknowledge(ctx, request),
        _ => answer(ctx, request),
    }
}

/// Queue the acknowledgement an accept carries where the message that started the work_item was
/// written.
pub fn acknowledge_accepted(
    ctx: &Ctx,
    work_item_id: &str,
    trigger: &crate::domain::InboundEvent,
    text: &str,
) {
    if !trigger.human {
        return;
    }
    ctx.mailbox.send(DeliveryMessage {
        id: key(&["ack", &trigger.id]),
        channel: trigger.channel.clone(),
        text: text.to_string(),
        kind: ResponseKind::Acknowledgement,
        work_item_id: Some(work_item_id.to_string()),
    });
}

/// Withdraw a work_item's question for a person from the mailbox, unless it went out already.
pub fn withdraw_pending_question(ctx: &Ctx, pending_question_id: &str) {
    ctx.mailbox
        .withdraw(&key(&["pending_question-reply", pending_question_id]));
}

fn acknowledge(ctx: &Ctx, request: &ResponseRequest) -> CoreResult<Response> {
    let work_item_id = request
        .work_item_id
        .as_deref()
        .ok_or_else(|| CoreError::new("unknown_work_item"))?;
    let work_item = ctx.require_work_item(work_item_id)?;
    if !work_item.is_live() {
        return Err(CoreError::new("ack_ended"));
    }
    let trigger_id = request
        .trigger_id
        .as_deref()
        .ok_or_else(|| CoreError::new("unknown_trigger"))?;
    let trigger = ctx
        .repo
        .trigger_get(trigger_id)?
        .ok_or_else(|| CoreError::new("unknown_trigger"))?;
    // A context-only thread is read-only and cannot receive an acknowledgement.
    if !ctx.reaches(&work_item, &trigger, false)? {
        return Err(CoreError::new("not_reached"));
    }
    let id = key(&["ack", &trigger.id]);
    let existing = ctx.mailbox.status(&id);
    if existing.is_none() && !trigger.human {
        return Err(CoreError::new("ack_not_person"));
    }
    if existing.is_none() {
        ctx.mailbox.send(DeliveryMessage {
            id: id.clone(),
            channel: trigger.channel.clone(),
            text: request.text.clone(),
            kind: ResponseKind::Acknowledgement,
            work_item_id: Some(work_item.id.clone()),
        });
    }
    ctx.take_up(&work_item.id, &trigger.id)?;
    Ok(Response {
        id: id.clone(),
        status: ctx.mailbox.status(&id).unwrap_or(DeliveryStatus::Pending),
        reused: existing.is_some(),
    })
}

fn answer(ctx: &Ctx, request: &ResponseRequest) -> CoreResult<Response> {
    let trigger = match &request.trigger_id {
        Some(id) => Some(
            ctx.repo
                .trigger_get(id)?
                .ok_or_else(|| CoreError::new("unknown_trigger"))?,
        ),
        None => None,
    };
    let mut work_item: Option<WorkItem> = match &request.work_item_id {
        Some(id) => Some(ctx.require_work_item(id)?),
        None => match &trigger {
            Some(trigger) => ctx
                .repo
                .work_item_list()?
                .into_iter()
                .find(|work_item| ctx.reaches(work_item, trigger, true).unwrap_or(false)),
            None => None,
        },
    };

    if request.purpose == ResponsePurpose::Result {
        let outcome = work_item
            .as_ref()
            .and_then(|work_item| work_item.ended.as_ref().map(|ended| ended.outcome));
        let reported = work_item
            .as_ref()
            .map(|work_item| {
                work_item.is_live()
                    && work_item
                        .latest_delegation()
                        .and_then(|delegation| delegation.report.as_ref())
                        .map(|report| report.state == RunState::Ready)
                        .unwrap_or(false)
            })
            .unwrap_or(false);
        let ready = matches!(
            outcome,
            Some(WorkItemOutcome::Merged)
                | Some(WorkItemOutcome::Completed)
                | Some(WorkItemOutcome::Dropped)
        ) || reported;
        if work_item.is_none() || !ready {
            return Err(CoreError::new("not_ready"));
        }
    }

    let pending_question = match request.purpose {
        ResponsePurpose::PendingQuestion => work_item
            .as_ref()
            .and_then(|work_item| work_item.pending_question.clone()),
        _ => None,
    };
    // An pending_question reply must match the work_item's currently open question.
    if request.purpose == ResponsePurpose::PendingQuestion {
        let Some(pending_question) = pending_question.as_ref() else {
            return Err(CoreError::new("not_pending_question"));
        };
        if Some(&pending_question.question) != request.question.as_ref() {
            return Err(CoreError::new("not_pending_question"));
        }
    }
    if request.purpose == ResponsePurpose::Answer {
        let Some(trigger) = trigger.as_ref() else {
            return Err(CoreError::new("not_question"));
        };
        if !trigger.human {
            return Err(CoreError::new("not_question"));
        }
    }

    let id = match &pending_question {
        Some(pending_question) => key(&["pending_question-reply", &pending_question.id]),
        None => key(&[
            "reply",
            trigger
                .as_ref()
                .map(|trigger| trigger.id.as_str())
                .or(work_item.as_ref().map(|work_item| work_item.id.as_str()))
                .unwrap_or(""),
            &request.text,
        ]),
    };
    let existing = ctx.mailbox.status(&id);
    let ready = match (&work_item, &trigger) {
        (Some(work_item), Some(trigger)) => work_item.answers.contains(&trigger.id),
        _ => true,
    };
    if request.purpose == ResponsePurpose::Answer && !ready && existing.is_none() {
        return Err(CoreError::new("no_answer"));
    }
    let asker = pending_question
        .as_ref()
        .and_then(|pending_question| pending_question.trigger_id.as_deref())
        .and_then(|id| ctx.repo.trigger_get(id).ok().flatten());
    let channel = match request.purpose {
        ResponsePurpose::Answer => trigger
            .as_ref()
            .map(|trigger| trigger.channel.clone())
            .ok_or_else(|| CoreError::new("no_channel"))?,
        _ => asker
            .as_ref()
            .map(|asker| asker.channel.clone())
            .or_else(|| trigger.as_ref().map(|trigger| trigger.channel.clone()))
            .or_else(|| work_item.as_ref().and_then(source_channel))
            .ok_or_else(|| CoreError::new("no_channel"))?,
    };
    ctx.mailbox.send(DeliveryMessage {
        id: id.clone(),
        channel,
        text: request.text.clone(),
        kind: ResponseKind::Response,
        work_item_id: work_item.as_ref().map(|work_item| work_item.id.clone()),
    });
    if request.purpose == ResponsePurpose::Answer {
        if let (Some(work_item), Some(trigger)) = (work_item.as_mut(), trigger.as_ref()) {
            if work_item.answers.contains(&trigger.id) {
                work_item.answers.retain(|id| id != &trigger.id);
                ctx.repo.work_item_save(work_item)?;
            }
        }
    }
    Ok(Response {
        id: id.clone(),
        status: ctx.mailbox.status(&id).unwrap_or(DeliveryStatus::Pending),
        reused: existing.is_some(),
    })
}

/// The conversation a work_item started in: its origin trigger's channel, else its first channel.
fn source_channel(work_item: &WorkItem) -> Option<crate::domain::Channel> {
    work_item.channels.first().cloned()
}
