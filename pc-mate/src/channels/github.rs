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

//! GitHub reads and approval-gated writes.
//!
//! M1 reads public issue data without a token. M2 mints a short-lived installation token from a
//! per-repository GitHub App, verifies that the installation has only `issues: write` and
//! `metadata: read`, and uses that token only from an approved pending action.

use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;
use std::time::Duration;

use anyhow::{bail, Context, Result};
use chrono::{DateTime, Duration as ChronoDuration, Utc};
use jsonwebtoken::{encode, Algorithm, EncodingKey, Header};
use serde::{Deserialize, Serialize};
use tokio::sync::Mutex;

use crate::config::{GithubConfig, GithubWriteMode, Settings};
use crate::domain::{is_human_login, short_hash, ExistingIssue, InboundEvent};
use crate::util::{parse_time, truncate_chars};

/// How many times a read is tried when the connection itself failed.
const READ_ATTEMPTS: usize = 3;

/// A read that failed in the connection rather than in GitHub.
///
/// The distinction matters to the caller: a connection that was closed on the way is worth
/// another attempt, while a rate limit, a refusal or an answer that does not parse is a
/// decision that another attempt will not change.
#[derive(Debug)]
struct TransportFailure(String);

impl std::fmt::Display for TransportFailure {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl std::error::Error for TransportFailure {}

/// Whether a read failed in the transport rather than in GitHub.
fn is_transport_failure(error: &anyhow::Error) -> bool {
    error
        .chain()
        .any(|cause| cause.downcast_ref::<TransportFailure>().is_some())
}

/// Whether another attempt is worth making after this failure.
fn should_retry(error: &anyhow::Error, attempt: usize) -> bool {
    attempt < READ_ATTEMPTS && is_transport_failure(error)
}

#[derive(Clone)]
pub struct GithubSource {
    config: GithubConfig,
    api_base: String,
    client: reqwest::Client,
    token: Arc<Mutex<Option<CachedToken>>>,
    read_after: Arc<Mutex<Option<DateTime<Utc>>>>,
    etag: Arc<Mutex<Option<String>>>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CommentCursor {
    updated_at: String,
    comments: usize,
    last_id: u64,
}

#[derive(Debug, Clone)]
struct CachedToken {
    value: String,
    expires_at: DateTime<Utc>,
}

#[derive(Debug, Clone)]
pub struct GithubPoll {
    pub triggers: Vec<InboundEvent>,
    pub own_login: String,
    pub cursors: BTreeMap<u64, CommentCursor>,
}

/// One read: the body, or `None` for a `304`, and the validator the next request reuses.
struct ReadResponse {
    body: Option<String>,
    etag: Option<String>,
}

/// The delay a `Retry-After` header names, in seconds or as an HTTP date.
fn parse_retry_after(value: &str) -> Option<DateTime<Utc>> {
    if let Ok(seconds) = value.trim().parse::<i64>() {
        return Some(Utc::now() + ChronoDuration::seconds(seconds.max(0)));
    }
    DateTime::parse_from_rfc2822(value.trim())
        .ok()
        .map(|at| at.with_timezone(&Utc))
}

/// The later of the window already in force and a new one.
fn later_read_after(current: Option<DateTime<Utc>>, until: DateTime<Utc>) -> DateTime<Utc> {
    current.map_or(until, |current| current.max(until))
}

/// A write is classified by what the service can honestly say happened.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WriteOutcome {
    Sent { remote_id: Option<String> },
    Failed { error: String },
    Unknown { error: String },
}

/// A pull request the installation opened.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OpenedPullRequest {
    /// The number GitHub gave the pull request.
    pub number: u64,
    /// Where the pull request lives.
    pub url: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PullRequestReview {
    Pending {
        head: String,
    },
    Approved {
        head: String,
        notes: Vec<String>,
    },
    ChangesRequested {
        head: String,
        findings: Vec<String>,
    },
    CommunityFeedback {
        head: String,
        findings: Vec<String>,
        otherwise: Box<PullRequestReview>,
    },
    Closed,
    Merged,
}

#[derive(Debug, Deserialize)]
struct PullRequestPayload {
    number: u64,
    #[serde(default)]
    html_url: Option<String>,
}

#[derive(Debug, Deserialize)]
struct ReviewPayload {
    id: u64,
    user: Option<User>,
    state: String,
    body: Option<String>,
    commit_id: Option<String>,
    submitted_at: Option<DateTime<Utc>>,
}

#[derive(Debug, Deserialize)]
struct ReviewCommentPayload {
    id: Option<u64>,
    node_id: Option<String>,
    in_reply_to_id: Option<u64>,
    pull_request_review_id: Option<u64>,
    body: Option<String>,
    path: Option<String>,
    line: Option<u64>,
}

#[derive(Deserialize)]
struct PullRequestReviewPayload {
    state: String,
    merged: bool,
    head: PullRequestHead,
    user: User,
}

#[derive(Deserialize)]
struct PullRequestHead {
    sha: String,
}

#[derive(Debug, Deserialize)]
struct Issue {
    number: u64,
    title: String,
    #[serde(default)]
    body: Option<String>,
    updated_at: String,
    #[serde(default)]
    comments: usize,
    html_url: Option<String>,
    user: User,
    #[serde(default)]
    labels: Vec<Label>,
    #[serde(default)]
    pull_request: Option<serde_json::Value>,
}

#[derive(Debug, Deserialize)]
struct RequestedIssue {
    number: u64,
    title: String,
    #[serde(default)]
    body: Option<String>,
    state: String,
    #[serde(default)]
    pull_request: Option<serde_json::Value>,
}

#[derive(Debug, Deserialize)]
struct User {
    login: String,
}

#[derive(Debug, Deserialize)]
struct Label {
    name: String,
}

#[derive(Debug, Deserialize)]
struct Comment {
    id: u64,
    #[serde(default)]
    body: Option<String>,
    created_at: String,
    user: User,
}

#[derive(Debug, Serialize)]
struct AppClaims {
    iat: i64,
    exp: i64,
    iss: u64,
}

#[derive(Debug, Deserialize)]
struct InstallationToken {
    token: String,
    expires_at: DateTime<Utc>,
    permissions: BTreeMap<String, String>,
    #[serde(default)]
    repositories: Vec<InstallationRepository>,
}

#[derive(Deserialize)]
struct InstallationRepositories {
    total_count: usize,
    repositories: Vec<InstallationRepository>,
}

#[derive(Debug, Deserialize)]
struct InstallationRepository {
    full_name: String,
}

fn issue_is_eligible(
    issue: &Issue,
    ignored: &BTreeSet<String>,
    allowed: &BTreeSet<String>,
    own_login: &str,
) -> bool {
    // A pull request is not a support case. It is read by the same API, but it must not become a
    // triage trigger and start a second case for the same change.
    if issue.pull_request.is_some() {
        return false;
    }
    let author = issue.user.login.as_str();
    if !is_human_login(author)
        || author.eq_ignore_ascii_case(own_login)
        || (!allowed.is_empty() && !allowed.contains(&author.to_ascii_lowercase()))
    {
        return false;
    }
    !issue
        .labels
        .iter()
        .any(|label| ignored.contains(&label.name.to_ascii_lowercase()))
}

/// Map one GitHub issue and its comments to a trigger.
///
/// Kept separate from the HTTP reads so the payload-to-message mapping can be tested without a
/// network: the command must come from the comment body, not from the assembled model context.
fn trigger_from_issue(
    issue: &Issue,
    comments: &[Comment],
    repository: &str,
    ignored: &BTreeSet<String>,
    allowed: &BTreeSet<String>,
    own_login: &str,
) -> Option<InboundEvent> {
    if !issue_is_eligible(issue, ignored, allowed, own_login) {
        return None;
    }
    let author = issue.user.login.as_str();
    let latest = comments.last();
    // A latest comment from a bot is not a message from the reporter. Falling back to the issue
    // author would attribute the bot's text to a human and let it pass the maintainer check.
    if latest
        .map(|comment| {
            !is_human_login(&comment.user.login)
                || comment.user.login.eq_ignore_ascii_case(own_login)
        })
        .unwrap_or(false)
    {
        return None;
    }
    let actor = latest
        .map(|comment| comment.user.login.as_str())
        .unwrap_or(author);
    if !allowed.is_empty() && !allowed.contains(&actor.to_ascii_lowercase()) {
        return None;
    }
    let at = latest
        .map(|comment| parse_time(&comment.created_at))
        .unwrap_or_else(|| parse_time(&issue.updated_at));
    let latest_comment_id = latest.map(|comment| comment.id);
    // The comment body is what the actor said. `body_text` below is built for the model, so an
    // approval instruction appended at the end of it would never be a command in its own right.
    let message = latest
        .and_then(|comment| comment.body.as_deref())
        .map(str::trim)
        .filter(|body| !body.is_empty())
        .map(str::to_string);
    let mut body_text = String::new();
    if let Some(body) = issue.body.as_deref().filter(|body| !body.trim().is_empty()) {
        body_text.push_str(body);
    }
    if let Some(comment) = latest {
        let body = comment.body.as_deref().unwrap_or("").trim();
        if !body.is_empty() {
            if !body_text.is_empty() {
                body_text.push_str("\n\n");
            }
            body_text.push_str(&format!(
                "\n\nLatest comment by @{} at {}:\n{}",
                comment.user.login, comment.created_at, body
            ));
        }
    }
    // An issue with no comments has no stable event identity in `updated_at`: a label, assignee or
    // milestone edit changes it, including our own approved label write. Key it on the content the
    // model actually triages so a metadata-only change does not become a new event.
    let updated_key = latest.map_or_else(
        || {
            format!(
                "body-{}",
                short_hash(&format!(
                    "{}\n{}",
                    issue.title,
                    issue.body.as_deref().unwrap_or("")
                ))
            )
        },
        |comment| comment.created_at.clone(),
    );
    Some(InboundEvent::github(
        repository,
        issue.number,
        &issue.title,
        &body_text,
        actor,
        at,
        issue.html_url.clone(),
        &updated_key,
        latest_comment_id,
        message,
    ))
}

impl GithubSource {
    pub fn from_settings(settings: &Settings) -> Self {
        Self::new(settings.github.clone())
    }

    pub fn new(config: GithubConfig) -> Self {
        let api_base = config.api_base.trim_end_matches('/').to_string();
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(90))
            .user_agent("pc-mate/0.1")
            .build()
            .expect("build GitHub HTTP client");
        Self {
            config,
            api_base,
            client,
            token: Arc::new(Mutex::new(None)),
            read_after: Arc::default(),
            etag: Arc::default(),
        }
    }

    /// Read and verify the issue a requester wants this installation to implement.
    pub async fn existing_issue(&self, repository: &str, number: u64) -> Result<ExistingIssue> {
        if number == 0 || !repository.eq_ignore_ascii_case(self.config.repository.trim()) {
            bail!("the requested issue is outside the configured repository");
        }
        let issue: RequestedIssue = self
            .read_json(&format!("/repos/{repository}/issues/{number}"))
            .await
            .context("read the requested GitHub issue")?;
        if issue.number != number || issue.pull_request.is_some() || issue.state != "open" {
            bail!("the requested item is not an open issue");
        }
        if issue.title.trim().is_empty() {
            bail!("the requested issue has no title");
        }
        Ok(ExistingIssue {
            repository: self.config.repository.trim().to_string(),
            number,
            title: truncate_chars(issue.title.trim(), 300),
            body: truncate_chars(issue.body.as_deref().unwrap_or_default(), 12_000),
        })
    }

    /// Validate M2 credentials when writes are enabled. M1 only needs the configured bot login.
    pub async fn own_login(&self) -> Result<String> {
        if self.config.bot_login.trim().is_empty() {
            bail!("github.botLogin must name the App bot login");
        }
        if matches!(self.config.write_mode, GithubWriteMode::Approved) {
            self.installation_token().await?;
        }
        Ok(self.config.bot_login.trim().to_string())
    }

    pub async fn poll(&self) -> Result<GithubPoll> {
        self.poll_after(&BTreeMap::new(), true, None).await
    }

    pub async fn poll_after(
        &self,
        committed: &BTreeMap<u64, CommentCursor>,
        latest_only: bool,
        previous_poll: Option<DateTime<Utc>>,
    ) -> Result<GithubPoll> {
        if !self.config.enabled {
            return Ok(GithubPoll {
                triggers: Vec::new(),
                own_login: String::new(),
                cursors: BTreeMap::new(),
            });
        }
        let repository = self.config.repository.trim();
        let own_login = self.own_login().await?;
        let limit = self.config.max_open_issues.clamp(1, 100);
        let endpoint = format!(
            "/repos/{repository}/issues?state=open&sort=updated&direction=desc&per_page=100"
        );
        let (issues, etag) = self.list_issues(&endpoint).await?;
        let Some(issues) = issues else {
            // The list did not change. Returning the committed cursor map keeps every open issue
            // without reading a single comment page.
            self.commit_etag(etag).await;
            return Ok(GithubPoll {
                triggers: Vec::new(),
                own_login,
                cursors: committed.clone(),
            });
        };
        let ignored = self
            .config
            .ignore_labels
            .iter()
            .map(|label| label.to_ascii_lowercase())
            .collect::<BTreeSet<_>>();
        let allowed = self
            .config
            .allowed
            .iter()
            .map(|login| login.to_ascii_lowercase())
            .collect::<BTreeSet<_>>();
        let mut triggers = Vec::new();
        let mut cursors = BTreeMap::new();
        let mut complete = true;
        // A cursor exists only for an issue that is still open. Carrying the committed value for
        // every open issue lets the caller replace its map and drop the closed ones.
        for issue in issues.iter().filter(|issue| issue.pull_request.is_none()) {
            if let Some(cursor) = committed.get(&issue.number) {
                cursors.insert(issue.number, cursor.clone());
            }
        }
        for issue in issues
            .into_iter()
            .filter(|issue| issue_is_eligible(issue, &ignored, &allowed, &own_login))
            .take(limit)
        {
            let cursor = committed.get(&issue.number);
            if cursor
                .is_some_and(|c| c.updated_at == issue.updated_at && c.comments == issue.comments)
            {
                continue;
            }
            let previous_id = cursor.map_or(0, |c| c.last_id);
            let (comments, observed_high_water) = match self
                .unseen_comments(
                    &issue,
                    previous_id,
                    latest_only && cursor.is_none(),
                    previous_poll.filter(|_| cursor.is_none()),
                )
                .await
            {
                Ok(value) => value,
                Err(_) => {
                    // The cursor stays where it was: the comment count and the page disagree,
                    // and the next poll re-reads this issue. One issue must not cost the others
                    // their round.
                    complete = false;
                    continue;
                }
            };
            let last_id = previous_id.max(observed_high_water);
            let mut emitted = false;
            for comment in &comments {
                if let Some(trigger) = trigger_from_issue(
                    &issue,
                    std::slice::from_ref(comment),
                    repository,
                    &ignored,
                    &allowed,
                    &own_login,
                ) {
                    triggers.push(trigger);
                    emitted = true;
                }
            }
            // A first-seen issue gets one trigger even when every comment so far is a bot's:
            // otherwise its cursor is stored and the issue is never assessed.
            if !emitted && cursor.is_none() {
                if let Some(trigger) =
                    trigger_from_issue(&issue, &[], repository, &ignored, &allowed, &own_login)
                {
                    triggers.push(trigger);
                }
            }
            cursors.insert(
                issue.number,
                CommentCursor {
                    updated_at: issue.updated_at,
                    comments: issue.comments,
                    last_id,
                },
            );
        }
        // The validator describes the list, but this round also had to read every changed
        // issue's comments. Committing it after a failed comment read would make the next list
        // request a 304 and skip the retry forever; keep the previous validator so the next poll
        // receives the list again.
        if complete {
            self.commit_etag(etag).await;
        }
        Ok(GithubPoll {
            triggers,
            own_login,
            cursors,
        })
    }

    async fn unseen_comments(
        &self,
        issue: &Issue,
        after: u64,
        latest_only: bool,
        since: Option<DateTime<Utc>>,
    ) -> Result<(Vec<Comment>, u64)> {
        let mut comments = Vec::new();
        // The highest ID seen on the pages, even when `since` filters the comment out. Without this
        // the cursor stays at zero and the next comment re-emits every historical comment.
        let mut high_water = 0u64;
        let mut page = issue.comments.div_ceil(100);
        while page > 0 {
            let endpoint = format!(
                "/repos/{}/issues/{}/comments?per_page=100&page={page}",
                self.config.repository.trim(),
                issue.number
            );
            let batch: Vec<Comment> = self
                .get_json(&endpoint)
                .await
                .with_context(|| format!("read issue #{} comments page {page}", issue.number))?;
            anyhow::ensure!(
                !batch.is_empty(),
                "comment count changed for issue #{}; retry on the next poll",
                issue.number
            );
            if latest_only {
                if let Some(comment) = batch.into_iter().next_back() {
                    high_water = comment.id;
                    comments.push(comment);
                }
                break;
            }
            high_water = high_water.max(batch.iter().map(|comment| comment.id).max().unwrap_or(0));
            let unseen = |comment: &Comment| {
                comment.id > after && since.is_none_or(|at| parse_time(&comment.created_at) >= at)
            };
            let reached_cursor = !unseen(&batch[0]);
            comments.extend(batch.into_iter().filter(unseen));
            if reached_cursor {
                break;
            }
            page -= 1;
        }
        comments.sort_unstable_by_key(|comment| comment.id);
        comments.dedup_by_key(|comment| comment.id);
        Ok((comments, high_water))
    }

    /// Create an issue. The caller must authorize the exact target and text before calling.
    pub async fn create_issue(&self, repository: &str, title: &str, body: &str) -> WriteOutcome {
        if let Err(error) = self.ensure_repository(repository) {
            return WriteOutcome::Failed {
                error: format!("{error:#}"),
            };
        }
        let token = match self.write_token().await {
            Ok(token) => token,
            Err(error) => {
                return WriteOutcome::Failed {
                    error: format!("{error:#}"),
                }
            }
        };
        let response = self
            .client
            .post(format!("{}/repos/{repository}/issues", self.api_base))
            .bearer_auth(token)
            .header("Accept", "application/vnd.github+json")
            .header("X-GitHub-Api-Version", "2022-11-28")
            .json(&serde_json::json!({
                "title": truncate_chars(title, 120),
                "body": body,
            }))
            .send()
            .await;
        classify_write(response, "create issue").await
    }

    /// Comment on an issue. The same approval and version checks apply.
    pub async fn comment(&self, repository: &str, number: u64, body: &str) -> WriteOutcome {
        if let Err(error) = self.ensure_repository(repository) {
            return WriteOutcome::Failed {
                error: format!("{error:#}"),
            };
        }
        let token = match self.write_token().await {
            Ok(token) => token,
            Err(error) => {
                return WriteOutcome::Failed {
                    error: format!("{error:#}"),
                }
            }
        };
        let response = self
            .client
            .post(format!(
                "{}/repos/{repository}/issues/{number}/comments",
                self.api_base
            ))
            .bearer_auth(token)
            .header("Accept", "application/vnd.github+json")
            .header("X-GitHub-Api-Version", "2022-11-28")
            .json(&serde_json::json!({ "body": body }))
            .send()
            .await;
        classify_write(response, "create comment").await
    }

    /// Update labels. This replaces only the labels named here and leaves others alone.
    pub async fn add_labels(
        &self,
        repository: &str,
        number: u64,
        labels: &[String],
    ) -> WriteOutcome {
        if let Err(error) = self.ensure_repository(repository) {
            return WriteOutcome::Failed {
                error: format!("{error:#}"),
            };
        }
        let token = match self.write_token().await {
            Ok(token) => token,
            Err(error) => {
                return WriteOutcome::Failed {
                    error: format!("{error:#}"),
                }
            }
        };
        let response = self
            .client
            .post(format!(
                "{}/repos/{repository}/issues/{number}/labels",
                self.api_base
            ))
            .bearer_auth(token)
            .header("Accept", "application/vnd.github+json")
            .header("X-GitHub-Api-Version", "2022-11-28")
            .json(&serde_json::json!({ "labels": labels }))
            .send()
            .await;
        classify_write(response, "add labels").await
    }

    /// Open a pull request for a branch that is already on the remote.
    ///
    /// The token is the submitter's own when the operator named one, and the installation
    /// token otherwise; either way the pull request carries the identity of that token.
    pub async fn create_pull_request(
        &self,
        head: &str,
        base: &str,
        title: &str,
        body: &str,
    ) -> Result<OpenedPullRequest> {
        let token = self.pull_request_token().await?;
        let repository = self.config.repository.trim();
        let response = self
            .client
            .post(format!("{}/repos/{repository}/pulls", self.api_base))
            .bearer_auth(token)
            .header("Accept", "application/vnd.github+json")
            .header("X-GitHub-Api-Version", "2022-11-28")
            .json(&serde_json::json!({
                "title": truncate_chars(title.trim(), 120),
                "head": head,
                "base": base,
                "body": body,
            }))
            .send()
            .await
            .context("create pull request")?;
        let status = response.status();
        let text = response.text().await.unwrap_or_default();
        if !status.is_success() {
            bail!(
                "creating the pull request returned {}: {}",
                status.as_u16(),
                text.chars().take(512).collect::<String>()
            );
        }
        let payload: PullRequestPayload =
            serde_json::from_str(&text).context("parse pull request response")?;
        Ok(OpenedPullRequest {
            number: payload.number,
            url: payload.html_url.unwrap_or_default(),
        })
    }

    /// Ask an account to review the pull request.
    ///
    /// GitHub does not accept a review request from the author of the pull request, so the
    /// account asked here has to be another one.
    pub async fn request_reviewers(&self, number: u64, reviewers: &[String]) -> Result<()> {
        if reviewers.is_empty() {
            return Ok(());
        }
        let token = self.pull_request_token().await?;
        let repository = self.config.repository.trim();
        let response = self
            .client
            .post(format!(
                "{}/repos/{repository}/pulls/{number}/requested_reviewers",
                self.api_base
            ))
            .bearer_auth(token)
            .header("Accept", "application/vnd.github+json")
            .header("X-GitHub-Api-Version", "2022-11-28")
            .json(&serde_json::json!({
                "reviewers": reviewers,
                "team_reviewers": [],
            }))
            .send()
            .await
            .context("request reviewers")?;
        let status = response.status();
        let text = response.text().await.unwrap_or_default();
        if !status.is_success() {
            bail!(
                "requesting the review returned {}: {}",
                status.as_u16(),
                text.chars().take(512).collect::<String>()
            );
        }
        Ok(())
    }

    /// Collect effective reviews for the current pull request head.
    pub async fn pull_request_review(
        &self,
        number: u64,
        reviewers: &[String],
    ) -> Result<PullRequestReview> {
        let repository = self.config.repository.trim();
        let endpoint = format!("/repos/{repository}/pulls/{number}");
        let pull_request: PullRequestReviewPayload = self
            .get_pull_request_json(&endpoint)
            .await
            .with_context(|| format!("read pull request #{number}"))?;
        if pull_request.merged {
            return Ok(PullRequestReview::Merged);
        }
        if pull_request.state == "closed" {
            return Ok(PullRequestReview::Closed);
        }
        let reviews: Vec<ReviewPayload> = self
            .pull_request_pages(&format!("{endpoint}/reviews"))
            .await
            .with_context(|| format!("read the reviews of pull request #{number}"))?;
        let head = pull_request.head.sha;
        let current = current_reviews(&reviews, &pull_request.user.login, &head);
        let feedback: Vec<_> = current
            .iter()
            .copied()
            .filter(|review| matches!(review.state.as_str(), "CHANGES_REQUESTED" | "COMMENTED"))
            .collect();
        let approvals: BTreeSet<String> = current
            .iter()
            .filter(|review| review.state == "APPROVED")
            .filter_map(|review| {
                review
                    .user
                    .as_ref()
                    .map(|user| user.login.to_ascii_lowercase())
            })
            .collect();
        // An empty invitation list has no one whose approval would finish the work item. Anyone
        // may still comment, but a vote only counts when the installation asked for it.
        let approved = !reviewers.is_empty()
            && !approvals.is_empty()
            && reviewers
                .iter()
                .all(|login| approvals.contains(&login.trim().to_ascii_lowercase()));
        if !feedback.is_empty() || approved {
            let comments: Vec<ReviewCommentPayload> = self
                .pull_request_pages(&format!("{endpoint}/comments"))
                .await
                .with_context(|| format!("read the review comments of pull request #{number}"))?;
            let active_reviews: BTreeSet<_> = current.iter().map(|review| review.id).collect();
            let resolved_roots: BTreeSet<_> = if comments.iter().any(|comment| {
                comment.node_id.is_some()
                    && comment
                        .pull_request_review_id
                        .is_some_and(|id| active_reviews.contains(&id))
            }) {
                let resolved = self.resolved_review_threads(number).await?;
                comments
                    .iter()
                    .filter(|comment| {
                        comment
                            .node_id
                            .as_ref()
                            .is_some_and(|id| resolved.contains(id))
                    })
                    .filter_map(|comment| comment.id)
                    .collect()
            } else {
                BTreeSet::new()
            };
            let mut comments_by_review = BTreeMap::<u64, Vec<_>>::new();
            for comment in comments {
                if comment
                    .in_reply_to_id
                    .or(comment.id)
                    .is_some_and(|id| resolved_roots.contains(&id))
                {
                    continue;
                }
                if let Some(id) = comment.pull_request_review_id {
                    comments_by_review.entry(id).or_default().push(comment);
                }
            }
            let mut invited_findings = Vec::new();
            let mut community_findings = Vec::new();
            let mut invited_change_request = false;
            for review in feedback {
                let invited = review.user.as_ref().is_some_and(|author| {
                    reviewers
                        .iter()
                        .any(|login| login.trim().eq_ignore_ascii_case(&author.login))
                });
                let findings = review_findings(
                    review,
                    comments_by_review
                        .get(&review.id)
                        .map_or(&[], Vec::as_slice),
                );
                if invited {
                    invited_change_request |= review.state == "CHANGES_REQUESTED";
                    invited_findings.extend(findings);
                } else {
                    community_findings.extend(findings);
                }
            }
            let otherwise = if invited_change_request || !invited_findings.is_empty() {
                PullRequestReview::ChangesRequested {
                    head: head.clone(),
                    findings: invited_findings,
                }
            } else if approved {
                let notes = current
                    .iter()
                    .filter(|review| review.state == "APPROVED")
                    .filter(|review| {
                        review.user.as_ref().is_some_and(|author| {
                            reviewers
                                .iter()
                                .any(|login| login.trim().eq_ignore_ascii_case(&author.login))
                        })
                    })
                    .filter_map(|review| comments_by_review.get(&review.id))
                    .flatten()
                    .filter_map(format_review_comment)
                    .collect();
                PullRequestReview::Approved {
                    head: head.clone(),
                    notes,
                }
            } else {
                PullRequestReview::Pending { head: head.clone() }
            };
            if community_findings.is_empty() {
                return Ok(otherwise);
            }
            return Ok(PullRequestReview::CommunityFeedback {
                head,
                findings: community_findings,
                otherwise: Box::new(otherwise),
            });
        }
        Ok(PullRequestReview::Pending { head })
    }

    async fn pull_request_pages<T: for<'de> Deserialize<'de>>(
        &self,
        endpoint: &str,
    ) -> Result<Vec<T>> {
        let mut items = Vec::new();
        for page in 1.. {
            let batch: Vec<T> = self
                .get_pull_request_json(&format!("{endpoint}?per_page=100&page={page}"))
                .await?;
            let last_page = batch.len() < 100;
            items.extend(batch);
            if last_page {
                break;
            }
        }
        Ok(items)
    }

    async fn resolved_review_threads(&self, number: u64) -> Result<BTreeSet<String>> {
        #[derive(Deserialize)]
        #[serde(rename_all = "camelCase")]
        struct PageInfo {
            has_next_page: bool,
            end_cursor: Option<String>,
        }
        #[derive(Deserialize)]
        #[serde(rename_all = "camelCase")]
        struct Thread {
            is_resolved: bool,
            comments: Nodes<CommentId>,
        }
        #[derive(Deserialize)]
        struct CommentId {
            id: String,
        }
        #[derive(Deserialize)]
        struct Nodes<T> {
            nodes: Vec<T>,
        }
        #[derive(Deserialize)]
        #[serde(rename_all = "camelCase")]
        struct Threads {
            nodes: Vec<Thread>,
            page_info: PageInfo,
        }
        #[derive(Deserialize)]
        #[serde(rename_all = "camelCase")]
        struct PullRequest {
            review_threads: Threads,
        }
        #[derive(Deserialize)]
        #[serde(rename_all = "camelCase")]
        struct Repository {
            pull_request: PullRequest,
        }
        #[derive(Deserialize)]
        struct Data {
            repository: Repository,
        }
        #[derive(Deserialize)]
        struct Response {
            data: Option<Data>,
            #[serde(default)]
            errors: Vec<serde_json::Value>,
        }
        let (owner, name) = self
            .config
            .repository
            .trim()
            .split_once('/')
            .context("GitHub repository must be owner/name")?;
        let token = self.pull_request_token().await?;
        let mut cursor = None;
        let mut resolved = BTreeSet::new();
        loop {
            let response: Response = self
                .send_with_retry(|| {
                    Ok(self
                        .client
                        .post(format!("{}/graphql", self.api_base))
                        .bearer_auth(&token)
                        .json(&serde_json::json!({
                            "query": "query($owner:String!,$name:String!,$number:Int!,$cursor:String) { repository(owner:$owner,name:$name) { pullRequest(number:$number) { reviewThreads(first:100,after:$cursor) { nodes { isResolved comments(first:1) { nodes { id } } } pageInfo { hasNextPage endCursor } } } } }",
                            "variables": {"owner":owner,"name":name,"number":number,"cursor":cursor},
                        })))
                })
                .await?;
            anyhow::ensure!(
                response.errors.is_empty(),
                "GitHub could not read PR #{number} review threads: {}",
                graphql_error_messages(&response.errors)
            );
            let page = response
                .data
                .context("missing GitHub review threads")?
                .repository
                .pull_request
                .review_threads;
            for thread in page.nodes.into_iter().filter(|thread| thread.is_resolved) {
                resolved.extend(thread.comments.nodes.into_iter().map(|comment| comment.id));
            }
            if !page.page_info.has_next_page {
                return Ok(resolved);
            }
            let next = page
                .page_info
                .end_cursor
                .context("missing review thread cursor")?;
            anyhow::ensure!(
                cursor.as_ref() != Some(&next),
                "repeated review thread cursor"
            );
            cursor = Some(next);
        }
    }

    /// The branch a pull request is opened against.
    pub async fn default_branch(&self) -> Result<String> {
        #[derive(Deserialize)]
        struct RepositoryPayload {
            default_branch: String,
        }
        let repository = self.config.repository.trim();
        let payload: RepositoryPayload = self
            .get_pull_request_json(&format!("/repos/{repository}"))
            .await
            .with_context(|| format!("read the default branch of {repository}"))?;
        Ok(payload.default_branch)
    }

    /// The token a pull request is written with.
    ///
    /// The submitter's own token when the operator named one, and the installation token
    /// otherwise. The installation token speaks for the App bot, so the pull request is the
    /// bot's; a token of its own lets the pull request be the submitter's.
    async fn pull_request_token(&self) -> Result<String> {
        if let Some(token) = self.config.pull_request.submitter_token()? {
            return Ok(token);
        }
        self.write_token().await
    }

    async fn get_json<T: for<'de> Deserialize<'de>>(&self, path: &str) -> Result<T> {
        self.read_json(path).await
    }

    async fn get_pull_request_json<T: for<'de> Deserialize<'de>>(&self, path: &str) -> Result<T> {
        self.read_json(path).await
    }

    /// Read the open-issue list, or nothing when the ETag still matches.
    ///
    /// The new validator is returned instead of stored so the caller commits it only after the
    /// whole round, including every comment page it triggered, has been read.
    async fn list_issues(&self, endpoint: &str) -> Result<(Option<Vec<Issue>>, Option<String>)> {
        let token = self.read_token().await?;
        let etag = self.etag.lock().await.clone();
        let path = format!("{}{endpoint}", self.api_base);
        let read = self
            .send_with_retry_optional(|| {
                let mut request = self
                    .client
                    .get(&path)
                    .header("Accept", "application/vnd.github+json")
                    .header("X-GitHub-Api-Version", "2022-11-28");
                if let Some(token) = token.as_ref() {
                    request = request.bearer_auth(token);
                }
                if let Some(etag) = etag.as_ref() {
                    request = request.header("If-None-Match", etag);
                }
                Ok(request)
            })
            .await?;
        match read.body {
            None => Ok((None, read.etag)),
            Some(text) => Ok((
                Some(serde_json::from_str(&text).context("parse GitHub issue list")?),
                read.etag,
            )),
        }
    }

    async fn commit_etag(&self, etag: Option<String>) {
        if let Some(etag) = etag {
            *self.etag.lock().await = Some(etag);
        }
    }

    async fn read_json<T: for<'de> Deserialize<'de>>(&self, path: &str) -> Result<T> {
        // The token the operator named reads everything this installation reads from GitHub:
        // the issues it polls and the pull request it watches. An anonymous read is limited to
        // 60 requests an hour, which a poll every minute reaches on its own.
        let token = self.read_token().await?;
        let path = path.to_string();
        self.send_with_retry(|| {
            let mut request = self
                .client
                .get(format!("{}{path}", self.api_base))
                .header("Accept", "application/vnd.github+json")
                .header("X-GitHub-Api-Version", "2022-11-28");
            if let Some(token) = token.as_ref() {
                request = request.bearer_auth(token);
            }
            Ok(request)
        })
        .await
    }

    /// The credential a read carries.
    async fn read_token(&self) -> Result<Option<String>> {
        if let Some(token) = self.config.pull_request.submitter_token()? {
            return Ok(Some(token));
        }
        if matches!(self.config.write_mode, GithubWriteMode::Approved) {
            return Ok(Some(self.installation_token().await?));
        }
        Ok(None)
    }

    /// Run a request, trying again when the connection itself failed.
    ///
    /// A proxy between the daemon and GitHub closes a connection without telling either end,
    /// and the read fails before GitHub sees it ("tls handshake eof", "connection closed
    /// before message completed"). The next attempt succeeds, so that failure is worth
    /// retrying inside the poll that saw it; a rate limit, a refusal or an answer that does
    /// not parse is a decision that another attempt will not change.
    async fn send_with_retry<T: for<'de> Deserialize<'de>>(
        &self,
        mut build: impl FnMut() -> Result<reqwest::RequestBuilder>,
    ) -> Result<T> {
        let mut attempt = 1;
        loop {
            let request = build()?;
            match self.read_body(request).await {
                Ok(read) => {
                    let text = read
                        .body
                        .context("GitHub answered 304 to a request without a validator")?;
                    return serde_json::from_str(&text).context("parse GitHub response");
                }
                Err(error) => {
                    if !should_retry(&error, attempt) {
                        return Err(error);
                    }
                    tokio::time::sleep(Duration::from_millis(500 * attempt as u64)).await;
                    attempt += 1;
                }
            }
        }
    }

    async fn send_with_retry_optional(
        &self,
        mut build: impl FnMut() -> Result<reqwest::RequestBuilder>,
    ) -> Result<ReadResponse> {
        let mut attempt = 1;
        loop {
            let request = build()?;
            match self.read_body(request).await {
                Ok(read) => return Ok(read),
                Err(error) => {
                    if !should_retry(&error, attempt) {
                        return Err(error);
                    }
                    tokio::time::sleep(Duration::from_millis(500 * attempt as u64)).await;
                    attempt += 1;
                }
            }
        }
    }

    async fn read_body(&self, request: reqwest::RequestBuilder) -> Result<ReadResponse> {
        if let Some(until) = *self.read_after.lock().await {
            anyhow::ensure!(Utc::now() >= until, "GitHub read budget resets at {until}");
        }
        let response = request
            .send()
            .await
            .map_err(|error| TransportFailure(error.to_string()))
            .context("send GitHub read request")?;
        let status = response.status();
        let headers = response.headers();
        let header = |name| {
            headers
                .get::<&str>(name)
                .and_then(|value| value.to_str().ok())
        };
        let etag = header("etag").map(str::to_string);
        let retry = header("retry-after").and_then(parse_retry_after);
        let reset = (header("x-ratelimit-remaining") == Some("0"))
            .then(|| {
                header("x-ratelimit-reset")?
                    .parse()
                    .ok()
                    .and_then(|s| DateTime::from_timestamp(s, 0))
            })
            .flatten();
        if let Some(until) = retry.into_iter().chain(reset).max() {
            let mut read_after = self.read_after.lock().await;
            *read_after = Some(later_read_after(*read_after, until));
        }
        if status == reqwest::StatusCode::NOT_MODIFIED {
            return Ok(ReadResponse { body: None, etag });
        }
        let text = response
            .text()
            .await
            .map_err(|error| TransportFailure(error.to_string()))
            .context("read GitHub response")?;
        if !status.is_success() {
            bail!(
                "GitHub read returned {}: {}",
                status.as_u16(),
                text.chars().take(512).collect::<String>()
            );
        }
        Ok(ReadResponse {
            body: Some(text),
            etag,
        })
    }

    fn ensure_repository(&self, repository: &str) -> Result<()> {
        if !repository
            .trim()
            .eq_ignore_ascii_case(self.config.repository.trim())
        {
            // An approval cannot redirect a write to a repository the installation did not authorize.
            // The caller must treat a mismatch as a definite failure, not an unknown outcome.
            bail!(
                "refusing write to {repository}; configured repository is {}",
                self.config.repository
            );
        }
        Ok(())
    }

    async fn write_token(&self) -> Result<String> {
        if !matches!(self.config.write_mode, GithubWriteMode::Approved) {
            bail!("GitHub writes are disabled by github.writeMode");
        }
        self.installation_token().await
    }

    async fn installation_token(&self) -> Result<String> {
        let now = Utc::now();
        {
            let cached = self.token.lock().await;
            if let Some(cached) = cached.as_ref() {
                if cached.expires_at > now + ChronoDuration::seconds(60) {
                    return Ok(cached.value.clone());
                }
            }
        }
        let private_key = std::fs::read(&self.config.private_key_path).with_context(|| {
            format!(
                "read GitHub App private key {}",
                self.config.private_key_path.display()
            )
        })?;
        let encoding_key =
            EncodingKey::from_rsa_pem(&private_key).context("parse GitHub App RSA private key")?;
        let claims = AppClaims {
            iat: now.timestamp() - 60,
            exp: now.timestamp() + 540,
            iss: self.config.app_id,
        };
        let jwt = encode(&Header::new(Algorithm::RS256), &claims, &encoding_key)
            .context("sign GitHub App JWT")?;
        let response = self
            .client
            .post(format!(
                "{}/app/installations/{}/access_tokens",
                self.api_base, self.config.installation_id
            ))
            .bearer_auth(jwt)
            .header("Accept", "application/vnd.github+json")
            .header("X-GitHub-Api-Version", "2022-11-28")
            .send()
            .await
            .context("request GitHub App installation token")?;
        let status = response.status();
        let text = response
            .text()
            .await
            .context("read installation token response")?;
        if !status.is_success() {
            bail!(
                "installation token request returned {}: {}",
                status.as_u16(),
                text.chars().take(512).collect::<String>()
            );
        }
        let mut parsed: InstallationToken =
            serde_json::from_str(&text).context("parse installation token response")?;
        if parsed.repositories.is_empty() {
            let inventory: InstallationRepositories = self
                .client
                .get(format!(
                    "{}/installation/repositories?per_page=2",
                    self.api_base
                ))
                .bearer_auth(&parsed.token)
                .header("Accept", "application/vnd.github+json")
                .header("X-GitHub-Api-Version", "2022-11-28")
                .send()
                .await?
                .error_for_status()?
                .json()
                .await?;
            anyhow::ensure!(
                inventory.total_count == 1,
                "GitHub App must have access to exactly one repository"
            );
            parsed.repositories = inventory.repositories;
        }
        validate_installation(&parsed, self.config.repository.trim(), Utc::now())?;
        if self.config.pull_request.enabled
            && self
                .config
                .pull_request
                .submitter_token_env
                .trim()
                .is_empty()
        {
            anyhow::ensure!(
                parsed.permissions.get("pull_requests").map(String::as_str) == Some("write"),
                "the installation token must have pull_requests: write to open a pull request"
            );
        }
        let expires_at = parsed.expires_at;
        let cached = CachedToken {
            value: parsed.token.clone(),
            expires_at,
        };
        *self.token.lock().await = Some(cached);
        Ok(parsed.token)
    }
}

/// The server's own messages, so a failed GraphQL read names the actual problem.
fn graphql_error_messages(errors: &[serde_json::Value]) -> String {
    let messages: Vec<&str> = errors
        .iter()
        .filter_map(|error| error.get("message").and_then(|value| value.as_str()))
        .collect();
    if messages.is_empty() {
        "no error message returned".to_string()
    } else {
        messages.join("; ")
    }
}

fn validate_installation(
    token: &InstallationToken,
    repository: &str,
    now: DateTime<Utc>,
) -> Result<()> {
    let expires_at = token.expires_at;
    anyhow::ensure!(!token.token.trim().is_empty(), "empty installation token");
    if expires_at <= now {
        bail!("installation token is already expired");
    }
    if expires_at > now + ChronoDuration::seconds(3700) {
        bail!("installation token lifetime exceeds one hour");
    }
    for permission in token.permissions.keys() {
        if !matches!(permission.as_str(), "issues" | "metadata" | "pull_requests") {
            bail!("installation token has unexpected permission {permission:?}");
        }
    }
    if token.permissions.get("issues").map(String::as_str) != Some("write") {
        bail!("installation token must have issues: write");
    }
    if token.permissions.get("metadata").map(String::as_str) != Some("read") {
        bail!("installation token must have metadata: read");
    }
    if token.repositories.len() != 1 {
        bail!("GitHub App must be installed on exactly the configured repository");
    }
    if !token.repositories[0]
        .full_name
        .eq_ignore_ascii_case(repository)
    {
        bail!(
            "installation token is for {}, not {repository}",
            token.repositories[0].full_name
        );
    }
    Ok(())
}

fn current_reviews<'a>(
    reviews: &'a [ReviewPayload],
    submitter: &str,
    head: &str,
) -> Vec<&'a ReviewPayload> {
    let mut submitted: Vec<_> = reviews
        .iter()
        .filter_map(|review| {
            let user = review.user.as_ref()?;
            (review.submitted_at.is_some()
                && review.commit_id.as_deref() == Some(head)
                && !user.login.eq_ignore_ascii_case(submitter))
            .then_some((user.login.to_ascii_lowercase(), review))
        })
        .collect();
    submitted.sort_unstable_by_key(|(_, review)| (review.submitted_at, review.id));

    let mut by_reviewer = BTreeMap::<_, Vec<&ReviewPayload>>::new();
    for (login, review) in submitted {
        let current = by_reviewer.entry(login).or_default();
        match review.state.as_str() {
            "APPROVED" | "DISMISSED" => current.clear(),
            "CHANGES_REQUESTED" => current.retain(|previous| previous.state == "COMMENTED"),
            "COMMENTED" => {}
            _ => continue,
        }
        if review.state != "DISMISSED" {
            current.push(review);
        }
    }
    let mut current: Vec<_> = by_reviewer.into_values().flatten().collect();
    current.sort_unstable_by_key(|review| (review.submitted_at, review.id));
    current
}

fn review_findings(review: &ReviewPayload, comments: &[ReviewCommentPayload]) -> Vec<String> {
    let mut findings: Vec<String> = review
        .body
        .as_deref()
        .map(str::trim)
        .filter(|body| review.state == "CHANGES_REQUESTED" && !body.is_empty())
        .map(str::to_string)
        .into_iter()
        .collect();
    findings.extend(comments.iter().filter_map(format_review_comment));
    findings
}

fn format_review_comment(comment: &ReviewCommentPayload) -> Option<String> {
    let body = comment.body.as_deref()?.trim();
    if body.is_empty() {
        return None;
    }
    Some(match (comment.path.as_deref(), comment.line) {
        (Some(path), Some(line)) => format!("{path}:{line}: {body}"),
        (Some(path), None) => format!("{path}: {body}"),
        (None, _) => body.to_string(),
    })
}

async fn classify_write(
    response: reqwest::Result<reqwest::Response>,
    operation: &str,
) -> WriteOutcome {
    match response {
        Ok(response) => {
            let status = response.status();
            let text = response.text().await.unwrap_or_default();
            classify_status(status, &text, operation)
        }
        Err(error) if error.is_connect() || error.is_builder() => WriteOutcome::Failed {
            error: format!("{operation} could not start: {error}"),
        },
        Err(error) => WriteOutcome::Unknown {
            error: format!("{operation} outcome is unknown: {error}"),
        },
    }
}

fn classify_status(status: reqwest::StatusCode, text: &str, operation: &str) -> WriteOutcome {
    if status.is_success() {
        let remote_id = serde_json::from_str::<serde_json::Value>(text)
            .ok()
            .and_then(|value| {
                value
                    .get("html_url")
                    .or_else(|| value.get("url"))
                    .and_then(|value| value.as_str())
                    .map(str::to_string)
            });
        return WriteOutcome::Sent { remote_id };
    }
    let detail = text.chars().take(512).collect::<String>();
    // A 4xx is a definite refusal: the request is not going to become a write by retrying as-is.
    // A 5xx may have reached the write path, so it is indeterminate and is never re-sent blindly.
    if status.is_client_error() {
        WriteOutcome::Failed {
            error: format!("{operation} returned {}: {detail}", status.as_u16()),
        }
    } else {
        WriteOutcome::Unknown {
            error: format!("{operation} returned {}: {detail}", status.as_u16()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn installation() -> InstallationToken {
        InstallationToken {
            token: "ghs_test".into(),
            expires_at: Utc::now() + ChronoDuration::minutes(60),
            permissions: BTreeMap::from([
                ("issues".to_string(), "write".to_string()),
                ("metadata".to_string(), "read".to_string()),
            ]),
            repositories: vec![InstallationRepository {
                full_name: "oceanbase/powercontext".into(),
            }],
        }
    }

    #[test]
    fn parses_open_issue_payload() {
        let payload = r#"
          [
            {"number":1,"title":"Bug","body":"body","updated_at":"2026-11-30T00:00:00Z",
             "html_url":"https://example/1","user":{"login":"alice"},
             "labels":[{"name":"bug"}],"pull_request":null}
          ]
        "#;
        let issues: Vec<Issue> = serde_json::from_str(payload).unwrap();
        assert_eq!(issues.len(), 1);
        assert_eq!(issues[0].number, 1);
        assert!(issues[0].pull_request.is_none());
    }

    #[tokio::test]
    async fn an_existing_target_must_be_an_open_issue_in_the_configured_repository() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let api_base = format!("http://{}", listener.local_addr().unwrap());
        let server = std::thread::spawn(move || {
            for (number, state, pull_request) in
                [(7, "open", false), (8, "closed", false), (9, "open", true)]
            {
                let (mut socket, _) = listener.accept().unwrap();
                let mut request = String::new();
                BufReader::new(&socket).read_line(&mut request).unwrap();
                assert!(request.contains(&format!("/repos/example/project/issues/{number}")));
                let body = serde_json::json!({"number":number,"title":"Fix startup","body":"Details","state":state,"pull_request":pull_request.then_some(serde_json::json!({}))}).to_string();
                write!(
                    socket,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                )
                .unwrap();
            }
        });
        let source = GithubSource::new(GithubConfig {
            api_base,
            repository: "example/project".into(),
            ..GithubConfig::default()
        });
        let issue = source.existing_issue("example/project", 7).await.unwrap();
        assert_eq!(issue.url(), "https://github.com/example/project/issues/7");
        assert_eq!(issue.body, "Details");
        assert!(source.existing_issue("example/project", 8).await.is_err());
        assert!(source.existing_issue("example/project", 9).await.is_err());
        assert!(source.existing_issue("other/repo", 7).await.is_err());
        server.join().unwrap();
    }

    #[tokio::test]
    async fn polling_a_changed_issue_keeps_unseen_human_comments_across_pages() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let api_base = format!("http://{}", listener.local_addr().unwrap());
        let issue = |count| {
            serde_json::json!([{"number":7,"title":"Bug","user":{"login":"alice"},
            "updated_at":"2026-12-01T00:00:00Z","comments":count}])
        };
        let comment = |id, author, body| serde_json::json!({"id":id,"created_at":"2026-12-01T00:00:00Z","user":{"login":author},"body":body});
        let last = comment(99, "alice", "old");
        let responses = [
            ("/issues?", issue(99)),
            ("page=1 ", serde_json::json!([last])),
            ("/issues?", issue(102)),
            (
                "page=2 ",
                serde_json::json!([
                    comment(101, "bob", "follow-up"),
                    comment(102, "ci[bot]", "bot")
                ]),
            ),
            (
                "page=1 ",
                serde_json::json!([last, comment(100, "alice", "confirm-resolved")]),
            ),
            ("/issues?", issue(102)),
        ];
        let (done, received) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            for (path, response) in responses {
                let (mut socket, _) = listener.accept().unwrap();
                let mut line = String::new();
                BufReader::new(&socket).read_line(&mut line).unwrap();
                assert!(line.contains(path), "{line}");
                let data = response.to_string();
                write!(
                    socket,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    data.len(),
                    data
                )
                .unwrap();
            }
            done.send(()).unwrap();
        });
        let source = GithubSource::new(GithubConfig {
            enabled: true,
            api_base,
            repository: "oceanbase/powercontext".into(),
            bot_login: "maintainer[bot]".into(),
            ..GithubConfig::default()
        });
        let baseline = source.poll().await.unwrap();
        let next = source
            .poll_after(&baseline.cursors, false, None)
            .await
            .unwrap();
        assert_eq!(
            next.triggers
                .iter()
                .map(InboundEvent::command_text)
                .collect::<Vec<_>>(),
            ["confirm-resolved", "follow-up"]
        );
        assert!(source
            .poll_after(&next.cursors, false, None)
            .await
            .unwrap()
            .triggers
            .is_empty());
        received.recv_timeout(Duration::from_secs(2)).unwrap();
    }

    #[test]
    fn a_minimal_one_repository_token_is_accepted() {
        validate_installation(&installation(), "oceanbase/powercontext", Utc::now())
            .expect("minimal token");
    }

    #[tokio::test]
    async fn a_read_that_lost_its_connection_is_tried_again() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;
        use std::sync::atomic::{AtomicUsize, Ordering};
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let api_base = format!("http://{}", listener.local_addr().unwrap());
        let attempts = Arc::new(AtomicUsize::new(0));
        let server_attempts = Arc::clone(&attempts);
        let server = std::thread::spawn(move || {
            for attempt in 0..3 {
                let (mut socket, _) = listener.accept().unwrap();
                let mut line = String::new();
                BufReader::new(&socket).read_line(&mut line).unwrap();
                server_attempts.fetch_add(1, Ordering::SeqCst);
                if attempt < 2 {
                    // The first connections die before the answer arrives, the way a proxy
                    // that closed the tunnel leaves them.
                    drop(socket);
                    continue;
                }
                let body = r#"{"number":1,"title":"Bug","updated_at":"2026-12-01T00:00:00Z","user":{"login":"alice"}}"#;
                write!(
                    socket,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                )
                .unwrap();
            }
        });
        let source = GithubSource::new(GithubConfig {
            enabled: true,
            api_base,
            repository: "oceanbase/powercontext".into(),
            bot_login: "maintainer[bot]".into(),
            ..GithubConfig::default()
        });

        let issue: Issue = source.read_json("/issues/1").await.unwrap();

        assert_eq!(issue.number, 1);
        assert_eq!(
            attempts.load(Ordering::SeqCst),
            3,
            "the lost connections are retried inside the same read"
        );
        server.join().unwrap();
    }

    #[test]
    fn a_lost_connection_is_retried_and_a_refusal_is_not() {
        let lost = anyhow::Error::new(TransportFailure("connection closed".into()))
            .context("send GitHub read request");
        let refused = anyhow::Error::msg("GitHub read returned 403: rate limit exceeded");

        assert!(is_transport_failure(&lost));
        assert!(should_retry(&lost, 1));
        assert!(
            !should_retry(&lost, READ_ATTEMPTS),
            "the last attempt is not tried again"
        );
        assert!(!is_transport_failure(&refused));
        assert!(!should_retry(&refused, 1));
    }

    #[test]
    fn token_expiration_must_be_rfc3339_and_repository_evidence_may_be_separate() {
        let mut response = serde_json::json!({
            "token":"installation", "expires_at":"not-a-date",
            "permissions":{"issues":"write","metadata":"read"}
        });
        assert!(serde_json::from_value::<InstallationToken>(response.clone()).is_err());
        response["expires_at"] =
            serde_json::json!((Utc::now() + ChronoDuration::minutes(30)).to_rfc3339());
        let parsed: InstallationToken = serde_json::from_value(response).unwrap();
        assert!(validate_installation(&parsed, "oceanbase/powercontext", Utc::now()).is_err());
    }

    #[test]
    fn extra_permissions_are_rejected() {
        let mut token = installation();
        token.permissions.insert("contents".into(), "write".into());
        assert!(validate_installation(&token, "oceanbase/powercontext", Utc::now()).is_err());
    }

    #[test]
    fn tokens_for_more_than_one_repository_are_rejected() {
        let mut token = installation();
        token.repositories.push(InstallationRepository {
            full_name: "oceanbase/another".into(),
        });
        assert!(validate_installation(&token, "oceanbase/powercontext", Utc::now()).is_err());
    }

    #[test]
    fn a_token_for_another_repository_is_rejected() {
        let mut token = installation();
        token.repositories[0].full_name = "someone/else".into();
        assert!(validate_installation(&token, "oceanbase/powercontext", Utc::now()).is_err());
    }

    #[test]
    fn a_long_lived_token_is_rejected() {
        let mut token = installation();
        token.expires_at = Utc::now() + ChronoDuration::hours(2);
        assert!(validate_installation(&token, "oceanbase/powercontext", Utc::now()).is_err());
    }

    #[test]
    fn missing_issue_write_is_rejected() {
        let mut token = installation();
        token.permissions.insert("issues".into(), "read".into());
        assert!(validate_installation(&token, "oceanbase/powercontext", Utc::now()).is_err());
    }

    #[test]
    fn missing_metadata_read_is_rejected() {
        let mut token = installation();
        token.permissions.remove("metadata");
        assert!(validate_installation(&token, "oceanbase/powercontext", Utc::now()).is_err());
    }

    #[test]
    fn graphql_errors_name_the_server_message() {
        let errors = vec![
            serde_json::json!({"message": "Could not resolve to a Repository"}),
            serde_json::json!({"message": "Resource not accessible by integration"}),
        ];
        assert_eq!(
            graphql_error_messages(&errors),
            "Could not resolve to a Repository; Resource not accessible by integration"
        );
        assert_eq!(graphql_error_messages(&[]), "no error message returned");
    }

    #[test]
    fn a_client_error_is_definite_and_a_server_error_is_unknown() {
        assert!(matches!(
            classify_status(
                reqwest::StatusCode::UNPROCESSABLE_ENTITY,
                "validation failed",
                "create issue"
            ),
            WriteOutcome::Failed { .. }
        ));
        assert!(matches!(
            classify_status(
                reqwest::StatusCode::BAD_GATEWAY,
                "bad gateway",
                "create issue"
            ),
            WriteOutcome::Unknown { .. }
        ));
        assert_eq!(
            classify_status(
                reqwest::StatusCode::CREATED,
                r#"{"html_url":"https://github.com/o/r/issues/1"}"#,
                "create issue"
            ),
            WriteOutcome::Sent {
                remote_id: Some("https://github.com/o/r/issues/1".to_string())
            }
        );
    }

    #[test]
    fn poll_maps_the_latest_comment_to_the_command_message() {
        let issues: Vec<Issue> = serde_json::from_str(
            r#"[{"number":7,"title":"Fix startup","body":"body","updated_at":"2026-11-30T00:00:00Z","html_url":"https://example/7","user":{"login":"alice"},"labels":[],"pull_request":null}]"#,
        )
        .unwrap();
        let comments: Vec<Comment> = serde_json::from_str(
            r#"[{"id":11,"body":"确认写入 act_1 deadbeef","created_at":"2026-11-30T00:01:00Z","user":{"login":"alice"}}]"#,
        )
        .unwrap();
        let ignored = std::collections::BTreeSet::new();
        let allowed = std::collections::BTreeSet::new();
        let trigger = trigger_from_issue(
            &issues[0],
            &comments,
            "oceanbase/powercontext",
            &ignored,
            &allowed,
            "pc-mate[bot]",
        )
        .unwrap();
        assert_eq!(trigger.message.as_deref(), Some("确认写入 act_1 deadbeef"));
        assert_eq!(trigger.command_text(), "确认写入 act_1 deadbeef");
        // The assembled context still buries the command under a `Latest comment by` header.
        assert!(crate::approvals::parse_approval(&trigger.text).is_none());
        let approval = crate::approvals::parse_approval(trigger.command_text()).unwrap();
        assert_eq!(approval.action_id, "act_1");
    }

    #[test]
    fn a_latest_bot_comment_is_not_attributed_to_the_issue_author() {
        let issues: Vec<Issue> = serde_json::from_str(
            r#"[{"number":8,"title":"Fix startup","body":"body","updated_at":"2026-11-30T00:00:00Z","html_url":"https://example/8","user":{"login":"alice"},"labels":[],"pull_request":null}]"#,
        )
        .unwrap();
        let comments: Vec<Comment> = serde_json::from_str(
            r#"[{"id":12,"body":"确认解决 问题版本=1 版本=1.6.0 结果=ok 证据=log","created_at":"2026-11-30T00:01:00Z","user":{"login":"dependabot[bot]"}}]"#,
        )
        .unwrap();
        let ignored = std::collections::BTreeSet::new();
        let allowed = std::collections::BTreeSet::new();
        assert!(
            trigger_from_issue(
                &issues[0],
                &comments,
                "oceanbase/powercontext",
                &ignored,
                &allowed,
                "pc-mate[bot]",
            )
            .is_none(),
            "a bot comment must not become a maintainer-authored command"
        );
    }
    fn review(id: u64, login: &str, state: &str, head: &str, submitted_at: &str) -> ReviewPayload {
        serde_json::from_value(serde_json::json!({
            "id": id,
            "user": {"login": login},
            "state": state,
            "commit_id": head,
            "submitted_at": submitted_at,
            "body": "Fix startup"
        }))
        .unwrap()
    }

    #[test]
    fn a_current_approval_supersedes_an_earlier_change_request_on_the_first_poll() {
        let reviews = [
            review(2, "reviewer", "APPROVED", "current", "2026-12-05T01:02:00Z"),
            review(
                99,
                "reviewer",
                "CHANGES_REQUESTED",
                "current",
                "2026-12-05T01:01:00Z",
            ),
            review(
                3,
                "reviewer",
                "COMMENTED",
                "current",
                "2026-12-05T01:00:00Z",
            ),
            review(
                4,
                "submitter",
                "CHANGES_REQUESTED",
                "current",
                "2026-12-05T01:04:00Z",
            ),
        ];

        let selected = current_reviews(&reviews, "SUBMITTER", "current");
        assert_eq!(
            selected.iter().map(|review| review.id).collect::<Vec<_>>(),
            [2]
        );
        assert!(current_reviews(&reviews, "submitter", "next").is_empty());
    }

    #[test]
    fn an_effective_change_request_carries_its_body_and_inline_comments() {
        let reviews = [
            review(1, "reviewer", "APPROVED", "current", "2026-12-05T01:01:00Z"),
            review(
                2,
                "reviewer",
                "CHANGES_REQUESTED",
                "current",
                "2026-12-05T01:01:00Z",
            ),
            review(3, "reviewer", "APPROVED", "old", "2026-12-05T01:03:00Z"),
        ];
        let comments = [ReviewCommentPayload {
            id: None,
            node_id: None,
            in_reply_to_id: None,
            pull_request_review_id: Some(2),
            body: Some("the flag is read twice".into()),
            path: Some("src/lib.rs".into()),
            line: Some(12),
        }];

        let selected = current_reviews(&reviews, "submitter", "current")[0];
        assert_eq!(selected.state, "CHANGES_REQUESTED");
        assert_eq!(
            review_findings(selected, &comments),
            ["Fix startup", "src/lib.rs:12: the flag is read twice"]
        );
    }

    const OPEN_PULL_REQUEST: &str =
        r#"{"state":"open","merged":false,"head":{"sha":"current"},"user":{"login":"submitter"}}"#;

    async fn poll_review_fixture(
        reviewers: &[String],
        reviews: serde_json::Value,
        comments: Option<serde_json::Value>,
        token_env: Option<&str>,
    ) -> PullRequestReview {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let api_base = format!("http://{}", listener.local_addr().unwrap());
        let authenticated = token_env.is_some();
        let mut responses = vec![
            (
                "/pulls/7 HTTP/",
                serde_json::from_str(OPEN_PULL_REQUEST).unwrap(),
            ),
            ("/pulls/7/reviews?per_page=100&page=1 HTTP/", reviews),
        ];
        if let Some(comments) = comments {
            let with_threads = comments
                .as_array()
                .unwrap()
                .iter()
                .any(|comment| comment.get("node_id").is_some());
            responses.push(("/pulls/7/comments?per_page=100&page=1 HTTP/", comments));
            if with_threads {
                responses.push(("/graphql HTTP/", serde_json::json!({
                    "data": {"repository": {"pullRequest": {"reviewThreads": {
                        "nodes": [{"isResolved": true, "comments": {"nodes": [{"id": "resolved-root"}]}}],
                        "pageInfo": {"hasNextPage": false, "endCursor": null}
                    }}}}
                })));
            }
        }
        let server = std::thread::spawn(move || {
            for (path, payload) in responses {
                let (mut socket, _) = listener.accept().unwrap();
                socket
                    .set_read_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                let mut reader = BufReader::new(&socket);
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                assert!(line.contains(path), "{line}");
                let mut authorized = false;
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap() == 0 || line == "\r\n" {
                        break;
                    }
                    authorized |= line
                        .trim()
                        .eq_ignore_ascii_case("authorization: Bearer test-token");
                }
                assert_eq!(authorized, authenticated, "{path}");
                let body = payload.to_string();
                write!(
                    socket,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                )
                .unwrap();
            }
        });
        let source = GithubSource::new(GithubConfig {
            api_base,
            repository: "oceanbase/powercontext".into(),
            pull_request: crate::config::PullRequestConfig {
                submitter_token_env: token_env.unwrap_or_default().into(),
                ..crate::config::PullRequestConfig::default()
            },
            ..GithubConfig::default()
        });
        let result = source.pull_request_review(7, reviewers).await.unwrap();
        server.join().unwrap();
        result
    }

    #[tokio::test]
    async fn public_pr_polling_uses_the_submitter_token_with_issue_writes_off() {
        let token_env = "PC_MATE_TEST_REVIEW_TOKEN";
        std::env::set_var(token_env, "test-token");
        let reviews = serde_json::json!([{
            "id": 1, "user": {"login": "reviewer"}, "state": "APPROVED",
            "commit_id": "current", "submitted_at": "2026-12-05T01:01:00Z"
        }]);
        let result = poll_review_fixture(
            &["reviewer".into()],
            reviews,
            Some(serde_json::json!([])),
            Some(token_env),
        )
        .await;
        std::env::remove_var(token_env);
        assert_eq!(
            result,
            PullRequestReview::Approved {
                head: "current".into(),
                notes: vec![]
            }
        );
    }

    #[tokio::test]
    async fn issue_polling_reads_with_the_submitter_token() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let api_base = format!("http://{}", listener.local_addr().unwrap());
        let token_env = "PC_MATE_TEST_ISSUE_READ_TOKEN";
        std::env::set_var(token_env, "test-token");
        let (done, received) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(&socket);
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            assert!(line.contains("/issues?"), "{line}");
            let mut authorized = false;
            loop {
                line.clear();
                if reader.read_line(&mut line).unwrap() == 0 || line == "\r\n" {
                    break;
                }
                authorized |= line
                    .trim()
                    .eq_ignore_ascii_case("authorization: Bearer test-token");
            }
            assert!(authorized, "the issue read is authenticated");
            let body = "[]";
            write!(
                socket,
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            )
            .unwrap();
            done.send(()).unwrap();
        });
        let source = GithubSource::new(GithubConfig {
            enabled: true,
            api_base,
            repository: "oceanbase/powercontext".into(),
            bot_login: "maintainer[bot]".into(),
            pull_request: crate::config::PullRequestConfig {
                submitter_token_env: token_env.into(),
                ..crate::config::PullRequestConfig::default()
            },
            ..GithubConfig::default()
        });
        let poll = source.poll().await.unwrap();
        std::env::remove_var(token_env);
        assert!(poll.triggers.is_empty());
        received.recv_timeout(Duration::from_secs(2)).unwrap();
    }

    #[tokio::test]
    async fn current_approval_discards_superseded_findings_and_keeps_advisory_comments() {
        let reviews = serde_json::json!([
            {"id": 2, "user": {"login": "reviewer"}, "state": "APPROVED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:02:00Z", "body": "Fixed"},
            {"id": 1, "user": {"login": "reviewer"}, "state": "CHANGES_REQUESTED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:01:00Z", "body": "Fix X"}
        ]);
        let comments = serde_json::json!([
            {"pull_request_review_id": 1, "body": "Superseded"},
            {"pull_request_review_id": 2, "body": "Optional follow-up"}
        ]);
        assert_eq!(
            poll_review_fixture(&["reviewer".into()], reviews, Some(comments), None).await,
            PullRequestReview::Approved {
                head: "current".into(),
                notes: vec!["Optional follow-up".into()]
            }
        );
    }

    #[tokio::test]
    async fn resolved_inline_threads_do_not_block_approval() {
        let reviews = serde_json::json!([
            {"id": 1, "user": {"login": "reviewer"}, "state": "APPROVED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:01:00Z"},
            {"id": 2, "user": {"login": "outsider"}, "state": "COMMENTED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:02:00Z"}
        ]);
        let comments = serde_json::json!([
            {"id": 31, "node_id": "resolved-root", "pull_request_review_id": 2, "body": "Already handled"},
            {"id": 32, "node_id": "resolved-reply", "in_reply_to_id": 31,
             "pull_request_review_id": 2, "body": "Follow-up on the same thread"}
        ]);
        let token_env = "PC_MATE_TEST_RESOLVED_THREAD_TOKEN";
        std::env::set_var(token_env, "test-token");
        let result = poll_review_fixture(
            &["reviewer".into()],
            reviews,
            Some(comments),
            Some(token_env),
        )
        .await;
        std::env::remove_var(token_env);
        assert_eq!(
            result,
            PullRequestReview::Approved {
                head: "current".into(),
                notes: vec![]
            }
        );
    }

    #[tokio::test]
    async fn feedback_from_uninvited_reviewers_is_returned_for_verification() {
        let reviews = serde_json::json!([
            {"id": 1, "user": {"login": "reviewer"}, "state": "APPROVED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:01:00Z"},
            {"id": 2, "user": {"login": "uninvited"}, "state": "COMMENTED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:02:00Z"},
            {"id": 5, "user": {"login": "uninvited"}, "state": "COMMENTED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:02:01Z", "body": "Thanks"},
            {"id": 3, "user": {"login": "another-reviewer"}, "state": "CHANGES_REQUESTED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:03:00Z", "body": "Check the error"},
            {"id": 4, "user": {"login": "uninvited"}, "state": "CHANGES_REQUESTED",
             "commit_id": "old", "submitted_at": "2026-12-05T01:00:00Z", "body": "Obsolete"}
        ]);
        let comments = serde_json::json!([
            {"pull_request_review_id": 1, "body": "Optional note", "path": "src/lib.rs", "line": 7},
            {"pull_request_review_id": 2, "body": "Handle the empty input", "path": "src/lib.rs", "line": 12},
            {"pull_request_review_id": 4, "body": "Old comment", "path": "src/lib.rs", "line": 15}
        ]);
        for (reviewers, otherwise) in [
            (
                vec!["reviewer".into()],
                PullRequestReview::Approved {
                    head: "current".into(),
                    notes: vec!["src/lib.rs:7: Optional note".into()],
                },
            ),
            (
                Vec::new(),
                PullRequestReview::Pending {
                    head: "current".into(),
                },
            ),
        ] {
            assert_eq!(
                poll_review_fixture(&reviewers, reviews.clone(), Some(comments.clone()), None)
                    .await,
                PullRequestReview::CommunityFeedback {
                    head: "current".into(),
                    findings: vec![
                        "src/lib.rs:12: Handle the empty input".into(),
                        "Check the error".into()
                    ],
                    otherwise: Box::new(otherwise),
                }
            );
        }
    }

    #[tokio::test]
    async fn automatic_approval_requires_every_invited_account() {
        let reviews = serde_json::json!([
            {"id": 1, "user": {"login": "alice"}, "state": "APPROVED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:01:00Z"},
            {"id": 2, "user": {"login": "outside"}, "state": "APPROVED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:02:00Z"}
        ]);
        for (reviewers, expected) in [
            (
                vec!["alice".into(), "bob".into()],
                PullRequestReview::Pending {
                    head: "current".into(),
                },
            ),
            (
                vec!["Alice".into(), "outside".into()],
                PullRequestReview::Approved {
                    head: "current".into(),
                    notes: vec![],
                },
            ),
            (
                Vec::new(),
                PullRequestReview::Pending {
                    head: "current".into(),
                },
            ),
        ] {
            let comments = matches!(expected, PullRequestReview::Approved { .. })
                .then_some(serde_json::json!([]));
            assert_eq!(
                poll_review_fixture(&reviewers, reviews.clone(), comments, None).await,
                expected
            );
        }
    }

    #[tokio::test]
    async fn advisory_notes_come_from_invited_approvers_only() {
        let reviews = serde_json::json!([
            {"id": 1, "user": {"login": "maintainer"}, "state": "APPROVED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:01:00Z"},
            {"id": 2, "user": {"login": "outside"}, "state": "APPROVED",
             "commit_id": "current", "submitted_at": "2026-12-05T01:02:00Z"}
        ]);
        let comments = serde_json::json!([
            {"id": 10, "pull_request_review_id": 1, "body": "invited note",
             "path": "src/lib.rs", "line": 3},
            {"id": 11, "pull_request_review_id": 2, "body": "outside note",
             "path": "src/lib.rs", "line": 4}
        ]);
        assert_eq!(
            poll_review_fixture(&["maintainer".into()], reviews, Some(comments), None).await,
            PullRequestReview::Approved {
                head: "current".into(),
                notes: vec!["src/lib.rs:3: invited note".into()],
            }
        );
    }

    #[test]
    fn a_retry_after_window_never_shrinks_and_accepts_an_http_date() {
        let base = Utc::now() + ChronoDuration::seconds(60);
        assert_eq!(
            later_read_after(Some(base), base - ChronoDuration::seconds(55)),
            base,
            "a later response must not shorten the window"
        );
        let seconds = parse_retry_after("120").expect("seconds");
        assert!(seconds >= Utc::now() + ChronoDuration::seconds(100));
        assert_eq!(
            parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT")
                .expect("http date")
                .timestamp(),
            1_445_412_480
        );
    }

    #[tokio::test]
    async fn a_new_issue_whose_only_comment_is_a_bots_is_triaged_from_its_body() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let api_base = format!("http://{}", listener.local_addr().unwrap());
        let issue = serde_json::json!([{
            "number": 7, "title": "Bug", "body": "the body",
            "user": {"login": "alice"},
            "updated_at": "2026-12-01T00:00:00Z", "comments": 1
        }]);
        let responses = [
            ("/issues?", issue.clone()),
            (
                "page=1 ",
                serde_json::json!([{
                    "id": 10, "created_at": "2026-12-01T00:00:00Z",
                    "user": {"login": "ci[bot]"}, "body": "welcome"
                }]),
            ),
            ("/issues?", issue),
        ];
        let (done, received) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            for (path, response) in responses {
                let (mut socket, _) = listener.accept().unwrap();
                let mut line = String::new();
                BufReader::new(&socket).read_line(&mut line).unwrap();
                assert!(line.contains(path), "{line}");
                let data = response.to_string();
                write!(
                    socket,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    data.len(),
                    data
                )
                .unwrap();
            }
            done.send(()).unwrap();
        });
        let source = GithubSource::new(GithubConfig {
            enabled: true,
            api_base,
            repository: "oceanbase/powercontext".into(),
            bot_login: "maintainer[bot]".into(),
            ..GithubConfig::default()
        });

        let baseline = source.poll().await.unwrap();
        assert_eq!(baseline.triggers.len(), 1, "the issue is triaged once");
        assert_eq!(baseline.triggers[0].actor, "alice");
        assert!(baseline.triggers[0].text.contains("the body"));
        let next = source
            .poll_after(&baseline.cursors, false, None)
            .await
            .unwrap();
        assert!(next.triggers.is_empty(), "the body is not emitted twice");
        received.recv_timeout(Duration::from_secs(2)).unwrap();
    }

    #[tokio::test]
    async fn one_issues_unreadable_comments_do_not_cost_the_others_their_round() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let api_base = format!("http://{}", listener.local_addr().unwrap());
        let responses = [
            (
                "/issues?",
                serde_json::json!([
                    {"number": 7, "title": "Broken", "user": {"login": "alice"},
                     "updated_at": "2026-12-01T00:00:00Z", "comments": 1},
                    {"number": 8, "title": "Healthy", "user": {"login": "bob"},
                     "updated_at": "2026-12-01T00:00:00Z", "comments": 1}
                ]),
            ),
            ("/issues/7/comments", serde_json::json!([])),
            (
                "/issues/8/comments",
                serde_json::json!([{
                    "id": 20, "created_at": "2026-12-01T00:00:00Z",
                    "user": {"login": "carol"}, "body": "please fix"
                }]),
            ),
        ];
        let (done, received) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            for (path, response) in responses {
                let (mut socket, _) = listener.accept().unwrap();
                let mut line = String::new();
                BufReader::new(&socket).read_line(&mut line).unwrap();
                assert!(line.contains(path), "{line}");
                let data = response.to_string();
                write!(
                    socket,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    data.len(),
                    data
                )
                .unwrap();
            }
            done.send(()).unwrap();
        });
        let source = GithubSource::new(GithubConfig {
            enabled: true,
            api_base,
            repository: "oceanbase/powercontext".into(),
            bot_login: "maintainer[bot]".into(),
            ..GithubConfig::default()
        });

        let poll = source
            .poll_after(&BTreeMap::new(), false, None)
            .await
            .expect("the healthy issue still yields its trigger");
        assert_eq!(poll.triggers.len(), 1);
        assert_eq!(poll.triggers[0].actor, "carol");
        assert!(poll.cursors.contains_key(&8));
        assert!(
            !poll.cursors.contains_key(&7),
            "the cursor of the unreadable issue is unchanged"
        );
        received.recv_timeout(Duration::from_secs(2)).unwrap();
    }

    #[tokio::test]
    async fn an_unchanged_issue_list_is_a_conditional_read() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let api_base = format!("http://{}", listener.local_addr().unwrap());
        let issue = serde_json::json!([{
            "number": 7, "title": "Bug", "body": "the body",
            "user": {"login": "alice"},
            "updated_at": "2026-12-01T00:00:00Z", "comments": 0
        }]);
        let (done, received) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            for (index, expected) in [None, Some("\"v1\"")].into_iter().enumerate() {
                let (mut socket, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(&socket);
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                assert!(line.contains("/issues?"), "{line}");
                let mut validator = None;
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap() == 0 || line == "\r\n" {
                        break;
                    }
                    if let Some(value) = line.to_ascii_lowercase().strip_prefix("if-none-match:") {
                        validator = Some(value.trim().to_string());
                    }
                }
                assert_eq!(validator.as_deref(), expected, "poll {index}");
                if index == 0 {
                    let data = issue.to_string();
                    write!(
                        socket,
                        "HTTP/1.1 200 OK\r\nETag: \"v1\"\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        data.len(),
                        data
                    )
                    .unwrap();
                } else {
                    write!(
                        socket,
                        "HTTP/1.1 304 Not Modified\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    .unwrap();
                }
            }
            done.send(()).unwrap();
        });
        let source = GithubSource::new(GithubConfig {
            enabled: true,
            api_base,
            repository: "oceanbase/powercontext".into(),
            bot_login: "maintainer[bot]".into(),
            ..GithubConfig::default()
        });

        let first = source.poll().await.unwrap();
        assert_eq!(first.triggers.len(), 1);
        let second = source
            .poll_after(&first.cursors, false, None)
            .await
            .unwrap();
        assert!(second.triggers.is_empty());
        assert_eq!(second.cursors, first.cursors);
        received.recv_timeout(Duration::from_secs(2)).unwrap();
    }

    #[tokio::test]
    async fn a_failed_comment_read_keeps_the_old_validator_and_retries_the_list() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let api_base = format!("http://{}", listener.local_addr().unwrap());
        let issue = serde_json::json!([{
            "number": 7, "title": "Bug", "body": "the body",
            "user": {"login": "alice"},
            "updated_at": "2026-12-01T00:00:00Z", "comments": 1
        }]);
        let comment = serde_json::json!([{
            "id": 10, "created_at": "2026-12-01T00:00:00Z",
            "user": {"login": "carol"}, "body": "please fix"
        }]);
        let (done, received) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            for (index, (path, status)) in [
                ("/issues?", 200),
                ("/issues/7/comments", 500),
                ("/issues?", 200),
                ("/issues/7/comments", 200),
            ]
            .into_iter()
            .enumerate()
            {
                let (mut socket, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(&socket);
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                assert!(line.contains(path), "request {index}: {line}");
                let mut validator = None;
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap() == 0 || line == "\r\n" {
                        break;
                    }
                    if let Some(value) = line.to_ascii_lowercase().strip_prefix("if-none-match:") {
                        validator = Some(value.trim().to_string());
                    }
                }
                assert_eq!(
                    validator, None,
                    "request {index} must not reuse a validator the failed round never committed"
                );
                if status == 200 {
                    let data = if path.starts_with("/issues?") {
                        issue.to_string()
                    } else {
                        comment.to_string()
                    };
                    write!(
                        socket,
                        "HTTP/1.1 200 OK\r\nETag: \"v1\"\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        data.len(),
                        data
                    )
                    .unwrap();
                } else {
                    write!(
                        socket,
                        "HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    .unwrap();
                }
            }
            done.send(()).unwrap();
        });
        let source = GithubSource::new(GithubConfig {
            enabled: true,
            api_base,
            repository: "oceanbase/powercontext".into(),
            bot_login: "maintainer[bot]".into(),
            ..GithubConfig::default()
        });

        let failed = source
            .poll_after(&BTreeMap::new(), false, None)
            .await
            .unwrap();
        assert!(failed.triggers.is_empty());
        assert!(
            !failed.cursors.contains_key(&7),
            "a failed comment read must not advance the issue"
        );

        let retried = source
            .poll_after(&failed.cursors, false, None)
            .await
            .unwrap();
        assert_eq!(retried.triggers.len(), 1);
        assert_eq!(retried.triggers[0].actor, "carol");
        assert_eq!(
            retried.triggers[0].message.as_deref(),
            Some("please fix"),
            "the retried round reaches the comment it could not read"
        );
        received.recv_timeout(Duration::from_secs(2)).unwrap();
    }
}
