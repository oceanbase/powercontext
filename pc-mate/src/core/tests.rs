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

//! The core's own behaviour: what one trigger does to one thread, and what a
//! ticket does with what reaches it.
//!
//! The tests drive the engine through its public surface, so they protect the
//! domain rules rather than the shape of the code that implements them.

use std::sync::Mutex;
use std::time::Duration;

use chrono::{DateTime, Duration as ChronoDuration, Utc};

use crate::core::assignments::WorkerReport;
use crate::core::engine::Engine;
use crate::core::evals;
use crate::core::model::{
    ActorRef, Addressed, AdmissionCell, MandateBasis, ReportState, Strength, ThreadRef,
};
use crate::core::ports::{
    AssessmentOutcome, Assessor, Candidate, Executor, GateResult, OutboundMessage, Outbox, Policy,
    ReplyKind, ReplyStatus, Repository, ScopeResult, SourceScope,
};
use crate::model::{
    Evidence, Priority, Source, TriageCategory, TriageDecision, TriageVerdict, Trigger,
};

const NOW: &str = "2026-12-03T08:00:00Z";

// ---- The doubles the engine talks to.

/// A policy that admits a listed person, explicitly when they addressed the
/// agent and inferred otherwise.
struct TestPolicy {
    listed: Vec<String>,
    admits_inferred: bool,
}

impl Policy for TestPolicy {
    fn version(&self) -> String {
        "test-1".to_string()
    }

    fn paused(&self) -> bool {
        false
    }

    fn gate(
        &self,
        trigger: &Trigger,
        _thread: &crate::core::model::Thread,
        _tickets: &[crate::core::model::Ticket],
        _received: Option<ScopeResult>,
    ) -> GateResult {
        if !trigger.human {
            return GateResult::Refused {
                reason: "bot".to_string(),
            };
        }
        if !self.listed.iter().any(|id| id == &trigger.actor) {
            return GateResult::Refused {
                reason: "not_allowed".to_string(),
            };
        }
        match trigger.addressed_kind() {
            Some(addressed) => GateResult::Admissible {
                strength: Strength::Explicit,
                basis: MandateBasis::Addressed {
                    addressed,
                    sender: Some(trigger.actor.clone()),
                    rules: Vec::new(),
                },
            },
            None => GateResult::Admissible {
                strength: Strength::Inferred,
                basis: MandateBasis::Admission {
                    cell: AdmissionCell::ListedUnaddressed,
                    addressed: None,
                    observation: None,
                    rules: Vec::new(),
                },
            },
        }
    }

    fn revalidate(&self, _mandate: &crate::core::model::Mandate) -> bool {
        true
    }

    fn admits_inferred(&self, _rules: &[String]) -> bool {
        self.admits_inferred
    }

    fn eval_timeout(&self) -> Duration {
        Duration::from_secs(120)
    }
}

/// A scope that listens everywhere, unless it is told to refuse.
struct TestScope {
    listened: bool,
}

impl SourceScope for TestScope {
    fn scope(&self, _source: &str, _meta: &serde_json::Value) -> ScopeResult {
        if self.listened {
            ScopeResult::Listened {
                observed: true,
                row: None,
            }
        } else {
            ScopeResult::Refused {
                reason: "source_off".to_string(),
            }
        }
    }
}

/// An assessor that hands back the outcome the test prepared.
#[derive(Default)]
struct TestAssessor {
    candidates: Mutex<Vec<Candidate>>,
}

impl TestAssessor {
    fn new() -> Self {
        Self {
            candidates: Mutex::new(Vec::new()),
        }
    }

    fn last(&self) -> Option<Candidate> {
        self.candidates.lock().unwrap().last().cloned()
    }

    fn count(&self) -> usize {
        self.candidates.lock().unwrap().len()
    }
}

impl Assessor for TestAssessor {
    fn request(&self, candidate: &Candidate) {
        self.candidates.lock().unwrap().push(candidate.clone());
    }
}

/// An executor that records what the engine asked it to do.
#[derive(Default)]
struct TestExecutor {
    started: Mutex<Vec<String>>,
    delivered: Mutex<Vec<(String, Vec<String>)>>,
    stopped: Mutex<Vec<String>>,
}

impl Executor for TestExecutor {
    fn start(
        &self,
        ticket: &crate::core::model::Ticket,
        _assignment: &crate::core::model::Assignment,
    ) {
        self.started.lock().unwrap().push(ticket.id.clone());
    }

    fn deliver(
        &self,
        ticket: &crate::core::model::Ticket,
        _assignment: &crate::core::model::Assignment,
    ) {
        self.delivered
            .lock()
            .unwrap()
            .push((ticket.id.clone(), ticket.undelivered.clone()));
    }

    fn stop(
        &self,
        ticket: &crate::core::model::Ticket,
        _assignment: &crate::core::model::Assignment,
        reason: &str,
    ) {
        self.stopped
            .lock()
            .unwrap()
            .push(format!("{}:{reason}", ticket.id));
    }
}

/// An outbox that keeps what was queued.
#[derive(Default)]
struct TestOutbox {
    messages: Mutex<Vec<OutboundMessage>>,
    sent: Mutex<Vec<String>>,
}

impl Outbox for TestOutbox {
    fn send(&self, message: OutboundMessage) {
        let mut messages = self.messages.lock().unwrap();
        if !messages.iter().any(|existing| existing.id == message.id) {
            messages.push(message);
        }
    }

    fn status(&self, id: &str) -> Option<ReplyStatus> {
        if self.messages.lock().unwrap().iter().any(|m| m.id == id) {
            return Some(ReplyStatus::Pending);
        }
        if self.sent.lock().unwrap().iter().any(|m| m == id) {
            return Some(ReplyStatus::Sent);
        }
        None
    }

    fn withdraw(&self, id: &str) {
        self.messages.lock().unwrap().retain(|m| m.id != id);
    }
}

// ---- The harness.

struct Harness {
    repo: crate::core::ports::MemoryRepository,
    policy: TestPolicy,
    scope: TestScope,
    assessor: TestAssessor,
    executor: TestExecutor,
    outbox: TestOutbox,
    now: DateTime<Utc>,
}

impl Harness {
    fn new() -> Self {
        Self {
            repo: crate::core::ports::MemoryRepository::default(),
            policy: TestPolicy {
                listed: vec!["yuyu".to_string()],
                admits_inferred: true,
            },
            scope: TestScope { listened: true },
            assessor: TestAssessor::new(),
            executor: TestExecutor::default(),
            outbox: TestOutbox::default(),
            now: NOW.parse().unwrap(),
        }
    }

    fn engine(&mut self) -> Engine<'_> {
        Engine {
            repo: &mut self.repo,
            policy: &self.policy,
            scope: &self.scope,
            assessor: &self.assessor,
            executor: &self.executor,
            outbox: &self.outbox,
            now: self.now,
        }
    }

    fn advance(&mut self, seconds: i64) {
        self.now += ChronoDuration::seconds(seconds);
    }
}

fn verdict(category: TriageCategory, decision: TriageDecision) -> TriageVerdict {
    TriageVerdict {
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
        reply: "Looking into it.".to_string(),
        labels: vec!["bug".to_string()],
        reason: "A crash is a defect.".to_string(),
    }
}

fn accept() -> AssessmentOutcome {
    AssessmentOutcome::Accept {
        title: "Fix the startup crash".to_string(),
        scope: crate::core::model::SCOPE_TRIAGE_IMPLEMENT.to_string(),
        reason: "The triage accepted the implementation.".to_string(),
        acknowledgement: Some("On it.".to_string()),
        rules: vec!["triage".to_string()],
        audit: None,
        verdict: Box::new(verdict(
            TriageCategory::BugReport,
            TriageDecision::Implement,
        )),
        case_id: "CASE-1".to_string(),
    }
}

/// The same accept, but for work that only answers.
fn accept_answer() -> AssessmentOutcome {
    match accept() {
        AssessmentOutcome::Accept {
            title,
            scope: _,
            reason,
            acknowledgement,
            rules,
            audit,
            verdict,
            case_id,
        } => AssessmentOutcome::Accept {
            title,
            scope: crate::core::model::SCOPE_TRIAGE_ANSWER.to_string(),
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
fn message(id: &str, text: &str, addressed: bool) -> Trigger {
    message_in(id, text, addressed, None)
}

/// A Feishu message that belongs to a named thread.
///
/// A message that starts a conversation is its own thread; a reply in a chain
/// belongs to the chain. The tests that need several messages in one thread
/// name it, so the batching they check is the one the source would produce.
fn message_in(id: &str, text: &str, addressed: bool, thread: Option<&str>) -> Trigger {
    let mut trigger = Trigger::feishu(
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
        trigger.threads = vec![ThreadRef::new("feishu", thread)];
    }
    trigger
}

// ---- The tests.

#[test]
fn a_trigger_that_arrives_twice_is_stored_once() {
    let mut harness = Harness::new();
    let trigger = message("om_1", "please fix the crash", true);
    {
        let mut engine = harness.engine();
        assert_eq!(
            engine.receive(trigger.clone()).unwrap(),
            crate::core::intake::ReceiveResult::Stored
        );
        assert_eq!(
            engine.receive(trigger).unwrap(),
            crate::core::intake::ReceiveResult::Duplicate
        );
    }
    assert!(harness.repo.trigger_get("feishu:om_1").unwrap().is_some());
}

#[test]
fn a_trigger_outside_the_source_scope_is_filtered_and_never_queued() {
    let mut harness = Harness::new();
    harness.scope.listened = false;
    {
        let mut engine = harness.engine();
        assert_eq!(
            engine.receive(message("om_1", "hello", false)).unwrap(),
            crate::core::intake::ReceiveResult::Filtered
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
        let mut engine = harness.engine();
        engine
            .receive(message_in(
                "om_1",
                "the server crashes",
                true,
                Some("oc_chat#t1"),
            ))
            .unwrap();
        engine
            .receive(message_in("om_2", "on startup", true, Some("oc_chat#t1")))
            .unwrap();
        // The window has not passed, so no evaluation has started.
        engine.evaluate_due(ChronoDuration::seconds(45)).unwrap();
    }
    assert_eq!(harness.assessor.count(), 0);

    harness.advance(46);
    {
        let mut engine = harness.engine();
        engine.evaluate_due(ChronoDuration::seconds(45)).unwrap();
    }
    assert_eq!(harness.assessor.count(), 1);
    let candidate = harness.assessor.last().unwrap();
    assert_eq!(candidate.triggers.len(), 2, "the burst is one assessment");
    assert_eq!(candidate.strength, Strength::Explicit);
}

#[test]
fn an_addressed_request_from_a_listed_person_gets_a_mandate_that_may_write() {
    let mut harness = Harness::new();
    {
        let mut engine = harness.engine();
        engine
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        engine.evaluate_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.assessor.last().unwrap();
    assert_eq!(candidate.strength, Strength::Explicit);

    let decision = {
        let mut engine = harness.engine();
        engine
            .decide(
                "feishu:om_1",
                evals::Outcome {
                    eval_id: Some(candidate.eval_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    assert_eq!(decision.kind, crate::core::model::DecisionKind::Accept);
    let mandate = decision.mandate.expect("an accept grants a mandate");
    assert_eq!(mandate.strength, Strength::Explicit);
    assert!(mandate.allows_write());
    assert!(matches!(mandate.basis, MandateBasis::Addressed { .. }));
}

#[test]
fn an_unaddressed_message_gets_an_inferred_mandate_that_cannot_write() {
    let mut harness = Harness::new();
    {
        let mut engine = harness.engine();
        engine
            .receive(message("om_1", "the server crashes", false))
            .unwrap();
        engine.evaluate_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.assessor.last().unwrap();
    assert_eq!(candidate.strength, Strength::Inferred);
    let decision = {
        let mut engine = harness.engine();
        engine
            .decide(
                "feishu:om_1",
                evals::Outcome {
                    eval_id: Some(candidate.eval_id.clone()),
                    kind: accept_answer(),
                },
            )
            .unwrap()
    };
    let mandate = decision.mandate.expect("an accept grants a mandate");
    assert_eq!(mandate.strength, Strength::Inferred);
    assert!(
        !mandate.allows_write(),
        "an inferred answer-only mandate may not change files"
    );
}

#[test]
fn an_inferred_candidate_needs_a_rule_the_policy_admits() {
    let mut harness = Harness::new();
    harness.policy.admits_inferred = false;
    {
        let mut engine = harness.engine();
        engine
            .receive(message("om_1", "the server crashes", false))
            .unwrap();
        engine.evaluate_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.assessor.last().unwrap();
    let error = {
        let mut engine = harness.engine();
        engine
            .decide(
                "feishu:om_1",
                evals::Outcome {
                    eval_id: Some(candidate.eval_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap_err()
    };
    assert_eq!(error.code, "not_explicit");
}

#[test]
fn an_accepted_request_creates_a_ticket_that_owns_its_thread() {
    let mut harness = Harness::new();
    {
        let mut engine = harness.engine();
        engine
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        engine.evaluate_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.assessor.last().unwrap();
    let decision = {
        let mut engine = harness.engine();
        engine
            .decide(
                "feishu:om_1",
                evals::Outcome {
                    eval_id: Some(candidate.eval_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    let ticket_id = decision.ticket_id.expect("an accept names a ticket");
    let ticket = harness.repo.ticket_get(&ticket_id).unwrap().unwrap();
    assert_eq!(ticket.mandate.strength, Strength::Explicit);
    assert_eq!(ticket.case_id, "CASE-1");
    assert_eq!(ticket.verdict.category, TriageCategory::BugReport);
    assert_eq!(ticket.assignments.len(), 1);
    assert_eq!(
        harness.executor.started.lock().unwrap().as_slice(),
        std::slice::from_ref(&ticket_id),
        "the assignment is queued for the executor"
    );
    let thread = harness
        .repo
        .thread_get("feishu:oc_chat#om_1")
        .unwrap()
        .expect("the thread exists");
    assert_eq!(thread.subscriptions, vec![ticket_id]);
}

#[test]
fn a_follow_up_on_the_thread_reaches_the_ticket_instead_of_a_new_evaluation() {
    let mut harness = Harness::new();
    {
        let mut engine = harness.engine();
        engine
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        engine.evaluate_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.assessor.last().unwrap();
    let decision = {
        let mut engine = harness.engine();
        engine
            .decide(
                "feishu:om_1",
                evals::Outcome {
                    eval_id: Some(candidate.eval_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    let ticket_id = decision.ticket_id.unwrap();

    {
        let mut engine = harness.engine();
        engine
            .receive(message_in(
                "om_2",
                "also the logs are red",
                true,
                Some("oc_chat#om_1"),
            ))
            .unwrap();
        engine.evaluate_due(ChronoDuration::zero()).unwrap();
    }
    assert_eq!(
        harness.assessor.count(),
        1,
        "the follow-up is the ticket's business, not a new assessment"
    );
    let ticket = harness.repo.ticket_get(&ticket_id).unwrap().unwrap();
    assert!(
        ticket
            .inputs
            .iter()
            .any(|input| input.trigger_id() == Some("feishu:om_2")),
        "the follow-up reached the ticket as an input"
    );
}

#[test]
fn a_question_waits_for_a_person_and_their_answer_resumes_the_ticket() {
    let mut harness = Harness::new();
    {
        let mut engine = harness.engine();
        engine
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        engine.evaluate_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.assessor.last().unwrap();
    let decision = {
        let mut engine = harness.engine();
        engine
            .decide(
                "feishu:om_1",
                evals::Outcome {
                    eval_id: Some(candidate.eval_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    let ticket_id = decision.ticket_id.unwrap();

    {
        let mut engine = harness.engine();
        engine
            .report(
                &ticket_id,
                &WorkerReport {
                    state: ReportState::Progress,
                    summary: "I need to know which config file is used.".to_string(),
                    question: Some("Which config file does the service read?".to_string()),
                    asked_by: Some("feishu:om_1".to_string()),
                    answers: None,
                },
            )
            .unwrap();
    }
    let ticket = harness.repo.ticket_get(&ticket_id).unwrap().unwrap();
    let attention = ticket
        .attention
        .clone()
        .expect("the question waits for a person");
    assert_eq!(attention.trigger_id.as_deref(), Some("feishu:om_1"));
    assert!(ticket.is_live(), "a question does not end the ticket");

    {
        let mut engine = harness.engine();
        engine
            .receive(message_in(
                "om_2",
                "it reads /etc/pc-mate.yaml",
                true,
                Some("oc_chat#om_1"),
            ))
            .unwrap();
    }
    let ticket = harness.repo.ticket_get(&ticket_id).unwrap().unwrap();
    assert!(
        ticket
            .inputs
            .iter()
            .any(|input| input.trigger_id() == Some("feishu:om_2")),
        "the answer reaches the ticket"
    );

    {
        let mut engine = harness.engine();
        engine
            .report(
                &ticket_id,
                &WorkerReport {
                    state: ReportState::Ready,
                    summary: "Fixed the config guard.".to_string(),
                    question: None,
                    asked_by: None,
                    answers: Some("feishu:om_2".to_string()),
                },
            )
            .unwrap();
    }
    let ticket = harness.repo.ticket_get(&ticket_id).unwrap().unwrap();
    assert!(ticket.attention.is_none(), "the answer clears the question");
    assert!(ticket.answers.contains(&"feishu:om_2".to_string()));
    assert!(ticket.ended.is_some(), "a ready result ends the ticket");
}

#[test]
fn a_person_stops_a_ticket() {
    let mut harness = Harness::new();
    {
        let mut engine = harness.engine();
        engine
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        engine.evaluate_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.assessor.last().unwrap();
    let decision = {
        let mut engine = harness.engine();
        engine
            .decide(
                "feishu:om_1",
                evals::Outcome {
                    eval_id: Some(candidate.eval_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    let ticket_id = decision.ticket_id.unwrap();
    {
        let mut engine = harness.engine();
        engine.stop_ticket(&ticket_id, Some("not needed")).unwrap();
    }
    let ticket = harness.repo.ticket_get(&ticket_id).unwrap().unwrap();
    let ended = ticket.ended.expect("a stopped ticket ends");
    assert_eq!(ended.by, crate::core::model::TicketEndBy::Human);
    assert_eq!(ended.outcome, crate::core::model::TicketOutcome::Stopped);
}

#[test]
fn a_work_that_reaches_nobody_is_ignored_with_a_reason() {
    let mut harness = Harness::new();
    {
        let mut engine = harness.engine();
        engine.receive(message("om_1", "hello", true)).unwrap();
        engine.evaluate_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.assessor.last().unwrap();
    let decision = {
        let mut engine = harness.engine();
        engine
            .decide(
                "feishu:om_1",
                evals::Outcome {
                    eval_id: Some(candidate.eval_id.clone()),
                    kind: AssessmentOutcome::Ignore {
                        reason: "Nothing to do here.".to_string(),
                        audit: None,
                    },
                },
            )
            .unwrap()
    };
    assert_eq!(decision.kind, crate::core::model::DecisionKind::Ignore);
    assert!(decision.ticket_id.is_none());
    assert!(harness.repo.ticket_list().unwrap().is_empty());
}

#[test]
fn the_acknowledgement_of_an_accepted_request_goes_to_the_conversation_it_came_from() {
    let mut harness = Harness::new();
    {
        let mut engine = harness.engine();
        engine
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        engine.evaluate_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.assessor.last().unwrap();
    {
        let mut engine = harness.engine();
        engine
            .decide(
                "feishu:om_1",
                evals::Outcome {
                    eval_id: Some(candidate.eval_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap();
    }
    let messages = harness.outbox.messages.lock().unwrap();
    assert_eq!(messages.len(), 1);
    assert_eq!(messages[0].kind, ReplyKind::Acknowledgement);
    assert_eq!(messages[0].text, "On it.");
    assert_eq!(messages[0].channel.chat_id.as_deref(), Some("oc_chat"));
}

#[test]
fn a_handback_returns_the_message_to_the_evaluator() {
    let mut harness = Harness::new();
    {
        let mut engine = harness.engine();
        engine
            .receive(message("om_1", "please fix the crash", true))
            .unwrap();
        engine.evaluate_due(ChronoDuration::zero()).unwrap();
    }
    let candidate = harness.assessor.last().unwrap();
    let decision = {
        let mut engine = harness.engine();
        engine
            .decide(
                "feishu:om_1",
                evals::Outcome {
                    eval_id: Some(candidate.eval_id.clone()),
                    kind: accept(),
                },
            )
            .unwrap()
    };
    let ticket_id = decision.ticket_id.unwrap();

    {
        let mut engine = harness.engine();
        engine
            .receive(message_in(
                "om_2",
                "also deploy it",
                true,
                Some("oc_chat#om_1"),
            ))
            .unwrap();
    }
    let handed_back = {
        let mut engine = harness.engine();
        engine
            .handback(&ticket_id, "feishu:om_2", "deployment is out of scope")
            .unwrap()
    };
    assert!(handed_back, "the message goes back to the evaluator");
    let thread = harness
        .repo
        .thread_get("feishu:oc_chat#om_1")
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
        crate::core::model::thread_key(&trigger.threads[0]),
        "feishu:oc_chat#om_1",
        "a message that starts a conversation is its own thread"
    );
    assert_eq!(
        trigger.addressed_kind(),
        Some(Addressed::Mention),
        "a group mention is a mention, not a direct message"
    );
    assert_eq!(
        ActorRef::new("feishu", "yuyu").id,
        "yuyu",
        "the actor keeps the source's own vocabulary"
    );
    assert_eq!(
        ThreadRef::new("feishu", "oc_chat").id,
        "oc_chat",
        "the thread keeps the source's own vocabulary"
    );
}
