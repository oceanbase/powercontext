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

//! Judgementuations: the thread-level assessments of queued triggers, and the
//! decisions they end with.
//!
use std::collections::HashMap;

use chrono::{DateTime, Duration, Utc};

use crate::kernel::contracts::{GateDecision, ReviewOutcome, ScopeReading, Suggestion};
use crate::kernel::ctx::Ctx;
use crate::kernel::entities::{
    Authority, AuthorityBasis, AuthorityLevel, Conversation, InboundEvent, Judgement, Ruling,
    RulingKind, SenderRef,
};
use crate::kernel::failure::{CoreError, CoreResult};
use crate::kernel::keys::key;
use crate::kernel::rationale::{said, Rationale};

/// How many times in a row an expired judgement queues its triggers again
/// before it is recorded as unavailable.
const REQUEUES: u32 = 2;

/// An outcome for the judgement that holds a trigger.
#[derive(Debug, Clone)]
pub struct ReviewResult {
    /// The judgement the outcome was judged for; a later judgement refuses it.
    pub judgement_id: Option<String>,
    pub kind: ReviewOutcome,
}

/// Start one judgement of the triggers queued on a thread.
pub fn start(ctx: &Ctx, thread_key: &str) -> CoreResult<()> {
    let Some(mut thread) = ctx.repo.thread_get(thread_key)? else {
        return Ok(());
    };
    let at = ctx.now;
    let policy_version = ctx.policy.version();

    // A person's follow-up a work_item still decides is that work_item's: one an
    // earlier version queued leaves the queue without a decision.
    let mut followups: Vec<String> = Vec::new();
    for id in &thread.pending {
        let Some(trigger) = ctx.repo.trigger_get(id)? else {
            continue;
        };
        if !ctx.owners(&trigger)?.is_empty() {
            followups.push(id.clone());
        }
    }
    if !followups.is_empty() {
        thread.pending.retain(|id| !followups.contains(id));
        thread.pending_since = None;
        ctx.repo.thread_save(&thread)?;
        if thread.pending.is_empty() {
            return Ok(());
        }
    }

    // Triggers that already originated a work_item cannot lend authority to a
    // new judgement or spawn a duplicate work_item.
    let accepted = accepted(ctx, &thread.key)?;
    let started: Vec<String> = thread
        .pending
        .iter()
        .filter(|id| accepted.contains_key(*id))
        .cloned()
        .collect();
    if !started.is_empty() {
        let mut rationale: Vec<Rationale> = Vec::new();
        for id in &started {
            let work_item = accepted
                .get(id)
                .and_then(|item| item.work_item_id.clone())
                .unwrap_or_default();
            rationale.push(
                Rationale::new("started_work_item")
                    .with("work_item", work_item)
                    .for_trigger(id.clone()),
            );
        }
        ignore(ctx, &mut thread, &started, rationale, &policy_version, at)?;
    }

    let triggers: Vec<InboundEvent> = thread
        .pending
        .iter()
        .filter_map(|id| ctx.repo.trigger_get(id).ok().flatten())
        .collect();
    let work_items = ctx.work_items_on_thread(&thread)?;
    let mut rationale: Vec<Rationale> = Vec::new();
    let mut strongest: Option<(InboundEvent, AuthorityLevel, AuthorityBasis)> = None;
    for trigger in &triggers {
        let received = ctx.scope.scope(trigger.source.as_str(), &trigger.meta);
        let gate = ctx
            .policy
            .gate(trigger, &thread, &work_items, Some(received));
        match gate {
            GateDecision::Refused { reason } => {
                rationale.push(Rationale::new(reason).for_trigger(trigger.id.clone()));
            }
            GateDecision::Admissible { strength, basis } => {
                let later = match strongest.as_ref() {
                    Some((current, current_strength, _)) => {
                        strength == *current_strength && trigger.at >= current.at
                    }
                    None => false,
                };
                let weaker = match strongest.as_ref() {
                    Some((_, current_strength, _)) => {
                        current_strength.stronger(strength) != *current_strength
                    }
                    None => true,
                };
                if weaker || later {
                    strongest = Some((trigger.clone(), strength, basis));
                }
            }
        }
    }

    let Some((primary, strength, basis)) = strongest else {
        if !thread.pending.is_empty() {
            let rationale = if rationale.is_empty() {
                vec![Rationale::new("no_admissible")]
            } else {
                rationale
            };
            let pending = thread.pending.clone();
            ignore(ctx, &mut thread, &pending, rationale, &policy_version, at)?;
        }
        return Ok(());
    };

    let judgement_id = key(&["judgement", &thread.key, &policy_version, &at.to_rfc3339()]);
    let timeout = timeout_of(ctx);
    let deadline = at + timeout;
    let actor = SenderRef::new(primary.source.as_str(), &primary.actor);
    thread.judging = Some(Judgement {
        id: judgement_id.clone(),
        thread_key: thread.key.clone(),
        trigger_ids: thread.pending.clone(),
        primary: Some(primary.id.clone()),
        strength,
        actor,
        basis,
        policy_version,
        started_at: at,
        delivered: None,
        deadline,
        paused_at: None,
    });
    thread.pending.clear();
    thread.pending_since = None;
    ctx.repo.thread_save(&thread)?;
    for trigger in &triggers {
        let mut disposition = ctx.repo.disposition_get(&trigger.id)?.unwrap_or_default();
        disposition.at = at;
        disposition.judgement_id = Some(judgement_id.clone());
        ctx.repo.disposition_save(&trigger.id, &disposition)?;
    }
    let candidate = candidate_of(ctx, &thread)?;
    ctx.reviewer.request(&candidate);
    Ok(())
}

/// Expire a thread's judgement past its deadline, unless processing is paused.
pub fn due(ctx: &Ctx, thread: &Conversation) -> CoreResult<()> {
    let Some(judgement) = thread.judging.as_ref() else {
        return Ok(());
    };
    if ctx.policy.paused() {
        if judgement.paused_at.is_none() {
            let mut thread = thread.clone();
            if let Some(current) = thread.judging.as_mut() {
                current.paused_at = Some(ctx.now);
            }
            ctx.repo.thread_save(&thread)?;
        }
        return Ok(());
    }
    let mut thread = thread.clone();
    let paused_at = thread.judging.as_ref().and_then(|item| item.paused_at);
    if let Some(paused_at) = paused_at {
        if let Some(current) = thread.judging.as_mut() {
            let shift = ctx.now - paused_at;
            current.deadline += shift;
            current.paused_at = None;
        }
        ctx.repo.thread_save(&thread)?;
        return Ok(());
    }
    let deadline = thread.judging.as_ref().map(|item| item.deadline).unwrap();
    // The deadline starts when the judgement starts and moves forward when its candidate reaches
    // the reviewer. It must not depend on `delivered`: a process that stopped between starting the
    // judgement and handing it over used to hold the thread for ever.
    if ctx.now < deadline {
        return Ok(());
    }
    expire(ctx, &mut thread)
}

/// An judgement's candidate reached the reviewer's session: its deadline
/// counts from now.
pub fn delivered(ctx: &Ctx, judgement_id: &str) -> CoreResult<()> {
    for mut thread in ctx.repo.thread_list()? {
        let Some(judgement) = thread.judging.as_ref() else {
            continue;
        };
        if judgement.id != judgement_id || judgement.delivered.is_some() {
            continue;
        }
        let timeout = timeout_of(ctx);
        if let Some(current) = thread.judging.as_mut() {
            current.delivered = Some(ctx.now);
            current.deadline = ctx.now + timeout;
        }
        ctx.repo.thread_save(&thread)?;
        return Ok(());
    }
    Ok(())
}

/// Queue an expired judgement's triggers again, up to `REQUEUES` times.
fn expire(ctx: &Ctx, thread: &mut Conversation) -> CoreResult<()> {
    let expired = thread.expired.unwrap_or(0) + 1;
    let Some(judgement) = thread.judging.clone() else {
        return Ok(());
    };
    if expired > REQUEUES {
        let outcome = Finished {
            kind: RulingKind::Unavailable,
            reason: vec![Rationale::new("timeout")],
            audit: None,
            work_item_id: None,
            authority: None,
        };
        finish(ctx, thread, &judgement, &outcome)?;
        return Ok(());
    }
    thread.judging = None;
    thread.expired = Some(expired);
    let mut pending = judgement.trigger_ids.clone();
    for id in &thread.pending {
        if !pending.contains(id) {
            pending.push(id.clone());
        }
    }
    thread.pending = pending;
    thread.pending_since = thread.pending_since.or(Some(ctx.now));
    ctx.repo.thread_save(thread)?;
    ctx.reviewer.release(&judgement.id);
    Ok(())
}

/// Decide a trigger: the judgement that holds it, or a direct judgement of
/// it alone.
pub fn decide(ctx: &Ctx, trigger_id: &str, outcome: ReviewResult) -> CoreResult<Ruling> {
    let trigger = ctx
        .repo
        .trigger_get(trigger_id)?
        .ok_or_else(|| CoreError::new("unknown_trigger"))?;
    let held = holding(ctx, trigger_id)?;
    if let Some(judgement_id) = outcome.judgement_id.as_ref() {
        let current = held.as_ref().and_then(|thread| {
            thread
                .judging
                .as_ref()
                .map(|judgement| judgement.id.clone())
        });
        if current.as_deref() != Some(judgement_id.as_str()) {
            let error =
                CoreError::new("judgement_finished").with("judgement", judgement_id.clone());
            return Err(error);
        }
    }
    // A replayed trigger that already created a work_item must not spawn a second.
    if matches!(outcome.kind, ReviewOutcome::Accept { .. }) {
        let key = thread_key_of(&trigger);
        let earlier = accepted(ctx, &key)?.get(trigger_id).cloned();
        if let Some(earlier) = earlier {
            return Ok(earlier);
        }
    }
    // A follow-up that reached a work_item is its worker's to judge: the main
    // session may only stop the work on it.
    if !matches!(outcome.kind, ReviewOutcome::Stop { .. }) {
        ctx.left_to_workers(&trigger)?;
    }
    let thread = match held {
        Some(thread) => thread,
        None => {
            let reference = trigger
                .threads
                .first()
                .cloned()
                .ok_or_else(|| CoreError::new("no_thread"))?;
            ctx.thread(&reference)?
        }
    };
    let judgement = match thread.judging.clone() {
        Some(judgement) => judgement,
        None => direct_judgement(ctx, &thread, &trigger, &outcome.kind)?,
    };
    // An inferred candidate is accepted only on enabled rules it matched.
    if let ReviewOutcome::Accept { rules, scope, .. } = &outcome.kind {
        let allowed = ctx.policy.admits_inferred(rules, scope);
        if judgement.strength != AuthorityLevel::Explicit && !allowed {
            // A refusal is a decision too: finish the judgement so the thread is not held by a
            // question that will never be answered.
            let refusal = ReviewOutcome::Unavailable {
                reason: "not_explicit".to_string(),
                audit: None,
            };
            decide_judgement(ctx, &thread, &judgement, refusal)?;
            return Err(CoreError::new("not_explicit"));
        }
    }
    decide_judgement(ctx, &thread, &judgement, outcome.kind)
}

/// Queue a stored trigger for a fresh judgement.
pub fn rejudge(ctx: &Ctx, trigger_id: &str) -> CoreResult<bool> {
    let trigger = ctx
        .repo
        .trigger_get(trigger_id)?
        .ok_or_else(|| CoreError::new("unknown_trigger"))?;
    if holding(ctx, trigger_id)?.is_some() {
        return Ok(false);
    }
    if !ctx.queue_for_judgement(&trigger)? {
        return Ok(false);
    }
    let mut disposition = ctx.repo.disposition_get(trigger_id)?.unwrap_or_default();
    disposition.requeued = true;
    ctx.repo.disposition_save(trigger_id, &disposition)?;
    Ok(true)
}

/// Record that a work_item's operator hands a trigger back as beyond the work_item.
pub fn handback(ctx: &Ctx, work_item_id: &str, trigger_id: &str, reason: &str) -> CoreResult<bool> {
    let work_item = ctx.require_work_item(work_item_id)?;
    let reached = work_item
        .inputs
        .iter()
        .any(|input| trigger_id_of(input) == Some(trigger_id));
    if !reached {
        return Err(CoreError::new("not_reached"));
    }
    let already = ctx
        .repo
        .disposition_get(trigger_id)?
        .map(|disposition| {
            disposition
                .handbacks
                .iter()
                .any(|handback| handback.work_item_id == work_item_id)
        })
        .unwrap_or(false);
    if already {
        return Err(CoreError::new("handed_back"));
    }
    let trigger = ctx
        .repo
        .trigger_get(trigger_id)?
        .ok_or_else(|| CoreError::new("unknown_trigger"))?;
    ctx.hand_back(work_item_id, &trigger, reason)
}

/// Mark an unavailable decision dismissed so the overview lists it no more.
pub fn dismiss(ctx: &Ctx, decision_id: &str) -> CoreResult<Ruling> {
    let mut decision = ctx
        .repo
        .decision_get(decision_id)?
        .ok_or_else(|| CoreError::new("unknown_problem"))?;
    if decision.kind != RulingKind::Unavailable {
        return Err(CoreError::new("unknown_problem"));
    }
    decision.dismissed = true;
    ctx.repo.decision_save(&decision)?;
    Ok(decision)
}

/// Take a trigger out of its thread's queue because it was routed by hand.
pub fn withdraw(ctx: &Ctx, trigger: &InboundEvent) -> CoreResult<()> {
    let key = thread_key_of(trigger);
    let Some(mut thread) = ctx.repo.thread_get(&key)? else {
        return Ok(());
    };
    if !thread.pending.contains(&trigger.id) {
        return Ok(());
    }
    thread.pending.retain(|id| id != &trigger.id);
    thread.pending_since = None;
    ctx.repo.thread_save(&thread)
}

/// End the judgement that holds a trigger routed to a work_item.
pub fn routed(ctx: &Ctx, trigger_id: &str, work_item_id: &str) -> CoreResult<()> {
    let Some(thread) = holding(ctx, trigger_id)? else {
        return Ok(());
    };
    let Some(judgement) = thread.judging.clone() else {
        return Ok(());
    };
    let reason = Rationale::new("routed").with("work_item", work_item_id);
    let outcome = Finished {
        kind: RulingKind::Ignore,
        reason: vec![reason.clone()],
        audit: None,
        work_item_id: None,
        authority: None,
    };
    if judgement.trigger_ids.len() == 1 {
        let mut owned = thread.clone();
        finish(ctx, &mut owned, &judgement, &outcome)?;
    } else {
        let without = Some(vec![trigger_id.to_string()]);
        reassess(ctx, &thread, reason, without)?;
    }
    Ok(())
}

/// End a thread's judgement as unavailable and queue its triggers again.
fn reassess(
    ctx: &Ctx,
    thread: &Conversation,
    reason: Rationale,
    without: Option<Vec<String>>,
) -> CoreResult<Ruling> {
    let Some(judgement) = thread.judging.clone() else {
        return Err(CoreError::new("unknown_problem"));
    };
    let ids: Vec<String> = judgement
        .trigger_ids
        .iter()
        .filter(|id| match &without {
            Some(list) => !list.contains(*id),
            None => true,
        })
        .cloned()
        .collect();
    let outcome = Finished {
        kind: RulingKind::Unavailable,
        reason: vec![reason],
        audit: None,
        work_item_id: None,
        authority: None,
    };
    let mut owned = thread.clone();
    let decision = finish(ctx, &mut owned, &judgement, &outcome)?;
    let mut current = ctx
        .repo
        .thread_get(&thread.key)?
        .unwrap_or_else(|| thread.clone());
    let mut pending = ids.clone();
    for id in &current.pending {
        if !pending.contains(id) {
            pending.push(id.clone());
        }
    }
    current.pending = pending;
    current.pending_since = current.pending_since.or(Some(ctx.now));
    ctx.repo.thread_save(&current)?;
    Ok(decision)
}

/// The thread whose judgement holds a trigger.
fn holding(ctx: &Ctx, trigger_id: &str) -> CoreResult<Option<Conversation>> {
    let Some(trigger) = ctx.repo.trigger_get(trigger_id)? else {
        return Ok(None);
    };
    let key = thread_key_of(&trigger);
    let Some(thread) = ctx.repo.thread_get(&key)? else {
        return Ok(None);
    };
    let held = thread
        .judging
        .as_ref()
        .map(|judgement| judgement.trigger_ids.contains(&trigger_id.to_string()))
        .unwrap_or(false);
    Ok(if held { Some(thread) } else { None })
}

/// The candidate of the judgement that holds a trigger.
pub fn candidate(ctx: &Ctx, trigger_id: &str) -> CoreResult<Option<Suggestion>> {
    let Some(thread) = holding(ctx, trigger_id)? else {
        return Ok(None);
    };
    Ok(Some(candidate_of(ctx, &thread)?))
}

fn candidate_of(ctx: &Ctx, thread: &Conversation) -> CoreResult<Suggestion> {
    let Some(judgement) = thread.judging.as_ref() else {
        return Err(CoreError::new("unknown_problem"));
    };
    let mut triggers = Vec::new();
    for id in &judgement.trigger_ids {
        if let Some(trigger) = ctx.repo.trigger_get(id)? {
            triggers.push(trigger);
        }
    }
    Ok(Suggestion {
        judgement_id: judgement.id.clone(),
        thread: thread.clone(),
        triggers,
        strength: judgement.strength,
        policy_version: judgement.policy_version.clone(),
        work_items: ctx.work_items_on_thread(thread)?,
    })
}

/// Record that the queued triggers of a thread start no judgement.
fn ignore(
    ctx: &Ctx,
    thread: &mut Conversation,
    ids: &[String],
    reason: Vec<Rationale>,
    policy_version: &str,
    at: DateTime<Utc>,
) -> CoreResult<()> {
    let judgement = Judgement {
        id: key(&[
            "judgement",
            &thread.key,
            "ignored",
            policy_version,
            &at.to_rfc3339(),
        ]),
        thread_key: thread.key.clone(),
        trigger_ids: ids.to_vec(),
        primary: None,
        strength: AuthorityLevel::Inferred,
        actor: SenderRef::new(thread.reference.source.clone(), ""),
        basis: AuthorityBasis::Continuation {
            authority: None,
            rules: Vec::new(),
        },
        policy_version: policy_version.to_string(),
        started_at: at,
        delivered: None,
        deadline: at,
        paused_at: None,
    };
    let outcome = Finished {
        kind: RulingKind::Ignore,
        reason,
        audit: None,
        work_item_id: None,
        authority: None,
    };
    record(ctx, thread, &judgement, &outcome)?;
    thread.pending.retain(|id| !ids.contains(id));
    thread.pending_since = None;
    thread.expired = None;
    ctx.repo.thread_save(thread)
}

/// The accept decisions of the triggers whose primary thread is `thread_key`.
fn accepted(ctx: &Ctx, thread_key: &str) -> CoreResult<HashMap<String, Ruling>> {
    let mut accepted: HashMap<String, Ruling> = HashMap::new();
    for decision in ctx.repo.decision_by_thread(thread_key)? {
        if decision.kind != RulingKind::Accept {
            continue;
        }
        let Some(work_item_id) = decision.work_item_id.clone() else {
            continue;
        };
        for id in &decision.trigger_ids {
            accepted.entry(id.clone()).or_insert_with(|| Ruling {
                work_item_id: Some(work_item_id.clone()),
                ..decision.clone()
            });
        }
    }
    Ok(accepted)
}

/// A gate-only judgement of one trigger.
fn direct_judgement(
    ctx: &Ctx,
    thread: &Conversation,
    trigger: &InboundEvent,
    outcome: &ReviewOutcome,
) -> CoreResult<Judgement> {
    let received: ScopeReading = ctx.scope.scope(trigger.source.as_str(), &trigger.meta);
    let work_items = ctx.work_items_on_thread(thread)?;
    let gate = ctx
        .policy
        .gate(trigger, thread, &work_items, Some(received));
    let (strength, basis) = match gate {
        GateDecision::Refused { reason } => {
            let error = CoreError::new("not_admissible").with("reason", reason);
            return Err(error);
        }
        GateDecision::Admissible { strength, basis } => (strength, basis),
    };
    let at = ctx.now;
    let mut owned = thread.clone();
    if owned.pending.contains(&trigger.id) {
        owned.pending.retain(|id| id != &trigger.id);
        owned.pending_since = None;
        ctx.repo.thread_save(&owned)?;
    }
    let kind = match outcome {
        ReviewOutcome::Stop { work_item_id, .. } => {
            format!("stop:{work_item_id}")
        }
        ReviewOutcome::Accept { .. } => "accept".to_string(),
        ReviewOutcome::Ignore { .. } => "ignore".to_string(),
        ReviewOutcome::Unavailable { .. } => "unavailable".to_string(),
    };
    Ok(Judgement {
        id: key(&[
            "judgement",
            &thread.key,
            "direct",
            &trigger.id,
            &kind,
            &at.to_rfc3339(),
        ]),
        thread_key: thread.key.clone(),
        trigger_ids: vec![trigger.id.clone()],
        primary: Some(trigger.id.clone()),
        strength,
        actor: SenderRef::new(trigger.source.as_str(), &trigger.actor),
        basis,
        policy_version: ctx.policy.version(),
        started_at: at,
        delivered: None,
        deadline: at,
        paused_at: None,
    })
}

/// Apply an outcome to an judgement.
fn decide_judgement(
    ctx: &Ctx,
    thread: &Conversation,
    judgement: &Judgement,
    outcome: ReviewOutcome,
) -> CoreResult<Ruling> {
    // Requeue if the policy changed without a live policy-change call.
    if ctx.policy.version() != judgement.policy_version {
        let owns = thread
            .judging
            .as_ref()
            .map(|current| current.id == judgement.id)
            .unwrap_or(false);
        if owns {
            return reassess(ctx, thread, Rationale::new("policy_changed"), None);
        }
        let outcome = Finished {
            kind: RulingKind::Unavailable,
            reason: vec![Rationale::new("policy_changed")],
            audit: None,
            work_item_id: None,
            authority: None,
        };
        let mut owned = thread.clone();
        return finish(ctx, &mut owned, judgement, &outcome);
    }
    match outcome {
        ReviewOutcome::Ignore { reason, audit } => {
            let outcome = Finished {
                kind: RulingKind::Ignore,
                reason: vec![said(reason)],
                audit,
                work_item_id: None,
                authority: None,
            };
            let mut owned = thread.clone();
            finish(ctx, &mut owned, judgement, &outcome)
        }
        ReviewOutcome::Unavailable { reason, audit } => {
            let outcome = Finished {
                kind: RulingKind::Unavailable,
                reason: vec![said(reason)],
                audit,
                work_item_id: None,
                authority: None,
            };
            let mut owned = thread.clone();
            finish(ctx, &mut owned, judgement, &outcome)
        }
        ReviewOutcome::Stop {
            work_item_id,
            reason,
            audit,
        } => {
            let found = ctx.repo.work_item_get(&work_item_id)?;
            let work_item = match found {
                Some(work_item) if work_item.is_live() => work_item,
                _ => {
                    let outcome = Finished {
                        kind: RulingKind::Ignore,
                        reason: vec![Rationale::new("stop_unknown")],
                        audit,
                        work_item_id: None,
                        authority: None,
                    };
                    let mut owned = thread.clone();
                    return finish(ctx, &mut owned, judgement, &outcome);
                }
            };
            if judgement.strength != AuthorityLevel::Explicit {
                let outcome = Finished {
                    kind: RulingKind::Ignore,
                    reason: vec![Rationale::new("stop_not_explicit")],
                    audit,
                    work_item_id: None,
                    authority: None,
                };
                let mut owned = thread.clone();
                return finish(ctx, &mut owned, judgement, &outcome);
            }
            let outcome = Finished {
                kind: RulingKind::Stop,
                reason: vec![said(reason.clone())],
                audit,
                work_item_id: Some(work_item.id.clone()),
                authority: None,
            };
            let mut owned = thread.clone();
            let decision = finish(ctx, &mut owned, judgement, &outcome)?;
            crate::kernel::workitems::end(
                ctx,
                &work_item.id,
                crate::kernel::entities::WorkItemEndBy::Human,
                crate::kernel::entities::WorkItemOutcome::Stopped,
                ctx.now,
                Some(&reason),
            )?;
            Ok(decision)
        }
        ReviewOutcome::Accept {
            title,
            scope,
            reason,
            acknowledgement,
            rules,
            audit,
            verdict,
            case_id,
        } => {
            let basis = with_rules(&judgement.basis, &rules);
            let authority = Authority {
                strength: judgement.strength,
                policy_version: judgement.policy_version.clone(),
                basis,
                actor: judgement.actor.clone(),
                scope,
            };
            let work_item_id = key(&["work_item", &judgement.id]);
            let outcome = Finished {
                kind: RulingKind::Accept,
                reason: vec![said(&reason)],
                audit,
                work_item_id: Some(work_item_id.clone()),
                authority: Some(authority.clone()),
            };
            let mut owned = thread.clone();
            let decision = finish(ctx, &mut owned, judgement, &outcome)?;
            let accept = ReviewOutcome::Accept {
                title,
                scope: authority.scope.clone(),
                reason,
                acknowledgement,
                rules,
                audit: None,
                verdict,
                case_id,
            };
            crate::kernel::workitems::create(
                ctx,
                &work_item_id,
                &decision.id,
                authority,
                &judgement.trigger_ids,
                judgement.primary.as_deref(),
                &accept,
            )?;
            Ok(decision)
        }
    }
}

/// The basis with the matched rules attached.
fn with_rules(basis: &AuthorityBasis, rules: &[String]) -> AuthorityBasis {
    let mut basis = basis.clone();
    match &mut basis {
        AuthorityBasis::Addressed { rules: slot, .. } => *slot = rules.to_vec(),
        AuthorityBasis::Continuation { rules: slot, .. } => *slot = rules.to_vec(),
        AuthorityBasis::Contact { rules: slot, .. } => *slot = rules.to_vec(),
    }
    basis
}

/// What an judgement ends with.
struct Finished {
    kind: RulingKind,
    reason: Vec<Rationale>,
    audit: Option<serde_json::Value>,
    work_item_id: Option<String>,
    authority: Option<Authority>,
}

/// Record an judgement's decision; the thread's own judgement ends with it.
fn finish(
    ctx: &Ctx,
    thread: &mut Conversation,
    judgement: &Judgement,
    outcome: &Finished,
) -> CoreResult<Ruling> {
    let decision = record(ctx, thread, judgement, outcome)?;
    // A direct judgement does not clear the thread's own judgement.
    let owns = thread
        .judging
        .as_ref()
        .map(|current| current.id == judgement.id)
        .unwrap_or(false);
    if !owns {
        return Ok(decision);
    }
    thread.judging = None;
    thread.expired = None;
    ctx.repo.thread_save(thread)?;
    ctx.reviewer.release(&judgement.id);
    Ok(decision)
}

/// Record a decision and its dispositions.
fn record(
    ctx: &Ctx,
    thread: &Conversation,
    judgement: &Judgement,
    outcome: &Finished,
) -> CoreResult<Ruling> {
    let decision = Ruling {
        id: key(&["decision", &judgement.id]),
        judgement_id: judgement.id.clone(),
        thread_key: thread.key.clone(),
        trigger_ids: judgement.trigger_ids.clone(),
        policy_version: judgement.policy_version.clone(),
        at: ctx.now,
        kind: outcome.kind,
        reason: outcome.reason.clone(),
        strength: judgement.strength,
        work_item_id: outcome.work_item_id.clone(),
        authority: outcome.authority.clone(),
        audit: outcome.audit.clone(),
        dismissed: false,
    };
    ctx.repo.decision_save(&decision)?;
    for id in &judgement.trigger_ids {
        let mut disposition = ctx.repo.disposition_get(id)?.unwrap_or_default();
        disposition.at = ctx.now;
        disposition.judgement_id = Some(judgement.id.clone());
        disposition.decision_id = Some(decision.id.clone());
        ctx.repo.disposition_save(id, &disposition)?;
    }
    Ok(decision)
}

/// How long an reviewer may take.
fn timeout_of(ctx: &Ctx) -> Duration {
    Duration::from_std(ctx.policy.judgement_timeout()).unwrap_or_else(|_| Duration::minutes(2))
}

/// The primary thread key of a trigger.
fn thread_key_of(trigger: &InboundEvent) -> String {
    trigger
        .threads
        .first()
        .map(crate::kernel::entities::thread_key)
        .unwrap_or_default()
}

/// The trigger a work_item input carries, if it carries one.
fn trigger_id_of(input: &crate::kernel::entities::WorkItemInput) -> Option<&str> {
    input.trigger_id()
}
