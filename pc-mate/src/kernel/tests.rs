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

//! The kernel's own behaviour: what one trigger does to one thread, and what a
//! work_item does with what reaches it.
//!
//! The tests drive the pipeline through its public surface, so they protect the
//! domain rules rather than the shape of the code that implements them.

use std::sync::Mutex;
use std::time::Duration;

use chrono::{DateTime, Duration as ChronoDuration, Utc};

use crate::domain::{
    Evidence, InboundEvent, IntentCategory, IntentDecision, IntentVerdict, Priority, Source,
};
use crate::kernel::contracts::{
    DeliveryMessage, DeliveryStatus, EvidenceScope, GateDecision, Gatekeeper, Mailbox, Operator,
    ResponseKind, ReviewOutcome, Reviewer, ScopeReading, Storage, Suggestion,
};
use crate::kernel::delegations::DelegationReport;
use crate::kernel::entities::{
    Addressed, AuthorityBasis, AuthorityLevel, ContactSlot, ConversationRef, RunState, SenderRef,
};
use crate::kernel::judgements;
use crate::kernel::pipeline::Pipeline;

const NOW: &str = "2026-12-03T08:00:00Z";

// ---- The doubles the pipeline talks to.

/// A policy that admits a listed person, explicitly when they addressed the
/// agent and inferred otherwise.
struct TestPolicy {
    listed: Vec<String>,
    admits_inferred: bool,
}

impl Gatekeeper for TestPolicy {
    fn version(&self) -> String {
        "test-1".to_string()
    }

    fn paused(&self) -> bool {
        false
    }

    fn gate(
        &self,
        trigger: &InboundEvent,
        _thread: &crate::kernel::entities::Conversation,
        _work_items: &[crate::kernel::entities::WorkItem],
        _received: Option<ScopeReading>,
    ) -> GateDecision {
        if !trigger.human {
            return GateDecision::Refused {
                reason: "bot".to_string(),
            };
        }
        if !self.listed.iter().any(|id| id == &trigger.actor) {
            return GateDecision::Refused {
                reason: "not_allowed".to_string(),
            };
        }
        match trigger.addressed_kind() {
            Some(addressed) => GateDecision::Admissible {
                strength: AuthorityLevel::Explicit,
                basis: AuthorityBasis::Addressed {
                    addressed,
                    sender: Some(trigger.actor.clone()),
                    rules: Vec::new(),
                },
            },
            None => GateDecision::Admissible {
                strength: AuthorityLevel::Inferred,
                basis: AuthorityBasis::Contact {
                    slot: ContactSlot::ListedQuiet,
                    addressed: None,
                    observation: None,
                    rules: Vec::new(),
                },
            },
        }
    }

    fn revalidate(&self, _authority: &crate::kernel::entities::Authority) -> bool {
        true
    }

    fn admits_inferred(&self, _rules: &[String], _scope: &str) -> bool {
        self.admits_inferred
    }

    fn judgement_timeout(&self) -> Duration {
        Duration::from_secs(120)
    }
}

/// A scope that listens everywhere, unless it is told to refuse.
struct TestScope {
    listened: bool,
}

impl EvidenceScope for TestScope {
    fn scope(&self, _source: &str, _meta: &serde_json::Value) -> ScopeReading {
        if self.listened {
            ScopeReading::Listened {
                observed: true,
                row: None,
            }
        } else {
            ScopeReading::Refused {
                reason: "source_off".to_string(),
            }
        }
    }
}

/// An reviewer that hands back the outcome the test prepared.
#[derive(Default)]
struct TestReviewer {
    candidates: Mutex<Vec<Suggestion>>,
}

impl TestReviewer {
    fn new() -> Self {
        Self {
            candidates: Mutex::new(Vec::new()),
        }
    }

    fn last(&self) -> Option<Suggestion> {
        self.candidates.lock().unwrap().last().cloned()
    }

    fn count(&self) -> usize {
        self.candidates.lock().unwrap().len()
    }
}

impl Reviewer for TestReviewer {
    fn request(&self, candidate: &Suggestion) {
        self.candidates.lock().unwrap().push(candidate.clone());
    }
}

/// An operator that records what the pipeline asked it to do.
#[derive(Default)]
struct TestOperator {
    started: Mutex<Vec<String>>,
    delivered: Mutex<Vec<(String, Vec<String>)>>,
    stopped: Mutex<Vec<String>>,
}

impl Operator for TestOperator {
    fn start(
        &self,
        work_item: &crate::kernel::entities::WorkItem,
        _delegation: &crate::kernel::entities::Delegation,
    ) {
        self.started.lock().unwrap().push(work_item.id.clone());
    }

    fn deliver(
        &self,
        work_item: &crate::kernel::entities::WorkItem,
        _delegation: &crate::kernel::entities::Delegation,
    ) {
        self.delivered
            .lock()
            .unwrap()
            .push((work_item.id.clone(), work_item.undelivered.clone()));
    }

    fn stop(
        &self,
        work_item: &crate::kernel::entities::WorkItem,
        _delegation: &crate::kernel::entities::Delegation,
        reason: &str,
    ) {
        self.stopped
            .lock()
            .unwrap()
            .push(format!("{}:{reason}", work_item.id));
    }
}

/// An mailbox that keeps what was queued.
#[derive(Default)]
struct TestMailbox {
    messages: Mutex<Vec<DeliveryMessage>>,
    sent: Mutex<Vec<String>>,
}

impl Mailbox for TestMailbox {
    fn send(&self, message: DeliveryMessage) {
        let mut messages = self.messages.lock().unwrap();
        if !messages.iter().any(|existing| existing.id == message.id) {
            messages.push(message);
        }
    }

    fn status(&self, id: &str) -> Option<DeliveryStatus> {
        if self.messages.lock().unwrap().iter().any(|m| m.id == id) {
            return Some(DeliveryStatus::Pending);
        }
        if self.sent.lock().unwrap().iter().any(|m| m == id) {
            return Some(DeliveryStatus::Sent);
        }
        None
    }

    fn withdraw(&self, id: &str) {
        self.messages.lock().unwrap().retain(|m| m.id != id);
    }
}

// ---- The harness.

struct Harness {
    repo: crate::kernel::contracts::MemoryStorage,
    policy: TestPolicy,
    scope: TestScope,
    reviewer: TestReviewer,
    operator: TestOperator,
    mailbox: TestMailbox,
    now: DateTime<Utc>,
}

impl Harness {
    fn new() -> Self {
        Self {
            repo: crate::kernel::contracts::MemoryStorage::default(),
            policy: TestPolicy {
                listed: vec!["yuyu".to_string()],
                admits_inferred: true,
            },
            scope: TestScope { listened: true },
            reviewer: TestReviewer::new(),
            operator: TestOperator::default(),
            mailbox: TestMailbox::default(),
            now: NOW.parse().unwrap(),
        }
    }

    fn pipeline(&mut self) -> Pipeline<'_> {
        Pipeline {
            repo: &mut self.repo,
            policy: &self.policy,
            scope: &self.scope,
            reviewer: &self.reviewer,
            operator: &self.operator,
            mailbox: &self.mailbox,
            now: self.now,
        }
    }

    fn advance(&mut self, seconds: i64) {
        self.now += ChronoDuration::seconds(seconds);
    }
}

fn verdict(category: IntentCategory, decision: IntentDecision) -> IntentVerdict {
    IntentVerdict {
        category,
        decision,
        title: "Fix the startup crash".to_string(),
        priority: Priority::High,
        confidence: 0.9,
        evidence: Evidence {
            version: "1.0".to_string(),
            reproduction: "start the server".to_string(),
            expected_actual: "it should start".to_string(),
            logs: "panic".to_string(),
        },
        analysis: "The server panics on startup.".to_string(),
        plan: "Guard the nil config.".to_string(),
        issue_body: String::new(),
        auto_track_issue: false,
        existing_issue: None,
        reply: "Looking into it.".to_string(),
        labels: vec!["bug".to_string()],
        reason: "A crash is a defect.".to_string(),
    }
}

fn accept() -> ReviewOutcome {
    ReviewOutcome::Accept {
        title: "Fix the startup crash".to_string(),
        scope: crate::kernel::entities::SCOPE_TRIAGE_IMPLEMENT.to_string(),
        reason: "The triage accepted the implementation.".to_string(),
        acknowledgement: Some("On it.".to_string()),
        rules: vec!["triage".to_string()],
        audit: None,
        verdict: Box::new(verdict(
            IntentCategory::BugReport,
            IntentDecision::Implement,
        )),
        case_id: "CASE-1".to_string(),
    }
}

/// The same accept, but for work that only answers.
fn accept_answer() -> ReviewOutcome {
    match accept() {
        ReviewOutcome::Accept {
            title,
            scope: _,
            reason,
            acknowledgement,
            rules,
            audit,
            verdict,
            case_id,
        } => ReviewOutcome::Accept {
            title,
            scope: crate::kernel::entities::SCOPE_TRIAGE_ANSWER.to_string(),
            reason,
            acknowledgement,
            rules,
            audit,
            verdict,
            case_id,
        },
        other => other,
    }
}

/// A Feishu message from `yuyu` in one chat.
fn message(id: &str, text: &str, addressed: bool) -> InboundEvent {
    message_in(id, text, addressed, None)
}

/// A Feishu message that belongs to a named conversation.
///
/// The source puts the messages of one person in one conversation; a test that needs a
/// conversation of its own names it.
fn message_in(id: &str, text: &str, addressed: bool, thread: Option<&str>) -> InboundEvent {
    let mut trigger = InboundEvent::feishu(
        "oc_chat",
        id,
        "yuyu",
        text,
        NOW.parse().unwrap(),
        false,
        addressed,
        None,
        None,
        None,
    );
    if let Some(thread) = thread {
        trigger.threads = vec![ConversationRef::new("feishu", thread)];
    }
    trigger
}

// ---- The tests.

#[test]
fn a_trigger_that_arrives_twice_is_stored_once() {
    let mut harness = Harness::new();
    let trigger = message("om_1", "please fix the crash", true);
    {
        let mut pipeline = harness.pipeline();
        assert_eq!(
            pipeline.receive(trigger.clone()).unwrap(),
            crate::kernel::ingress::ReceiveResult::Stored
        );
        assert_eq!(
            pipeline.receive(trigger).unwrap(),
            crate::kernel::ingress::ReceiveResult::Duplicate
        );
    }
    assert!(harness.repo.trigger_get("feishu:om_1").unwrap().is_some());
}

#[test]
fn a_trigger_outside_the_source_scope_is_filtered_and_never_queued() {
    let mut harness = Harness::new();
    harness.scope.listened = false;
    {
        let mut pipeline = harness.pipeline();
        assert_eq!(
            pipeline.receive(message("om_1", "hello", false)).unwrap(),
            crate::kernel::ingress::ReceiveResult::Filtered
        );
    }
    let disposition = harness
        .repo
        .disposition_get("feishu:om_1")
        .unwrap()
        .unwrap();
    assert_eq!(
        disposition.filtered.map(|reason| reason.code),
        Some("source_off".to_string())
    );
    assert!(disposition.fanout.is_empty());
}

#[test]
fn consecutive_messages_on_one_thread_are_assessed_together_after_the_quiet_period() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message_in("om_1", "the server crashes", true, None))
            .unwrap();
        pipeline
            .receive(message_in("om_2", "on startup", true, None))
            .unwrap();
        // The window has not passed, so no judgement has started.
        pipeline.judge_due(ChronoDuration::seconds(45)).unwrap();
    }
    assert_eq!(harness.reviewer.count(), 0);

    harness.advance(46);
    {
        let mut pipeline = harness.pipeline();
        pipeline.judge_due(ChronoDuration::seconds(45)).unwrap();
    }
    assert_eq!(harness.reviewer.count(), 1);
    let candidate = harness.reviewer.last().unwrap();
    assert_eq!(candidate.triggers.len(), 2, "the burst is one assessment");
    assert_eq!(candidate.strength, AuthorityLevel::Explicit);
}

#[test]
fn an_addressed_request_from_a_listed_person_gets_a_authority_that_may_write() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    assert_eq!(candidate.strength, AuthorityLevel::Explicit);

    let decision = {
        let mut pipeline = harness.pipeline();
        pipeline
            .decide(
                "feishu:om_1",
                judgements::ReviewResult {
                    judgement_id: Some(candidate.judgement_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    assert_eq!(decision.kind, crate::kernel::entities::RulingKind::Accept);
    let authority = decision.authority.expect("an accept grants a authority");
    assert_eq!(authority.strength, AuthorityLevel::Explicit);
    assert!(authority.allows_write());
    assert!(matches!(authority.basis, AuthorityBasis::Addressed { .. }));
}

#[test]
fn an_unaddressed_message_gets_an_inferred_authority_that_cannot_write() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_1", "the server crashes", false))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    assert_eq!(candidate.strength, AuthorityLevel::Inferred);
    let decision = {
        let mut pipeline = harness.pipeline();
        pipeline
            .decide(
                "feishu:om_1",
                judgements::ReviewResult {
                    judgement_id: Some(candidate.judgement_id.clone()),
                    kind: accept_answer(),
                },
            )
            .unwrap()
    };
    let authority = decision.authority.expect("an accept grants a authority");
    assert_eq!(authority.strength, AuthorityLevel::Inferred);
    assert!(
        !authority.allows_write(),
        "an inferred answer-only authority may not change files"
    );
}

#[test]
fn an_inferred_candidate_needs_a_rule_the_policy_admits() {
    let mut harness = Harness::new();
    harness.policy.admits_inferred = false;
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_1", "the server crashes", false))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    let error = {
        let mut pipeline = harness.pipeline();
        pipeline
            .decide(
                "feishu:om_1",
                judgements::ReviewResult {
                    judgement_id: Some(candidate.judgement_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap_err()
    };
    assert_eq!(error.code, "not_explicit");

    // A refusal is still a decision: the judgement must not keep holding the conversation.
    let thread = harness
        .repo
        .thread_get(&candidate.thread.key)
        .unwrap()
        .expect("the thread");
    assert!(
        thread.judging.is_none(),
        "the refused judgement is finished"
    );
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_2", "any update?", false))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    assert_eq!(
        harness.reviewer.count(),
        2,
        "a later message is assessed after the refusal"
    );
}

#[test]
fn a_judgement_that_was_never_delivered_expires_after_its_deadline() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_1", "the server crashes", false))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    let timeout = harness.policy.judgement_timeout().as_secs() as i64;

    harness.advance(timeout - 1);
    {
        let mut pipeline = harness.pipeline();
        pipeline.judge_due(ChronoDuration::seconds(10_000)).unwrap();
    }
    let thread = harness
        .repo
        .thread_get(&candidate.thread.key)
        .unwrap()
        .expect("the thread");
    assert!(
        thread.judging.is_some(),
        "the judgement is not expired before its deadline"
    );

    harness.advance(2);
    {
        let mut pipeline = harness.pipeline();
        // A long batch window keeps the re-queued triggers queued, so the thread itself is
        // observable after the expiry.
        pipeline.judge_due(ChronoDuration::seconds(10_000)).unwrap();
    }
    let thread = harness
        .repo
        .thread_get(&candidate.thread.key)
        .unwrap()
        .expect("the thread");
    assert!(thread.judging.is_none(), "the expired judgement is gone");
    assert_eq!(thread.expired, Some(1));
    assert!(
        !thread.pending.is_empty(),
        "the triggers are queued for another judgement"
    );
}

#[test]
fn an_accepted_request_creates_a_work_item_that_owns_its_thread() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    let decision = {
        let mut pipeline = harness.pipeline();
        pipeline
            .decide(
                "feishu:om_1",
                judgements::ReviewResult {
                    judgement_id: Some(candidate.judgement_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    let work_item_id = decision.work_item_id.expect("an accept names a work_item");
    let work_item = harness.repo.work_item_get(&work_item_id).unwrap().unwrap();
    assert_eq!(work_item.authority.strength, AuthorityLevel::Explicit);
    assert_eq!(work_item.case_id, "CASE-1");
    assert_eq!(work_item.verdict.category, IntentCategory::BugReport);
    assert_eq!(work_item.delegations.len(), 1);
    assert_eq!(
        harness.operator.started.lock().unwrap().as_slice(),
        std::slice::from_ref(&work_item_id),
        "the delegation is queued for the operator"
    );
    let thread = harness
        .repo
        .thread_get("feishu:oc_chat#yuyu")
        .unwrap()
        .expect("the thread exists");
    assert_eq!(thread.subscriptions, vec![work_item_id]);
}

#[test]
fn a_follow_up_on_the_thread_reaches_the_work_item_instead_of_a_new_judgement() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    let decision = {
        let mut pipeline = harness.pipeline();
        pipeline
            .decide(
                "feishu:om_1",
                judgements::ReviewResult {
                    judgement_id: Some(candidate.judgement_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    let work_item_id = decision.work_item_id.unwrap();

    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message_in("om_2", "also the logs are red", true, None))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    assert_eq!(
        harness.reviewer.count(),
        1,
        "the follow-up is the work_item's business, not a new assessment"
    );
    let work_item = harness.repo.work_item_get(&work_item_id).unwrap().unwrap();
    assert!(
        work_item
            .inputs
            .iter()
            .any(|input| input.trigger_id() == Some("feishu:om_2")),
        "the follow-up reached the work_item as an input"
    );
}

#[test]
fn a_question_waits_for_a_person_and_their_answer_resumes_the_work_item() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    let decision = {
        let mut pipeline = harness.pipeline();
        pipeline
            .decide(
                "feishu:om_1",
                judgements::ReviewResult {
                    judgement_id: Some(candidate.judgement_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    let work_item_id = decision.work_item_id.unwrap();

    {
        let mut pipeline = harness.pipeline();
        pipeline
            .report(
                &work_item_id,
                &DelegationReport {
                    state: RunState::Progress,
                    summary: "I need to know which config file is used.".to_string(),
                    reply_text: None,
                    question: Some("Which config file does the service read?".to_string()),
                    asked_by: Some("feishu:om_1".to_string()),
                    answers: None,
                },
            )
            .unwrap();
    }
    let work_item = harness.repo.work_item_get(&work_item_id).unwrap().unwrap();
    let pending_question = work_item
        .pending_question
        .clone()
        .expect("the question waits for a person");
    assert_eq!(pending_question.trigger_id.as_deref(), Some("feishu:om_1"));
    assert!(work_item.is_live(), "a question does not end the work_item");

    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message_in("om_2", "it reads /etc/pc-mate.yaml", true, None))
            .unwrap();
    }
    let work_item = harness.repo.work_item_get(&work_item_id).unwrap().unwrap();
    assert!(
        work_item
            .inputs
            .iter()
            .any(|input| input.trigger_id() == Some("feishu:om_2")),
        "the answer reaches the work_item"
    );

    {
        let mut pipeline = harness.pipeline();
        pipeline
            .report(
                &work_item_id,
                &DelegationReport {
                    state: RunState::Ready,
                    summary: "Fixed the config guard.".to_string(),
                    reply_text: None,
                    question: None,
                    asked_by: None,
                    answers: Some("feishu:om_2".to_string()),
                },
            )
            .unwrap();
    }
    let work_item = harness.repo.work_item_get(&work_item_id).unwrap().unwrap();
    assert!(
        work_item.pending_question.is_none(),
        "the answer clears the question"
    );
    assert!(work_item.answers.contains(&"feishu:om_2".to_string()));
    assert!(
        work_item.ended.is_some(),
        "a ready result ends the work_item"
    );
}

#[test]
fn a_person_stops_a_work_item() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    let decision = {
        let mut pipeline = harness.pipeline();
        pipeline
            .decide(
                "feishu:om_1",
                judgements::ReviewResult {
                    judgement_id: Some(candidate.judgement_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    let work_item_id = decision.work_item_id.unwrap();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .stop_work_item(&work_item_id, Some("not needed"))
            .unwrap();
    }
    let work_item = harness.repo.work_item_get(&work_item_id).unwrap().unwrap();
    let ended = work_item.ended.expect("a stopped work_item ends");
    assert_eq!(ended.by, crate::kernel::entities::WorkItemEndBy::Human);
    assert_eq!(
        ended.outcome,
        crate::kernel::entities::WorkItemOutcome::Stopped
    );
}

#[test]
fn a_message_after_a_finished_work_item_is_assessed_on_its_own() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    let decision = {
        let mut pipeline = harness.pipeline();
        pipeline
            .decide(
                "feishu:om_1",
                judgements::ReviewResult {
                    judgement_id: Some(candidate.judgement_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    let work_item_id = decision.work_item_id.unwrap();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .report(
                &work_item_id,
                &DelegationReport {
                    state: RunState::Ready,
                    summary: "Fixed the crash.".to_string(),
                    reply_text: None,
                    question: None,
                    asked_by: None,
                    answers: None,
                },
            )
            .unwrap();
    }
    assert!(
        harness
            .repo
            .work_item_get(&work_item_id)
            .unwrap()
            .unwrap()
            .ended
            .is_some(),
        "a ready result ends the work_item"
    );

    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_2", "thanks, that helped", true))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    assert_eq!(
        harness.reviewer.count(),
        2,
        "the message after the finished work is assessed on its own"
    );
    let work_item = harness.repo.work_item_get(&work_item_id).unwrap().unwrap();
    assert_eq!(
        work_item.delegations.len(),
        1,
        "a finished work_item is not resumed by the next message"
    );
    assert!(
        !work_item
            .inputs
            .iter()
            .any(|input| input.trigger_id() == Some("feishu:om_2")),
        "the finished work_item does not take the next message"
    );
}

#[test]
fn a_work_that_reaches_nobody_is_ignored_with_a_reason() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline.receive(message("om_1", "hello", true)).unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    let decision = {
        let mut pipeline = harness.pipeline();
        pipeline
            .decide(
                "feishu:om_1",
                judgements::ReviewResult {
                    judgement_id: Some(candidate.judgement_id.clone()),
                    kind: ReviewOutcome::Ignore {
                        reason: "Nothing to do here.".to_string(),
                        audit: None,
                    },
                },
            )
            .unwrap()
    };
    assert_eq!(decision.kind, crate::kernel::entities::RulingKind::Ignore);
    assert!(decision.work_item_id.is_none());
    assert!(harness.repo.work_item_list().unwrap().is_empty());
}

#[test]
fn the_acknowledgement_of_an_accepted_request_goes_to_the_conversation_it_came_from() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .decide(
                "feishu:om_1",
                judgements::ReviewResult {
                    judgement_id: Some(candidate.judgement_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap();
    }
    let messages = harness.mailbox.messages.lock().unwrap();
    assert_eq!(messages.len(), 1);
    assert_eq!(messages[0].kind, ResponseKind::Acknowledgement);
    assert_eq!(messages[0].text, "On it.");
    assert_eq!(messages[0].channel.chat_id.as_deref(), Some("oc_chat"));
}

#[test]
fn a_handback_returns_the_message_to_the_reviewer() {
    let mut harness = Harness::new();
    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        pipeline.judge_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.reviewer.last().unwrap();
    let decision = {
        let mut pipeline = harness.pipeline();
        pipeline
            .decide(
                "feishu:om_1",
                judgements::ReviewResult {
                    judgement_id: Some(candidate.judgement_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    let work_item_id = decision.work_item_id.unwrap();

    {
        let mut pipeline = harness.pipeline();
        pipeline
            .receive(message_in("om_2", "also deploy it", true, None))
            .unwrap();
    }
    let handed_back = {
        let mut pipeline = harness.pipeline();
        pipeline
            .handback(&work_item_id, "feishu:om_2", "deployment is out of scope")
            .unwrap()
    };
    assert!(handed_back, "the message goes back to the reviewer");
    let thread = harness
        .repo
        .thread_get("feishu:oc_chat#yuyu")
        .unwrap()
        .unwrap();
    assert!(
        thread.pending.contains(&"feishu:om_2".to_string()),
        "the handed-back message waits for a new assessment"
    );
}

#[test]
fn the_actor_and_the_thread_of_a_trigger_come_from_its_source() {
    let trigger = message("om_1", "hello", true);
    assert_eq!(trigger.source, Source::Feishu);
    assert_eq!(trigger.actor, "yuyu");
    assert_eq!(trigger.threads.len(), 1);
    assert_eq!(
        crate::kernel::entities::thread_key(&trigger.threads[0]),
        "feishu:oc_chat#yuyu",
        "the conversation is the person who wrote the message"
    );
    assert_eq!(
        trigger.addressed_kind(),
        Some(Addressed::Mention),
        "a group mention is a mention, not a direct message"
    );
    assert_eq!(
        SenderRef::new("feishu", "yuyu").id,
        "yuyu",
        "the actor keeps the source's own vocabulary"
    );
    assert_eq!(
        ConversationRef::new("feishu", "oc_chat").id,
        "oc_chat",
        "the thread keeps the source's own vocabulary"
    );
}
