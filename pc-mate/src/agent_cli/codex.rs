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
use std::sync::atomic::{AtomicU64, Ordering};

use anyhow::{bail, Context, Result};
use async_trait::async_trait;

use super::{check_binary, checkout_status, finish_run, AgentResult, AgentRun, AgentRunner};
use crate::config::AgentConfig;
use crate::util::{attempt_lease_path, run_command, run_command_with_lease};

pub struct CodexRunner {
    pub binary: String,
    pub model: Option<String>,
    pub extra_args: Vec<String>,
    pub env: BTreeMap<OsString, OsString>,
}

#[async_trait]
impl AgentRunner for CodexRunner {
    fn name(&self) -> &'static str {
        "codex"
    }

    async fn available(&self) -> bool {
        check_binary(&self.binary, &self.env).await
    }

    async fn run(&self, run: AgentRun, _agent: &AgentConfig) -> Result<AgentResult> {
        let last_message = last_message_path()?;
        let args = self.args_for(&run, &last_message);
        let checkout_before = if run.read_only {
            checkout_status(&run.cwd).await
        } else {
            None
        };
        // Fail before spending a model call when the baseline is unavailable: without it the run can
        // never be verified, so its answer must not reach triage or a proposal.
        if run.read_only && checkout_before.is_none() {
            bail!(
                "could not read the checkout status before a read-only run in {}",
                run.cwd.display()
            );
        }
        let output = if run.read_only {
            run_command(
                &self.binary,
                &args,
                &run.cwd,
                Some(&run.env),
                Some(&run.prompt),
                run.timeout,
            )
            .await?
        } else {
            run_command_with_lease(
                &self.binary,
                &args,
                &run.cwd,
                Some(&run.env),
                Some(&run.prompt),
                run.timeout,
                &attempt_lease_path(&run.cwd),
            )
            .await?
        };
        let final_text = read_last_message(&last_message)
            .await
            .filter(|text| !text.trim().is_empty())
            .unwrap_or_else(|| last_assistant_message(&output.stdout));
        let _ = tokio::fs::remove_file(&last_message).await;
        finish_run(&run.cwd, run.read_only, checkout_before, output, final_text).await
    }
}

/// The output file for one invocation.
///
/// The name used to be shared per checkout, so a controller crash left the previous answer in place
/// and the next run, failing before it overwrote the file, was read as if that old verdict were its
/// own. The pid separates controllers and the counter separates runs inside one process.
fn last_message_path() -> Result<PathBuf> {
    static SEQUENCE: AtomicU64 = AtomicU64::new(0);
    let sequence = SEQUENCE.fetch_add(1, Ordering::Relaxed);
    // Keep the helper's own file out of the checkout: a read-only run must not create `.pc-mate/`
    // in the repository either. The file is created exclusively here, so a predictable path in a
    // shared temp directory cannot be pre-created or replaced by a symlink.
    for attempt in 0..16 {
        let path = std::env::temp_dir().join(format!(
            "pc-mate-codex-last-message-{}-{sequence}-{attempt}-{}.txt",
            std::process::id(),
            chrono::Utc::now()
                .timestamp_nanos_opt()
                .unwrap_or_default()
                .unsigned_abs()
        ));
        match create_private_file(&path) {
            Ok(()) => return Ok(path),
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error).context("create the Codex last-message file"),
        }
    }
    bail!("could not create a private Codex last-message file")
}

fn create_private_file(path: &std::path::Path) -> std::io::Result<()> {
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    options.open(path).map(|_| ())
}

async fn read_last_message(path: &PathBuf) -> Option<String> {
    tokio::fs::read_to_string(path)
        .await
        .ok()
        .map(|text| text.trim().to_string())
}

fn last_assistant_message(stdout: &str) -> String {
    let mut found = String::new();
    for line in stdout.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let Ok(value) = serde_json::from_str::<serde_json::Value>(trimmed) else {
            continue;
        };
        if value.get("type").and_then(|value| value.as_str()) == Some("item.completed") {
            if let Some(item) = value.get("item") {
                if item.get("type").and_then(|value| value.as_str()) == Some("agent_message") {
                    if let Some(text) = item.get("text").and_then(|value| value.as_str()) {
                        found = text.to_string();
                    }
                }
            }
        }
    }
    found
}

impl CodexRunner {
    /// The argument vector for one run. Read-only is the sandbox, which the binary enforces.
    fn args_for(&self, run: &AgentRun, last_message: &std::path::Path) -> Vec<String> {
        let mut args = vec![
            "exec".to_string(),
            // Do not load ~/.codex/config.toml: it can register MCP servers whose tools are not
            // constrained by the filesystem sandbox. Auth still comes from CODEX_HOME.
            "--ignore-user-config".to_string(),
            // Project execpolicy rules can also start processes; the bot has no use for them.
            "--ignore-rules".to_string(),
            // Ignoring the user config also drops its approval policy, and the CLI default asks a
            // human. A non-interactive run cannot answer that request, so it aborts the whole
            // turn. The sandbox flag below is the boundary; nothing here needs an approval.
            "-c".to_string(),
            "approval_policy=\"never\"".to_string(),
            "--ephemeral".to_string(),
            "--sandbox".to_string(),
            if run.read_only {
                "read-only".to_string()
            } else {
                "workspace-write".to_string()
            },
            "--skip-git-repo-check".to_string(),
            "--json".to_string(),
            "-o".to_string(),
            last_message.to_string_lossy().into_owned(),
            "-C".to_string(),
            run.cwd.to_string_lossy().into_owned(),
        ];
        let model = run.model.as_ref().or(self.model.as_ref());
        if let Some(model) = model {
            args.extend(["-m".to_string(), model.clone()]);
        }
        args.extend(self.extra_args.iter().cloned());
        for image in &run.images {
            args.extend(["--image".to_string(), image.to_string_lossy().into_owned()]);
        }
        args.push("-".to_string());
        args
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn the_last_message_file_cannot_be_pre_created() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("message.txt");
        create_private_file(&path).expect("the first creation succeeds");
        assert!(
            create_private_file(&path).is_err(),
            "an existing file is never reused"
        );
        #[cfg(unix)]
        {
            let link = temp.path().join("link.txt");
            std::os::unix::fs::symlink(temp.path().join("outside.txt"), &link).unwrap();
            assert!(
                create_private_file(&link).is_err(),
                "a pre-created symlink is not followed"
            );
        }
        let first = last_message_path().expect("a private file is created");
        let second = last_message_path().expect("a second private file is created");
        assert_ne!(first, second);
        assert!(first.is_file() && second.is_file());
    }

    fn runner() -> CodexRunner {
        CodexRunner {
            binary: "codex".to_string(),
            model: None,
            extra_args: Vec::new(),
            env: BTreeMap::new(),
        }
    }

    fn run(read_only: bool) -> AgentRun {
        AgentRun {
            prompt: "hi".to_string(),
            cwd: PathBuf::from("/tmp/checkout"),
            images: Vec::new(),
            env: BTreeMap::new(),
            model: None,
            read_only,
            timeout: Duration::from_secs(5),
        }
    }

    fn sandbox(args: &[String]) -> Option<&str> {
        let index = args.iter().position(|arg| arg == "--sandbox")?;
        args.get(index + 1).map(String::as_str)
    }

    #[test]
    fn a_read_only_run_is_confined_by_the_sandbox_flag() {
        let args = runner().args_for(&run(true), std::path::Path::new("/tmp/m.txt"));
        assert_eq!(sandbox(&args), Some("read-only"));
        // A user MCP server can perform network writes even when the filesystem is read-only.
        assert!(args.iter().any(|arg| arg == "--ignore-user-config"));
        assert!(args.iter().any(|arg| arg == "--ignore-rules"));
        assert!(
            args.windows(2)
                .any(|pair| pair[0] == "-c" && pair[1] == "approval_policy=\"never\""),
            "a non-interactive run must not stop at an approval prompt"
        );
        assert!(args.iter().any(|arg| arg == "--ephemeral"));
        // The prompt arrives on stdin, so a `-` must be the last argument and nothing may follow it.
        assert_eq!(args.last().map(String::as_str), Some("-"));
    }

    #[test]
    fn a_writable_run_widens_the_sandbox_only_to_the_workspace() {
        let args = runner().args_for(&run(false), std::path::Path::new("/tmp/m.txt"));
        assert_eq!(sandbox(&args), Some("workspace-write"));
    }

    #[test]
    fn images_are_passed_to_codex_before_the_stdin_prompt() {
        let mut input = run(true);
        input.images = vec![
            PathBuf::from("/tmp/first.jpg"),
            PathBuf::from("/tmp/second.png"),
        ];
        let args = runner().args_for(&input, std::path::Path::new("/tmp/m.txt"));
        assert!(args
            .windows(2)
            .any(|pair| pair == ["--image", "/tmp/first.jpg"]));
        assert!(args
            .windows(2)
            .any(|pair| pair == ["--image", "/tmp/second.png"]));
        assert_eq!(args.last().map(String::as_str), Some("-"));
    }

    #[test]
    fn every_run_writes_its_own_message_file() {
        // A shared path let a crashed run leave its answer behind, and a later run that failed
        // before writing reported that text as its own verdict. The file also lives outside the
        // checkout so a read-only run does not create `.pc-mate/` in the repository.
        let first = last_message_path().expect("a private file is created");
        let second = last_message_path().expect("a second private file is created");

        assert_ne!(first, second);
        assert_eq!(first.parent(), Some(std::env::temp_dir().as_path()));
        assert!(!first.to_string_lossy().contains(".pc-mate"));
        assert_ne!(
            first
                .file_name()
                .map(|name| name.to_string_lossy().into_owned()),
            Some("codex-last-message.txt".to_string()),
            "the shared name must be gone"
        );
    }

    #[tokio::test]
    async fn a_read_only_run_without_a_baseline_never_spawns_the_agent() {
        let temp = tempfile::tempdir().unwrap();
        let mut run = run(true);
        run.cwd = temp.path().to_path_buf();
        let error = runner()
            .run(run, &crate::config::AgentConfig::default())
            .await
            .expect_err("no baseline means no run");
        assert!(
            format!("{error:#}").contains("could not read the checkout status before"),
            "the baseline check must run before the agent: {error:#}"
        );
    }
}
