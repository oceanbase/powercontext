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

use anyhow::{bail, Result};
use async_trait::async_trait;

use super::{check_binary, checkout_status, finish_run, AgentResult, AgentRun, AgentRunner};
use crate::config::AgentConfig;
use crate::util::{attempt_lease_path, run_command, run_command_with_lease};

pub struct ClaudeRunner {
    pub binary: String,
    pub model: Option<String>,
    pub extra_args: Vec<String>,
    pub dangerous_permissions: bool,
    pub env: BTreeMap<OsString, OsString>,
}

#[async_trait]
impl AgentRunner for ClaudeRunner {
    fn name(&self) -> &'static str {
        "claude"
    }

    async fn available(&self) -> bool {
        check_binary(&self.binary, &self.env).await
    }

    async fn run(&self, run: AgentRun, _agent: &AgentConfig) -> Result<AgentResult> {
        if !run.images.is_empty() {
            bail!("the claude runner does not support image inputs");
        }
        let args = self.args_for(&run);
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
        let final_text = last_result_text(&output.stdout);
        finish_run(&run.cwd, run.read_only, checkout_before, output, final_text).await
    }
}

impl ClaudeRunner {
    /// The argument vector for one run.
    ///
    /// Read-only is enforced by removing the write tools, not by asking the model to behave: a
    /// restriction that depends on the model cooperating is not a restriction.
    fn args_for(&self, run: &AgentRun) -> Vec<String> {
        let mut args = vec![
            "-p".to_string(),
            "--output-format".to_string(),
            "stream-json".to_string(),
            "--verbose".to_string(),
            // MCP tools are outside the built-in tool list; without these flags a project or
            // user MCP server could still perform writes while the built-in tools are read-only.
            "--disallowedTools".to_string(),
            "mcp__*".to_string(),
            "--strict-mcp-config".to_string(),
            "--mcp-config".to_string(),
            "{\"mcpServers\":{}}".to_string(),
            "--setting-sources".to_string(),
            String::new(),
        ];
        if run.read_only {
            args.extend(["--tools".to_string(), "Read,Grep,Glob".to_string()]);
        } else if self.dangerous_permissions {
            args.push("--dangerously-skip-permissions".to_string());
        } else {
            args.extend(["--permission-mode".to_string(), "acceptEdits".to_string()]);
        }
        let model = run.model.as_ref().or(self.model.as_ref());
        if let Some(model) = model {
            args.extend(["--model".to_string(), model.clone()]);
        }
        args.extend(self.extra_args.iter().cloned());
        args
    }
}

fn last_result_text(stdout: &str) -> String {
    let mut last = String::new();
    for line in stdout.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let Ok(value) = serde_json::from_str::<serde_json::Value>(trimmed) else {
            continue;
        };
        if value.get("type").and_then(|value| value.as_str()) == Some("result") {
            if let Some(text) = value.get("result").and_then(|value| value.as_str()) {
                last = text.to_string();
            }
        } else if value.get("type").and_then(|value| value.as_str()) == Some("assistant") {
            if let Some(content) = value
                .get("message")
                .and_then(|message| message.get("content"))
                .and_then(|content| content.as_array())
            {
                let text = content
                    .iter()
                    .filter(|part| {
                        part.get("type").and_then(|value| value.as_str()) == Some("text")
                    })
                    .filter_map(|part| part.get("text").and_then(|value| value.as_str()))
                    .collect::<String>();
                if !text.is_empty() {
                    last = text;
                }
            }
        }
    }
    last
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::time::Duration;

    fn runner() -> ClaudeRunner {
        ClaudeRunner {
            binary: "claude".to_string(),
            model: None,
            extra_args: Vec::new(),
            dangerous_permissions: true,
            env: BTreeMap::new(),
        }
    }

    fn run(read_only: bool) -> AgentRun {
        AgentRun {
            prompt: "hi".to_string(),
            cwd: PathBuf::from("/tmp"),
            images: Vec::new(),
            env: BTreeMap::new(),
            model: None,
            read_only,
            timeout: Duration::from_secs(5),
        }
    }

    #[test]
    fn a_read_only_run_gets_no_write_tool_and_no_skip_permissions() {
        let args = runner().args_for(&run(true));
        let tools = args
            .iter()
            .position(|arg| arg == "--tools")
            .map(|index| args[index + 1].as_str());
        assert_eq!(tools, Some("Read,Grep,Glob"));
        // A read-only run must not also ask for permissions that would skip the restriction.
        assert!(!args
            .iter()
            .any(|arg| arg == "--dangerously-skip-permissions"));
        assert!(!args.iter().any(|arg| arg == "--permission-mode"));
        assert!(args.iter().any(|arg| arg == "--strict-mcp-config"));
        assert!(args.iter().any(|arg| arg == "mcp__*"));
        assert!(!args.iter().any(|arg| arg.contains("powercontext")));
    }

    #[test]
    fn a_writable_run_names_the_permission_mode_instead_of_a_tool_list() {
        let args = runner().args_for(&run(false));
        assert!(args
            .iter()
            .any(|arg| arg == "--dangerously-skip-permissions"));
        assert!(!args.iter().any(|arg| arg == "--tools"));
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
