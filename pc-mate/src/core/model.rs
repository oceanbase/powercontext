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

//! The domain model of a proactive agent: the concepts and their invariants.
//!
//! This is the port of `smallnest/superagent`'s `src/core/model.ts`. The vocabulary is kept
//! deliberately: a *Trigger* is one immutable event from a source, a *Thread* is the conversation
//! it belongs to, an *Evaluation* is one assessment of a thread's queued triggers, a *Decision* is
//! what that assessment ends with, a *Mandate* is the immutable authorization an accept grants, a
//! *Ticket* is the authorized work, and an *Assignment* is one execution of it.
//!
//! The module depends on [`crate::model`] for pc-mate's own vocabulary (a trigger, a triage
//! verdict, a pipeline stage), and [`crate::model`] reaches back for the thread identity a trigger
//! carries. The two modules are one domain; neither is optional.

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

pub use crate::model::{
    AgentReport, Channel, ReplyRecord, Source, TicketState, TriageVerdict, Trigger,
};

/// Actor identity in the source's own vocabulary.
///
/// The Policy decides which actors may originate work; the core never does.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ActorRef {
    pub source: String,
    pub id: String,
}

impl ActorRef {
    pub fn new(source: impl Into<String>, id: impl Into<String>) -> Self {
        Self {
            source: source.into(),
            id: id.into(),
        }
    }
}

/// Thread identity. The rule that derives `id` from a native event belongs to the source.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ThreadRef {
    pub source: String,
    pub id: String,
}

impl ThreadRef {
    pub fn new(source: impl Into<String>, id: impl Into<String>) -> Self {
        Self {
            source: source.into(),
            id: id.into(),
        }
    }

    /// The thread a channel belongs to.
    ///
    /// A GitHub issue is its own thread; a Feishu group message belongs to the thread it replies
    /// in, and a direct message to the chat itself.
    pub fn for_channel(channel: &Channel) -> Self {
        match channel.source {
            Source::Github => Self {
                source: Source::Github.as_str().to_string(),
                id: format!(
                    "{}#{}",
                    channel.repository.as_deref().unwrap_or("unknown"),
                    channel.number.unwrap_or_default()
                ),
            },
            Source::Feishu => {
                let chat = channel.chat_id.as_deref().unwrap_or("unknown");
                let thread = channel
                    .thread_id
                    .as_deref()
                    .or(channel.message_id.as_deref())
                    .filter(|_| !channel.direct);
                match thread {
                    Some(thread) => Self {
                        source: Source::Feishu.as_str().to_string(),
                        id: format!("{chat}#{thread}"),
                    },
                    None => Self {
                        source: Source::Feishu.as_str().to_string(),
                        id: chat.to_string(),
                    },
                }
            }
        }
    }
}

/// The stable key of a thread across the whole domain.
pub fn thread_key(reference: &ThreadRef) -> String {
    format!("{}:{}", reference.source, reference.id)
}

/// How a trigger reached the domain, and where it went.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct TriggerDisposition {
    /// Rejected by the source scope filter before entering the domain.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub filtered: Option<crate::core::reasons::Reason>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub eval_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub decision_id: Option<String>,
    /// The tickets it reached, by subscription fan-out or attachment.
    #[serde(default)]
    pub fanout: Vec<String>,
    /// The tickets of `fanout` it reached only on a thread their executor follows for context.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub context: Vec<String>,
    /// A person, or the main session, sent it to the evaluator again.
    #[serde(default)]
    pub requeued: bool,
    /// The tickets whose executor handed it back as beyond the ticket.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub handbacks: Vec<Handback>,
    /// The tickets whose executor acknowledged or answered it.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub acked: Vec<String>,
    pub at: DateTime<Utc>,
}

/// One ticket's refusal to take a message as its work.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Handback {
    pub ticket_id: String,
    pub reason: String,
    pub at: DateTime<Utc>,
}

/// How strong an authorization is.
///
/// `explicit` comes from a person on the source's list who addressed the agent; `inferred` comes
/// from an assessment that judged a message worth work without a person having ordered it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Strength {
    Explicit,
    Inferred,
}

impl Strength {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Explicit => "explicit",
            Self::Inferred => "inferred",
        }
    }

    /// The stronger of two strengths.
    pub fn stronger(self, other: Self) -> Self {
        match (self, other) {
            (Self::Explicit, _) | (_, Self::Explicit) => Self::Explicit,
            _ => Self::Inferred,
        }
    }
}

/// The cell of a receiving scope's admission row.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum AdmissionCell {
    ListedUnaddressed,
    UnlistedAddressed,
    UnlistedUnaddressed,
}

impl AdmissionCell {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::ListedUnaddressed => "listedUnaddressed",
            Self::UnlistedAddressed => "unlistedAddressed",
            Self::UnlistedUnaddressed => "unlistedUnaddressed",
        }
    }
}

/// Whether proactive candidates are accepted, only recorded, or not admitted at all.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AcceptMode {
    Off,
    Observe,
    Auto,
}

impl AcceptMode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::Observe => "observe",
            Self::Auto => "auto",
        }
    }
}

/// How a sender addressed the agent.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Addressed {
    Mention,
    Direct,
}

/// The accept mode a candidate was observed under.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Observation {
    pub mode: AcceptMode,
}

/// How the gate admitted the trigger a mandate came from.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "via", rename_all = "camelCase")]
pub enum MandateBasis {
    /// A sender on the source's list addressed the agent.
    Addressed {
        addressed: Addressed,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        sender: Option<String>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        rules: Vec<String>,
    },
    /// A message on a thread that has tickets.
    Followup {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        authority: Option<String>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        rules: Vec<String>,
    },
    /// The cell of the receiving scope's admission row.
    Admission {
        cell: AdmissionCell,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        addressed: Option<Addressed>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        observation: Option<Observation>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        rules: Vec<String>,
    },
}

/// Immutable authorization produced by an accept decision.
///
/// Execution is bounded by it and it never changes.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Mandate {
    pub strength: Strength,
    pub policy_version: String,
    pub basis: MandateBasis,
    pub actor: ActorRef,
    /// What the work is about, for example `triage_implement`.
    pub scope: String,
}

/// The scope that lets an executor write.
pub const SCOPE_TRIAGE_IMPLEMENT: &str = "triage_implement";
/// The scope of a read-only assessment.
pub const SCOPE_TRIAGE_ANSWER: &str = "triage_answer";

impl Mandate {
    /// Whether the mandate lets an executor change files.
    ///
    /// An explicit request from a listed person may write. An inferred one may write only when
    /// the assessment that produced it says the work is an implementation; every other inferred
    /// mandate is read-only, and a worker that needs to write must ask.
    pub fn allows_write(&self) -> bool {
        // The answer scope is read-only by construction: the analysis that produced it said the
        // work is an answer, not a change. This is pc-mate's own scope — superagent has no way to
        // ask a question — so the rule belongs here rather than in the ported policy.
        if self.scope == SCOPE_TRIAGE_ANSWER {
            return false;
        }
        self.strength == Strength::Explicit || self.scope == SCOPE_TRIAGE_IMPLEMENT
    }
}

/// An active trigger evaluation on a thread; at most one exists per thread.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Evaluation {
    pub id: String,
    pub thread_key: String,
    pub trigger_ids: Vec<String>,
    /// The admissible trigger that gave the batch its strength.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub primary: Option<String>,
    pub strength: Strength,
    pub actor: ActorRef,
    pub basis: MandateBasis,
    pub policy_version: String,
    pub started_at: DateTime<Utc>,
    /// When the candidate reached the assessor's session; its deadline counts from then.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub delivered: Option<DateTime<Utc>>,
    /// Expiration timestamp, counted from delivery.
    pub deadline: DateTime<Utc>,
    /// When a processing pause began; resuming moves the deadline forward.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub paused_at: Option<DateTime<Utc>>,
}

/// Thread aggregate: the consistency boundary of an evaluation, and the holder of subscriptions.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Thread {
    pub key: String,
    pub reference: ThreadRef,
    pub created_at: DateTime<Utc>,
    /// Time of the newest trigger on the thread.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_at: Option<DateTime<Utc>>,
    /// Tickets subscribed to this thread.
    #[serde(default)]
    pub subscriptions: Vec<String>,
    /// The subscribed tickets whose executor follows the thread for read-only context.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub context: Vec<String>,
    /// Keys of threads that shared a trigger with this one.
    #[serde(default)]
    pub correlated: Vec<String>,
    /// Triggers waiting for the next evaluation.
    #[serde(default)]
    pub pending: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub evaluating: Option<Evaluation>,
    /// How many evaluations of the queued triggers expired in a row.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expired: Option<u32>,
    /// When the newest queued trigger arrived, so a burst can be batched.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pending_since: Option<DateTime<Utc>>,
    /// Source-native attributes the channels need.
    #[serde(default)]
    pub meta: serde_json::Value,
}

impl Thread {
    pub fn new(reference: ThreadRef, now: DateTime<Utc>) -> Self {
        Self {
            key: thread_key(&reference),
            reference,
            created_at: now,
            last_at: None,
            subscriptions: Vec::new(),
            context: Vec::new(),
            correlated: Vec::new(),
            pending: Vec::new(),
            evaluating: None,
            expired: None,
            pending_since: None,
            meta: serde_json::Value::Null,
        }
    }
}

/// What one evaluation ends with.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DecisionKind {
    Ignore,
    Accept,
    Reopen,
    Stop,
    Unavailable,
}

impl DecisionKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Ignore => "ignore",
            Self::Accept => "accept",
            Self::Reopen => "reopen",
            Self::Stop => "stop",
            Self::Unavailable => "unavailable",
        }
    }
}

/// Outcome of one evaluation, recorded on the thread.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Decision {
    pub id: String,
    pub eval_id: String,
    pub thread_key: String,
    pub trigger_ids: Vec<String>,
    pub policy_version: String,
    pub at: DateTime<Utc>,
    pub kind: DecisionKind,
    /// Why, by code.
    pub reason: Vec<crate::core::reasons::Reason>,
    pub strength: Strength,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ticket_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mandate: Option<Mandate>,
    /// Assessor-supplied audit data.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub audit: Option<serde_json::Value>,
    /// A person dismissed the problem an unavailable decision shows.
    #[serde(default)]
    pub dismissed: bool,
}

/// Whether a decision settled what a person's message asks for.
pub fn settled(decision: &Decision) -> bool {
    if matches!(
        decision.kind,
        DecisionKind::Stop | DecisionKind::Unavailable
    ) {
        return false;
    }
    !decision.reason.iter().any(|reason| {
        matches!(
            reason.code.as_str(),
            "stop_not_explicit" | "stop_unknown" | "routed"
        )
    })
}

/// Whether an assignment is still running.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AssignmentState {
    Pending,
    Running,
    Ended,
}

/// What an assignment reports.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReportState {
    /// Work is in progress.
    Progress,
    /// The worker waits for a trigger.
    Waiting,
    /// A result is ready.
    Ready,
    /// A person must act to unblock it.
    Blocked,
    /// The worker failed.
    Failed,
    /// Nothing is left to do.
    Dropped,
}

impl ReportState {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Progress => "progress",
            Self::Waiting => "waiting",
            Self::Ready => "ready",
            Self::Blocked => "blocked",
            Self::Failed => "failed",
            Self::Dropped => "dropped",
        }
    }
}

/// A binding between a ticket and one executor instance.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Assignment {
    pub id: String,
    pub state: AssignmentState,
    pub created_at: DateTime<Utc>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub started_at: Option<DateTime<Utc>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ended_at: Option<DateTime<Utc>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ended_reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub report: Option<AssignmentReport>,
    /// When inputs last reached the worker.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub delivered_at: Option<DateTime<Utc>>,
    /// When a turn of the worker last ended with nothing left to run for it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub idle_at: Option<DateTime<Utc>>,
    /// The stage this assignment runs: the read-only assessment or the writable implementation.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stage: Option<AssignmentStage>,
}

/// Which half of the work an assignment performs.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AssignmentStage {
    /// Read-only: the agent may look, not write.
    Assess,
    /// Writable: the agent works in its own worktree.
    Implement,
}

/// The report one assignment made.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AssignmentReport {
    pub state: ReportState,
    pub summary: String,
    pub at: DateTime<Utc>,
}

/// One input a ticket's worker has to read.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum TicketInput {
    /// A trigger on one of the ticket's threads, or attached to it.
    Trigger {
        id: String,
        trigger_id: String,
        at: DateTime<Utc>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        note: Option<String>,
        #[serde(default)]
        human: bool,
        /// It reached the ticket only on a thread its executor follows for context.
        #[serde(default)]
        context: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        read_at: Option<Option<DateTime<Utc>>>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        delivered_to: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        delivered_at: Option<DateTime<Utc>>,
    },
    /// The policy changed in a way that bears on the ticket.
    PolicyChanged {
        id: String,
        from: String,
        to: String,
        at: DateTime<Utc>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        effect: Option<PolicyEffect>,
    },
    /// A decision reopened the ticket.
    Reopen {
        id: String,
        decision_id: String,
        at: DateTime<Utc>,
    },
    /// A human's message on one of the ticket's threads resumed the ended ticket.
    Resumed {
        id: String,
        trigger_id: String,
        at: DateTime<Utc>,
    },
    /// Text the ticket's own controller queued for the worker.
    Text {
        id: String,
        text: String,
        at: DateTime<Utc>,
    },
    /// A fact another task gave the ticket: context that asks for nothing.
    Note {
        id: String,
        text: String,
        at: DateTime<Utc>,
    },
}

impl TicketInput {
    pub fn id(&self) -> &str {
        match self {
            Self::Trigger { id, .. }
            | Self::PolicyChanged { id, .. }
            | Self::Reopen { id, .. }
            | Self::Resumed { id, .. }
            | Self::Text { id, .. }
            | Self::Note { id, .. } => id,
        }
    }

    pub fn at(&self) -> DateTime<Utc> {
        match self {
            Self::Trigger { at, .. }
            | Self::PolicyChanged { at, .. }
            | Self::Reopen { at, .. }
            | Self::Resumed { at, .. }
            | Self::Text { at, .. }
            | Self::Note { at, .. } => *at,
        }
    }

    /// Whether the input is a message no person wrote.
    pub fn is_automatic(&self) -> bool {
        match self {
            Self::Note { .. } => true,
            Self::Trigger { human, .. } => !*human,
            _ => false,
        }
    }

    pub fn trigger_id(&self) -> Option<&str> {
        match self {
            Self::Trigger { trigger_id, .. } | Self::Resumed { trigger_id, .. } => Some(trigger_id),
            _ => None,
        }
    }
}

/// How a policy change bears on a ticket.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PolicyEffect {
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub rules: Vec<RuleChange>,
    #[serde(default)]
    pub proactive: bool,
    #[serde(default)]
    pub requester_allowed: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub requester: Option<ActorRef>,
}

/// One rule's change under a new policy.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RuleChange {
    pub id: String,
    pub name: String,
    pub change: RuleChangeKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub instruction: Option<String>,
}

/// Whether a rule changed or stopped applying.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RuleChangeKind {
    Changed,
    Disabled,
}

/// Who ended a ticket.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TicketEndBy {
    Executor,
    Human,
}

/// How a ticket ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TicketOutcome {
    Completed,
    Merged,
    Closed,
    Dropped,
    Stopped,
}

impl TicketOutcome {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Completed => "completed",
            Self::Merged => "merged",
            Self::Closed => "closed",
            Self::Dropped => "dropped",
            Self::Stopped => "stopped",
        }
    }
}

/// When, by whom and how a ticket ended.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TicketEnd {
    pub at: DateTime<Utc>,
    pub by: TicketEndBy,
    pub outcome: TicketOutcome,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

/// A question for a person.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Attention {
    pub id: String,
    pub question: String,
    /// The human message that raised it, whose conversation the question goes back to.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trigger_id: Option<String>,
}

/// A thread a ticket follows.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Follow {
    pub thread: String,
    pub own: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub closed: Option<FollowClose>,
}

/// How a followed thread closed.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FollowClose {
    pub at: DateTime<Utc>,
    pub outcome: FollowOutcome,
}

/// Whether a followed thread was merged or closed.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FollowOutcome {
    Merged,
    Closed,
}

/// What the executor of a ticket chose.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Execution {
    pub name: String,
    pub directory: String,
    pub assignment: String,
}

/// The triggers a ticket was accepted from.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TicketOrigin {
    pub trigger_id: String,
    pub trigger_ids: Vec<String>,
}

/// The latest failed delivery of an input to a ticket's worker.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DeliveryFailure {
    pub error: String,
    pub at: DateTime<Utc>,
}

/// The ticket aggregate: an authorized work item with its assignments, channels and inputs.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Ticket {
    pub id: String,
    pub title: String,
    pub decision_id: String,
    pub mandate: Mandate,
    /// The channels of the messages it was accepted from; its replies go to them.
    #[serde(default)]
    pub channels: Vec<Channel>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ended: Option<TicketEnd>,
    /// Open question for a person.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub attention: Option<Attention>,
    #[serde(default)]
    pub assignments: Vec<Assignment>,
    #[serde(default)]
    pub inputs: Vec<TicketInput>,
    /// Inputs not yet handed to a running assignment.
    #[serde(default)]
    pub undelivered: Vec<String>,
    /// Threads the source made the ticket follow.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub follows: Vec<Follow>,
    /// People's questions the worker answered.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub answers: Vec<String>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
    /// The triggers it was accepted from: the one that started it, and the batch it held.
    pub origin: TicketOrigin,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub execution: Option<Execution>,
    /// The latest failed delivery of an input to its worker.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub delivery: Option<DeliveryFailure>,

    // ---- pc-mate's own bookkeeping.
    /// The RFC 2919 case this ticket belongs to.
    pub case_id: String,
    /// The trigger the ticket started from.
    pub trigger: Trigger,
    /// The four-way intent analysis that accepted the work.
    pub verdict: TriageVerdict,
    /// Where the ticket stands in pc-mate's pipeline.
    pub state: TicketState,
    /// The last report the agent produced.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub report: Option<AgentReport>,
    /// The last public reply this ticket produced.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reply: Option<ReplyRecord>,
    /// When the ticket should look at itself again.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub followup_at: Option<DateTime<Utc>>,
}

impl Ticket {
    /// Whether the ticket is open: it has not ended.
    pub fn is_live(&self) -> bool {
        self.ended.is_none()
    }

    pub fn running_assignment(&self) -> Option<&Assignment> {
        self.assignments
            .iter()
            .find(|assignment| assignment.state == AssignmentState::Running)
    }

    pub fn latest_assignment(&self) -> Option<&Assignment> {
        self.assignments.last()
    }

    /// The latest report any of the ticket's assignments made.
    pub fn latest_report(&self) -> Option<&AssignmentReport> {
        self.assignments
            .iter()
            .rev()
            .find_map(|assignment| assignment.report.as_ref())
    }

    /// Until when the ticket's worker had a turn to read what reached it.
    pub fn read_until(&self, progress: bool) -> Option<DateTime<Utc>> {
        let report =
            self.assignments
                .iter()
                .rev()
                .find_map(|assignment| match &assignment.report {
                    Some(report) if progress || report.state != ReportState::Progress => {
                        Some(report.at)
                    }
                    _ => None,
                });
        let idle = self
            .assignments
            .iter()
            .filter_map(|assignment| assignment.idle_at)
            .max();
        match (report, idle) {
            (Some(report), Some(idle)) => Some(report.max(idle)),
            (Some(report), None) => Some(report),
            (None, Some(idle)) => Some(idle),
            (None, None) => None,
        }
    }

    /// Whether the ticket waits for a person: its latest assignment reported blocked or failed,
    /// and no person's message reached it since.
    pub fn waits_for_person(&self) -> bool {
        let Some(report) = self.latest_report() else {
            return false;
        };
        if !matches!(report.state, ReportState::Blocked | ReportState::Failed) {
            return false;
        }
        !self.inputs.iter().any(|input| {
            matches!(
                input,
                TicketInput::Trigger {
                    human: true,
                    context,
                    at,
                    ..
                } if !*context && *at > report.at
            )
        })
    }

    /// Whether the ticket may be retried.
    pub fn can_retry(&self) -> bool {
        self.is_live() && (self.waits_for_person() || self.delivery.is_some())
    }

    pub fn touch(&mut self, state: TicketState) {
        self.state = state;
        self.updated_at = Utc::now();
    }
}

/// The high-level stage of a ticket.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "stage", rename_all = "snake_case")]
pub enum TicketStage {
    /// Waiting on a person.
    Person { action: PersonAction },
    /// Actively working or queued.
    Working {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        queued: Option<bool>,
    },
    /// Idle between turns.
    Idle,
    /// Ended.
    Ended,
}

/// What a person is expected to do about a ticket.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PersonAction {
    Delivery,
    Answer,
    Review,
    Blocked,
    Failed,
}

impl TicketStage {
    /// Classify a ticket's stage.
    pub fn of(ticket: &Ticket) -> Self {
        if ticket.ended.is_some() {
            return Self::Ended;
        }
        if ticket.delivery.is_some() {
            return Self::Person {
                action: PersonAction::Delivery,
            };
        }
        if ticket.attention.is_some() {
            return Self::Person {
                action: PersonAction::Answer,
            };
        }
        let assignment = ticket.latest_assignment();
        let report = assignment.and_then(|assignment| assignment.report.as_ref());
        if report.map(|report| report.state) == Some(ReportState::Ready) {
            return Self::Person {
                action: PersonAction::Review,
            };
        }
        if matches!(
            report.map(|report| report.state),
            Some(ReportState::Blocked) | Some(ReportState::Failed)
        ) && ticket.waits_for_person()
        {
            return Self::Person {
                action: match report.map(|report| report.state) {
                    Some(ReportState::Failed) => PersonAction::Failed,
                    _ => PersonAction::Blocked,
                },
            };
        }
        match assignment {
            None => Self::Working { queued: Some(true) },
            Some(assignment) if assignment.state == AssignmentState::Pending => {
                Self::Working { queued: Some(true) }
            }
            Some(assignment)
                if assignment.state == AssignmentState::Ended
                    || report.map(|report| report.state) == Some(ReportState::Waiting) =>
            {
                Self::Idle
            }
            Some(_) => Self::Working { queued: None },
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mandate(strength: Strength, scope: &str) -> Mandate {
        Mandate {
            strength,
            policy_version: "v1".into(),
            basis: MandateBasis::Admission {
                cell: AdmissionCell::ListedUnaddressed,
                addressed: None,
                observation: None,
                rules: vec![],
            },
            actor: ActorRef::new("feishu", "ou_1"),
            scope: scope.into(),
        }
    }

    #[test]
    fn an_explicit_mandate_may_write_but_an_inferred_one_only_for_an_implementation() {
        assert!(mandate(Strength::Explicit, SCOPE_TRIAGE_IMPLEMENT).allows_write());
        assert!(mandate(Strength::Inferred, SCOPE_TRIAGE_IMPLEMENT).allows_write());
        // An inferred assessment that is not an implementation stays read-only.
        assert!(!mandate(Strength::Inferred, SCOPE_TRIAGE_ANSWER).allows_write());
        // An answer is an answer, whoever asked for it.
        assert!(!mandate(Strength::Explicit, SCOPE_TRIAGE_ANSWER).allows_write());
    }

    #[test]
    fn the_stronger_of_two_strengths_wins() {
        assert_eq!(
            Strength::Explicit.stronger(Strength::Inferred),
            Strength::Explicit
        );
        assert_eq!(
            Strength::Inferred.stronger(Strength::Inferred),
            Strength::Inferred
        );
    }

    #[test]
    fn a_thread_key_carries_the_source() {
        let reference = ThreadRef::new("feishu", "oc_1#om_7");
        assert_eq!(thread_key(&reference), "feishu:oc_1#om_7");
    }

    #[test]
    fn a_feishu_reply_belongs_to_the_thread_it_replies_in() {
        let channel = Channel {
            thread_id: Some("om_7".into()),
            ..Channel::feishu("oc_1", "om_9", false)
        };
        assert_eq!(ThreadRef::for_channel(&channel).id, "oc_1#om_7");
        // A direct message has no thread, so the chat is the conversation.
        let direct = Channel::feishu("oc_2", "om_8", true);
        assert_eq!(ThreadRef::for_channel(&direct).id, "oc_2");
    }
}
