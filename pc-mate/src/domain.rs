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

use std::path::PathBuf;

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Source {
    Github,
    Feishu,
}

impl Source {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Github => "github",
            Self::Feishu => "feishu",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Channel {
    pub source: Source,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub repository: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub number: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub chat_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub message_id: Option<String>,
    /// Root message of a Feishu thread. A reply keeps its own `message_id` for delivery and
    /// deduplication, while the case follows the root so a resolution finds the original report.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub thread_id: Option<String>,
    /// The conversation a message belongs to when the source keys it by the person rather than by
    /// a thread.
    ///
    /// A Feishu group has no thread of its own, so the conversation is the person talking in that
    /// chat: the messages that continue a request and the answer to a question the bot asked
    /// belong to the same one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub conversation_id: Option<String>,
    #[serde(default)]
    pub direct: bool,
}

impl Channel {
    pub fn github(repository: impl Into<String>, number: u64) -> Self {
        Self {
            source: Source::Github,
            repository: Some(repository.into()),
            number: Some(number),
            chat_id: None,
            message_id: None,
            thread_id: None,
            conversation_id: None,
            direct: false,
        }
    }

    pub fn feishu(chat_id: impl Into<String>, message_id: impl Into<String>, direct: bool) -> Self {
        Self {
            source: Source::Feishu,
            repository: None,
            number: None,
            chat_id: Some(chat_id.into()),
            message_id: Some(message_id.into()),
            thread_id: None,
            conversation_id: None,
            direct,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct InboundEvent {
    pub id: String,
    pub source: Source,
    pub actor: String,
    pub at: DateTime<Utc>,
    /// The threads this event belongs to. The first is the primary thread that hosts its
    /// judgement; the others are threads the same event was seen on.
    #[serde(default)]
    pub threads: Vec<crate::kernel::entities::ConversationRef>,
    /// Everything the model is shown: the issue title and body plus the latest comment, or the
    /// Feishu message. Assembled context, not a verbatim sentence anyone typed.
    pub text: String,
    /// The message the actor actually sent, kept verbatim so a command is read from what was said
    /// rather than from the assembled context around it. `None` means the actor's own text is not
    /// separable from `text`; command parsing then falls back to `text`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
    pub channel: Channel,
    #[serde(default)]
    pub human: bool,
    #[serde(default)]
    pub addressed: bool,
    #[serde(default)]
    pub meta: serde_json::Value,
}

impl InboundEvent {
    /// The text a typed command is parsed from.
    ///
    /// A command is one sentence a person wrote. On GitHub that is the latest comment, never the
    /// title-and-body context the model reads; on Feishu it is the message with its mention
    /// normalized. Falls back to `text` when the source cannot separate the two.
    pub fn command_text(&self) -> &str {
        crate::util::strip_leading_mention(self.message.as_deref().unwrap_or(&self.text))
    }

    /// The thread this trigger belongs to.
    pub fn thread(&self) -> Option<&crate::kernel::entities::ConversationRef> {
        self.threads.first()
    }

    /// Whether the trigger addressed the agent, and how.
    pub fn addressed_kind(&self) -> Option<crate::kernel::entities::Addressed> {
        if !self.addressed {
            return None;
        }
        match self.source {
            Source::Feishu => {
                let direct = self
                    .meta
                    .get("direct")
                    .and_then(serde_json::Value::as_bool)
                    .unwrap_or(false);
                Some(if direct {
                    crate::kernel::entities::Addressed::Direct
                } else {
                    crate::kernel::entities::Addressed::Mention
                })
            }
            // A GitHub notification is the platform's own delivery of the comment, so it is
            // treated as a mention.
            Source::Github => Some(crate::kernel::entities::Addressed::Mention),
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn github(
        repository: &str,
        number: u64,
        title: &str,
        body: &str,
        actor: &str,
        at: DateTime<Utc>,
        url: Option<String>,
        updated_at: &str,
        latest_comment_id: Option<u64>,
        message: Option<String>,
    ) -> Self {
        let id = github_trigger_id(repository, number, updated_at, latest_comment_id);
        let text = if body.trim().is_empty() {
            title.to_string()
        } else {
            format!("{title}\n\n{body}")
        };
        Self {
            id,
            source: Source::Github,
            actor: actor.to_string(),
            at,
            threads: vec![crate::kernel::entities::ConversationRef::for_channel(
                &Channel::github(repository, number),
            )],
            text,
            message,
            url,
            channel: Channel::github(repository, number),
            human: is_human_login(actor),
            addressed: true,
            meta: serde_json::json!({
                "repository": repository,
                "number": number,
                "updated_at": updated_at,
                "latest_comment_id": latest_comment_id,
            }),
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn feishu(
        chat_id: &str,
        message_id: &str,
        actor: &str,
        text: &str,
        at: DateTime<Utc>,
        direct: bool,
        mentioned: bool,
        url: Option<String>,
        root_id: Option<String>,
        message: Option<String>,
    ) -> Self {
        let mut channel = Channel::feishu(chat_id, message_id, direct);
        channel.thread_id = root_id.clone().filter(|root| !root.is_empty() && !direct);
        // A group conversation is the person talking in it. Their follow-up messages, and the
        // answer to a question the bot asked them, belong to the same conversation; a thread root
        // only says where a reply was written.
        if !direct {
            channel.conversation_id = Some(format!("{chat_id}#{actor}"));
        }
        Self {
            id: format!("feishu:{message_id}"),
            source: Source::Feishu,
            actor: actor.to_string(),
            at,
            threads: vec![crate::kernel::entities::ConversationRef::for_channel(
                &channel,
            )],
            text: text.to_string(),
            // The source removes the bot's structured mention before it expands display names, so
            // this stays a command a parser can read even when that name contains a space.
            message: message.or_else(|| Some(text.to_string())),
            url,
            channel,
            human: true,
            addressed: direct || mentioned,
            meta: serde_json::json!({
                "chat_id": chat_id,
                "message_id": message_id,
                "direct": direct,
                "mentioned": mentioned,
                "root_id": root_id,
            }),
        }
    }
}

pub fn github_trigger_id(
    repository: &str,
    number: u64,
    updated_at: &str,
    latest_comment_id: Option<u64>,
) -> String {
    let comment = latest_comment_id
        .map(|id| id.to_string())
        .unwrap_or_else(|| "none".to_string());
    format!("github:{repository}:{number}:{updated_at}:{comment}")
}

pub fn short_hash(value: &str) -> String {
    let digest = Sha256::digest(value.as_bytes());
    hex::encode(&digest[..6])
}

pub fn work_item_id(trigger_id: &str) -> String {
    format!("work_item-{}", short_hash(trigger_id))
}

pub fn is_human_login(login: &str) -> bool {
    !login.ends_with("[bot]") && !login.is_empty()
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum IntentCategory {
    BugReport,
    FeatureRequest,
    Question,
    #[default]
    Other,
}

impl IntentCategory {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::BugReport => "bug_report",
            Self::FeatureRequest => "feature_request",
            Self::Question => "question",
            Self::Other => "other",
        }
    }

    /// The kind a name stands for.
    ///
    /// A name this build does not know is not an error. The vocabulary is configuration, so a
    /// model may answer with an intent the configuration added and this build cannot act on
    /// yet; such an intent is `other`, which is what an unknown name is worth here.
    pub fn from_name(name: &str) -> Self {
        match name.trim() {
            "bug_report" => Self::BugReport,
            "feature_request" => Self::FeatureRequest,
            "question" => Self::Question,
            _ => Self::Other,
        }
    }
}

impl<'de> Deserialize<'de> for IntentCategory {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        let raw = String::deserialize(deserializer)?;
        Ok(Self::from_name(&raw))
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum IntentDecision {
    Implement,
    Answer,
    Decline,
    NeedsInfo,
    Duplicate,
    #[default]
    Ignore,
}

impl IntentDecision {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Implement => "implement",
            Self::Answer => "answer",
            Self::Decline => "decline",
            Self::NeedsInfo => "needs_info",
            Self::Duplicate => "duplicate",
            Self::Ignore => "ignore",
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Priority {
    High,
    #[default]
    Medium,
    Low,
}

/// The four pieces of evidence #2899 requires before a report may become a tracking issue.
///
/// Each field is a plain string: the report is written by a person or by an agent reading a person's
/// message, and a missing field must be distinguishable from a field saying "not applicable".
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Evidence {
    #[serde(default)]
    pub version: String,
    #[serde(default)]
    pub reproduction: String,
    #[serde(default, rename = "expectedActual")]
    pub expected_actual: String,
    #[serde(default)]
    pub logs: String,
}

impl Evidence {
    /// The fields that are still empty, named the way the reply names them.
    pub fn missing(&self) -> Vec<&'static str> {
        let mut missing = Vec::new();
        if self.version.trim().is_empty() {
            missing.push("版本");
        }
        if self.reproduction.trim().is_empty() {
            missing.push("复现步骤");
        }
        if self.expected_actual.trim().is_empty() {
            missing.push("期望与实际");
        }
        if self.logs.trim().is_empty() {
            missing.push("日志");
        }
        missing
    }

    pub fn is_complete(&self) -> bool {
        self.missing().is_empty()
    }

    pub fn present_count(&self) -> usize {
        4 - self.missing().len()
    }
}

/// What #2899's confidence gate permits. The thresholds are on its own 0–10 scale.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ConfidenceGate {
    /// `≥ 8` with all four evidence fields: a tracking issue may be drafted.
    File,
    /// `2 ≤ score < 8`, or `≥ 8` without complete evidence: a draft stays in the thread and a person
    /// confirms it.
    Draft,
    /// `< 2`: say the evidence is insufficient. Never guess, never file.
    Insufficient,
}

impl ConfidenceGate {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::File => "file",
            Self::Draft => "draft",
            Self::Insufficient => "insufficient",
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct IntentVerdict {
    pub category: IntentCategory,
    pub decision: IntentDecision,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub priority: Priority,
    /// A response that omits the field gets zero, not a guess.
    ///
    /// The default used to be 0.8, which `confidence_score` turns into exactly the filing threshold:
    /// a malformed verdict with a plan and four evidence fields could become a filing proposal
    /// without the model ever assessing its confidence. Zero lands in `Insufficient` instead.
    #[serde(default)]
    pub confidence: f64,
    #[serde(default)]
    pub evidence: Evidence,
    #[serde(default)]
    pub analysis: String,
    #[serde(default)]
    pub plan: String,
    #[serde(default)]
    pub reply: String,
    #[serde(default)]
    pub labels: Vec<String>,
    #[serde(default)]
    pub reason: String,
}

impl IntentVerdict {
    /// #2899 states the gate on a 0–10 scale; the model answer is a 0–1 probability.
    pub fn confidence_score(&self) -> f64 {
        self.confidence.clamp(0.0, 1.0) * 10.0
    }

    /// Which action the confidence gate allows.
    ///
    /// High confidence alone is not enough to file: #2899 requires the four evidence fields as well,
    /// so a confident verdict with an empty evidence block is a draft, not a filing.
    pub fn gate(&self) -> ConfidenceGate {
        let score = self.confidence_score();
        if score < 2.0 {
            return ConfidenceGate::Insufficient;
        }
        if score >= 8.0 && self.evidence.is_complete() {
            ConfidenceGate::File
        } else {
            ConfidenceGate::Draft
        }
    }

    pub fn is_actionable(&self) -> bool {
        !matches!(self.category, IntentCategory::Other)
            && !matches!(self.decision, IntentDecision::Ignore)
    }

    pub fn wants_implementation(&self) -> bool {
        matches!(self.decision, IntentDecision::Implement)
            && matches!(
                self.category,
                IntentCategory::BugReport | IntentCategory::FeatureRequest
            )
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum IntentMode {
    Observe,
    Response,
    Auto,
}

impl IntentMode {
    /// The name the configuration reads and the records write.
    ///
    /// The name is the mode's own spelling in every place: the configuration reads
    /// `response`, the triage record writes `response`, and the authority gate labels a policy
    /// `response`. A second spelling here would drift from the configuration without anything
    /// failing, so the test below holds the three together.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Observe => "observe",
            Self::Response => "response",
            Self::Auto => "auto",
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IntentRecord {
    pub trigger_id: String,
    pub source: Source,
    pub actor: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
    pub at: DateTime<Utc>,
    pub verdict: IntentVerdict,
    pub mode: IntentMode,
    #[serde(default)]
    pub replied: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reply_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub work_item_id: Option<String>,
    #[serde(default)]
    pub implemented: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkItemState {
    Triaged,
    /// A read-only analysis produced an implementation plan and handed it to a person. This is the
    /// terminal state of a task that stops after triage and analysis.
    Proposed,
    /// The agent implemented the task inside the case's own Git worktree. The branch is local:
    /// pushing, opening a pull request and merging remain a person's work.
    Implemented,
    Failed,
    Ended,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ResponseRecord {
    pub source: Source,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    pub text: String,
    pub at: DateTime<Utc>,
}

/// The reviews of a pull request that have been read already.
///
/// GitHub keeps every review and every comment a reviewer leaves on a pull request, and reports
/// all of them every time they are asked for. A review loop that reads them again and again
/// needs to know which ones it has seen: without that, the findings of the first round are handed
/// to the implementation of the second round, the implementation changes nothing the reviewer
/// asked about, and the loop spends its round budget without ever settling.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct SeenReviews {
    /// The ids of the reviews that were read.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub review_ids: Vec<u64>,
    /// The ids of the review comments that were read.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub comment_ids: Vec<u64>,
}

impl SeenReviews {
    /// Whether a review was read already.
    pub fn saw_review(&self, id: u64) -> bool {
        self.review_ids.contains(&id)
    }

    /// Whether a review comment was read already.
    pub fn saw_comment(&self, id: u64) -> bool {
        self.comment_ids.contains(&id)
    }

    /// Whether nothing was read yet.
    pub fn is_empty(&self) -> bool {
        self.review_ids.is_empty() && self.comment_ids.is_empty()
    }

    /// Take the ids of another reading into account.
    pub fn merge(&mut self, other: &SeenReviews) {
        for id in &other.review_ids {
            if !self.review_ids.contains(id) {
                self.review_ids.push(*id);
            }
        }
        for id in &other.comment_ids {
            if !self.comment_ids.contains(id) {
                self.comment_ids.push(*id);
            }
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RunState {
    #[default]
    Ready,
    Blocked,
    Failed,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Lesson {
    pub rule: String,
    pub why: String,
    #[serde(default)]
    pub evidence: String,
    #[serde(default)]
    pub section: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AgentReport {
    #[serde(default)]
    pub summary: String,
    #[serde(default)]
    pub state: RunState,
    #[serde(default)]
    pub details: String,
    #[serde(default)]
    pub prs: Vec<String>,
    #[serde(default)]
    pub question: String,
    #[serde(default)]
    pub lesson: Option<Lesson>,
    #[serde(default, rename = "noLessonReason")]
    pub no_lesson_reason: String,
    #[serde(default)]
    pub notes: String,
    #[serde(default, rename = "followupAfterSeconds")]
    pub followup_after_seconds: Option<u64>,
}

impl Default for AgentReport {
    fn default() -> Self {
        Self {
            summary: String::new(),
            state: RunState::Ready,
            details: String::new(),
            prs: Vec::new(),
            question: String::new(),
            lesson: None,
            no_lesson_reason: String::new(),
            notes: String::new(),
            followup_after_seconds: None,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WorkItemSummary {
    pub id: String,
    pub state: WorkItemState,
    pub source: Source,
    pub actor: String,
    pub title: String,
    pub updated_at: DateTime<Utc>,
    pub work_item_dir: PathBuf,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_mode_is_spelled_the_same_way_in_the_configuration_and_in_the_records() {
        for mode in [IntentMode::Observe, IntentMode::Response, IntentMode::Auto] {
            let spelled = mode.as_str();
            // The configuration reads the mode by this name.
            let parsed: IntentMode = serde_yaml::from_str(spelled).expect("the mode is read back");
            assert_eq!(parsed, mode);
            // The records write it by the same name.
            let written = serde_json::to_string(&mode).expect("the mode is written");
            assert_eq!(written, format!("\"{spelled}\""));
        }
    }

    fn verdict(confidence: f64, evidence: Evidence) -> IntentVerdict {
        IntentVerdict {
            category: IntentCategory::BugReport,
            decision: IntentDecision::Implement,
            title: "startup fails after upgrade".into(),
            priority: Priority::High,
            confidence,
            evidence,
            analysis: String::new(),
            plan: String::new(),
            reply: String::new(),
            labels: Vec::new(),
            reason: String::new(),
        }
    }

    fn complete_evidence() -> Evidence {
        Evidence {
            version: "1.6.0 / linux-amd64".into(),
            reproduction: "upgrade, then start".into(),
            expected_actual: "expected a clean start, saw exit 1".into(),
            logs: "paste#L12".into(),
        }
    }

    #[test]
    fn the_confidence_gate_uses_the_2899_scale() {
        assert_eq!(
            verdict(0.1, complete_evidence()).gate(),
            ConfidenceGate::Insufficient
        );
        assert_eq!(
            verdict(0.5, complete_evidence()).gate(),
            ConfidenceGate::Draft
        );
        assert_eq!(
            verdict(0.9, complete_evidence()).gate(),
            ConfidenceGate::File
        );
    }

    #[test]
    fn high_confidence_without_evidence_is_a_draft_not_a_filing() {
        // #2899 requires the four evidence fields as well as the score, so confidence alone must not
        // open the filing path.
        assert_eq!(
            verdict(0.95, Evidence::default()).gate(),
            ConfidenceGate::Draft
        );
        assert_eq!(
            verdict(
                0.95,
                Evidence {
                    logs: "one line".into(),
                    ..Default::default()
                }
            )
            .gate(),
            ConfidenceGate::Draft
        );
    }

    #[test]
    fn a_verdict_that_omits_confidence_cannot_file() {
        // The default was 0.8, which is exactly the filing threshold once scaled to ten. A model
        // response without the field therefore looked confident and could become a filing.
        let parsed: IntentVerdict = serde_json::from_str(
            r#"{
                "category": "bug_report",
                "decision": "implement",
                "plan": "bump the lock file",
                "evidence": {
                    "version": "1.6.0",
                    "reproduction": "upgrade",
                    "expectedActual": "clean start",
                    "logs": "paste#L12"
                }
            }"#,
        )
        .expect("verdict without confidence");
        assert_eq!(parsed.confidence, 0.0);
        assert_eq!(parsed.gate(), ConfidenceGate::Insufficient);
    }

    #[test]
    fn missing_evidence_is_named_in_the_order_people_look_for_it() {
        let missing = Evidence {
            version: "1.6.0".into(),
            ..Default::default()
        }
        .missing();
        assert_eq!(missing, vec!["复现步骤", "期望与实际", "日志"]);
        assert!(!Evidence::default().is_complete());
        assert_eq!(Evidence::default().present_count(), 0);
        assert_eq!(complete_evidence().present_count(), 4);
    }

    #[test]
    fn a_question_is_never_implemented() {
        let mut question = verdict(1.0, complete_evidence());
        question.category = IntentCategory::Question;
        question.decision = IntentDecision::Answer;
        assert!(!question.wants_implementation());
        // Even a mistaken `implement` decision on a question does not open the implementation path.
        question.decision = IntentDecision::Implement;
        assert!(!question.wants_implementation());
    }
}
