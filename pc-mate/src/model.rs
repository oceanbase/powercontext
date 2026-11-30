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

#[derive(Debug, Clone, Serialize, Deserialize)]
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
            direct,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Trigger {
    pub id: String,
    pub source: Source,
    pub actor: String,
    pub at: DateTime<Utc>,
    pub text: String,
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

impl Trigger {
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
            text,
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
    ) -> Self {
        Self {
            id: format!("feishu:{message_id}"),
            source: Source::Feishu,
            actor: actor.to_string(),
            at,
            text: text.to_string(),
            url,
            channel: Channel::feishu(chat_id, message_id, direct),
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

pub fn ticket_id(trigger_id: &str) -> String {
    format!("ticket-{}", short_hash(trigger_id))
}

pub fn is_human_login(login: &str) -> bool {
    !login.ends_with("[bot]") && !login.is_empty()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TriageCategory {
    BugReport,
    FeatureRequest,
    Question,
    Other,
}

impl TriageCategory {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::BugReport => "bug_report",
            Self::FeatureRequest => "feature_request",
            Self::Question => "question",
            Self::Other => "other",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TriageDecision {
    Implement,
    Answer,
    Decline,
    NeedsInfo,
    Duplicate,
    Ignore,
}

impl TriageDecision {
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

fn default_confidence() -> f64 {
    0.8
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TriageVerdict {
    pub category: TriageCategory,
    pub decision: TriageDecision,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub priority: Priority,
    #[serde(default = "default_confidence")]
    pub confidence: f64,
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

impl TriageVerdict {
    pub fn is_actionable(&self) -> bool {
        !matches!(self.category, TriageCategory::Other)
            && !matches!(self.decision, TriageDecision::Ignore)
    }

    pub fn wants_implementation(&self) -> bool {
        matches!(self.decision, TriageDecision::Implement)
            && matches!(
                self.category,
                TriageCategory::BugReport | TriageCategory::FeatureRequest
            )
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TriageMode {
    Observe,
    Reply,
    Auto,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TriageRecord {
    pub trigger_id: String,
    pub source: Source,
    pub actor: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
    pub at: DateTime<Utc>,
    pub verdict: TriageVerdict,
    pub mode: TriageMode,
    #[serde(default)]
    pub replied: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reply_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ticket_id: Option<String>,
    #[serde(default)]
    pub implemented: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TicketState {
    Triaged,
    Implementing,
    Ready,
    Blocked,
    Failed,
    Ended,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WorktreeRecord {
    pub directory: PathBuf,
    pub branch: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub base: Option<String>,
    #[serde(default)]
    pub pushed: bool,
    #[serde(default)]
    pub removed: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReplyRecord {
    pub source: Source,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    pub text: String,
    pub at: DateTime<Utc>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Ticket {
    pub id: String,
    pub trigger: Trigger,
    pub verdict: TriageVerdict,
    pub state: TicketState,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub worktree: Option<WorktreeRecord>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub report: Option<AgentReport>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reply: Option<ReplyRecord>,
}

impl Ticket {
    pub fn new(trigger: Trigger, verdict: TriageVerdict) -> Self {
        let now = Utc::now();
        Self {
            id: ticket_id(&trigger.id),
            trigger,
            verdict,
            state: TicketState::Triaged,
            created_at: now,
            updated_at: now,
            worktree: None,
            report: None,
            reply: None,
        }
    }

    pub fn touch(&mut self, state: TicketState) {
        self.state = state;
        self.updated_at = Utc::now();
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReportState {
    #[default]
    Ready,
    Blocked,
    Failed,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Lesson {
    pub rule: String,
    pub why: String,
    #[serde(default)]
    pub evidence: String,
    #[serde(default)]
    pub section: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentReport {
    #[serde(default)]
    pub summary: String,
    #[serde(default)]
    pub state: ReportState,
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
            state: ReportState::Ready,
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
pub struct TicketSummary {
    pub id: String,
    pub state: TicketState,
    pub source: Source,
    pub actor: String,
    pub title: String,
    pub updated_at: DateTime<Utc>,
    pub ticket_dir: PathBuf,
}
