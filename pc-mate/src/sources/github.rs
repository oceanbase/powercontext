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

use std::collections::{BTreeMap, BTreeSet};
use std::ffi::OsString;
use std::path::PathBuf;
use std::time::Duration;

use anyhow::{anyhow, Context, Result};
use serde::Deserialize;

use crate::config::{GithubConfig, Settings};
use crate::model::{is_human_login, Trigger};
use crate::util::{format_error, parse_time, run_command, truncate_chars};

#[derive(Clone)]
pub struct GithubSource {
    config: GithubConfig,
    env: BTreeMap<OsString, OsString>,
    checkout: PathBuf,
}

#[derive(Debug, Clone)]
pub struct GithubPoll {
    pub triggers: Vec<Trigger>,
    pub own_login: String,
}

#[derive(Debug, Deserialize)]
struct Issue {
    number: u64,
    title: String,
    #[serde(default)]
    body: Option<String>,
    updated_at: String,
    html_url: Option<String>,
    user: User,
    #[serde(default)]
    labels: Vec<Label>,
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

impl GithubSource {
    pub fn from_settings(settings: &Settings) -> Self {
        Self {
            config: settings.github.clone(),
            env: settings.agent.environment(),
            checkout: settings.checkout.clone(),
        }
    }

    pub fn new(config: GithubConfig, env: BTreeMap<OsString, OsString>, checkout: PathBuf) -> Self {
        Self {
            config,
            env,
            checkout,
        }
    }

    pub async fn own_login(&self) -> Result<String> {
        let output = self
            .gh(&["api".into(), "user".into()])
            .await
            .context("read authenticated GitHub user")?;
        if !output.success() {
            anyhow::bail!("gh api user failed: {}", format_error(&output));
        }
        let value: serde_json::Value =
            serde_json::from_str(output.stdout.trim()).context("parse gh api user response")?;
        value
            .get("login")
            .and_then(|value| value.as_str())
            .map(str::to_string)
            .ok_or_else(|| anyhow!("gh api user response has no login"))
    }

    pub async fn poll(&self) -> Result<GithubPoll> {
        if !self.config.enabled {
            return Ok(GithubPoll {
                triggers: Vec::new(),
                own_login: String::new(),
            });
        }
        let repository = self.config.repository.trim();
        let own_login = self.own_login().await?;
        let limit = self.config.max_open_issues.clamp(1, 100);
        let endpoint = format!(
            "repos/{repository}/issues?state=open&sort=updated&direction=desc&per_page=100"
        );
        let output = self
            .gh(&["api".into(), endpoint])
            .await
            .context("list open GitHub issues")?;
        if !output.success() {
            anyhow::bail!("gh api issues failed: {}", format_error(&output));
        }
        let issues: Vec<Issue> =
            serde_json::from_str(output.stdout.trim()).context("parse GitHub issue list")?;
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
        for issue in issues {
            if issue.pull_request.is_some() {
                continue;
            }
            if triggers.len() >= limit {
                break;
            }
            let author = issue.user.login.as_str();
            if !is_human_login(author)
                || author.eq_ignore_ascii_case(&own_login)
                || (!allowed.is_empty() && !allowed.contains(&author.to_ascii_lowercase()))
            {
                continue;
            }
            if issue
                .labels
                .iter()
                .any(|label| ignored.contains(&label.name.to_ascii_lowercase()))
            {
                continue;
            }
            let comments = self.latest_comments(issue.number).await.unwrap_or_default();
            let latest = comments.last();
            if latest
                .map(|comment| comment.user.login.eq_ignore_ascii_case(&own_login))
                .unwrap_or(false)
            {
                continue;
            }
            let actor = latest
                .map(|comment| comment.user.login.as_str())
                .filter(|login| is_human_login(login) && !login.eq_ignore_ascii_case(&own_login))
                .unwrap_or(author);
            if !allowed.is_empty() && !allowed.contains(&actor.to_ascii_lowercase()) {
                continue;
            }
            let at = latest
                .map(|comment| parse_time(&comment.created_at))
                .unwrap_or_else(|| parse_time(&issue.updated_at));
            let latest_comment_id = latest.map(|comment| comment.id);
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
            let trigger = Trigger::github(
                repository,
                issue.number,
                &issue.title,
                &body_text,
                actor,
                at,
                issue.html_url,
                &issue.updated_at,
                latest_comment_id,
            );
            triggers.push(trigger);
        }
        Ok(GithubPoll {
            triggers,
            own_login,
        })
    }

    async fn latest_comments(&self, number: u64) -> Result<Vec<Comment>> {
        let repository = self.config.repository.trim();
        let endpoint = format!("repos/{repository}/issues/{number}/comments?per_page=100");
        let output = self
            .gh(&["api".into(), endpoint])
            .await
            .with_context(|| format!("list comments on issue #{number}"))?;
        if !output.success() {
            anyhow::bail!("gh api issue comments failed: {}", format_error(&output));
        }
        serde_json::from_str(output.stdout.trim()).context("parse GitHub issue comments")
    }

    pub async fn reply(&self, trigger: &Trigger, text: &str) -> Result<Option<String>> {
        let number = trigger
            .channel
            .number
            .ok_or_else(|| anyhow!("GitHub trigger has no issue number"))?;
        let repository = trigger
            .channel
            .repository
            .as_deref()
            .unwrap_or(self.config.repository.trim());
        let output = self
            .gh_with_stdin(
                &[
                    "issue".into(),
                    "comment".into(),
                    number.to_string(),
                    "--repo".into(),
                    repository.to_string(),
                    "--body-file".into(),
                    "-".into(),
                ],
                text,
            )
            .await
            .context("reply to GitHub issue")?;
        if !output.success() {
            anyhow::bail!("gh issue comment failed: {}", format_error(&output));
        }
        let id = output
            .stdout
            .lines()
            .map(str::trim)
            .rfind(|line| line.starts_with("http"))
            .map(str::to_string);
        Ok(id)
    }

    pub async fn add_labels(&self, trigger: &Trigger, labels: &[String]) -> Result<()> {
        if labels.is_empty() {
            return Ok(());
        }
        let number = trigger
            .channel
            .number
            .ok_or_else(|| anyhow!("GitHub trigger has no issue number"))?;
        let repository = trigger
            .channel
            .repository
            .as_deref()
            .unwrap_or(self.config.repository.trim());
        let output = self
            .gh(&[
                "issue".into(),
                "edit".into(),
                number.to_string(),
                "--repo".into(),
                repository.to_string(),
                "--add-label".into(),
                labels.join(","),
            ])
            .await
            .context("add labels to GitHub issue")?;
        if !output.success() {
            anyhow::bail!("gh issue edit failed: {}", format_error(&output));
        }
        Ok(())
    }

    pub async fn create_draft_pr(
        &self,
        branch: &str,
        base: &str,
        title: &str,
        body: &str,
    ) -> Result<String> {
        let output = self
            .gh_with_stdin(
                &[
                    "pr".into(),
                    "create".into(),
                    "--draft".into(),
                    "--repo".into(),
                    self.config.repository.trim().to_string(),
                    "--head".into(),
                    branch.to_string(),
                    "--base".into(),
                    base.to_string(),
                    "--title".into(),
                    truncate_chars(title, 120),
                    "--body-file".into(),
                    "-".into(),
                ],
                body,
            )
            .await
            .context("create draft pull request")?;
        if !output.success() {
            anyhow::bail!("gh pr create failed: {}", format_error(&output));
        }
        output
            .stdout
            .lines()
            .map(str::trim)
            .rfind(|line| line.starts_with("http"))
            .map(str::to_string)
            .ok_or_else(|| anyhow!("gh pr create returned no URL"))
    }

    pub async fn default_branch(&self) -> Result<String> {
        let output = self
            .gh(&[
                "repo".into(),
                "view".into(),
                self.config.repository.trim().to_string(),
                "--json".into(),
                "defaultBranchRef".into(),
            ])
            .await
            .context("read repository default branch")?;
        if !output.success() {
            anyhow::bail!("gh repo view failed: {}", format_error(&output));
        }
        let value: serde_json::Value =
            serde_json::from_str(output.stdout.trim()).context("parse gh repo view")?;
        value
            .get("defaultBranchRef")
            .and_then(|value| value.get("name"))
            .and_then(|value| value.as_str())
            .map(str::to_string)
            .ok_or_else(|| anyhow!("repository default branch missing"))
    }

    async fn gh(&self, args: &[String]) -> Result<crate::util::CommandOutput> {
        run_command(
            &self.config.cli,
            args,
            &self.checkout,
            &self.env,
            None,
            Duration::from_secs(60),
        )
        .await
    }

    async fn gh_with_stdin(
        &self,
        args: &[String],
        input: &str,
    ) -> Result<crate::util::CommandOutput> {
        run_command(
            &self.config.cli,
            args,
            &self.checkout,
            &self.env,
            Some(input),
            Duration::from_secs(90),
        )
        .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_open_issue_payload() {
        let payload = r#"[
          {"number":1,"title":"Bug","body":"body","updated_at":"2026-11-30T00:00:00Z",
           "html_url":"https://example/1","user":{"login":"alice"},
           "labels":[{"name":"bug"}],"pull_request":null}
        ]"#;
        let issues: Vec<Issue> = serde_json::from_str(payload).unwrap();
        assert_eq!(issues.len(), 1);
        assert_eq!(issues[0].number, 1);
        assert!(issues[0].pull_request.is_none());
    }
}
