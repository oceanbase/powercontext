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
//! The vocabulary is deliberate: an *InboundEvent* is one immutable event from a source, a *Conversation* is the conversation
//! it belongs to, an *Judgement* is one assessment of a thread's queued triggers, a *Ruling* is
//! what that assessment ends with, a *Authority* is the immutable authorization an accept grants, a
//! *WorkItem* is the authorized work, and an *Delegation* is one execution of it.
//!
//! The module depends on [`crate::domain`] for pc-mate's own vocabulary (a trigger, a triage
//! verdict, a pipeline stage), and [`crate::domain`] reaches back for the thread identity a trigger
//! carries. The two modules are one domain; neither is optional.

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

pub use crate::domain::{
    AgentReport, Channel, InboundEvent, IntentVerdict, ResponseRecord, Source, WorkItemState,
};

/// Actor identity in the source's own vocabulary.
///
/// The Gatekeeper decides which actors may originate work; the kernel never does.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SenderRef {
    pub source: String,
    pub id: String,
}

impl SenderRef {
    pub fn new(source: impl Into<String>, id: impl Into<String>) -> Self {
        Self {
            source: source.into(),
            id: id.into(),
        }
    }
}

/// Conversation identity. The rule that derives `id` from a native event belongs to the source.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ConversationRef {
    pub source: String,
    pub id: String,
}

impl ConversationRef {
    pub fn new(source: impl Into<String>, id: impl Into<String>) -> Self {
        Self {
            source: source.into(),
            id: id.into(),
        }
    }

    /// The thread a channel belongs to.
    ///
    /// A GitHub issue is its own thread; a Feishu group message belongs to the conversation of the
    /// person who wrote it, and a direct message to the chat itself.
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
                // The source says who the conversation is; a thread root only says where a reply
                // was written.
                if let Some(conversation) = channel.conversation_id.as_deref() {
                    return Self {
                        source: Source::Feishu.as_str().to_string(),
                        id: conversation.to_string(),
                    };
                }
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
pub fn thread_key(reference: &ConversationRef) -> String {
    format!("{}:{}", reference.source, reference.id)
}

/// How a trigger reached the domain, and where it went.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct InboundDisposition {
    /// Rejected by the source scope filter before entering the domain.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub filtered: Option<crate::kernel::rationale::Rationale>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub judgement_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub decision_id: Option<String>,
    /// The work_items it reached, by subscription fan-out or attachment.
    #[serde(default)]
    pub fanout: Vec<String>,
    /// The work_items of `fanout` it reached only on a thread their operator follows for context.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub context: Vec<String>,
    /// A person, or the main session, sent it to the reviewer again.
    #[serde(default)]
    pub requeued: bool,
    /// The work_items whose operator handed it back as beyond the work_item.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub handbacks: Vec<ReturnHandoff>,
    /// The work_items whose operator acknowledged or answered it.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub acked: Vec<String>,
    pub at: DateTime<Utc>,
}

/// One work_item's refusal to take a message as its work.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ReturnHandoff {
    pub work_item_id: String,
    pub reason: String,
    pub at: DateTime<Utc>,
}

/// How strong an authorization is.
///
/// `explicit` comes from a person on the source's list who addressed the agent; `inferred` comes
/// from an assessment that judged a message worth work without a person having ordered it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AuthorityLevel {
    Explicit,
    Inferred,
}

impl AuthorityLevel {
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

/// The slot of a receiving scope's contact row.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum ContactSlot {
    ListedQuiet,
    UnlistedDirect,
    UnlistedQuiet,
}

impl ContactSlot {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::ListedQuiet => "listedQuiet",
            Self::UnlistedDirect => "unlistedDirect",
            Self::UnlistedQuiet => "unlistedQuiet",
        }
    }
}

/// Whether proactive candidates are accepted, only recorded, or not admitted at all.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AcceptanceMode {
    Off,
    Observe,
    Auto,
}

impl AcceptanceMode {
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
pub struct Notice {
    pub mode: AcceptanceMode,
}

/// How the gate admitted the trigger an authority came from.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "via", rename_all = "camelCase")]
pub enum AuthorityBasis {
    /// A sender on the source's list addressed the agent.
    Addressed {
        addressed: Addressed,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        sender: Option<String>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        rules: Vec<String>,
    },
    /// A message on a thread that has work items.
    Continuation {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        authority: Option<String>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        rules: Vec<String>,
    },
    /// The slot of the receiving scope's contact row.
    Contact {
        slot: ContactSlot,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        addressed: Option<Addressed>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        observation: Option<Notice>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        rules: Vec<String>,
    },
}

/// Immutable authorization produced by an accept decision.
///
/// The execution slot is bounded by it and it never changes.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Authority {
    pub strength: AuthorityLevel,
    pub policy_version: String,
    pub basis: AuthorityBasis,
    pub actor: SenderRef,
    /// What the work is about, for example `triage_implement`.
    pub scope: String,
}

/// The scope that lets an operator write.
pub const SCOPE_TRIAGE_IMPLEMENT: &str = "triage_implement";
/// The scope of a read-only assessment.
pub const SCOPE_TRIAGE_ANSWER: &str = "triage_answer";

impl Authority {
    /// Whether the authority lets an operator change files.
    ///
    /// An explicit request from a listed person may write. An inferred one may write only when
    /// the assessment that produced it says the work is an implementation; every other inferred
    /// authority is read-only, and a worker that needs to write must ask.
    pub fn allows_write(&self) -> bool {
        // The answer scope is read-only by construction: the analysis that produced it said the
        // work is an answer, not a change. This is pc-mate's own scope: the assessment can ask a
        // person a question, so the rule belongs here rather than in the shared gate.
        if self.scope == SCOPE_TRIAGE_ANSWER {
            return false;
        }
        self.strength == AuthorityLevel::Explicit || self.scope == SCOPE_TRIAGE_IMPLEMENT
    }
}

/// An active trigger judgement on a thread; at most one exists per thread.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Judgement {
    pub id: String,
    pub thread_key: String,
    pub trigger_ids: Vec<String>,
    /// The admissible trigger that gave the batch its strength.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub primary: Option<String>,
    pub strength: AuthorityLevel,
    pub actor: SenderRef,
    pub basis: AuthorityBasis,
    pub policy_version: String,
    pub started_at: DateTime<Utc>,
    /// When the candidate reached the reviewer's session; its deadline counts from then.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub delivered: Option<DateTime<Utc>>,
    /// Expiration timestamp, counted from delivery.
    pub deadline: DateTime<Utc>,
    /// When a processing pause began; resuming moves the deadline forward.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub paused_at: Option<DateTime<Utc>>,
}

/// Conversation aggregate: the consistency boundary of an judgement, and the holder of subscriptions.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Conversation {
    pub key: String,
    pub reference: ConversationRef,
    pub created_at: DateTime<Utc>,
    /// Time of the newest trigger on the thread.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_at: Option<DateTime<Utc>>,
    /// WorkItems subscribed to this thread.
    #[serde(default)]
    pub subscriptions: Vec<String>,
    /// The subscribed work_items whose operator follows the thread for read-only context.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub context: Vec<String>,
    /// Keys of threads that shared a trigger with this one.
    #[serde(default)]
    pub correlated: Vec<String>,
    /// Triggers waiting for the next judgement.
    #[serde(default)]
    pub pending: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub judging: Option<Judgement>,
    /// How many judgements of the queued triggers expired in a row.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expired: Option<u32>,
    /// When the newest queued trigger arrived, so a burst can be batched.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pending_since: Option<DateTime<Utc>>,
    /// Source-native attributes the channels need.
    #[serde(default)]
    pub meta: serde_json::Value,
}

impl Conversation {
    pub fn new(reference: ConversationRef, now: DateTime<Utc>) -> Self {
        Self {
            key: thread_key(&reference),
            reference,
            created_at: now,
            last_at: None,
            subscriptions: Vec::new(),
            context: Vec::new(),
            correlated: Vec::new(),
            pending: Vec::new(),
            judging: None,
            expired: None,
            pending_since: None,
            meta: serde_json::Value::Null,
        }
    }
}

/// What one judgement ends with.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RulingKind {
    Ignore,
    Accept,
    Reopen,
    Stop,
    Unavailable,
}

impl RulingKind {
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

/// ReviewResult of one judgement, recorded on the thread.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Ruling {
    pub id: String,
    pub judgement_id: String,
    pub thread_key: String,
    pub trigger_ids: Vec<String>,
    pub policy_version: String,
    pub at: DateTime<Utc>,
    pub kind: RulingKind,
    /// Why, by code.
    pub reason: Vec<crate::kernel::rationale::Rationale>,
    pub strength: AuthorityLevel,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub work_item_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub authority: Option<Authority>,
    /// Reviewer-supplied audit data.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub audit: Option<serde_json::Value>,
    /// A person dismissed the problem an unavailable decision shows.
    #[serde(default)]
    pub dismissed: bool,
}

/// Whether a decision settled what a person's message asks for.
pub fn settled(decision: &Ruling) -> bool {
    if matches!(decision.kind, RulingKind::Stop | RulingKind::Unavailable) {
        return false;
    }
    !decision.reason.iter().any(|reason| {
        matches!(
            reason.code.as_str(),
            "stop_not_explicit" | "stop_unknown" | "routed"
        )
    })
}

/// Whether an delegation is still running.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DelegationState {
    Pending,
    Running,
    Ended,
}

/// What an delegation reports.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RunState {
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

impl RunState {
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

/// A binding between a work_item and one operator instance.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Delegation {
    pub id: String,
    pub state: DelegationState,
    pub created_at: DateTime<Utc>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub started_at: Option<DateTime<Utc>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ended_at: Option<DateTime<Utc>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ended_reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub report: Option<DelegationSummary>,
    /// When inputs last reached the worker.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub delivered_at: Option<DateTime<Utc>>,
    /// When a turn of the worker last ended with nothing left to run for it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub idle_at: Option<DateTime<Utc>>,
    /// The stage this delegation runs: the read-only assessment or the writable implementation.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stage: Option<DelegationStage>,
}

/// Which half of the work an delegation performs.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DelegationStage {
    /// Read-only: the agent may look, not write.
    Assess,
    /// Writable: the agent works in its own worktree.
    Implement,
}

/// The report one delegation made.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DelegationSummary {
    pub state: RunState,
    pub summary: String,
    pub at: DateTime<Utc>,
}

/// One input a work_item's worker has to read.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum WorkItemInput {
    /// A trigger on one of the work_item's threads, or attached to it.
    InboundEvent {
        id: String,
        trigger_id: String,
        at: DateTime<Utc>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        note: Option<String>,
        #[serde(default)]
        human: bool,
        /// It reached the work_item only on a thread its operator follows for context.
        #[serde(default)]
        context: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        read_at: Option<Option<DateTime<Utc>>>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        delivered_to: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        delivered_at: Option<DateTime<Utc>>,
    },
    /// The policy changed in a way that bears on the work_item.
    PolicyChanged {
        id: String,
        from: String,
        to: String,
        at: DateTime<Utc>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        effect: Option<AuthorityEffect>,
    },
    /// A decision reopened the work_item.
    Reopen {
        id: String,
        decision_id: String,
        at: DateTime<Utc>,
    },
    /// A human's message on one of the work_item's threads resumed the ended work_item.
    Resumed {
        id: String,
        trigger_id: String,
        at: DateTime<Utc>,
    },
    /// Text the work_item's own controller queued for the worker.
    Text {
        id: String,
        text: String,
        at: DateTime<Utc>,
    },
    /// A fact another task gave the work_item: context that asks for nothing.
    Note {
        id: String,
        text: String,
        at: DateTime<Utc>,
    },
}

impl WorkItemInput {
    pub fn id(&self) -> &str {
        match self {
            Self::InboundEvent { id, .. }
            | Self::PolicyChanged { id, .. }
            | Self::Reopen { id, .. }
            | Self::Resumed { id, .. }
            | Self::Text { id, .. }
            | Self::Note { id, .. } => id,
        }
    }

    pub fn at(&self) -> DateTime<Utc> {
        match self {
            Self::InboundEvent { at, .. }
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
            Self::InboundEvent { human, .. } => !*human,
            _ => false,
        }
    }

    pub fn trigger_id(&self) -> Option<&str> {
        match self {
            Self::InboundEvent { trigger_id, .. } | Self::Resumed { trigger_id, .. } => {
                Some(trigger_id)
            }
            _ => None,
        }
    }
}

/// How a policy change bears on a work_item.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AuthorityEffect {
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub rules: Vec<RuleUpdate>,
    #[serde(default)]
    pub proactive: bool,
    #[serde(default)]
    pub requester_allowed: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub requester: Option<SenderRef>,
}

/// One rule's change under a new policy.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RuleUpdate {
    pub id: String,
    pub name: String,
    pub change: RuleUpdateKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub instruction: Option<String>,
}

/// Whether a rule changed or stopped applying.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RuleUpdateKind {
    Changed,
    Disabled,
}

/// Who ended a work_item.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkItemEndBy {
    Operator,
    Human,
}

/// How a work_item ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkItemOutcome {
    Completed,
    Merged,
    Closed,
    Dropped,
    Stopped,
}

impl WorkItemOutcome {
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

/// When, by whom and how a work_item ended.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkItemEnd {
    pub at: DateTime<Utc>,
    pub by: WorkItemEndBy,
    pub outcome: WorkItemOutcome,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

/// A question for a person.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PendingQuestion {
    pub id: String,
    pub question: String,
    /// The human message that raised it, whose conversation the question goes back to.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trigger_id: Option<String>,
}

/// A thread a work_item follows.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Watch {
    pub thread: String,
    pub own: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub closed: Option<WatchClose>,
}

/// How a followed thread closed.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WatchClose {
    pub at: DateTime<Utc>,
    pub outcome: WatchOutcome,
}

/// Whether a followed thread was merged or closed.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WatchOutcome {
    Merged,
    Closed,
}

/// What the operator of a work_item chose.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExecutionSlot {
    pub name: String,
    pub directory: String,
    pub delegation: String,
}

/// The triggers a work_item was accepted from.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkItemOrigin {
    pub trigger_id: String,
    pub trigger_ids: Vec<String>,
}

/// The latest failed delivery of an input to a work_item's worker.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SendFailure {
    pub error: String,
    pub at: DateTime<Utc>,
}

/// The pull request a work_item opened, and the review loop around it.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CommunityVerification {
    pub fingerprint: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub confirmed_findings: Option<Vec<String>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PullRequestState {
    /// The number GitHub gave the pull request.
    pub number: u64,
    /// Where the pull request lives.
    pub url: String,
    /// The branch the pull request carries.
    pub branch: String,
    /// How many implementation rounds the pull request has seen.
    pub round: u32,
    /// What the latest review asked for.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub findings: Vec<String>,
    /// The state of the latest review that was read.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub review: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub review_head: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub review_deadline: Option<DateTime<Utc>>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub community_verifications: Vec<CommunityVerification>,
    /// When the review is looked at again.
    ///
    /// `None` ends automatic review polling.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub next_check_at: Option<DateTime<Utc>>,
}

/// The work_item aggregate: an authorized work item with its delegations, channels and inputs.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkItem {
    pub id: String,
    pub title: String,
    pub decision_id: String,
    pub authority: Authority,
    /// The channels of the messages it was accepted from; its responses go to them.
    #[serde(default)]
    pub channels: Vec<Channel>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ended: Option<WorkItemEnd>,
    /// Open question for a person.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pending_question: Option<PendingQuestion>,
    #[serde(default)]
    pub delegations: Vec<Delegation>,
    #[serde(default)]
    pub inputs: Vec<WorkItemInput>,
    /// Inputs not yet handed to a running delegation.
    #[serde(default)]
    pub undelivered: Vec<String>,
    /// Threads the source made the work_item follow.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub follows: Vec<Watch>,
    /// People's questions the worker answered.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub answers: Vec<String>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
    /// The triggers it was accepted from: the one that started it, and the batch it held.
    pub origin: WorkItemOrigin,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub execution: Option<ExecutionSlot>,
    /// The latest failed delivery of an input to its worker.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub delivery: Option<SendFailure>,

    // ---- pc-mate's own bookkeeping.
    /// The RFC 2919 case this work_item belongs to.
    pub case_id: String,
    /// The trigger the work_item started from.
    pub trigger: InboundEvent,
    /// The four-way intent analysis that accepted the work.
    pub verdict: IntentVerdict,
    /// Where the work_item stands in pc-mate's pipeline.
    pub state: WorkItemState,
    /// The last report the agent produced.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub report: Option<AgentReport>,
    /// The last public reply this work_item produced.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reply: Option<ResponseRecord>,
    /// When the work_item should look at itself again.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub followup_at: Option<DateTime<Utc>>,
    /// How many self-scheduled re-checks this work_item has asked for.
    #[serde(default)]
    pub followups: u32,
    /// The pull request this work_item opened, when it opened one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pull_request: Option<PullRequestState>,
}

impl WorkItem {
    /// Whether the work_item is open: it has not ended.
    pub fn is_live(&self) -> bool {
        self.ended.is_none()
    }

    pub fn running_delegation(&self) -> Option<&Delegation> {
        self.delegations
            .iter()
            .find(|delegation| delegation.state == DelegationState::Running)
    }

    pub fn latest_delegation(&self) -> Option<&Delegation> {
        self.delegations.last()
    }

    /// The latest report any of the work_item's delegations made.
    pub fn latest_report(&self) -> Option<&DelegationSummary> {
        self.delegations
            .iter()
            .rev()
            .find_map(|delegation| delegation.report.as_ref())
    }

    /// Until when the work_item's worker had a turn to read what reached it.
    pub fn read_until(&self, progress: bool) -> Option<DateTime<Utc>> {
        let report =
            self.delegations
                .iter()
                .rev()
                .find_map(|delegation| match &delegation.report {
                    Some(report) if progress || report.state != RunState::Progress => {
                        Some(report.at)
                    }
                    _ => None,
                });
        let idle = self
            .delegations
            .iter()
            .filter_map(|delegation| delegation.idle_at)
            .max();
        match (report, idle) {
            (Some(report), Some(idle)) => Some(report.max(idle)),
            (Some(report), None) => Some(report),
            (None, Some(idle)) => Some(idle),
            (None, None) => None,
        }
    }

    /// Whether the work_item waits for a person: its latest delegation reported blocked or failed,
    /// and no person's message reached it since.
    pub fn waits_for_person(&self) -> bool {
        let Some(report) = self.latest_report() else {
            return false;
        };
        if !matches!(report.state, RunState::Blocked | RunState::Failed) {
            return false;
        }
        !self.inputs.iter().any(|input| {
            matches!(
                input,
                WorkItemInput::InboundEvent {
                    human: true,
                    context,
                    at,
                    ..
                } if !*context && *at > report.at
            )
        })
    }

    /// Whether the work_item asked a question that is still open.
    ///
    /// A finished work_item has nothing left to continue, so a person's next message belongs to a
    /// new assessment. A work_item that asked a question is the exception: the answer continues
    /// that work_item instead of starting another one.
    pub fn awaits_answer(&self) -> bool {
        self.pending_question.is_some()
    }

    /// Whether the work_item may be retried.
    pub fn can_retry(&self) -> bool {
        self.is_live() && (self.waits_for_person() || self.delivery.is_some())
    }

    pub fn touch(&mut self, state: WorkItemState) {
        self.state = state;
        self.updated_at = Utc::now();
    }

    /// The state an operator reads, derived from what actually happened rather than from the
    /// write-through field older records may still carry.
    pub fn lifecycle_state(&self) -> WorkItemState {
        if self.ended.is_some() {
            return WorkItemState::Ended;
        }
        match self.latest_report().map(|report| report.state) {
            Some(RunState::Failed) => WorkItemState::Failed,
            Some(RunState::Ready)
                if self
                    .delegations
                    .iter()
                    .any(|delegation| delegation.stage == Some(DelegationStage::Implement)) =>
            {
                WorkItemState::Implemented
            }
            Some(RunState::Ready) => WorkItemState::Proposed,
            Some(RunState::Dropped) => WorkItemState::Ended,
            _ => WorkItemState::Triaged,
        }
    }
}

/// The high-level stage of a work_item.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "stage", rename_all = "snake_case")]
pub enum WorkItemStage {
    /// Waiting on a person.
    Person { action: HumanAction },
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

/// What a person is expected to do about a work_item.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HumanAction {
    Delivery,
    Answer,
    Review,
    Blocked,
    Failed,
}

impl WorkItemStage {
    /// Classify a work_item's stage.
    pub fn of(work_item: &WorkItem) -> Self {
        if work_item.ended.is_some() {
            return Self::Ended;
        }
        if work_item.delivery.is_some() {
            return Self::Person {
                action: HumanAction::Delivery,
            };
        }
        if work_item.pending_question.is_some() {
            return Self::Person {
                action: HumanAction::Answer,
            };
        }
        let delegation = work_item.latest_delegation();
        let report = delegation.and_then(|delegation| delegation.report.as_ref());
        if report.map(|report| report.state) == Some(RunState::Ready) {
            return Self::Person {
                action: HumanAction::Review,
            };
        }
        if matches!(
            report.map(|report| report.state),
            Some(RunState::Blocked) | Some(RunState::Failed)
        ) && work_item.waits_for_person()
        {
            return Self::Person {
                action: match report.map(|report| report.state) {
                    Some(RunState::Failed) => HumanAction::Failed,
                    _ => HumanAction::Blocked,
                },
            };
        }
        match delegation {
            None => Self::Working { queued: Some(true) },
            Some(delegation) if delegation.state == DelegationState::Pending => {
                Self::Working { queued: Some(true) }
            }
            Some(delegation)
                if delegation.state == DelegationState::Ended
                    || report.map(|report| report.state) == Some(RunState::Waiting) =>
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

    fn authority(strength: AuthorityLevel, scope: &str) -> Authority {
        Authority {
            strength,
            policy_version: "v1".into(),
            basis: AuthorityBasis::Contact {
                slot: ContactSlot::ListedQuiet,
                addressed: None,
                observation: None,
                rules: vec![],
            },
            actor: SenderRef::new("feishu", "ou_1"),
            scope: scope.into(),
        }
    }

    #[test]
    fn an_explicit_authority_may_write_but_an_inferred_one_only_for_an_implementation() {
        assert!(authority(AuthorityLevel::Explicit, SCOPE_TRIAGE_IMPLEMENT).allows_write());
        assert!(authority(AuthorityLevel::Inferred, SCOPE_TRIAGE_IMPLEMENT).allows_write());
        // An inferred assessment that is not an implementation stays read-only.
        assert!(!authority(AuthorityLevel::Inferred, SCOPE_TRIAGE_ANSWER).allows_write());
        // An answer is an answer, whoever asked for it.
        assert!(!authority(AuthorityLevel::Explicit, SCOPE_TRIAGE_ANSWER).allows_write());
    }

    #[test]
    fn the_stronger_of_two_strengths_wins() {
        assert_eq!(
            AuthorityLevel::Explicit.stronger(AuthorityLevel::Inferred),
            AuthorityLevel::Explicit
        );
        assert_eq!(
            AuthorityLevel::Inferred.stronger(AuthorityLevel::Inferred),
            AuthorityLevel::Inferred
        );
    }

    #[test]
    fn a_thread_key_carries_the_source() {
        let reference = ConversationRef::new("feishu", "oc_1#om_7");
        assert_eq!(thread_key(&reference), "feishu:oc_1#om_7");
    }

    #[test]
    fn a_feishu_message_belongs_to_the_conversation_of_its_author() {
        let channel = Channel {
            conversation_id: Some("oc_1#alice".into()),
            thread_id: Some("om_7".into()),
            ..Channel::feishu("oc_1", "om_9", false)
        };
        assert_eq!(ConversationRef::for_channel(&channel).id, "oc_1#alice");
        // A direct message has no thread, so the chat is the conversation.
        let direct = Channel::feishu("oc_2", "om_8", true);
        assert_eq!(ConversationRef::for_channel(&direct).id, "oc_2");
    }
}
