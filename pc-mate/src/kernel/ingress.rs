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

//! InboundEvent ingestion: deduplication, scope filtering, subscription fan-out and judgement queuing.
//!
use crate::kernel::contracts::ScopeReading;
use crate::kernel::ctx::Ctx;
use crate::kernel::entities::{thread_key, InboundDisposition, InboundEvent, WorkItemInput};
use crate::kernel::failure::{CoreError, CoreResult};
use crate::kernel::keys::key;

/// Where a trigger went.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReceiveResult {
    Stored,
    Duplicate,
    Filtered,
}

/// Take in a trigger: store it once, fan it out to the work_items that subscribe to its threads, and
/// queue it for judgement on its primary thread unless a work_item's worker decides it.
pub fn receive(ctx: &Ctx, trigger: InboundEvent) -> CoreResult<ReceiveResult> {
    if trigger.threads.is_empty() {
        return Err(CoreError::new("no_thread"));
    }
    if ctx.repo.trigger_get(&trigger.id)?.is_some() {
        return Ok(ReceiveResult::Duplicate);
    }
    let filter = ctx.scope.scope(trigger.source.as_str(), &trigger.meta);
    if let ScopeReading::Refused { reason } = filter {
        ctx.repo.trigger_save(&trigger)?;
        ctx.repo.disposition_save(
            &trigger.id,
            &InboundDisposition {
                filtered: Some(crate::kernel::rationale::Rationale::new(reason)),
                at: ctx.now,
                ..Default::default()
            },
        )?;
        return Ok(ReceiveResult::Filtered);
    }
    ctx.repo.trigger_save(&trigger)?;

    let keys: Vec<String> = trigger.threads.iter().map(thread_key).collect();
    // The work_items that reached the trigger, and whether they reached it only through a thread
    // their operator follows for context.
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
        for work_item_id in thread.subscriptions.clone() {
            let Some(work_item) = ctx.repo.work_item_get(&work_item_id)? else {
                continue;
            };
            // Only a person's message on a thread the work_item owns resumes an ended work_item; a bot
            // or CI does not, and a work_item a person stopped receives nothing at all. A finished
            // work_item is not resumed either: its next message belongs to a new assessment, so a
            // word of thanks does not produce another answer.
            let followed = thread.context.contains(&work_item_id);
            let resumes = trigger.human
                && work_item
                    .ended
                    .as_ref()
                    .map(|ended| ended.by != crate::kernel::entities::WorkItemEndBy::Human)
                    .unwrap_or(true)
                && work_item.awaits_answer()
                && !followed;
            if !work_item.is_live() && !resumes {
                continue;
            }
            let context = followed
                && reached
                    .iter()
                    .find(|(id, _)| id == &work_item_id)
                    .map(|(_, context)| *context)
                    .unwrap_or(true);
            if !reached.iter().any(|(id, _)| id == &work_item_id) {
                reached.push((work_item_id, context));
            }
        }
        ctx.repo.thread_save(&thread)?;
    }

    for (work_item_id, context) in &reached {
        let Some(mut work_item) = ctx.repo.work_item_get(work_item_id)? else {
            continue;
        };
        let input_id = key(&["input", work_item_id, "trigger", &trigger.id]);
        crate::kernel::workitems::add_input(
            ctx,
            &mut work_item,
            WorkItemInput::InboundEvent {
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
        &InboundDisposition {
            fanout: fanout.clone(),
            context,
            at: ctx.now,
            ..Default::default()
        },
    )?;

    // A person's message that no work_item decides, and every bot's, goes to the reviewer.
    if ctx.owners(&trigger)?.is_empty() {
        ctx.queue_for_judgement(&trigger)?;
    }
    for work_item_id in &fanout {
        crate::kernel::workitems::wake(ctx, work_item_id)?;
    }
    Ok(ReceiveResult::Stored)
}
