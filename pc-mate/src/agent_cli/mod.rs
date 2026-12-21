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
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use anyhow::{bail, Result};
use async_trait::async_trait;

use crate::config::{AgentConfig, AgentKind, Settings};

pub mod claude;
pub mod codex;
pub mod opencode;

#[derive(Clone)]
pub struct AgentRun {
    pub prompt: String,
    pub cwd: PathBuf,
    /// Local image files supplied as visual inputs for this run.
    pub images: Vec<PathBuf>,
    pub env: BTreeMap<OsString, OsString>,
    pub model: Option<String>,
    pub read_only: bool,
    pub timeout: Duration,
}

#[derive(Clone, Debug, Default)]
pub struct AgentResult {
    pub ok: bool,
    pub exit_code: Option<i32>,
    pub final_text: String,
    pub stdout: String,
    pub stderr: String,
    pub timed_out: bool,
}

impl AgentResult {
    pub fn text(&self) -> &str {
        if self.final_text.trim().is_empty() {
            self.stdout.trim()
        } else {
            self.final_text.trim()
        }
    }

    /// Why the run produced nothing usable, when the reason is more than the output itself.
    ///
    /// A run that ran out of time, or that exited badly, produced no text at all. A parser
    /// would report that as malformed output and hide the real cause, so the caller checks
    /// this first and names the failure the operator can act on.
    pub fn empty_reason(&self) -> Option<String> {
        if self.timed_out {
            return Some("the agent run timed out".to_string());
        }
        if !self.ok {
            let stderr = self.stderr.trim();
            return Some(if stderr.is_empty() {
                format!("the agent exited {:?}", self.exit_code)
            } else {
                format!("the agent exited {:?}: {}", self.exit_code, stderr)
            });
        }
        None
    }
}

#[async_trait]
pub trait AgentRunner: Send + Sync {
    fn name(&self) -> &'static str;
    async fn available(&self) -> bool;
    async fn run(&self, run: AgentRun, agent: &AgentConfig) -> Result<AgentResult>;
}

pub fn from_settings(settings: &Settings) -> Arc<dyn AgentRunner> {
    let config = &settings.agent;
    match config.kind {
        AgentKind::Claude => Arc::new(claude::ClaudeRunner {
            binary: config.program(),
            model: config.model.clone(),
            extra_args: config.extra_args.clone(),
            dangerous_permissions: config.dangerous_permissions,
            env: config.environment(),
        }),
        AgentKind::Codex => Arc::new(codex::CodexRunner {
            binary: config.program(),
            model: config.model.clone(),
            extra_args: config.extra_args.clone(),
            env: config.environment(),
        }),
        AgentKind::Opencode => Arc::new(opencode::OpencodeRunner {
            binary: config.program(),
            model: config.model.clone(),
            extra_args: config.extra_args.clone(),
            env: config.environment(),
        }),
    }
}

pub async fn check_binary(binary: &str, env: &BTreeMap<OsString, OsString>) -> bool {
    let output = crate::util::run_command(
        binary,
        &["--version".to_string()],
        &std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")),
        Some(env),
        None,
        Duration::from_secs(10),
    )
    .await;
    output.map(|value| value.success()).unwrap_or(false)
}

/// The checkout state a read-only run must leave untouched.
///
/// `None` means Git could not report it (not a repository, or `git` unavailable). The caller then
/// has no evidence either way; a read-only run is not silently treated as verified.
pub(crate) async fn checkout_status(cwd: &std::path::Path) -> Option<String> {
    let output = crate::util::run_command(
        "git",
        &[
            "-c".to_string(),
            "core.fsmonitor=false".to_string(),
            "--no-optional-locks".to_string(),
            "status".to_string(),
            "--porcelain=v1".to_string(),
            "--untracked-files=all".to_string(),
        ],
        cwd,
        Some(&crate::util::git_environment(None)),
        None,
        Duration::from_secs(30),
    )
    .await
    .ok()?;
    output.success().then_some(output.stdout)
}

pub(crate) async fn finish_run(
    cwd: &std::path::Path,
    read_only: bool,
    checkout_before: Option<String>,
    output: crate::util::CommandOutput,
    final_text: String,
) -> Result<AgentResult> {
    // The sandbox flag is a request to the CLI. This is the observed property: a read-only run
    // must leave the same worktree it started with. A mismatch discards the answer because it was
    // produced by a process that could write, and `bail!` stops triage or filing from using it.
    if read_only {
        let Some(before) = checkout_before else {
            bail!("could not read the checkout status before a read-only run");
        };
        match checkout_status(cwd).await {
            Some(after) if after == before => {}
            Some(after) => bail!(
                "checkout changed during a read-only run: {}",
                crate::util::truncate_chars(&after, 1000)
            ),
            None => bail!("could not verify the checkout after a read-only run"),
        }
    }
    Ok(AgentResult {
        ok: output.success(),
        exit_code: output.status,
        final_text,
        stdout: output.stdout,
        stderr: output.stderr,
        timed_out: output.timed_out,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::util::CommandOutput;
    use std::process::Command;

    fn git_available() -> bool {
        Command::new("git")
            .arg("--version")
            .output()
            .map(|output| output.status.success())
            .unwrap_or(false)
    }

    fn output() -> CommandOutput {
        CommandOutput {
            status: Some(0),
            stdout: "answer".to_string(),
            stderr: String::new(),
            timed_out: false,
        }
    }

    #[tokio::test]
    async fn a_read_only_run_must_leave_the_checkout_unchanged() {
        if !git_available() {
            return;
        }
        let temp = tempfile::tempdir().unwrap();
        let init = Command::new("git")
            .arg("-C")
            .arg(temp.path())
            .args(["init", "--quiet"])
            .status()
            .unwrap();
        assert!(init.success());
        let before = checkout_status(temp.path())
            .await
            .expect("git status of a fresh repository");
        assert_eq!(before, "");

        let clean = finish_run(
            temp.path(),
            true,
            Some(before.clone()),
            output(),
            "answer".into(),
        )
        .await
        .unwrap();
        assert!(clean.ok);

        tokio::fs::write(temp.path().join("written.txt"), "x")
            .await
            .unwrap();
        let error = finish_run(temp.path(), true, Some(before), output(), "answer".into())
            .await
            .unwrap_err();
        assert!(
            format!("{error:#}").contains("checkout changed during a read-only run"),
            "{error:#}"
        );

        // A writable run is expected to change the checkout.
        let writable = finish_run(temp.path(), false, None, output(), "answer".into())
            .await
            .unwrap();
        assert!(writable.ok);
    }

    #[tokio::test]
    async fn a_read_only_run_without_a_checkout_baseline_fails_closed() {
        let error = finish_run(
            std::path::Path::new("."),
            true,
            None,
            output(),
            "answer".into(),
        )
        .await
        .unwrap_err();
        assert!(
            format!("{error:#}").contains("could not read the checkout status"),
            "{error:#}"
        );
    }
}
