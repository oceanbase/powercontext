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

//! Durable pending actions.
//!
//! RFC 2919 L208: a side effect that needs approval is stored as a pending action, and the approval
//! binds the target, the content and the version. L232 lists what the record holds. L180 adds that a
//! channel without buttons degrades to a typed command but runs the *same* identity check, content
//! version check and authorization flow — so a typed approval is not a weaker path.
//!
//! The consequence that matters: a reviewer approves text, not an intent. If the text changes after
//! the approval, the approval no longer applies and the action is refused rather than sent.

use std::fmt;

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

/// Full digest of the exact content. Action identity uses this; an approval binds the wider
/// envelope built by [`PendingAction::token`].
pub fn content_hash(content: &str) -> String {
    format!("{:x}", Sha256::digest(content.as_bytes()))
}

/// The short form shown in a reply and typed back by the approver.
///
/// Twelve hex characters is short enough to copy out of a comment and long enough that guessing one
/// is not a plausible way to approve something you did not read.
pub fn approval_token(content: &str) -> String {
    content_hash(content).chars().take(12).collect()
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MailboxError {
    StaleApproval { approved: String, observed: String },
    StaleVersion { proposed: u64, current: u64 },
    IllegalTransition { from: String, to: String },
    MissingEvidence { field: String },
    UnknownAction,
}

impl MailboxError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::StaleApproval { .. } => "stale_approval",
            Self::StaleVersion { .. } => "stale_version",
            Self::IllegalTransition { .. } => "illegal_transition",
            Self::MissingEvidence { .. } => "missing_evidence",
            Self::UnknownAction => "unknown_action",
        }
    }
}

impl fmt::Display for MailboxError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::StaleApproval { approved, observed } => write!(
                formatter,
                "the approval named {approved} but the content is {observed}"
            ),
            Self::StaleVersion { proposed, current } => write!(
                formatter,
                "the action was written for case version {proposed}, but the current version is {current}"
            ),
            Self::IllegalTransition { from, to } => {
                write!(formatter, "an action cannot move from {from} to {to}")
            }
            Self::MissingEvidence { field } => write!(formatter, "the action is missing {field}"),
            Self::UnknownAction => write!(formatter, "no pending action carries that id"),
        }
    }
}

impl std::error::Error for MailboxError {}

/// Where a side effect goes. Values are plain data so the record survives a restart.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", tag = "kind")]
pub enum ActionTarget {
    GithubIssue {
        repository: String,
        title: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        origin: Option<crate::domain::Channel>,
        /// The person who asked for the issue. The result notification mentions them, and a topic
        /// group has no other way to know who is waiting for it.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        requester: Option<String>,
        /// Whether the request was written in English; the status notifications follow it.
        ///
        /// Omitted when false so a target written before this field existed keeps its exact
        /// encoding: the approval token and digest bind the serialized target.
        #[serde(default, skip_serializing_if = "is_false")]
        english: bool,
    },
    GithubComment {
        repository: String,
        number: u64,
    },
    GithubLabels {
        repository: String,
        number: u64,
        labels: Vec<String>,
    },
    ChannelMessage {
        chat_id: String,
    },
}

/// Serde helper: keep the field out of the encoding when it carries its default.
fn is_false(value: &bool) -> bool {
    !*value
}

impl ActionTarget {
    /// Operator-readable form written to the audit record.
    pub fn describe(&self) -> String {
        match self {
            Self::GithubIssue {
                repository, title, ..
            } => {
                format!("github issue {repository}: {title}")
            }
            Self::GithubComment { repository, number } => {
                format!("github comment {repository}#{number}")
            }
            Self::GithubLabels {
                repository,
                number,
                labels,
            } => format!("github labels {repository}#{number}: {}", labels.join(",")),
            Self::ChannelMessage { chat_id } => format!("channel message {chat_id}"),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ActionStatus {
    /// Queued, waiting for a maintainer's approval.
    Pending,
    Approved,
    /// The approved request has started leaving the process. A crash here is indeterminate and
    /// must be reconciled, never re-approved into a second send.
    Sending,
    Sent,
    /// The request left the process and the outcome is not known. Never resent blindly.
    Unknown,
    Failed,
    /// The problem was resolved before anyone approved this, so it must never be published.
    Cancelled,
}

impl ActionStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Pending => "pending",
            Self::Approved => "approved",
            Self::Sending => "sending",
            Self::Sent => "sent",
            Self::Unknown => "unknown",
            Self::Failed => "failed",
            Self::Cancelled => "cancelled",
        }
    }

    pub fn parse(raw: &str) -> Option<Self> {
        Some(match raw {
            "pending" => Self::Pending,
            "approved" => Self::Approved,
            "sending" => Self::Sending,
            "sent" => Self::Sent,
            "unknown" => Self::Unknown,
            "failed" => Self::Failed,
            "cancelled" => Self::Cancelled,
            _ => return None,
        })
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PendingAction {
    pub id: String,
    pub case_id: String,
    pub target: ActionTarget,
    /// Exactly what will be published. Stored so a reviewer approves the text, not a summary of it.
    pub content: String,
    pub content_hash: String,
    pub status: ActionStatus,
    /// The case version this exact content was written against. A later state change invalidates it.
    pub case_version: u64,
    pub approved_by: Option<String>,
    pub approved_hash: Option<String>,
    pub approved_case_version: Option<u64>,
    pub remote_id: Option<String>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

impl PendingAction {
    pub fn new(
        id: impl Into<String>,
        case_id: impl Into<String>,
        case_version: u64,
        target: ActionTarget,
        content: impl Into<String>,
        now: DateTime<Utc>,
    ) -> Self {
        let content = content.into();
        Self {
            id: id.into(),
            case_id: case_id.into(),
            content_hash: content_hash(&content),
            content,
            target,
            status: ActionStatus::Pending,
            case_version,
            approved_by: None,
            approved_hash: None,
            approved_case_version: None,
            remote_id: None,
            created_at: now,
            updated_at: now,
        }
    }

    pub fn token(&self) -> String {
        approval_token(&self.approval_envelope())
    }

    /// Everything the reviewer is approving, in a stable order.
    ///
    /// Hashing only the body let a changed target or case version keep the old token valid. The
    /// envelope binds the case identity, the destination and the exact content together.
    fn approval_envelope(&self) -> String {
        let target =
            serde_json::to_string(&self.target).expect("ActionTarget is a plain serializable enum");
        format!(
            "{}\n{}\n{}\n{}",
            self.case_id, self.case_version, target, self.content
        )
    }

    fn approval_digest(&self) -> String {
        content_hash(&self.approval_envelope())
    }

    /// Approve the exact envelope the reviewer saw: target, case version and content.
    pub fn approve(
        &mut self,
        approver: &str,
        expected_token: &str,
        current_case_version: u64,
        now: DateTime<Utc>,
    ) -> Result<(), MailboxError> {
        if current_case_version != self.case_version {
            return Err(MailboxError::StaleVersion {
                proposed: self.case_version,
                current: current_case_version,
            });
        }
        if approver.trim().is_empty() {
            return Err(MailboxError::MissingEvidence {
                field: "approver".to_string(),
            });
        }
        if !self.token().eq_ignore_ascii_case(expected_token.trim()) {
            return Err(MailboxError::StaleApproval {
                approved: expected_token.trim().to_string(),
                observed: self.token(),
            });
        }
        // `Approved` is included so a crash between approval and send can be finished by approving
        // the same unchanged text again. A different token still fails the content check first.
        if !matches!(
            self.status,
            ActionStatus::Pending | ActionStatus::Failed | ActionStatus::Approved
        ) {
            return Err(MailboxError::IllegalTransition {
                from: self.status.as_str().to_string(),
                to: ActionStatus::Approved.as_str().to_string(),
            });
        }
        self.status = ActionStatus::Approved;
        self.approved_by = Some(approver.trim().to_string());
        self.approved_hash = Some(self.approval_digest());
        self.approved_case_version = Some(self.case_version);
        self.updated_at = now;
        Ok(())
    }

    /// Retire the action because the problem it was written for no longer needs it.
    ///
    /// Only an action that never left the process can be retired: `Sent` has a remote id to keep, and
    /// `Unknown` may or may not have been created, so calling either "cancelled" would assert
    /// something this service cannot know.
    pub fn cancel(&mut self, now: DateTime<Utc>) -> Result<(), MailboxError> {
        match self.status {
            ActionStatus::Pending | ActionStatus::Approved | ActionStatus::Failed => {}
            other => {
                return Err(MailboxError::IllegalTransition {
                    from: other.as_str().to_string(),
                    to: ActionStatus::Cancelled.as_str().to_string(),
                });
            }
        }
        self.status = ActionStatus::Cancelled;
        self.updated_at = now;
        Ok(())
    }

    /// Check the action may still go out: approved, unchanged, and not already in an unknown state.
    pub fn ready_to_send(&self) -> Result<(), MailboxError> {
        match self.status {
            ActionStatus::Approved => {}
            other => {
                return Err(MailboxError::IllegalTransition {
                    from: other.as_str().to_string(),
                    to: ActionStatus::Sent.as_str().to_string(),
                });
            }
        }
        let approved = self.approved_hash.clone().unwrap_or_default();
        let observed = self.approval_digest();
        if approved != observed {
            return Err(MailboxError::StaleApproval { approved, observed });
        }
        if self.approved_case_version != Some(self.case_version) {
            return Err(MailboxError::StaleVersion {
                proposed: self.case_version,
                current: self.approved_case_version.unwrap_or_default(),
            });
        }
        Ok(())
    }

    pub fn mark_sent(&mut self, remote_id: Option<&str>, now: DateTime<Utc>) {
        self.status = ActionStatus::Sent;
        if let Some(remote_id) = remote_id {
            self.remote_id = Some(remote_id.to_string());
        }
        self.updated_at = now;
    }

    /// Record that the request is leaving before any bytes are handed to the network.
    ///
    /// This closes the restart window where GitHub accepted a write but the process died before
    /// `mark_sent`: after this point a second approval is an illegal transition, so recovery reports
    /// the action for reconciliation instead of duplicating the public write.
    pub fn mark_sending(&mut self, now: DateTime<Utc>) -> Result<(), MailboxError> {
        if self.status != ActionStatus::Approved {
            return Err(MailboxError::IllegalTransition {
                from: self.status.as_str().to_string(),
                to: ActionStatus::Sending.as_str().to_string(),
            });
        }
        self.status = ActionStatus::Sending;
        self.updated_at = now;
        Ok(())
    }

    /// The request was handed off but the response was lost. Recorded, never resent blindly.
    pub fn mark_unknown(&mut self, now: DateTime<Utc>) {
        self.status = ActionStatus::Unknown;
        self.updated_at = now;
    }

    pub fn mark_failed(&mut self, now: DateTime<Utc>) {
        self.status = ActionStatus::Failed;
        self.updated_at = now;
    }
}

/// A typed approval read out of a message.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ApprovalInput {
    pub action_id: String,
    /// The content digest the approver read. Required: approving without naming what was read is
    /// approving whatever the service happens to hold now.
    pub token: String,
}

/// Parse an approval command (`approve <action-id> <token>` and its Chinese spelling) out of a
/// message.
///
/// Strict on purpose. A message that merely contains the approval word must not approve anything,
/// and a trailing word after an otherwise complete command is a different sentence, not an approval,
/// so it is refused rather than read generously.
pub fn parse_approval(text: &str) -> Option<ApprovalInput> {
    // A Feishu group message must mention the bot to reach the parser, so the mention is dropped
    // before the strict match. Cutting it here rather than at the call site keeps every entry point
    // — adapter, replay and test — on the same rule.
    let trimmed = crate::util::strip_leading_mention(text).trim();
    let rest = trimmed
        .strip_prefix("确认写入 ")
        .or_else(|| trimmed.strip_prefix("approve "))?;
    let mut parts = rest.split_whitespace();
    let action_id = parts.next()?;
    let token = parts.next()?;
    if parts.next().is_some() {
        return None;
    }
    if !is_action_id(action_id) || !is_approval_token(token) {
        return None;
    }
    Some(ApprovalInput {
        action_id: action_id.to_string(),
        token: token.to_string(),
    })
}

fn is_action_id(value: &str) -> bool {
    let mut chars = value.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    if !(first.is_ascii_alphanumeric() || first == '_') {
        return false;
    }
    chars.all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
}

fn is_approval_token(value: &str) -> bool {
    value.len() >= 8 && value.chars().all(|ch| ch.is_ascii_hexdigit())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn action() -> PendingAction {
        PendingAction::new(
            "act_1",
            "CASE-001",
            1,
            ActionTarget::GithubIssue {
                repository: "oceanbase/powercontext".to_string(),
                title: "startup fails after upgrade".to_string(),
                origin: None,
                requester: None,
                english: false,
            },
            "body",
            Utc::now(),
        )
    }

    #[test]
    fn a_target_written_before_the_language_field_keeps_its_encoding() {
        // A pre-upgrade record has no `origin`, `requester` or `english`. Re-serializing it must
        // produce the same bytes, because the approval token and digest bind this encoding.
        let legacy = r#"{"kind":"github_issue","repository":"oceanbase/powercontext","title":"startup fails"}"#;
        let target: ActionTarget = serde_json::from_str(legacy).unwrap();
        assert_eq!(serde_json::to_string(&target).unwrap(), legacy);
        assert!(matches!(
            target,
            ActionTarget::GithubIssue {
                requester: None,
                english: false,
                ..
            }
        ));
    }

    #[test]
    fn approval_is_bound_to_the_reviewed_content() {
        let mut action = action();
        let stale = approval_token("something else");
        assert_eq!(
            action
                .approve("ou_maintainer", &stale, 1, Utc::now())
                .expect_err("expected this call to fail")
                .code(),
            "stale_approval"
        );
        assert_eq!(action.status, ActionStatus::Pending);
    }

    #[test]
    fn the_token_binds_the_target_and_case_version() {
        let action = action();
        let mut moved = action.clone();
        moved.target = ActionTarget::GithubComment {
            repository: "oceanbase/powercontext".to_string(),
            number: 1,
        };
        assert_ne!(action.token(), moved.token());

        let mut bumped = action.clone();
        bumped.case_version += 1;
        assert_ne!(action.token(), bumped.token());
    }

    #[test]
    fn changing_the_target_after_approval_invalidates_it() {
        let mut action = action();
        let token = action.token();
        action
            .approve("ou_maintainer", &token, 1, Utc::now())
            .expect("approve");
        action.target = ActionTarget::GithubComment {
            repository: "oceanbase/powercontext".to_string(),
            number: 1,
        };
        assert_eq!(
            action
                .ready_to_send()
                .expect_err("expected this call to fail")
                .code(),
            "stale_approval"
        );
    }

    #[test]
    fn editing_after_approval_invalidates_it() {
        let mut action = action();
        let token = action.token();
        action
            .approve("ou_maintainer", &token, 1, Utc::now())
            .expect("approve");
        action.content.push_str(" and more");
        action.content_hash = content_hash(&action.content);
        assert_eq!(
            action
                .ready_to_send()
                .expect_err("expected this call to fail")
                .code(),
            "stale_approval"
        );
    }

    #[test]
    fn an_unapproved_action_cannot_be_sent() {
        let action = action();
        assert_eq!(
            action
                .ready_to_send()
                .expect_err("expected this call to fail")
                .code(),
            "illegal_transition"
        );
    }

    #[test]
    fn a_stale_case_version_cannot_be_approved() {
        let mut action = action();
        let token = action.token();
        assert_eq!(
            action
                .approve("ou_maintainer", &token, 2, Utc::now())
                .expect_err("expected this call to fail")
                .code(),
            "stale_version"
        );
        assert_eq!(action.status, ActionStatus::Pending);
    }

    #[test]
    fn an_approved_action_can_be_finished_by_approving_it_again() {
        let now = Utc::now();
        let mut action = action();
        let token = action.token();
        action
            .approve("ou_maintainer", &token, 1, now)
            .expect("approve");
        // The send failed before any bytes left. Re-approving the same text is the recovery path.
        action
            .approve("ou_maintainer", &token, 1, now)
            .expect("approve again");
        action.ready_to_send().expect("ready");
    }

    #[test]
    fn an_unknown_outcome_is_not_resent() {
        let mut action = action();
        let token = action.token();
        action
            .approve("ou_maintainer", &token, 1, Utc::now())
            .expect("approve");
        action.mark_unknown(Utc::now());
        assert_eq!(
            action
                .ready_to_send()
                .expect_err("expected this call to fail")
                .code(),
            "illegal_transition"
        );
    }

    #[test]
    fn a_started_send_cannot_be_reapproved_into_a_second_write() {
        let mut action = action();
        let token = action.token();
        action
            .approve("ou_maintainer", &token, 1, Utc::now())
            .expect("approve");
        action.mark_sending(Utc::now()).expect("mark sending");
        assert_eq!(action.status, ActionStatus::Sending);
        assert_eq!(
            action
                .approve("ou_maintainer", &token, 1, Utc::now())
                .expect_err("a send already started")
                .code(),
            "illegal_transition"
        );
        assert!(action.ready_to_send().is_err());
        // A definite failure may be retried; only an in-flight request is fenced off.
        action.mark_failed(Utc::now());
        action
            .approve("ou_maintainer", &token, 1, Utc::now())
            .expect("failed sends can be retried");
    }

    #[test]
    fn an_approved_and_unchanged_action_may_go_out() {
        let mut action = action();
        let token = action.token();
        action
            .approve("ou_maintainer", &token, 1, Utc::now())
            .expect("approve");
        action.ready_to_send().expect("ready");
        action.mark_sent(Some("https://example/1"), Utc::now());
        assert_eq!(action.status, ActionStatus::Sent);
        assert_eq!(action.remote_id.as_deref(), Some("https://example/1"));
    }

    #[test]
    fn the_token_is_short_enough_to_copy_and_still_bound_to_the_content() {
        let action = action();
        assert_eq!(action.token().len(), 12);
        assert_ne!(action.token(), approval_token("other content"));
        assert!(action.token().chars().all(|ch| ch.is_ascii_hexdigit()));
    }

    #[test]
    fn a_typed_approval_names_the_action_and_the_text_that_was_read() {
        let parsed = parse_approval("确认写入 act_1 0a1b2c3d4e5f").expect("approval");
        assert_eq!(parsed.action_id, "act_1");
        assert_eq!(parsed.token, "0a1b2c3d4e5f");

        let english = parse_approval("approve act-2 0A1B2C3D").expect("approval");
        assert_eq!(english.action_id, "act-2");
    }

    #[test]
    fn an_approval_without_a_token_or_with_extra_words_is_refused() {
        // No token: the approver did not say what they read.
        assert_eq!(parse_approval("确认写入 act_1"), None);
        // A trailing word makes it a different sentence.
        assert_eq!(parse_approval("确认写入 act_1 0a1b2c3d4e5f 快点"), None);
        // Chatter that happens to contain the command is not an approval.
        assert_eq!(
            parse_approval("我觉得可以确认写入 act_1 0a1b2c3d4e5f"),
            None
        );
        // A too-short token would be guessable.
        assert_eq!(parse_approval("确认写入 act_1 abc"), None);
        // A non-hex token is not a digest.
        assert_eq!(parse_approval("确认写入 act_1 zzzzzzzz"), None);
    }

    #[test]
    fn only_an_action_that_never_left_the_process_can_be_cancelled() {
        let now = Utc::now();
        let mut pending = action();
        pending.cancel(now).expect("cancel pending");
        assert_eq!(pending.status, ActionStatus::Cancelled);
        // Cancelling twice is not an error state, it is a second attempt at the same result.
        assert_eq!(
            pending.cancel(now).expect_err("already cancelled").code(),
            "illegal_transition"
        );

        // A sent action has a remote id: calling it cancelled would hide a real issue.
        let mut sent = action();
        sent.approve("alice", &sent.token(), 1, now)
            .expect("approve");
        sent.mark_sent(Some("https://example/1"), now);
        assert_eq!(
            sent.cancel(now)
                .expect_err("sent cannot be cancelled")
                .code(),
            "illegal_transition"
        );

        // An unknown outcome is exactly the state where this service does not know.
        let mut unknown = action();
        unknown
            .approve("alice", &unknown.token(), 1, now)
            .expect("approve");
        unknown.mark_unknown(now);
        assert!(unknown.cancel(now).is_err());
        assert_eq!(unknown.status, ActionStatus::Unknown);
    }
}
