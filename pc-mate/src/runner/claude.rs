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

use anyhow::Result;
use async_trait::async_trait;

use super::{check_binary, finish_run, AgentResult, AgentRun, AgentRunner};
use crate::config::AgentConfig;
use crate::util::run_command;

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
        let mut args = vec![
            "-p".to_string(),
            "--output-format".to_string(),
            "stream-json".to_string(),
            "--verbose".to_string(),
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
        let output = run_command(
            &self.binary,
            &args,
            &run.cwd,
            &run.env,
            Some(&run.prompt),
            run.timeout,
        )
        .await?;
        let final_text = last_result_text(&output.stdout);
        Ok(finish_run(&run.cwd, output, final_text).await)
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
