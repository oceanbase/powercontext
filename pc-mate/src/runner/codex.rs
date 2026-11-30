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

use anyhow::Result;
use async_trait::async_trait;

use super::{check_binary, finish_run, AgentResult, AgentRun, AgentRunner};
use crate::config::AgentConfig;
use crate::util::run_command;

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
        let hidden = run.cwd.join(".pc-maintainer");
        tokio::fs::create_dir_all(&hidden).await?;
        let last_message = hidden.join("codex-last-message.txt");
        let mut args = vec![
            "exec".to_string(),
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
        args.push("-".to_string());
        let output = run_command(
            &self.binary,
            &args,
            &run.cwd,
            &run.env,
            Some(&run.prompt),
            run.timeout,
        )
        .await?;
        let final_text = read_last_message(&last_message)
            .await
            .filter(|text| !text.trim().is_empty())
            .unwrap_or_else(|| last_assistant_message(&output.stdout));
        let _ = tokio::fs::remove_file(&last_message).await;
        Ok(finish_run(&run.cwd, output, final_text).await)
    }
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
