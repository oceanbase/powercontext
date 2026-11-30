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

use std::collections::BTreeMap;
use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{bail, Context, Result};

use crate::config::Settings;
use crate::model::{Ticket, WorktreeRecord};
use crate::state::atomic_write;
use crate::util::{format_error, run_command, slug};

#[derive(Clone)]
pub struct WorktreeManager {
    checkout: PathBuf,
    work_root: PathBuf,
    state_dir: PathBuf,
    branch_prefix: String,
    remote: String,
    env: BTreeMap<OsString, OsString>,
}

impl WorktreeManager {
    pub fn from_settings(settings: &Settings) -> Self {
        Self {
            checkout: settings.checkout.clone(),
            work_root: settings.work_dir(),
            state_dir: settings.state_dir.clone(),
            branch_prefix: settings.implementation.branch_prefix.clone(),
            remote: settings.git.remote.clone(),
            env: settings.agent.environment(),
        }
    }

    pub fn new(
        checkout: PathBuf,
        work_root: PathBuf,
        state_dir: PathBuf,
        branch_prefix: String,
        remote: String,
        env: BTreeMap<OsString, OsString>,
    ) -> Self {
        Self {
            checkout,
            work_root,
            state_dir,
            branch_prefix,
            remote,
            env,
        }
    }

    pub fn path(&self) -> &Path {
        &self.work_root
    }

    pub fn branch_name(&self, ticket: &Ticket) -> String {
        let title = if ticket.verdict.title.trim().is_empty() {
            &ticket.trigger.text
        } else {
            &ticket.verdict.title
        };
        let mut slug = slug(title, 48);
        if slug.is_empty() {
            slug = "maintenance".to_string();
        }
        let suffix = ticket
            .id
            .chars()
            .rev()
            .take(6)
            .collect::<String>()
            .chars()
            .rev()
            .collect::<String>();
        format!("{}{}-{}", self.branch_prefix, slug, suffix)
    }

    pub async fn create(&self, ticket: &Ticket) -> Result<WorktreeRecord> {
        std::fs::create_dir_all(&self.work_root)
            .with_context(|| format!("create {}", self.work_root.display()))?;
        let directory = self.work_root.join(&ticket.id);
        if directory.exists() {
            bail!("worktree already exists: {}", directory.display());
        }
        if !self.is_git_checkout().await? {
            std::fs::create_dir_all(&directory)
                .with_context(|| format!("create {}", directory.display()))?;
            return Ok(WorktreeRecord {
                directory,
                branch: String::new(),
                base: None,
                pushed: false,
                removed: false,
            });
        }
        let base = self.head_sha().await?;
        let branch = self.branch_name(ticket);
        let output = self
            .git(
                &self.checkout,
                &[
                    "worktree".into(),
                    "add".into(),
                    "-b".into(),
                    branch.clone(),
                    directory.to_string_lossy().into_owned(),
                    base.clone(),
                ],
            )
            .await?;
        if !output.success() {
            bail!("git worktree add failed: {}", format_error(&output));
        }
        Ok(WorktreeRecord {
            directory,
            branch,
            base: Some(base),
            pushed: false,
            removed: false,
        })
    }

    pub async fn is_dirty(&self, worktree: &Path) -> Result<bool> {
        if !self.is_git_checkout().await? {
            return Ok(false);
        }
        let output = self
            .git(worktree, &["status".into(), "--porcelain".into()])
            .await?;
        if !output.success() {
            bail!("git status failed: {}", format_error(&output));
        }
        Ok(!output.stdout.trim().is_empty())
    }

    pub async fn commit_if_dirty(
        &self,
        worktree: &Path,
        name: &str,
        email: &str,
        message: &str,
    ) -> Result<Option<String>> {
        if !self.is_git_checkout().await? || !self.is_dirty(worktree).await? {
            return Ok(None);
        }
        let add = self.git(worktree, &["add".into(), "-A".into()]).await?;
        if !add.success() {
            bail!("git add failed: {}", format_error(&add));
        }
        let commit = self
            .git(
                worktree,
                &[
                    "-c".into(),
                    format!("user.name={name}"),
                    "-c".into(),
                    format!("user.email={email}"),
                    "commit".into(),
                    "-m".into(),
                    message.to_string(),
                ],
            )
            .await?;
        if !commit.success() {
            bail!("git commit failed: {}", format_error(&commit));
        }
        let sha = self
            .git(worktree, &["rev-parse".into(), "HEAD".into()])
            .await?;
        Ok(Some(sha.stdout.trim().to_string()))
    }

    pub async fn save_patch(&self, worktree: &Path, ticket_id: &str) -> Result<Option<PathBuf>> {
        if !self.is_git_checkout().await? {
            return Ok(None);
        }
        let output = self
            .git(worktree, &["diff".into(), "--binary".into(), "HEAD".into()])
            .await?;
        if !output.success() || output.stdout.trim().is_empty() {
            return Ok(None);
        }
        let path = self
            .state_dir
            .join("tickets")
            .join(ticket_id)
            .join("worktree.patch");
        atomic_write(&path, output.stdout.as_bytes())?;
        Ok(Some(path))
    }

    pub async fn push(&self, worktree: &Path, branch: &str) -> Result<()> {
        if branch.trim().is_empty() {
            bail!("cannot push from a non-git worktree");
        }
        let output = self
            .git(
                worktree,
                &[
                    "push".into(),
                    "-u".into(),
                    self.remote.clone(),
                    branch.to_string(),
                ],
            )
            .await?;
        if !output.success() {
            bail!("git push failed: {}", format_error(&output));
        }
        Ok(())
    }

    pub async fn commits_ahead(&self, worktree: &Path, base: Option<&str>) -> Result<usize> {
        let Some(base) = base else {
            return Ok(0);
        };
        if !self.is_git_checkout().await? {
            return Ok(0);
        }
        let output = self
            .git(
                worktree,
                &["rev-list".into(), "--count".into(), format!("{base}..HEAD")],
            )
            .await?;
        if !output.success() {
            bail!("git rev-list failed: {}", format_error(&output));
        }
        Ok(output.stdout.trim().parse::<usize>().unwrap_or(0))
    }

    pub async fn cleanup(
        &self,
        ticket_id: &str,
        record: &mut WorktreeRecord,
        push: bool,
        keep_on_failure: bool,
        remove_on_success: bool,
        success: bool,
    ) -> Result<bool> {
        if !success && keep_on_failure {
            return Ok(false);
        }
        if success && !remove_on_success {
            return Ok(false);
        }
        let directory = record.directory.clone();
        if !self.is_safe_path(&directory) {
            bail!(
                "refusing to remove worktree outside {}: {}",
                self.work_root.display(),
                directory.display()
            );
        }
        if !directory.exists() {
            record.removed = true;
            return Ok(true);
        }
        let patch = self.save_patch(&directory, ticket_id).await?;
        if patch.is_some() {
            tracing::warn!(
                target: "pc_maintainer::worktree",
                ticket = ticket_id,
                "dirty worktree patch saved before cleanup"
            );
        }
        if push && !record.branch.trim().is_empty() {
            self.push(&directory, &record.branch).await?;
            record.pushed = true;
        }
        if self.is_git_checkout().await? {
            let output = self
                .git(
                    &self.checkout,
                    &[
                        "worktree".into(),
                        "remove".into(),
                        "--force".into(),
                        directory.to_string_lossy().into_owned(),
                    ],
                )
                .await?;
            if !output.success() {
                bail!("git worktree remove failed: {}", format_error(&output));
            }
            if !record.branch.trim().is_empty() {
                let _ = self
                    .git(
                        &self.checkout,
                        &["branch".into(), "-D".into(), record.branch.clone()],
                    )
                    .await;
            }
        } else {
            std::fs::remove_dir_all(&directory)
                .with_context(|| format!("remove {}", directory.display()))?;
        }
        record.removed = true;
        Ok(true)
    }

    fn is_safe_path(&self, path: &Path) -> bool {
        if path == self.work_root {
            return false;
        }
        path.starts_with(&self.work_root)
    }

    async fn is_git_checkout(&self) -> Result<bool> {
        let output = self
            .git(
                &self.checkout,
                &["rev-parse".into(), "--is-inside-work-tree".into()],
            )
            .await?;
        Ok(output.success() && output.stdout.trim() == "true")
    }

    async fn head_sha(&self) -> Result<String> {
        let output = self
            .git(&self.checkout, &["rev-parse".into(), "HEAD".into()])
            .await?;
        if !output.success() {
            bail!("git rev-parse HEAD failed: {}", format_error(&output));
        }
        let sha = output.stdout.trim().to_string();
        if sha.is_empty() {
            bail!("git rev-parse HEAD returned an empty sha");
        }
        Ok(sha)
    }

    async fn git(&self, cwd: &Path, args: &[String]) -> Result<crate::util::CommandOutput> {
        let mut full = vec!["-C".to_string(), cwd.to_string_lossy().into_owned()];
        full.extend(args.iter().cloned());
        run_command(
            "git",
            &full,
            &self.checkout,
            &self.env,
            None,
            Duration::from_secs(120),
        )
        .await
        .context("run git")
    }

    pub fn ensure_work_root(&self) -> Result<()> {
        std::fs::create_dir_all(&self.work_root)
            .with_context(|| format!("create {}", self.work_root.display()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::{Priority, TriageCategory, TriageDecision, TriageVerdict, Trigger};
    use chrono::Utc;
    use std::process::Command;

    fn git(cwd: &Path, args: &[&str]) {
        let output = Command::new("git")
            .args(args)
            .current_dir(cwd)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "git {:?} failed: {}",
            args,
            String::from_utf8_lossy(&output.stderr)
        );
    }

    fn ticket() -> Ticket {
        let trigger = Trigger::github(
            "owner/repo",
            1,
            "Fix startup",
            "body",
            "alice",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            None,
        );
        let verdict = TriageVerdict {
            category: TriageCategory::BugReport,
            decision: TriageDecision::Implement,
            title: "Fix startup".into(),
            priority: Priority::High,
            confidence: 0.9,
            analysis: "verified".into(),
            plan: "edit README.md and test".into(),
            reply: "working on it".into(),
            labels: vec![],
            reason: String::new(),
        };
        Ticket::new(trigger, verdict)
    }

    fn manager(root: &Path) -> WorktreeManager {
        let env = std::env::vars_os().collect();
        WorktreeManager::new(
            root.join("checkout"),
            root.join("state").join("work"),
            root.join("state"),
            "maintainer/".into(),
            "origin".into(),
            env,
        )
    }

    #[tokio::test]
    async fn creates_commits_and_removes_an_isolated_worktree() {
        let temp = tempfile::tempdir().unwrap();
        let checkout = temp.path().join("checkout");
        std::fs::create_dir_all(&checkout).unwrap();
        git(&checkout, &["init"]);
        git(&checkout, &["config", "user.name", "Test"]);
        git(&checkout, &["config", "user.email", "test@example.com"]);
        std::fs::write(checkout.join("README.md"), "base\n").unwrap();
        git(&checkout, &["add", "-A"]);
        git(&checkout, &["commit", "-m", "base"]);

        let manager = manager(temp.path());
        let ticket = ticket();
        let mut record = manager.create(&ticket).await.unwrap();
        assert!(record.directory.exists());
        assert!(record.branch.starts_with("maintainer/"));

        std::fs::write(record.directory.join("README.md"), "changed\n").unwrap();
        let commit = manager
            .commit_if_dirty(
                &record.directory,
                "pc-maintainer",
                "pc-maintainer@example.com",
                "fix: test",
            )
            .await
            .unwrap();
        assert!(commit.is_some());
        assert_eq!(
            manager
                .commits_ahead(&record.directory, record.base.as_deref())
                .await
                .unwrap(),
            1
        );

        assert!(manager
            .cleanup(&ticket.id, &mut record, false, false, true, true)
            .await
            .unwrap());
        assert!(!record.directory.exists());
    }
}
