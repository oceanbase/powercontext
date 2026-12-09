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

//! Publishing a tracking issue for an accepted Feishu implementation request.

use std::sync::OnceLock;

use async_trait::async_trait;
use regex::Regex;
use sha2::{Digest, Sha256};

use crate::channels::github::{GithubSource, WriteOutcome};
use crate::config::GithubConfig;
use crate::kernel::entities::WorkItem;

#[async_trait]
pub trait IssueChannel: Send + Sync {
    async fn create(&self, repository: &str, title: &str, body: &str) -> WriteOutcome;
}

pub struct GithubIssues(GithubSource);

impl GithubIssues {
    pub fn new(config: GithubConfig) -> Self {
        Self(GithubSource::new(config))
    }
}

#[async_trait]
impl IssueChannel for GithubIssues {
    async fn create(&self, repository: &str, title: &str, body: &str) -> WriteOutcome {
        self.0.create_issue(repository, title, body).await
    }
}

/// A stable key ties the external write to the accepted work item, including after a restart.
pub fn reservation_key(work_item_id: &str) -> String {
    let mut digest = Sha256::new();
    digest.update(b"pc-mate:tracking-issue:");
    digest.update(work_item_id.as_bytes());
    hex::encode(digest.finalize())
}

/// Do not copy a raw conversation to a public issue. Refuse common credential and private
/// connection patterns in the model's summary; the requester can send a clean description.
pub fn draft(work_item: &WorkItem) -> Option<(String, String)> {
    static PRIVATE: OnceLock<Regex> = OnceLock::new();
    let private = PRIVATE.get_or_init(|| {
        Regex::new(concat!(
            r"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|",
            r"\b(?:sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9_]{12,}|github_pat_[a-z0-9_]{12,})\b|",
            r"\b(?:password|passwd|api[_-]?key|access[_-]?token|secret)\s*[:=]\s*[\x22']?[^\s,;\x22']{4,}|",
            r"\b(?:mysql|postgres(?:ql)?|mongodb|redis)://|",
            r"\b\d{1,3}(?:\.\d{1,3}){3}\b|",
            r"\bhttps?://(?:[^/\s@]+@|localhost(?:[:/\s)]|$)|",
            r"[a-z0-9.-]*internal[a-z0-9.-]*(?:[:/\s)]|$)|",
            r"[a-z0-9.-]+\.(?:corp|local|lan)(?:[:/\s)]|$))|",
            r"/(?:home|root|etc|data)/[^\s]+)"
        ))
        .expect("the public issue guard is a valid regular expression")
    });
    let title = work_item.title.trim();
    let body = work_item.verdict.issue_body.trim();
    if title.is_empty() || body.is_empty() || private.is_match(title) || private.is_match(body) {
        return None;
    }
    Some((
        crate::util::truncate_chars(title, 120),
        crate::util::truncate_chars(body, 12_000),
    ))
}
