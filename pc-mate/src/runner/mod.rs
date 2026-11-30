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

use anyhow::Result;
use async_trait::async_trait;

use crate::config::{AgentConfig, AgentKind, Settings};
use crate::model::AgentReport;

pub mod claude;
pub mod codex;
pub mod opencode;

pub const REPORT_FILE: &str = ".pc-maintainer/report.json";

#[derive(Clone)]
pub struct AgentRun {
    pub prompt: String,
    pub cwd: PathBuf,
    pub env: BTreeMap<OsString, OsString>,
    pub model: Option<String>,
    pub read_only: bool,
    pub timeout: Duration,
}

#[derive(Clone, Default)]
pub struct AgentResult {
    pub ok: bool,
    pub exit_code: Option<i32>,
    pub final_text: String,
    pub report: Option<AgentReport>,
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
        env,
        None,
        Duration::from_secs(10),
    )
    .await;
    output.map(|value| value.success()).unwrap_or(false)
}

async fn read_report(cwd: &std::path::Path) -> Option<AgentReport> {
    let path = cwd.join(REPORT_FILE);
    let text = tokio::fs::read_to_string(path).await.ok()?;
    let report: AgentReport = serde_json::from_str(&text).ok()?;
    if report.summary.trim().is_empty() {
        None
    } else {
        Some(report)
    }
}

async fn remove_report(cwd: &std::path::Path) {
    let _ = tokio::fs::remove_file(cwd.join(REPORT_FILE)).await;
}

pub(crate) async fn finish_run(
    cwd: &std::path::Path,
    output: crate::util::CommandOutput,
    final_text: String,
) -> AgentResult {
    let report = read_report(cwd).await;
    if report.is_some() {
        remove_report(cwd).await;
    }
    AgentResult {
        ok: output.success(),
        exit_code: output.status,
        final_text,
        report,
        stdout: output.stdout,
        stderr: output.stderr,
        timed_out: output.timed_out,
    }
}
