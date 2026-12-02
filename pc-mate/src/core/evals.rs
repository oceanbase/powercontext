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

//! Evaluations: the thread-level assessments of queued triggers, and the
//! decisions they end with.
//!
//! The port of `smallnest/superagent`'s `src/core/evals.ts`.

use std::collections::HashMap;

use chrono::{DateTime, Duration, Utc};

use crate::core::ctx::Ctx;
use crate::core::errors::{CoreError, CoreResult};
use crate::core::ids::key;
use crate::core::model::{
    ActorRef, Decision, DecisionKind, Evaluation, Mandate, MandateBasis, Strength, Thread, Trigger,
};
use crate::core::ports::{AssessmentOutcome, Candidate, GateResult, ScopeResult};
use crate::core::reasons::{said, Reason};

/// How many times in a row an expired evaluation queues its triggers again
/// before it is recorded as unavailable.
const REQUEUES: u32 = 2;

/// An outcome for the evaluation that holds a trigger.
#[derive(Debug, Clone)]
pub struct Outcome {
    /// The evaluation the outcome was judged for; a later evaluation refuses it.
    pub eval_id: Option<String>,
    pub kind: AssessmentOutcome,
}

/// Start one evaluation of the triggers queued on a thread.
pub fn start(ctx: &Ctx, thread_key: &str) -> CoreResult<()> {
    let Some(mut thread) = ctx.repo.thread_get(thread_key)? else {
        return Ok(());
    };
    let at = ctx.now;
    let policy_version = ctx.policy.version();

    // A person's follow-up a ticket still decides is that ticket's: one an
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

    // Triggers that already originated a ticket cannot lend authority to a
    // new evaluation or spawn a duplicate ticket.
    let accepted = accepted(ctx, &thread.key)?;
    let started: Vec<String> = thread
        .pending
        .iter()
        .filter(|id| accepted.contains_key(*id))
        .cloned()
        .collect();
    if !started.is_empty() {
        let mut reasons: Vec<Reason> = Vec::new();
        for id in &started {
            let ticket = accepted
                .get(id)
                .and_then(|item| item.ticket_id.clone())
                .unwrap_or_default();
            reasons.push(
                Reason::new("started_ticket")
                    .with("ticket", ticket)
                    .for_trigger(id.clone()),
            );
        }
        ignore(ctx, &mut thread, &started, reasons, &policy_version, at)?;
    }

    let triggers: Vec<Trigger> = thread
        .pending
        .iter()
        .filter_map(|id| ctx.repo.trigger_get(id).ok().flatten())
        .collect();
    let tickets = ctx.tickets_on_thread(&thread)?;
    let mut reasons: Vec<Reason> = Vec::new();
    let mut strongest: Option<(Trigger, Strength, MandateBasis)> = None;
    for trigger in &triggers {
        let received = ctx.scope.scope(trigger.source.as_str(), &trigger.meta);
        let gate = ctx.policy.gate(trigger, &thread, &tickets, Some(received));
        match gate {
            GateResult::Refused { reason } => {
                reasons.push(Reason::new(reason).for_trigger(trigger.id.clone()));
            }
            GateResult::Admissible { strength, basis } => {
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
            let reasons = if reasons.is_empty() {
                vec![Reason::new("no_admissible")]
            } else {
                reasons
            };
            let pending = thread.pending.clone();
            ignore(ctx, &mut thread, &pending, reasons, &policy_version, at)?;
        }
        return Ok(());
    };

    let eval_id = key(&["eval", &thread.key, &policy_version, &at.to_rfc3339()]);
    let timeout = timeout_of(ctx);
    let deadline = at + timeout;
    let actor = ActorRef::new(primary.source.as_str(), &primary.actor);
    thread.evaluating = Some(Evaluation {
        id: eval_id.clone(),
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
        disposition.eval_id = Some(eval_id.clone());
        ctx.repo.disposition_save(&trigger.id, &disposition)?;
    }
    let candidate = candidate_of(ctx, &thread)?;
    ctx.assessor.request(&candidate);
    Ok(())
}

/// Expire a thread's evaluation past its deadline, unless processing is paused.
pub fn due(ctx: &Ctx, thread: &Thread) -> CoreResult<()> {
    let Some(evaluation) = thread.evaluating.as_ref() else {
        return Ok(());
    };
    if ctx.policy.paused() {
        if evaluation.paused_at.is_none() {
            let mut thread = thread.clone();
            if let Some(current) = thread.evaluating.as_mut() {
                current.paused_at = Some(ctx.now);
            }
            ctx.repo.thread_save(&thread)?;
        }
        return Ok(());
    }
    let mut thread = thread.clone();
    let paused_at = thread.evaluating.as_ref().and_then(|item| item.paused_at);
    if let Some(paused_at) = paused_at {
        if let Some(current) = thread.evaluating.as_mut() {
            let shift = ctx.now - paused_at;
            current.deadline += shift;
            current.paused_at = None;
        }
        ctx.repo.thread_save(&thread)?;
        return Ok(());
    }
    let delivered = thread.evaluating.as_ref().and_then(|item| item.delivered);
    let Some(delivered) = delivered else {
        return Ok(());
    };
    let deadline = thread
        .evaluating
        .as_ref()
        .map(|item| item.deadline)
        .unwrap();
    if delivered > deadline {
        return Ok(());
    }
    expire(ctx, &mut thread)
}

/// An evaluation's candidate reached the assessor's session: its deadline
/// counts from now.
pub fn delivered(ctx: &Ctx, eval_id: &str) -> CoreResult<()> {
    for mut thread in ctx.repo.thread_list()? {
        let Some(evaluation) = thread.evaluating.as_ref() else {
            continue;
        };
        if evaluation.id != eval_id || evaluation.delivered.is_some() {
            continue;
        }
        let timeout = timeout_of(ctx);
        if let Some(current) = thread.evaluating.as_mut() {
            current.delivered = Some(ctx.now);
            current.deadline = ctx.now + timeout;
        }
        ctx.repo.thread_save(&thread)?;
        return Ok(());
    }
    Ok(())
}

/// Queue an expired evaluation's triggers again, up to `REQUEUES` times.
fn expire(ctx: &Ctx, thread: &mut Thread) -> CoreResult<()> {
    let expired = thread.expired.unwrap_or(0) + 1;
    let Some(evaluation) = thread.evaluating.clone() else {
        return Ok(());
    };
    if expired > REQUEUES {
        let outcome = Finished {
            kind: DecisionKind::Unavailable,
            reason: vec![Reason::new("timeout")],
            audit: None,
            ticket_id: None,
            mandate: None,
        };
        finish(ctx, thread, &evaluation, &outcome)?;
        return Ok(());
    }
    thread.evaluating = None;
    thread.expired = Some(expired);
    let mut pending = evaluation.trigger_ids.clone();
    for id in &thread.pending {
        if !pending.contains(id) {
            pending.push(id.clone());
        }
    }
    thread.pending = pending;
    thread.pending_since = thread.pending_since.or(Some(ctx.now));
    ctx.repo.thread_save(thread)?;
    ctx.assessor.release(&evaluation.id);
    Ok(())
}

/// Decide a trigger: the evaluation that holds it, or a direct evaluation of
/// it alone.
pub fn decide(ctx: &Ctx, trigger_id: &str, outcome: Outcome) -> CoreResult<Decision> {
    let trigger = ctx
        .repo
        .trigger_get(trigger_id)?
        .ok_or_else(|| CoreError::new("unknown_trigger"))?;
    let held = holding(ctx, trigger_id)?;
    if let Some(eval_id) = outcome.eval_id.as_ref() {
        let current = held.as_ref().and_then(|thread| {
            thread
                .evaluating
                .as_ref()
                .map(|evaluation| evaluation.id.clone())
        });
        if current.as_deref() != Some(eval_id.as_str()) {
            let error = CoreError::new("eval_finished").with("eval", eval_id.clone());
            return Err(error);
        }
    }
    // A replayed trigger that already created a ticket must not spawn a second.
    if matches!(outcome.kind, AssessmentOutcome::Accept { .. }) {
        let key = thread_key_of(&trigger);
        let earlier = accepted(ctx, &key)?.get(trigger_id).cloned();
        if let Some(earlier) = earlier {
            return Ok(earlier);
        }
    }
    // A follow-up that reached a ticket is its worker's to judge: the main
    // session may only stop the work on it.
    if !matches!(outcome.kind, AssessmentOutcome::Stop { .. }) {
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
    let evaluation = match thread.evaluating.clone() {
        Some(evaluation) => evaluation,
        None => direct_eval(ctx, &thread, &trigger, &outcome.kind)?,
    };
    // An inferred candidate is accepted only on enabled rules it matched.
    if let AssessmentOutcome::Accept { rules, .. } = &outcome.kind {
        let allowed = ctx.policy.admits_inferred(rules);
        if evaluation.strength != Strength::Explicit && !allowed {
            return Err(CoreError::new("not_explicit"));
        }
    }
    decide_eval(ctx, &thread, &evaluation, outcome.kind)
}

/// Queue a stored trigger for a fresh evaluation.
pub fn reevaluate(ctx: &Ctx, trigger_id: &str) -> CoreResult<bool> {
    let trigger = ctx
        .repo
        .trigger_get(trigger_id)?
        .ok_or_else(|| CoreError::new("unknown_trigger"))?;
    if holding(ctx, trigger_id)?.is_some() {
        return Ok(false);
    }
    if !ctx.queue_for_eval(&trigger)? {
        return Ok(false);
    }
    let mut disposition = ctx.repo.disposition_get(trigger_id)?.unwrap_or_default();
    disposition.requeued = true;
    ctx.repo.disposition_save(trigger_id, &disposition)?;
    Ok(true)
}

/// Record that a ticket's executor hands a trigger back as beyond the ticket.
pub fn handback(ctx: &Ctx, ticket_id: &str, trigger_id: &str, reason: &str) -> CoreResult<bool> {
    let ticket = ctx.require_ticket(ticket_id)?;
    let reached = ticket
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
                .any(|handback| handback.ticket_id == ticket_id)
        })
        .unwrap_or(false);
    if already {
        return Err(CoreError::new("handed_back"));
    }
    let trigger = ctx
        .repo
        .trigger_get(trigger_id)?
        .ok_or_else(|| CoreError::new("unknown_trigger"))?;
    ctx.hand_back(ticket_id, &trigger, reason)
}

/// Mark an unavailable decision dismissed so the overview lists it no more.
pub fn dismiss(ctx: &Ctx, decision_id: &str) -> CoreResult<Decision> {
    let mut decision = ctx
        .repo
        .decision_get(decision_id)?
        .ok_or_else(|| CoreError::new("unknown_problem"))?;
    if decision.kind != DecisionKind::Unavailable {
        return Err(CoreError::new("unknown_problem"));
    }
    decision.dismissed = true;
    ctx.repo.decision_save(&decision)?;
    Ok(decision)
}

/// Take a trigger out of its thread's queue because it was routed by hand.
pub fn withdraw(ctx: &Ctx, trigger: &Trigger) -> CoreResult<()> {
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

/// End the evaluation that holds a trigger routed to a ticket.
pub fn routed(ctx: &Ctx, trigger_id: &str, ticket_id: &str) -> CoreResult<()> {
    let Some(thread) = holding(ctx, trigger_id)? else {
        return Ok(());
    };
    let Some(evaluation) = thread.evaluating.clone() else {
        return Ok(());
    };
    let reason = Reason::new("routed").with("ticket", ticket_id);
    let outcome = Finished {
        kind: DecisionKind::Ignore,
        reason: vec![reason.clone()],
        audit: None,
        ticket_id: None,
        mandate: None,
    };
    if evaluation.trigger_ids.len() == 1 {
        let mut owned = thread.clone();
        finish(ctx, &mut owned, &evaluation, &outcome)?;
    } else {
        let without = Some(vec![trigger_id.to_string()]);
        reassess(ctx, &thread, reason, without)?;
    }
    Ok(())
}

/// End a thread's evaluation as unavailable and queue its triggers again.
fn reassess(
    ctx: &Ctx,
    thread: &Thread,
    reason: Reason,
    without: Option<Vec<String>>,
) -> CoreResult<Decision> {
    let Some(evaluation) = thread.evaluating.clone() else {
        return Err(CoreError::new("unknown_problem"));
    };
    let ids: Vec<String> = evaluation
        .trigger_ids
        .iter()
        .filter(|id| match &without {
            Some(list) => !list.contains(*id),
            None => true,
        })
        .cloned()
        .collect();
    let outcome = Finished {
        kind: DecisionKind::Unavailable,
        reason: vec![reason],
        audit: None,
        ticket_id: None,
        mandate: None,
    };
    let mut owned = thread.clone();
    let decision = finish(ctx, &mut owned, &evaluation, &outcome)?;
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

/// The thread whose evaluation holds a trigger.
fn holding(ctx: &Ctx, trigger_id: &str) -> CoreResult<Option<Thread>> {
    let Some(trigger) = ctx.repo.trigger_get(trigger_id)? else {
        return Ok(None);
    };
    let key = thread_key_of(&trigger);
    let Some(thread) = ctx.repo.thread_get(&key)? else {
        return Ok(None);
    };
    let held = thread
        .evaluating
        .as_ref()
        .map(|evaluation| evaluation.trigger_ids.contains(&trigger_id.to_string()))
        .unwrap_or(false);
    Ok(if held { Some(thread) } else { None })
}

/// The candidate of the evaluation that holds a trigger.
pub fn candidate(ctx: &Ctx, trigger_id: &str) -> CoreResult<Option<Candidate>> {
    let Some(thread) = holding(ctx, trigger_id)? else {
        return Ok(None);
    };
    Ok(Some(candidate_of(ctx, &thread)?))
}

fn candidate_of(ctx: &Ctx, thread: &Thread) -> CoreResult<Candidate> {
    let Some(evaluation) = thread.evaluating.as_ref() else {
        return Err(CoreError::new("unknown_problem"));
    };
    let mut triggers = Vec::new();
    for id in &evaluation.trigger_ids {
        if let Some(trigger) = ctx.repo.trigger_get(id)? {
            triggers.push(trigger);
        }
    }
    Ok(Candidate {
        eval_id: evaluation.id.clone(),
        thread: thread.clone(),
        triggers,
        strength: evaluation.strength,
        policy_version: evaluation.policy_version.clone(),
        tickets: ctx.tickets_on_thread(thread)?,
    })
}

/// Record that the queued triggers of a thread start no evaluation.
fn ignore(
    ctx: &Ctx,
    thread: &mut Thread,
    ids: &[String],
    reason: Vec<Reason>,
    policy_version: &str,
    at: DateTime<Utc>,
) -> CoreResult<()> {
    let evaluation = Evaluation {
        id: key(&[
            "eval",
            &thread.key,
            "ignored",
            policy_version,
            &at.to_rfc3339(),
        ]),
        thread_key: thread.key.clone(),
        trigger_ids: ids.to_vec(),
        primary: None,
        strength: Strength::Inferred,
        actor: ActorRef::new(thread.reference.source.clone(), ""),
        basis: MandateBasis::Followup {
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
        kind: DecisionKind::Ignore,
        reason,
        audit: None,
        ticket_id: None,
        mandate: None,
    };
    record(ctx, thread, &evaluation, &outcome)?;
    thread.pending.retain(|id| !ids.contains(id));
    thread.pending_since = None;
    thread.expired = None;
    ctx.repo.thread_save(thread)
}

/// The accept decisions of the triggers whose primary thread is `thread_key`.
fn accepted(ctx: &Ctx, thread_key: &str) -> CoreResult<HashMap<String, Decision>> {
    let mut accepted: HashMap<String, Decision> = HashMap::new();
    for decision in ctx.repo.decision_by_thread(thread_key)? {
        if decision.kind != DecisionKind::Accept {
            continue;
        }
        let Some(ticket_id) = decision.ticket_id.clone() else {
            continue;
        };
        for id in &decision.trigger_ids {
            accepted.entry(id.clone()).or_insert_with(|| Decision {
                ticket_id: Some(ticket_id.clone()),
                ..decision.clone()
            });
        }
    }
    Ok(accepted)
}

/// A gate-only evaluation of one trigger.
fn direct_eval(
    ctx: &Ctx,
    thread: &Thread,
    trigger: &Trigger,
    outcome: &AssessmentOutcome,
) -> CoreResult<Evaluation> {
    let received: ScopeResult = ctx.scope.scope(trigger.source.as_str(), &trigger.meta);
    let tickets = ctx.tickets_on_thread(thread)?;
    let gate = ctx.policy.gate(trigger, thread, &tickets, Some(received));
    let (strength, basis) = match gate {
        GateResult::Refused { reason } => {
            let error = CoreError::new("not_admissible").with("reason", reason);
            return Err(error);
        }
        GateResult::Admissible { strength, basis } => (strength, basis),
    };
    let at = ctx.now;
    let mut owned = thread.clone();
    if owned.pending.contains(&trigger.id) {
        owned.pending.retain(|id| id != &trigger.id);
        owned.pending_since = None;
        ctx.repo.thread_save(&owned)?;
    }
    let kind = match outcome {
        AssessmentOutcome::Stop { ticket_id, .. } => {
            format!("stop:{ticket_id}")
        }
        AssessmentOutcome::Accept { .. } => "accept".to_string(),
        AssessmentOutcome::Ignore { .. } => "ignore".to_string(),
        AssessmentOutcome::Unavailable { .. } => "unavailable".to_string(),
    };
    Ok(Evaluation {
        id: key(&[
            "eval",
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
        actor: ActorRef::new(trigger.source.as_str(), &trigger.actor),
        basis,
        policy_version: ctx.policy.version(),
        started_at: at,
        delivered: None,
        deadline: at,
        paused_at: None,
    })
}

/// Apply an outcome to an evaluation.
fn decide_eval(
    ctx: &Ctx,
    thread: &Thread,
    evaluation: &Evaluation,
    outcome: AssessmentOutcome,
) -> CoreResult<Decision> {
    // Requeue if the policy changed without a live policy-change call.
    if ctx.policy.version() != evaluation.policy_version {
        let owns = thread
            .evaluating
            .as_ref()
            .map(|current| current.id == evaluation.id)
            .unwrap_or(false);
        if owns {
            return reassess(ctx, thread, Reason::new("policy_changed"), None);
        }
        let outcome = Finished {
            kind: DecisionKind::Unavailable,
            reason: vec![Reason::new("policy_changed")],
            audit: None,
            ticket_id: None,
            mandate: None,
        };
        let mut owned = thread.clone();
        return finish(ctx, &mut owned, evaluation, &outcome);
    }
    match outcome {
        AssessmentOutcome::Ignore { reason, audit } => {
            let outcome = Finished {
                kind: DecisionKind::Ignore,
                reason: vec![said(reason)],
                audit,
                ticket_id: None,
                mandate: None,
            };
            let mut owned = thread.clone();
            finish(ctx, &mut owned, evaluation, &outcome)
        }
        AssessmentOutcome::Unavailable { reason, audit } => {
            let outcome = Finished {
                kind: DecisionKind::Unavailable,
                reason: vec![said(reason)],
                audit,
                ticket_id: None,
                mandate: None,
            };
            let mut owned = thread.clone();
            finish(ctx, &mut owned, evaluation, &outcome)
        }
        AssessmentOutcome::Stop {
            ticket_id,
            reason,
            audit,
        } => {
            let found = ctx.repo.ticket_get(&ticket_id)?;
            let ticket = match found {
                Some(ticket) if ticket.is_live() => ticket,
                _ => {
                    let outcome = Finished {
                        kind: DecisionKind::Ignore,
                        reason: vec![Reason::new("stop_unknown")],
                        audit,
                        ticket_id: None,
                        mandate: None,
                    };
                    let mut owned = thread.clone();
                    return finish(ctx, &mut owned, evaluation, &outcome);
                }
            };
            if evaluation.strength != Strength::Explicit {
                let outcome = Finished {
                    kind: DecisionKind::Ignore,
                    reason: vec![Reason::new("stop_not_explicit")],
                    audit,
                    ticket_id: None,
                    mandate: None,
                };
                let mut owned = thread.clone();
                return finish(ctx, &mut owned, evaluation, &outcome);
            }
            let outcome = Finished {
                kind: DecisionKind::Stop,
                reason: vec![said(reason.clone())],
                audit,
                ticket_id: Some(ticket.id.clone()),
                mandate: None,
            };
            let mut owned = thread.clone();
            let decision = finish(ctx, &mut owned, evaluation, &outcome)?;
            crate::core::tickets::end(
                ctx,
                &ticket.id,
                crate::core::model::TicketEndBy::Human,
                crate::core::model::TicketOutcome::Stopped,
                ctx.now,
                Some(&reason),
            )?;
            Ok(decision)
        }
        AssessmentOutcome::Accept {
            title,
            scope,
            reason,
            acknowledgement,
            rules,
            audit,
            verdict,
            case_id,
        } => {
            let basis = with_rules(&evaluation.basis, &rules);
            let mandate = Mandate {
                strength: evaluation.strength,
                policy_version: evaluation.policy_version.clone(),
                basis,
                actor: evaluation.actor.clone(),
                scope,
            };
            let ticket_id = key(&["ticket", &evaluation.id]);
            let outcome = Finished {
                kind: DecisionKind::Accept,
                reason: vec![said(&reason)],
                audit,
                ticket_id: Some(ticket_id.clone()),
                mandate: Some(mandate.clone()),
            };
            let mut owned = thread.clone();
            let decision = finish(ctx, &mut owned, evaluation, &outcome)?;
            let accept = AssessmentOutcome::Accept {
                title,
                scope: mandate.scope.clone(),
                reason,
                acknowledgement,
                rules,
                audit: None,
                verdict,
                case_id,
            };
            crate::core::tickets::create(
                ctx,
                &ticket_id,
                &decision.id,
                mandate,
                &evaluation.trigger_ids,
                evaluation.primary.as_deref(),
                &accept,
            )?;
            Ok(decision)
        }
    }
}

/// The basis with the matched rules attached.
fn with_rules(basis: &MandateBasis, rules: &[String]) -> MandateBasis {
    let mut basis = basis.clone();
    match &mut basis {
        MandateBasis::Addressed { rules: slot, .. } => *slot = rules.to_vec(),
        MandateBasis::Followup { rules: slot, .. } => *slot = rules.to_vec(),
        MandateBasis::Admission { rules: slot, .. } => *slot = rules.to_vec(),
    }
    basis
}

/// What an evaluation ends with.
struct Finished {
    kind: DecisionKind,
    reason: Vec<Reason>,
    audit: Option<serde_json::Value>,
    ticket_id: Option<String>,
    mandate: Option<Mandate>,
}

/// Record an evaluation's decision; the thread's own evaluation ends with it.
fn finish(
    ctx: &Ctx,
    thread: &mut Thread,
    evaluation: &Evaluation,
    outcome: &Finished,
) -> CoreResult<Decision> {
    let decision = record(ctx, thread, evaluation, outcome)?;
    // A direct evaluation does not clear the thread's own evaluation.
    let owns = thread
        .evaluating
        .as_ref()
        .map(|current| current.id == evaluation.id)
        .unwrap_or(false);
    if !owns {
        return Ok(decision);
    }
    thread.evaluating = None;
    thread.expired = None;
    ctx.repo.thread_save(thread)?;
    ctx.assessor.release(&evaluation.id);
    Ok(decision)
}

/// Record a decision and its dispositions.
fn record(
    ctx: &Ctx,
    thread: &Thread,
    evaluation: &Evaluation,
    outcome: &Finished,
) -> CoreResult<Decision> {
    let decision = Decision {
        id: key(&["decision", &evaluation.id]),
        eval_id: evaluation.id.clone(),
        thread_key: thread.key.clone(),
        trigger_ids: evaluation.trigger_ids.clone(),
        policy_version: evaluation.policy_version.clone(),
        at: ctx.now,
        kind: outcome.kind,
        reason: outcome.reason.clone(),
        strength: evaluation.strength,
        ticket_id: outcome.ticket_id.clone(),
        mandate: outcome.mandate.clone(),
        audit: outcome.audit.clone(),
        dismissed: false,
    };
    ctx.repo.decision_save(&decision)?;
    for id in &evaluation.trigger_ids {
        let mut disposition = ctx.repo.disposition_get(id)?.unwrap_or_default();
        disposition.at = ctx.now;
        disposition.eval_id = Some(evaluation.id.clone());
        disposition.decision_id = Some(decision.id.clone());
        ctx.repo.disposition_save(id, &disposition)?;
    }
    Ok(decision)
}

/// How long an assessor may take.
fn timeout_of(ctx: &Ctx) -> Duration {
    Duration::from_std(ctx.policy.eval_timeout()).unwrap_or_else(|_| Duration::minutes(2))
}

/// The primary thread key of a trigger.
fn thread_key_of(trigger: &Trigger) -> String {
    trigger
        .threads
        .first()
        .map(crate::core::model::thread_key)
        .unwrap_or_default()
}

/// The trigger a ticket input carries, if it carries one.
fn trigger_id_of(input: &crate::core::model::TicketInput) -> Option<&str> {
    input.trigger_id()
}
