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

use anyhow::{bail, Context, Result};
use async_trait::async_trait;
use chrono::Utc;

use super::{check_binary, finish_run, AgentResult, AgentRun, AgentRunner};
use crate::config::AgentConfig;
use crate::util::run_command_with_lease;

pub struct OpencodeRunner {
    pub binary: String,
    pub model: Option<String>,
    pub extra_args: Vec<String>,
    pub env: BTreeMap<OsString, OsString>,
}

#[async_trait]
impl AgentRunner for OpencodeRunner {
    fn name(&self) -> &'static str {
        "opencode"
    }

    async fn available(&self) -> bool {
        check_binary(&self.binary, &self.env).await
    }

    async fn run(&self, run: AgentRun, _agent: &AgentConfig) -> Result<AgentResult> {
        if !run.images.is_empty() {
            bail!("the opencode runner does not support image inputs");
        }
        // OpenCode has no documented flag that removes its write and shell tools for one run, and its
        // `permission` schema differs between major versions. An empty config only removes user and
        // project configuration — the built-in `edit`, `write` and `bash` tools stay available, so a
        // triage run could modify the checkout before any approval. Until the restriction can be
        // expressed at the tool boundary, read-only work is refused rather than assumed safe.
        if run.read_only {
            bail!(
                "the opencode runner cannot run read-only work: its write and shell tools cannot be \
                 disabled for a single run, so triage, proposal and every other read-only path \
                 refuse it. Use agent.kind: claude or agent.kind: codex; `pc-mate run --write` is \
                 still available for a manual run."
            );
        }
        // Only the explicit writable path reaches here. An empty config still keeps user and project
        // MCP servers from adding tools to that manual run; the built-in edit/write/bash tools remain
        // available by design and are why read-only work is refused above.
        let empty_config = private_config()?;
        let _guard = RemoveScratch(empty_config.clone());
        let mut env = run.env;
        env.insert(
            OsString::from("OPENCODE_CONFIG"),
            empty_config.into_os_string(),
        );
        let mut args = vec![
            "run".to_string(),
            "--format".to_string(),
            "json".to_string(),
            "--dir".to_string(),
            run.cwd.to_string_lossy().into_owned(),
        ];
        let model = run.model.as_ref().or(self.model.as_ref());
        if let Some(model) = model {
            args.extend(["--model".to_string(), model.clone()]);
        }
        args.extend(self.extra_args.iter().cloned());
        args.push("-".to_string());
        let output = run_command_with_lease(
            &self.binary,
            &args,
            &run.cwd,
            Some(&env),
            Some(&run.prompt),
            run.timeout,
            &crate::util::attempt_lease_path(&run.cwd),
        )
        .await?;
        let final_text = last_text(&output.stdout);
        finish_run(&run.cwd, false, None, output, final_text).await
    }
}

/// A one-run OpenCode config outside the worktree, so `git add -A` cannot commit it.
fn private_config() -> Result<PathBuf> {
    let path = std::env::temp_dir().join(format!(
        "pc-mate-opencode-{}-{}.json",
        std::process::id(),
        Utc::now()
            .timestamp_nanos_opt()
            .unwrap_or_default()
            .unsigned_abs()
    ));
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    use std::io::Write;
    let mut file = options
        .open(&path)
        .with_context(|| format!("create {}", path.display()))?;
    file.write_all(b"{}\n")?;
    Ok(path)
}

struct RemoveScratch(PathBuf);

impl Drop for RemoveScratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

fn last_text(stdout: &str) -> String {
    let mut last = String::new();
    for line in stdout.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let Ok(value) = serde_json::from_str::<serde_json::Value>(trimmed) else {
            continue;
        };
        if value.get("type").and_then(|value| value.as_str()) == Some("text") {
            if let Some(text) = value
                .get("part")
                .and_then(|part| part.get("text"))
                .and_then(|value| value.as_str())
            {
                last = text.to_string();
            }
        }
    }
    last
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::agent_cli::AgentRun;
    use std::time::Duration;

    fn runner() -> OpencodeRunner {
        OpencodeRunner {
            // The refusal happens before anything is spawned, so the binary does not need to exist.
            binary: "pc-mate-test-no-such-opencode".to_string(),
            model: None,
            extra_args: Vec::new(),
            env: BTreeMap::new(),
        }
    }

    fn run(read_only: bool, cwd: &std::path::Path) -> AgentRun {
        AgentRun {
            prompt: "create a marker file".to_string(),
            cwd: cwd.to_path_buf(),
            images: Vec::new(),
            env: BTreeMap::new(),
            model: None,
            read_only,
            timeout: Duration::from_secs(1),
        }
    }

    #[tokio::test]
    async fn a_read_only_run_is_refused_rather_than_assumed_safe() {
        let temp = tempfile::tempdir().unwrap();
        let Err(error) = runner()
            .run(run(true, temp.path()), &AgentConfig::default())
            .await
        else {
            panic!("read-only work must not reach the CLI");
        };
        assert!(
            error.to_string().contains("cannot run read-only"),
            "unexpected error: {error}"
        );
        // Nothing was written on the way to the refusal.
        assert!(!temp.path().join(".pc-mate").exists());
    }

    #[tokio::test]
    async fn a_writable_run_still_reaches_the_cli() {
        let temp = tempfile::tempdir().unwrap();
        // The refusal is specific to read-only work: a writable manual run proceeds to the spawn and
        // fails on the missing binary instead.
        let Err(error) = runner()
            .run(run(false, temp.path()), &AgentConfig::default())
            .await
        else {
            panic!("the stub binary does not exist");
        };
        assert!(!error.to_string().contains("cannot run read-only"));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_writable_run_leaves_no_scratch_config_in_the_worktree() {
        use std::os::unix::fs::PermissionsExt;

        let temp = tempfile::tempdir().unwrap();
        let binary = temp.path().join("opencode");
        std::fs::write(&binary, "#!/bin/sh\nexit 0\n").unwrap();
        std::fs::set_permissions(&binary, std::fs::Permissions::from_mode(0o755)).unwrap();
        let worktree = temp.path().join("work");
        std::fs::create_dir_all(&worktree).unwrap();
        let runner = OpencodeRunner {
            binary: binary.to_string_lossy().into_owned(),
            model: None,
            extra_args: Vec::new(),
            env: BTreeMap::new(),
        };
        runner
            .run(
                AgentRun {
                    prompt: "work".into(),
                    cwd: worktree.clone(),
                    images: Vec::new(),
                    env: BTreeMap::new(),
                    model: None,
                    read_only: false,
                    timeout: Duration::from_secs(10),
                },
                &AgentConfig::default(),
            )
            .await
            .expect("the stub exits cleanly");
        assert!(!worktree.join(".pc-mate/opencode-empty.json").exists());
    }
}
