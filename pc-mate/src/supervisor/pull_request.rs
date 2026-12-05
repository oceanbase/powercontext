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

//! The pull request a finished implementation opens, and the review loop around it.
//!
//! A work item that implemented something can end in a pull request of its own: the branch is
//! already on the remote, so the pull request is one API call and one review request. What
//! comes back from that review is read again, and the implementation runs once more with the
//! findings, until the review is satisfied or the round budget is spent.
//!
//! The channel is a trait so that the loop can be tested without a network. What is under
//! test is what pc-mate does with a review, not how GitHub answers one.

use anyhow::Result;
use async_trait::async_trait;

use crate::channels::github::{GithubSource, OpenedPullRequest, ReviewFindings};
use crate::domain::SeenReviews;

/// What the supervisor needs from GitHub to open a pull request and read its review.
#[async_trait]
pub trait PullRequestChannel: Send + Sync {
    /// Open a pull request for a branch that is already on the remote.
    async fn open(
        &self,
        head: &str,
        base: &str,
        title: &str,
        body: &str,
    ) -> Result<OpenedPullRequest>;
    /// Ask an account to review the pull request.
    async fn request_review(&self, number: u64, reviewers: &[String]) -> Result<()>;
    /// What the reviews of the pull request say that was not read yet.
    ///
    /// The channel reports every review of a pull request again and again, so it is told which
    /// ones were read already. The answer carries only what is new, together with the ids of
    /// everything this reading covered.
    async fn findings(&self, number: u64, seen: &SeenReviews) -> Result<ReviewFindings>;
    /// The branch a pull request is opened against.
    async fn default_branch(&self) -> Result<String>;
}

/// The channel that talks to GitHub.
pub struct GithubPullRequests {
    source: GithubSource,
}

impl GithubPullRequests {
    pub fn new(config: crate::config::GithubConfig) -> Self {
        Self {
            source: GithubSource::new(config),
        }
    }
}

#[async_trait]
impl PullRequestChannel for GithubPullRequests {
    async fn open(
        &self,
        head: &str,
        base: &str,
        title: &str,
        body: &str,
    ) -> Result<OpenedPullRequest> {
        self.source
            .create_pull_request(head, base, title, body)
            .await
    }

    async fn request_review(&self, number: u64, reviewers: &[String]) -> Result<()> {
        self.source.request_reviewers(number, reviewers).await
    }

    async fn findings(&self, number: u64, seen: &SeenReviews) -> Result<ReviewFindings> {
        self.source.pull_request_findings(number, seen).await
    }

    async fn default_branch(&self) -> Result<String> {
        self.source.default_branch().await
    }
}
