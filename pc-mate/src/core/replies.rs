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

//! The engine's messages to channels, each by the rule that allows it.
//!
//! The port of `smallnest/superagent`'s `src/core/replies.ts`.

use crate::core::ctx::Ctx;
use crate::core::errors::{CoreError, CoreResult};
use crate::core::ids::key;
use crate::core::model::{ReportState, Ticket, TicketOutcome};
use crate::core::ports::{OutboundMessage, ReplyKind, ReplyStatus};

/// What a message is for.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReplyPurpose {
    /// The executor acknowledges a person's request it works on.
    Acknowledgement,
    /// The answer to a person's question.
    Answer,
    /// A ticket's question for a person.
    Attention,
    /// The result of a finished ticket.
    Result,
    /// A notice that belongs to no one question.
    Notice,
}

/// A request to queue a message.
#[derive(Debug, Clone)]
pub struct ReplyRequest {
    pub purpose: ReplyPurpose,
    pub ticket_id: Option<String>,
    pub trigger_id: Option<String>,
    /// The question an attention reply answers; it must match the ticket's open question.
    pub question: Option<String>,
    pub text: String,
}

/// A queued message.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Reply {
    pub id: String,
    pub status: ReplyStatus,
    /// Whether an earlier request had queued it already.
    pub reused: bool,
}

/// Queue a message for the channel its purpose names.
pub fn reply(ctx: &Ctx, request: &ReplyRequest) -> CoreResult<Reply> {
    match request.purpose {
        ReplyPurpose::Acknowledgement => acknowledge(ctx, request),
        _ => answer(ctx, request),
    }
}

/// Queue the acknowledgement an accept carries where the message that started the ticket was
/// written.
pub fn acknowledge_accepted(
    ctx: &Ctx,
    ticket_id: &str,
    trigger: &crate::model::Trigger,
    text: &str,
) {
    if !trigger.human {
        return;
    }
    ctx.outbox.send(OutboundMessage {
        id: key(&["ack", &trigger.id]),
        channel: trigger.channel.clone(),
        text: text.to_string(),
        kind: ReplyKind::Acknowledgement,
        ticket_id: Some(ticket_id.to_string()),
    });
}

/// Withdraw a ticket's question for a person from the outbox, unless it went out already.
pub fn withdraw_attention(ctx: &Ctx, attention_id: &str) {
    ctx.outbox
        .withdraw(&key(&["attention-reply", attention_id]));
}

fn acknowledge(ctx: &Ctx, request: &ReplyRequest) -> CoreResult<Reply> {
    let ticket_id = request
        .ticket_id
        .as_deref()
        .ok_or_else(|| CoreError::new("unknown_ticket"))?;
    let ticket = ctx.require_ticket(ticket_id)?;
    if !ticket.is_live() {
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
    if !ctx.reaches(&ticket, &trigger, false)? {
        return Err(CoreError::new("not_reached"));
    }
    let id = key(&["ack", &trigger.id]);
    let existing = ctx.outbox.status(&id);
    if existing.is_none() && !trigger.human {
        return Err(CoreError::new("ack_not_person"));
    }
    if existing.is_none() {
        ctx.outbox.send(OutboundMessage {
            id: id.clone(),
            channel: trigger.channel.clone(),
            text: request.text.clone(),
            kind: ReplyKind::Acknowledgement,
            ticket_id: Some(ticket.id.clone()),
        });
    }
    ctx.take_up(&ticket.id, &trigger.id)?;
    Ok(Reply {
        id: id.clone(),
        status: ctx.outbox.status(&id).unwrap_or(ReplyStatus::Pending),
        reused: existing.is_some(),
    })
}

fn answer(ctx: &Ctx, request: &ReplyRequest) -> CoreResult<Reply> {
    let trigger = match &request.trigger_id {
        Some(id) => Some(
            ctx.repo
                .trigger_get(id)?
                .ok_or_else(|| CoreError::new("unknown_trigger"))?,
        ),
        None => None,
    };
    let mut ticket: Option<Ticket> = match &request.ticket_id {
        Some(id) => Some(ctx.require_ticket(id)?),
        None => match &trigger {
            Some(trigger) => ctx
                .repo
                .ticket_list()?
                .into_iter()
                .find(|ticket| ctx.reaches(ticket, trigger, true).unwrap_or(false)),
            None => None,
        },
    };

    if request.purpose == ReplyPurpose::Result {
        let outcome = ticket
            .as_ref()
            .and_then(|ticket| ticket.ended.as_ref().map(|ended| ended.outcome));
        let reported = ticket
            .as_ref()
            .map(|ticket| {
                ticket.is_live()
                    && ticket
                        .latest_assignment()
                        .and_then(|assignment| assignment.report.as_ref())
                        .map(|report| report.state == ReportState::Ready)
                        .unwrap_or(false)
            })
            .unwrap_or(false);
        let ready = matches!(
            outcome,
            Some(TicketOutcome::Merged)
                | Some(TicketOutcome::Completed)
                | Some(TicketOutcome::Dropped)
        ) || reported;
        if ticket.is_none() || !ready {
            return Err(CoreError::new("not_ready"));
        }
    }

    let attention = match request.purpose {
        ReplyPurpose::Attention => ticket.as_ref().and_then(|ticket| ticket.attention.clone()),
        _ => None,
    };
    // An attention reply must match the ticket's currently open question.
    if request.purpose == ReplyPurpose::Attention {
        let Some(attention) = attention.as_ref() else {
            return Err(CoreError::new("not_attention"));
        };
        if Some(&attention.question) != request.question.as_ref() {
            return Err(CoreError::new("not_attention"));
        }
    }
    if request.purpose == ReplyPurpose::Answer {
        let Some(trigger) = trigger.as_ref() else {
            return Err(CoreError::new("not_question"));
        };
        if !trigger.human {
            return Err(CoreError::new("not_question"));
        }
    }

    let id = match &attention {
        Some(attention) => key(&["attention-reply", &attention.id]),
        None => key(&[
            "reply",
            trigger
                .as_ref()
                .map(|trigger| trigger.id.as_str())
                .or(ticket.as_ref().map(|ticket| ticket.id.as_str()))
                .unwrap_or(""),
            &request.text,
        ]),
    };
    let existing = ctx.outbox.status(&id);
    let ready = match (&ticket, &trigger) {
        (Some(ticket), Some(trigger)) => ticket.answers.contains(&trigger.id),
        _ => true,
    };
    if request.purpose == ReplyPurpose::Answer && !ready && existing.is_none() {
        return Err(CoreError::new("no_answer"));
    }
    let asker = attention
        .as_ref()
        .and_then(|attention| attention.trigger_id.as_deref())
        .and_then(|id| ctx.repo.trigger_get(id).ok().flatten());
    let channel = match request.purpose {
        ReplyPurpose::Answer => trigger
            .as_ref()
            .map(|trigger| trigger.channel.clone())
            .ok_or_else(|| CoreError::new("no_channel"))?,
        _ => asker
            .as_ref()
            .map(|asker| asker.channel.clone())
            .or_else(|| trigger.as_ref().map(|trigger| trigger.channel.clone()))
            .or_else(|| ticket.as_ref().and_then(source_channel))
            .ok_or_else(|| CoreError::new("no_channel"))?,
    };
    ctx.outbox.send(OutboundMessage {
        id: id.clone(),
        channel,
        text: request.text.clone(),
        kind: ReplyKind::Reply,
        ticket_id: ticket.as_ref().map(|ticket| ticket.id.clone()),
    });
    if request.purpose == ReplyPurpose::Answer {
        if let (Some(ticket), Some(trigger)) = (ticket.as_mut(), trigger.as_ref()) {
            if ticket.answers.contains(&trigger.id) {
                ticket.answers.retain(|id| id != &trigger.id);
                ctx.repo.ticket_save(ticket)?;
            }
        }
    }
    Ok(Reply {
        id: id.clone(),
        status: ctx.outbox.status(&id).unwrap_or(ReplyStatus::Pending),
        reused: existing.is_some(),
    })
}

/// The conversation a ticket started in: its origin trigger's channel, else its first channel.
fn source_channel(ticket: &Ticket) -> Option<crate::model::Channel> {
    ticket.channels.first().cloned()
}
