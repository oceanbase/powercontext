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

//! Trigger ingestion: deduplication, scope filtering, subscription fan-out and evaluation queuing.
//!
//! The port of `smallnest/superagent`'s `src/core/intake.ts`.

use crate::core::ctx::Ctx;
use crate::core::errors::{CoreError, CoreResult};
use crate::core::ids::key;
use crate::core::model::{thread_key, TicketInput, Trigger, TriggerDisposition};
use crate::core::ports::ScopeResult;

/// Where a trigger went.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReceiveResult {
    Stored,
    Duplicate,
    Filtered,
}

/// Take in a trigger: store it once, fan it out to the tickets that subscribe to its threads, and
/// queue it for evaluation on its primary thread unless a ticket's worker decides it.
pub fn receive(ctx: &Ctx, trigger: Trigger) -> CoreResult<ReceiveResult> {
    if trigger.threads.is_empty() {
        return Err(CoreError::new("no_thread"));
    }
    if ctx.repo.trigger_get(&trigger.id)?.is_some() {
        return Ok(ReceiveResult::Duplicate);
    }
    let filter = ctx.scope.scope(trigger.source.as_str(), &trigger.meta);
    if let ScopeResult::Refused { reason } = filter {
        ctx.repo.trigger_save(&trigger)?;
        ctx.repo.disposition_save(
            &trigger.id,
            &TriggerDisposition {
                filtered: Some(crate::core::reasons::Reason::new(reason)),
                at: ctx.now,
                ..Default::default()
            },
        )?;
        return Ok(ReceiveResult::Filtered);
    }
    ctx.repo.trigger_save(&trigger)?;

    let keys: Vec<String> = trigger.threads.iter().map(thread_key).collect();
    // The tickets that reached the trigger, and whether they reached it only through a thread
    // their executor follows for context.
    let mut reached: Vec<(String, bool)> = Vec::new();
    for reference in &trigger.threads {
        let mut thread = ctx.thread(reference)?;
        if thread.last_at.map(|last| trigger.at > last).unwrap_or(true) {
            thread.last_at = Some(trigger.at);
        }
        for other in &keys {
            if other != &thread.key && !thread.correlated.contains(other) {
                thread.correlated.push(other.clone());
            }
        }
        for ticket_id in thread.subscriptions.clone() {
            let Some(ticket) = ctx.repo.ticket_get(&ticket_id)? else {
                continue;
            };
            // Only a person's message on a thread the ticket owns resumes an ended ticket; a bot
            // or CI does not, and a ticket a person stopped receives nothing at all.
            let followed = thread.context.contains(&ticket_id);
            let resumes = trigger.human
                && ticket
                    .ended
                    .as_ref()
                    .map(|ended| ended.by != crate::core::model::TicketEndBy::Human)
                    .unwrap_or(true)
                && !followed;
            if !ticket.is_live() && !resumes {
                continue;
            }
            let context = followed
                && reached
                    .iter()
                    .find(|(id, _)| id == &ticket_id)
                    .map(|(_, context)| *context)
                    .unwrap_or(true);
            if !reached.iter().any(|(id, _)| id == &ticket_id) {
                reached.push((ticket_id, context));
            }
        }
        ctx.repo.thread_save(&thread)?;
    }

    for (ticket_id, context) in &reached {
        let Some(mut ticket) = ctx.repo.ticket_get(ticket_id)? else {
            continue;
        };
        let input_id = key(&["input", ticket_id, "trigger", &trigger.id]);
        crate::core::tickets::add_input(
            ctx,
            &mut ticket,
            TicketInput::Trigger {
                id: input_id,
                trigger_id: trigger.id.clone(),
                at: ctx.now,
                note: None,
                human: trigger.human,
                context: *context,
                read_at: None,
                delivered_to: None,
                delivered_at: None,
            },
        )?;
    }

    let fanout: Vec<String> = reached.iter().map(|(id, _)| id.clone()).collect();
    let context: Vec<String> = reached
        .iter()
        .filter(|(_, context)| *context)
        .map(|(id, _)| id.clone())
        .collect();
    ctx.repo.disposition_save(
        &trigger.id,
        &TriggerDisposition {
            fanout: fanout.clone(),
            context,
            at: ctx.now,
            ..Default::default()
        },
    )?;

    // A person's message that no ticket decides, and every bot's, goes to the evaluator.
    if ctx.owners(&trigger)?.is_empty() {
        ctx.queue_for_eval(&trigger)?;
    }
    for ticket_id in &fanout {
        crate::core::tickets::wake(ctx, ticket_id)?;
    }
    Ok(ReceiveResult::Stored)
}
