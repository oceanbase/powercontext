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

//! The deterministic case state machine.
//!
//! RFC 2919 separates a *delivery* from a *case*. A work_item says "this message was triaged"; a case
//! says "this problem is still open, and here is why". Two rules follow from the RFC and drive this
//! module:
//!
//! 1. An external fact — issue closed, pull request merged, release published — is recorded and never
//!    treated as a resolution (L216). Only an explicit confirmation from the reporter, or a
//!    maintainer's verification evidence, resolves a case (L218).
//! 2. Every accepted state change bumps `version`, so a confirmation that addressed an older version
//!    is rejected instead of silently applied (L218, L235).
//!
//! Nothing here calls a model or a platform. A state that depends on a model's opinion would not be
//! deterministic, and the RFC's point is that this part is.

use std::fmt;

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

use crate::domain::{short_hash, Channel, Source};
use crate::util::strip_leading_mention;

/// The identity of the conversation a case follows.
///
/// Keyed by the conversation, not by the message: consecutive messages about the same problem must
/// land on the same case, or a reporter's confirmation would open a second one instead of
/// resolving the first.
pub fn case_key(channel: &Channel) -> String {
    match channel.source {
        Source::Github => format!(
            "github:{}#{}",
            channel.repository.as_deref().unwrap_or("unknown"),
            channel.number.unwrap_or_default()
        ),
        // A group chat holds unrelated problems, so the person talking in it — not the chat —
        // identifies the case. A direct message has no other party, and there the chat is the
        // conversation.
        Source::Feishu => {
            let conversation = channel.chat_id.as_deref().unwrap_or("unknown");
            // The source says who the conversation is; a thread root only says where a reply was
            // written.
            if let Some(id) = channel.conversation_id.as_deref() {
                return format!("feishu:{id}");
            }
            let thread = channel
                .thread_id
                .as_deref()
                .or(channel.message_id.as_deref())
                .filter(|_| !channel.direct)
                .unwrap_or("");
            if thread.is_empty() {
                format!("feishu:{conversation}")
            } else {
                format!("feishu:{conversation}#{thread}")
            }
        }
    }
}

pub fn case_id(key: &str) -> String {
    format!("CASE-{}", short_hash(key))
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CaseError {
    /// `resolved` is reached through [`Case::resolve`], never by a bare transition.
    RequiresConfirmation,
    MissingEvidence {
        field: String,
    },
    MissingReason {
        state: String,
    },
    IllegalTransition {
        from: String,
        to: String,
    },
    /// The confirmation addressed a case version that is no longer current.
    StaleVersion {
        expected: u64,
        actual: u64,
    },
    OwnerUnknown,
}

impl CaseError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::RequiresConfirmation => "requires_confirmation",
            Self::MissingEvidence { .. } => "missing_evidence",
            Self::MissingReason { .. } => "missing_reason",
            Self::IllegalTransition { .. } => "illegal_transition",
            Self::StaleVersion { .. } => "stale_version",
            Self::OwnerUnknown => "owner_unknown",
        }
    }
}

impl fmt::Display for CaseError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::RequiresConfirmation => write!(
                formatter,
                "resolving a case requires an explicit confirmation, not a transition"
            ),
            Self::MissingEvidence { field } => {
                write!(formatter, "the confirmation is missing {field}")
            }
            Self::MissingReason { state } => {
                write!(formatter, "entering {state} requires a concrete reason")
            }
            Self::IllegalTransition { from, to } => {
                write!(formatter, "a case cannot move from {from} to {to}")
            }
            Self::StaleVersion { expected, actual } => write!(
                formatter,
                "the confirmation addressed case version {expected}, current is {actual}"
            ),
            Self::OwnerUnknown => write!(formatter, "an owner must be a verified maintainer"),
        }
    }
}

impl std::error::Error for CaseError {}

/// `open -> investigating -> waiting_reporter -> resolved`, with `paused` reachable from the open
/// states and `investigating` reachable again from `waiting_reporter` and `resolved`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CaseState {
    Open,
    Investigating,
    /// Covers both "needs more information" and "needs verification"; the reason says which.
    WaitingReporter,
    Resolved,
    Paused,
}

impl CaseState {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Open => "open",
            Self::Investigating => "investigating",
            Self::WaitingReporter => "waiting_reporter",
            Self::Resolved => "resolved",
            Self::Paused => "paused",
        }
    }

    pub fn parse(raw: &str) -> Option<Self> {
        Some(match raw {
            "open" => Self::Open,
            "investigating" => Self::Investigating,
            "waiting_reporter" => Self::WaitingReporter,
            "resolved" => Self::Resolved,
            "paused" => Self::Paused,
            _ => return None,
        })
    }

    /// Whether the RFC allows this move. `resolved` is deliberately absent as a target: it needs a
    /// confirmation, so it is reached through [`Case::resolve`] only.
    pub fn allows(self, to: Self) -> bool {
        use CaseState::{Investigating, Open, Paused, Resolved, WaitingReporter};
        matches!(
            (self, to),
            (Open, Investigating | WaitingReporter | Paused)
                | (Investigating, WaitingReporter | Paused)
                | (WaitingReporter, Investigating | Paused)
                // A resolved case reopens when the problem comes back, which is a real report, not a
                // reopening of the old confirmation.
                | (Resolved, Investigating)
                | (Paused, Investigating)
        )
    }
}

/// An explicit resolution record. History is appended, never rewritten: a correction after a
/// confirmation is a second record, and the first one stays readable.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Confirmation {
    /// Verified platform identity of the confirmer. A display name never decides this.
    pub confirmer: String,
    pub confirmed_at: DateTime<Utc>,
    /// Version and environment the verification ran on.
    pub verification: String,
    /// What the confirmer observed, in their words.
    pub statement: String,
    /// Message, log or check that supports the statement.
    pub evidence: String,
    /// The case version this confirmation addressed.
    pub case_version: u64,
}

/// A linked external fact. Recording one never changes the case state.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FactKind {
    IssueOpened,
    IssueClosed,
    PullRequestOpened,
    PullRequestClosed,
    PullRequestMerged,
    ReleasePublished,
}

impl FactKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::IssueOpened => "issue_opened",
            Self::IssueClosed => "issue_closed",
            Self::PullRequestOpened => "pull_request_opened",
            Self::PullRequestClosed => "pull_request_closed",
            Self::PullRequestMerged => "pull_request_merged",
            Self::ReleasePublished => "release_published",
        }
    }

    pub fn parse(raw: &str) -> Option<Self> {
        Some(match raw {
            "issue_opened" => Self::IssueOpened,
            "issue_closed" => Self::IssueClosed,
            "pull_request_opened" => Self::PullRequestOpened,
            "pull_request_closed" => Self::PullRequestClosed,
            "pull_request_merged" => Self::PullRequestMerged,
            "release_published" => Self::ReleasePublished,
            _ => return None,
        })
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LinkedFact {
    pub kind: FactKind,
    /// `owner/repo#123`, a tag, or a repository-relative reference.
    pub reference: String,
    pub observed_at: DateTime<Utc>,
    /// Claimed state as read from the authoritative platform.
    pub state: String,
}

/// What happened to the recorded fact for one reference.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FactChange {
    Recorded,
    /// A late, older observation arrived after a newer one. The newer state is kept, so an
    /// out-of-order webhook cannot move a linked issue or pull request backwards.
    IgnoredStale,
}

/// The tracked problem.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Case {
    pub id: String,
    /// The conversation key this case follows, so a follow-up message finds it again.
    pub key: String,
    pub state: CaseState,
    /// Bumped on every accepted state change; guards stale confirmations.
    pub version: u64,
    pub owner: Option<String>,
    pub next_step: Option<String>,
    /// Required while `waiting_reporter`: it covers both "needs information" and "needs verification".
    pub waiting_reason: Option<String>,
    pub confirmations: Vec<Confirmation>,
    pub facts: Vec<LinkedFact>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

impl Case {
    pub fn new(key: &str, now: DateTime<Utc>) -> Self {
        Self {
            id: case_id(key),
            key: key.to_string(),
            state: CaseState::Open,
            version: 1,
            owner: None,
            next_step: None,
            waiting_reason: None,
            confirmations: Vec::new(),
            facts: Vec::new(),
            created_at: now,
            updated_at: now,
        }
    }

    pub fn is_terminal(&self) -> bool {
        self.state == CaseState::Resolved
    }

    /// Move to a state the RFC allows.
    ///
    /// `resolved` and `waiting_reporter` carry extra requirements, so they are rejected here and must
    /// go through [`Case::resolve`] and [`Case::wait_for_reporter`]. A caller that cannot express the
    /// requirement must not reach the state.
    pub fn transition(
        &mut self,
        to: CaseState,
        reason: Option<&str>,
        now: DateTime<Utc>,
    ) -> Result<(), CaseError> {
        if to == CaseState::Resolved {
            return Err(CaseError::RequiresConfirmation);
        }
        if to == CaseState::WaitingReporter {
            return Err(CaseError::MissingReason {
                state: "waiting_reporter".to_string(),
            });
        }
        self.apply(to, reason, now)
    }

    /// Enter `waiting_reporter` with the concrete reason the RFC requires.
    pub fn wait_for_reporter(&mut self, reason: &str, now: DateTime<Utc>) -> Result<(), CaseError> {
        if reason.trim().is_empty() {
            return Err(CaseError::MissingReason {
                state: "waiting_reporter".to_string(),
            });
        }
        self.apply(CaseState::WaitingReporter, Some(reason), now)?;
        self.waiting_reason = Some(reason.trim().to_string());
        Ok(())
    }

    /// Replace the reason a case is waiting, without a state change.
    ///
    /// A second message in the same thread can ask for something different; the RFC requires that the
    /// reason be concrete, so keeping the old one would describe a request nobody made.
    pub fn update_waiting_reason(
        &mut self,
        reason: &str,
        now: DateTime<Utc>,
    ) -> Result<(), CaseError> {
        if reason.trim().is_empty() {
            return Err(CaseError::MissingReason {
                state: "waiting_reporter".to_string(),
            });
        }
        if self.state != CaseState::WaitingReporter {
            return Err(CaseError::IllegalTransition {
                from: self.state.as_str().to_string(),
                to: CaseState::WaitingReporter.as_str().to_string(),
            });
        }
        self.waiting_reason = Some(reason.trim().to_string());
        self.next_step = Some(reason.trim().to_string());
        self.updated_at = now;
        Ok(())
    }

    /// Resolve with an explicit confirmation.
    ///
    /// Rejected when any required field is empty, when the confirmation addressed another version,
    /// or when the current state cannot reach `resolved`. Silence, a thumbs-up, a model's own
    /// judgement and a successful tool call all fail to produce a `Confirmation`, which is the
    /// mechanism — not a convention.
    pub fn resolve(
        &mut self,
        confirmation: Confirmation,
        now: DateTime<Utc>,
    ) -> Result<(), CaseError> {
        for (field, value) in [
            ("confirmer", confirmation.confirmer.as_str()),
            ("verification", confirmation.verification.as_str()),
            ("statement", confirmation.statement.as_str()),
            ("evidence", confirmation.evidence.as_str()),
        ] {
            if value.trim().is_empty() {
                return Err(CaseError::MissingEvidence {
                    field: field.to_string(),
                });
            }
        }
        if confirmation.case_version != self.version {
            return Err(CaseError::StaleVersion {
                expected: confirmation.case_version,
                actual: self.version,
            });
        }
        if !matches!(
            self.state,
            CaseState::Investigating | CaseState::WaitingReporter
        ) {
            return Err(CaseError::IllegalTransition {
                from: self.state.as_str().to_string(),
                to: CaseState::Resolved.as_str().to_string(),
            });
        }
        self.confirmations.push(confirmation);
        self.state = CaseState::Resolved;
        self.version += 1;
        self.waiting_reason = None;
        self.updated_at = now;
        Ok(())
    }

    /// Record a platform fact. State and `version` are untouched: a merged pull request is progress,
    /// not proof, and an out-of-order observation cannot roll the recorded state backwards.
    pub fn record_fact(
        &mut self,
        fact: LinkedFact,
        now: DateTime<Utc>,
    ) -> Result<FactChange, CaseError> {
        if fact.reference.trim().is_empty() {
            return Err(CaseError::MissingEvidence {
                field: "reference".to_string(),
            });
        }
        // One reference carries its latest observation. Re-reading the platform replaces the state
        // instead of appending a second, contradictory fact; the earlier state stays in the audit log.
        match self
            .facts
            .iter_mut()
            .find(|existing| existing.reference == fact.reference)
        {
            Some(existing) if existing.observed_at > fact.observed_at => {
                Ok(FactChange::IgnoredStale)
            }
            Some(existing) => {
                *existing = fact;
                self.updated_at = now;
                Ok(FactChange::Recorded)
            }
            None => {
                self.facts.push(fact);
                self.updated_at = now;
                Ok(FactChange::Recorded)
            }
        }
    }

    /// Claim by a verified maintainer. The model never gets to invent one, and an unclaimed case says
    /// so instead of showing a guessed owner.
    pub fn claim(&mut self, maintainer: &str, now: DateTime<Utc>) -> Result<(), CaseError> {
        if maintainer.trim().is_empty() {
            return Err(CaseError::OwnerUnknown);
        }
        self.owner = Some(maintainer.trim().to_string());
        self.updated_at = now;
        self.version += 1;
        Ok(())
    }

    pub fn set_next_step(&mut self, next_step: &str, now: DateTime<Utc>) {
        self.next_step = Some(next_step.trim().to_string());
        self.updated_at = now;
    }

    fn apply(
        &mut self,
        to: CaseState,
        reason: Option<&str>,
        now: DateTime<Utc>,
    ) -> Result<(), CaseError> {
        if to == self.state || !self.state.allows(to) {
            return Err(CaseError::IllegalTransition {
                from: self.state.as_str().to_string(),
                to: to.as_str().to_string(),
            });
        }
        if to == CaseState::Paused && reason.map(|value| value.trim().is_empty()).unwrap_or(true) {
            return Err(CaseError::MissingReason {
                state: "paused".to_string(),
            });
        }
        self.state = to;
        self.version += 1;
        self.updated_at = now;
        if to != CaseState::WaitingReporter {
            self.waiting_reason = None;
        }
        Ok(())
    }
}

/// A resolution a reporter or maintainer typed out, with the evidence the RFC requires.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfirmationInput {
    /// The case version the confirmer was looking at. A stale confirmation must not resolve a
    /// problem whose state changed after the command was written.
    pub case_version: u64,
    /// Version and environment the verification ran on, e.g. `1.6.0 / linux-amd64`.
    pub verification: String,
    /// What the confirmer observed, in their words.
    pub statement: String,
    /// A message link, log path or check that supports the statement.
    pub evidence: String,
}

/// The result of reading a resolution out of a message.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConfirmationAttempt {
    /// Every auditable field is present.
    Complete(ConfirmationInput),
    /// The command was used but fields are missing; the reply names them instead of guessing.
    Incomplete(Vec<&'static str>),
}

/// Parse a resolution command with version, environment, result and evidence fields out of a
/// message; the Chinese and English spellings are both accepted.
///
/// Deliberately not fuzzy. A sentence that merely contains a resolution phrase must never resolve a
/// case, and a confirmation missing the version, the observation or the evidence is reported as
/// incomplete rather than completed with invented values.
pub fn parse_confirmation(text: &str) -> Option<ConfirmationAttempt> {
    let body = strip_leading_mention(text);
    let mut rest = body.trim();
    let command = rest.split_whitespace().next()?;
    if !matches!(command, "确认解决" | "确认已解决" | "confirm-resolved") {
        return None;
    }
    rest = rest[command.len()..].trim_start();

    let mut version = String::new();
    let mut environment = String::new();
    let mut statement = String::new();
    let mut evidence = String::new();
    let mut case_version = String::new();
    for (key, value) in key_values(rest) {
        match key {
            "版本" | "version" => version = value,
            "环境" | "env" | "environment" => environment = value,
            "结果" | "result" | "statement" => statement = value,
            "证据" | "evidence" | "link" | "链接" => evidence = value,
            "问题版本" | "caseVersion" | "case-version" | "case_version" => {
                case_version = value
            }
            // An unknown key is kept in the observation so nothing the confirmer wrote is dropped.
            _ => {
                if !statement.is_empty() {
                    statement.push(' ');
                }
                statement.push_str(&format!("{key}={value}"));
            }
        }
    }

    let verification = match (version.trim().is_empty(), environment.trim().is_empty()) {
        (false, false) => format!("{} / {}", version.trim(), environment.trim()),
        (false, true) => version.trim().to_string(),
        (true, false) => environment.trim().to_string(),
        (true, true) => String::new(),
    };

    let mut missing = Vec::new();
    if verification.is_empty() {
        missing.push("版本/环境");
    }
    if case_version.trim().is_empty() {
        missing.push("问题版本");
    }
    if statement.trim().is_empty() {
        missing.push("结果");
    }
    if evidence.trim().is_empty() {
        missing.push("证据");
    }
    if !missing.is_empty() {
        return Some(ConfirmationAttempt::Incomplete(missing));
    }
    let Ok(case_version) = case_version.trim().parse::<u64>() else {
        return Some(ConfirmationAttempt::Incomplete(vec!["问题版本"]));
    };
    Some(ConfirmationAttempt::Complete(ConfirmationInput {
        case_version,
        verification,
        statement: statement.trim().to_string(),
        evidence: evidence.trim().to_string(),
    }))
}

/// A case number the reporter typed. It routes the message; it grants no authorization.
pub fn mentioned_case(text: &str) -> Option<String> {
    text.split(|ch: char| !(ch.is_ascii_alphanumeric() || ch == '-'))
        .find_map(|token| {
            let digits = token.strip_prefix("CASE-")?;
            if digits.is_empty() || !digits.chars().all(|ch| ch.is_ascii_hexdigit()) {
                return None;
            }
            Some(token.to_string())
        })
}

/// Split `key=value` pairs where a value may contain spaces up to the next known key.
fn key_values(text: &str) -> Vec<(&str, String)> {
    const KEYS: [&str; 16] = [
        "版本",
        "version",
        "环境",
        "env",
        "environment",
        "结果",
        "result",
        "statement",
        "证据",
        "evidence",
        "link",
        "链接",
        "问题版本",
        "caseVersion",
        "case-version",
        "case_version",
    ];
    let mut pairs = Vec::new();
    let mut cursor = 0usize;
    while cursor < text.len() {
        let rest = &text[cursor..];
        let Some(eq) = rest.find('=') else { break };
        let key = rest[..eq].split_whitespace().next_back();
        let value_start = cursor + eq + 1;
        let value_end = next_key_start(&text[value_start..], &KEYS)
            .map(|offset| value_start + offset)
            .unwrap_or(text.len());
        if let Some(key) = key {
            pairs.push((key, text[value_start..value_end].trim().to_string()));
        }
        cursor = value_end;
    }
    pairs
}

fn next_key_start(text: &str, keys: &[&str]) -> Option<usize> {
    let mut best: Option<usize> = None;
    for key in keys {
        let mut from = 0usize;
        while let Some(found) = text[from..].find(key) {
            let start = from + found;
            let before_ok = start == 0 || text[..start].ends_with(char::is_whitespace);
            let after = &text[start + key.len()..];
            if before_ok && after.starts_with('=') {
                best = Some(best.map_or(start, |current: usize| current.min(start)));
                break;
            }
            from = start + key.len();
        }
    }
    best
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::domain::Channel;

    fn case() -> Case {
        Case::new("feishu:oc_1", Utc::now())
    }

    fn confirmation(version: u64) -> Confirmation {
        Confirmation {
            confirmer: "ou_maintainer".to_string(),
            confirmed_at: Utc::now(),
            verification: "1.6.0 / macOS".to_string(),
            statement: "starts cleanly".to_string(),
            evidence: "om_42".to_string(),
            case_version: version,
        }
    }

    #[test]
    fn a_case_is_keyed_by_the_conversation_nothing_else() {
        // Two messages of one person must resolve to one case, or a reporter's confirmation would
        // open a second case instead of resolving the first.
        let group = Channel {
            conversation_id: Some("oc_1#alice".to_string()),
            ..Channel::feishu("oc_1", "om_7", false)
        };
        assert_eq!(case_key(&group), "feishu:oc_1#alice");
        // A reply has its own message id, but the conversation of the person still identifies the
        // case.
        let reply = Channel {
            conversation_id: Some("oc_1#alice".to_string()),
            thread_id: Some("om_7".to_string()),
            ..Channel::feishu("oc_1", "om_9", false)
        };
        assert_eq!(case_key(&reply), "feishu:oc_1#alice");
        // A direct message has no thread, so the chat is the conversation.
        let direct = Channel::feishu("oc_2", "om_8", true);
        assert_eq!(case_key(&direct), "feishu:oc_2");
        let github = Channel::github("oceanbase/powercontext", 42);
        assert_eq!(case_key(&github), "github:oceanbase/powercontext#42");
        assert!(case_id("github:oceanbase/powercontext#42").starts_with("CASE-"));
    }

    #[test]
    fn happy_path_reaches_resolved_only_through_confirmation() {
        let mut case = case();
        let now = Utc::now();
        case.transition(CaseState::Investigating, None, now)
            .expect("open -> investigating");
        case.wait_for_reporter("need version and log", now)
            .expect("investigating -> waiting_reporter");
        case.transition(CaseState::Investigating, None, now)
            .expect("waiting_reporter -> investigating");
        let version = case.version;
        case.resolve(confirmation(version), now).expect("resolve");
        assert_eq!(case.state, CaseState::Resolved);
        assert_eq!(case.confirmations.len(), 1);
        assert!(case.is_terminal());
    }

    #[test]
    fn a_bare_transition_cannot_resolve() {
        let mut case = case();
        let now = Utc::now();
        case.transition(CaseState::Investigating, None, now)
            .expect("investigate");
        let error = case
            .transition(CaseState::Resolved, Some("looks fixed"), now)
            .expect_err("expected this call to fail");
        assert_eq!(error.code(), "requires_confirmation");
    }

    #[test]
    fn merged_pull_request_never_resolves_a_case() {
        let mut case = case();
        let now = Utc::now();
        case.transition(CaseState::Investigating, None, now)
            .expect("investigate");
        let before = (case.state, case.version);
        case.record_fact(
            LinkedFact {
                kind: FactKind::PullRequestMerged,
                reference: "oceanbase/powercontext#2919".to_string(),
                observed_at: now,
                state: "merged".to_string(),
            },
            now,
        )
        .expect("record");
        assert_eq!((case.state, case.version), before);
    }

    #[test]
    fn a_late_older_observation_does_not_roll_a_fact_back() {
        let mut case = case();
        let now = Utc::now();
        case.transition(CaseState::Investigating, None, now)
            .expect("investigate");
        case.record_fact(
            LinkedFact {
                kind: FactKind::PullRequestMerged,
                reference: "oceanbase/powercontext#2919".to_string(),
                observed_at: now,
                state: "merged".to_string(),
            },
            now,
        )
        .expect("record");
        let late = LinkedFact {
            kind: FactKind::PullRequestOpened,
            reference: "oceanbase/powercontext#2919".to_string(),
            observed_at: now - chrono::Duration::minutes(5),
            state: "open".to_string(),
        };
        assert_eq!(
            case.record_fact(late, now).expect("record"),
            FactChange::IgnoredStale
        );
        assert_eq!(case.facts.len(), 1);
        assert_eq!(case.facts[0].state, "merged");
    }

    #[test]
    fn a_stale_confirmation_is_rejected() {
        let mut case = case();
        let now = Utc::now();
        case.transition(CaseState::Investigating, None, now)
            .expect("investigate");
        let stale = case.version - 1;
        let error = case
            .resolve(confirmation(stale), now)
            .expect_err("expected this call to fail");
        assert_eq!(error.code(), "stale_version");
        // The rejected confirmation is not appended: history only records what was accepted.
        assert!(case.confirmations.is_empty());
    }

    #[test]
    fn a_parsed_confirmation_for_an_older_version_cannot_resolve_the_case() {
        let mut case = case();
        let now = Utc::now();
        case.transition(CaseState::Investigating, None, now)
            .expect("investigate");
        let current = case.version;
        let parsed = parse_confirmation(&format!(
            "确认解决 问题版本={} 版本=1.6.0 环境=linux-amd64 结果=启动正常 证据=om_1",
            current - 1
        ));
        let Some(ConfirmationAttempt::Complete(input)) = parsed else {
            panic!("expected a complete confirmation");
        };
        assert_eq!(
            case.resolve(
                Confirmation {
                    confirmer: "ou_maintainer".to_string(),
                    confirmed_at: now,
                    verification: input.verification,
                    statement: input.statement,
                    evidence: input.evidence,
                    case_version: input.case_version,
                },
                now
            )
            .expect_err("expected this call to fail")
            .code(),
            "stale_version"
        );
        assert_eq!(case.state, CaseState::Investigating);
    }

    #[test]
    fn a_confirmation_without_evidence_cannot_resolve() {
        let mut case = case();
        let now = Utc::now();
        case.transition(CaseState::Investigating, None, now)
            .expect("investigate");
        let version = case.version;
        let mut empty = confirmation(version);
        empty.evidence = "  ".to_string();
        assert_eq!(
            case.resolve(empty, now)
                .expect_err("expected this call to fail")
                .code(),
            "missing_evidence"
        );
        assert_eq!(case.state, CaseState::Investigating);
    }

    #[test]
    fn a_new_reason_does_not_need_a_state_change_but_needs_to_be_concrete() {
        let mut waiting = case();
        let now = Utc::now();
        waiting.wait_for_reporter("缺少版本", now).expect("wait");
        let version = waiting.version;
        waiting
            .update_waiting_reason("缺少日志", now)
            .expect("update");
        assert_eq!(waiting.waiting_reason.as_deref(), Some("缺少日志"));
        assert_eq!(waiting.version, version);
        assert_eq!(
            waiting
                .update_waiting_reason("  ", now)
                .expect_err("expected this call to fail")
                .code(),
            "missing_reason"
        );
        // Updating the reason of a case that is not waiting is not a move the RFC defines.
        let mut investigating = case();
        investigating
            .transition(CaseState::Investigating, None, now)
            .expect("investigate");
        assert_eq!(
            investigating
                .update_waiting_reason("缺少日志", now)
                .expect_err("expected this call to fail")
                .code(),
            "illegal_transition"
        );
    }

    #[test]
    fn waiting_requires_a_reason_and_pause_requires_one_too() {
        let mut case = case();
        let now = Utc::now();
        assert_eq!(
            case.wait_for_reporter("  ", now)
                .expect_err("expected this call to fail")
                .code(),
            "missing_reason"
        );
        assert_eq!(
            case.transition(CaseState::Paused, None, now)
                .expect_err("expected this call to fail")
                .code(),
            "missing_reason"
        );
    }

    #[test]
    fn illegal_moves_are_refused() {
        let mut case = case();
        let now = Utc::now();
        case.wait_for_reporter("need info", now).expect("wait");
        // waiting_reporter -> open is not a move the RFC defines.
        assert_eq!(
            case.transition(CaseState::Open, None, now)
                .expect_err("expected this call to fail")
                .code(),
            "illegal_transition"
        );
        let version = case.version;
        case.resolve(confirmation(version), now).expect("resolve");
        // A resolved case reopens as an investigation, never as "waiting for the reporter".
        assert_eq!(
            case.wait_for_reporter("verify again", now)
                .expect_err("expected this call to fail")
                .code(),
            "illegal_transition"
        );
        case.transition(CaseState::Investigating, None, now)
            .expect("resolved -> investigating on a reproduction");
        assert_eq!(case.state, CaseState::Investigating);
        // The earlier confirmation is still readable; reopening is not a rewrite.
        assert_eq!(case.confirmations.len(), 1);
    }

    #[test]
    fn an_unclaimed_case_shows_no_owner_and_claiming_bumps_the_version() {
        let mut case = case();
        assert!(case.owner.is_none());
        let before = case.version;
        case.claim("ou_maintainer", Utc::now()).expect("claim");
        assert_eq!(case.owner.as_deref(), Some("ou_maintainer"));
        assert_eq!(case.version, before + 1);
        assert_eq!(
            case.claim("   ", Utc::now())
                .expect_err("expected this call to fail")
                .code(),
            "owner_unknown"
        );
    }

    #[test]
    fn a_complete_confirmation_carries_every_auditable_field() {
        let parsed = parse_confirmation(
            "确认解决 问题版本=3 版本=1.6.0 环境=linux-amd64 结果=升级后启动正常 证据=https://feishu.example/om_5",
        );
        assert_eq!(
            parsed,
            Some(ConfirmationAttempt::Complete(ConfirmationInput {
                case_version: 3,
                verification: "1.6.0 / linux-amd64".to_string(),
                statement: "升级后启动正常".to_string(),
                evidence: "https://feishu.example/om_5".to_string(),
            }))
        );
    }

    #[test]
    fn confirms_a_named_case_after_unicode_whitespace() {
        let fields = "caseVersion=2 version=1 env=linux result=works evidence=log";
        let expected = parse_confirmation(&format!("confirm-resolved {fields}"));
        assert!(matches!(expected, Some(ConfirmationAttempt::Complete(_))));
        assert_eq!(
            parse_confirmation(&format!("confirm-resolved CASE-001　{fields}")),
            expected
        );
    }

    #[test]
    fn a_leading_mention_is_not_part_of_the_command() {
        let parsed = parse_confirmation(
            "@小派 确认解决 caseVersion=4 version=2.0.0 result=starts now evidence=log#L12",
        );
        assert!(matches!(parsed, Some(ConfirmationAttempt::Complete(_))));
    }

    #[test]
    fn a_case_version_field_does_not_have_to_come_first() {
        // The delimiter list must know every alias, otherwise `caseVersion=2` is absorbed into the
        // preceding environment value and a complete command is reported as missing a field.
        let parsed = parse_confirmation(
            "confirm-resolved version=1.6.0 env=linux caseVersion=2 result=works evidence=log",
        );
        assert_eq!(
            parsed,
            Some(ConfirmationAttempt::Complete(ConfirmationInput {
                case_version: 2,
                verification: "1.6.0 / linux".to_string(),
                statement: "works".to_string(),
                evidence: "log".to_string(),
            }))
        );
    }

    #[test]
    fn a_confirmation_without_evidence_is_incomplete_not_guessed() {
        assert_eq!(
            parse_confirmation("确认解决 问题版本=2 版本=1.6.0 结果=好了"),
            Some(ConfirmationAttempt::Incomplete(vec!["证据"]))
        );
    }

    #[test]
    fn plain_resolved_wording_is_not_a_confirmation() {
        // Only the explicit command with fields can resolve a case; a sentence about being resolved
        // is chatter, and the exact-match action path answers it with the missing fields instead.
        assert_eq!(parse_confirmation("已解决"), None);
        assert_eq!(
            parse_confirmation("确认解决"),
            Some(ConfirmationAttempt::Incomplete(vec![
                "版本/环境",
                "问题版本",
                "结果",
                "证据"
            ]))
        );
        assert_eq!(
            parse_confirmation("我觉得确认解决 版本=1 结果=好了 证据=x"),
            None
        );
    }

    #[test]
    fn a_value_may_contain_spaces_up_to_the_next_key() {
        let parsed = parse_confirmation(
            "确认解决 问题版本=5 版本=1.6.0 结果=启动失败后按文档改配置再启动成功 证据=https://x/1",
        );
        let Some(ConfirmationAttempt::Complete(input)) = parsed else {
            panic!("expected a complete confirmation");
        };
        assert_eq!(input.statement, "启动失败后按文档改配置再启动成功");
        assert_eq!(input.verification, "1.6.0");
    }

    #[test]
    fn a_case_number_is_routed_but_grants_nothing() {
        assert_eq!(
            mentioned_case("CASE-001 还是不行").as_deref(),
            Some("CASE-001")
        );
        assert_eq!(mentioned_case("no number here"), None);
        assert_eq!(mentioned_case("CASE-"), None);
    }
}
