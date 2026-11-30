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

use std::sync::Arc;
use std::time::Duration;

use anyhow::{anyhow, Result};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

use crate::config::Settings;
use crate::keynotes::KeynotesManager;
use crate::model::Trigger;
use crate::runner::{self, AgentRun};
use crate::sources::{FeishuEventStream, FeishuSource, GithubSource};
use crate::state::StateStore;
use crate::store::{AuditEntry, Reserve, Store};
use crate::workflow::{ProcessOutcome, Workflow};

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PollSummary {
    pub github_polled: usize,
    pub github_processed: usize,
    pub github_skipped: usize,
    pub feishu_processed: usize,
    pub errors: usize,
}

pub struct App {
    settings: Arc<Settings>,
    state: Arc<StateStore>,
    store: Arc<Store>,
    keynotes: Arc<KeynotesManager>,
    workflow: Workflow,
    github: Option<GithubSource>,
    feishu_source: Option<FeishuSource>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct GithubState {
    initialized: bool,
    own_login: String,
    last_poll: Option<DateTime<Utc>>,
}

impl App {
    pub fn new(settings: Settings) -> Result<Self> {
        let settings = Arc::new(settings);
        let state = Arc::new(StateStore::open(settings.state_path())?);
        let store = Arc::new(Store::open(&settings.state_path().join("state.db"))?);
        let keynotes = Arc::new(KeynotesManager::from_settings(&settings));
        let runner = runner::from_settings(&settings);
        let workflow = Workflow::new(settings.clone(), state.clone(), keynotes.clone(), runner);
        let github = settings
            .github
            .enabled
            .then(|| GithubSource::from_settings(&settings));
        let feishu_source = settings
            .feishu
            .enabled
            .then(|| FeishuSource::from_settings(&settings));
        Ok(Self {
            settings,
            state,
            store,
            keynotes,
            workflow,
            github,
            feishu_source,
        })
    }

    pub fn settings(&self) -> &Settings {
        &self.settings
    }

    pub fn state(&self) -> &StateStore {
        &self.state
    }

    pub fn store(&self) -> &Store {
        &self.store
    }

    pub fn keynotes(&self) -> &KeynotesManager {
        &self.keynotes
    }

    pub async fn poll_once(&mut self) -> Result<PollSummary> {
        let _lock = self.state.lock()?;
        self.workflow.refresh_site(true).await;
        let mut summary = PollSummary::default();
        if self.github.is_some() {
            match self.poll_github(true).await {
                Ok(result) => {
                    summary.github_polled = result.github_polled;
                    summary.github_processed = result.github_processed;
                    summary.github_skipped = result.github_skipped;
                    summary.errors += result.errors;
                }
                Err(error) => {
                    summary.errors += 1;
                    self.state
                        .append_main_log(&format!("github poll failed: {error:#}"))?;
                }
            }
        }
        if self.feishu_source.is_some() {
            match self.feishu_source.as_ref().unwrap().start().await {
                Ok(mut stream) => {
                    let deadline = tokio::time::Instant::now() + Duration::from_secs(3);
                    loop {
                        let temporary = tokio::time::sleep_until(deadline);
                        tokio::pin!(temporary);
                        tokio::select! {
                            _ = &mut temporary => break,
                            event = stream.next() => {
                                match event {
                                    Some(Ok(trigger)) => {
                                        if self.process_trigger(trigger).await {
                                            summary.feishu_processed += 1;
                                        }
                                    }
                                    Some(Err(error)) => {
                                        summary.errors += 1;
                                        self.state.append_main_log(&format!("feishu event failed: {error:#}"))?;
                                    }
                                    None => break,
                                }
                            }
                        }
                    }
                    stream.close().await;
                }
                Err(error) => {
                    summary.errors += 1;
                    self.state
                        .append_main_log(&format!("feishu stream failed: {error:#}"))?;
                }
            }
        }
        if let Err(error) = self.prune_keynotes().await {
            summary.errors += 1;
            self.state
                .append_main_log(&format!("keynotes prune failed: {error:#}"))?;
        }
        Ok(summary)
    }

    pub async fn run_forever(&mut self) -> Result<()> {
        if self.github.is_none() && self.feishu_source.is_none() {
            return Err(anyhow!(
                "no sources enabled; enable github or feishu in settings"
            ));
        }
        let _lock = self.state.lock()?;
        self.workflow.refresh_site(false).await;
        let mut feishu_stream: Option<FeishuEventStream> = match &self.feishu_source {
            Some(source) => match source.start().await {
                Ok(stream) => Some(stream),
                Err(error) => {
                    self.state
                        .append_main_log(&format!("Feishu stream start failed: {error:#}"))?;
                    None
                }
            },
            None => None,
        };
        let github_interval = Duration::from_secs(self.settings.github.poll_seconds.max(15));
        let mut next_github = if self.github.is_some() {
            tokio::time::Instant::now()
        } else {
            tokio::time::Instant::now() + Duration::from_secs(3600)
        };
        let mut next_feishu_retry = if self.feishu_source.is_some() && feishu_stream.is_none() {
            tokio::time::Instant::now() + Duration::from_secs(30)
        } else {
            tokio::time::Instant::now() + Duration::from_secs(3600)
        };
        let mut last_prune = tokio::time::Instant::now();
        let result = async {
            loop {
                let now = tokio::time::Instant::now();
                if feishu_stream.is_none() && now >= next_feishu_retry {
                    if let Some(source) = &self.feishu_source {
                        match source.start().await {
                            Ok(stream) => {
                                feishu_stream = Some(stream);
                                self.state
                                    .append_main_log("Feishu event stream reconnected")?;
                            }
                            Err(error) => {
                                self.state.append_main_log(&format!(
                                    "Feishu stream reconnect failed: {error:#}"
                                ))?;
                                next_feishu_retry =
                                    tokio::time::Instant::now() + Duration::from_secs(30);
                            }
                        }
                    }
                }
                if self.github.is_some() && now >= next_github {
                    if let Err(error) = self.poll_github(false).await {
                        self.state
                            .append_main_log(&format!("github poll failed: {error:#}"))?;
                    }
                    next_github = tokio::time::Instant::now() + github_interval;
                }
                if last_prune.elapsed() >= Duration::from_secs(6 * 3600) {
                    if let Err(error) = self.prune_keynotes().await {
                        self.state
                            .append_main_log(&format!("keynotes prune failed: {error:#}"))?;
                    }
                    last_prune = tokio::time::Instant::now();
                }
                let mut sleep_until = next_github;
                if self.feishu_source.is_some() && feishu_stream.is_none() {
                    sleep_until = sleep_until.min(next_feishu_retry);
                }
                let mut feishu_ended = false;
                if let Some(stream) = feishu_stream.as_mut() {
                    tokio::select! {
                        _ = tokio::signal::ctrl_c() => break,
                        _ = tokio::time::sleep_until(sleep_until) => {}
                        event = stream.next() => {
                            match event {
                                Some(Ok(trigger)) => {
                                    if let Err(error) = self.process_trigger_result(trigger).await {
                                        self.state.append_main_log(&format!("process trigger failed: {error:#}"))?;
                                    }
                                }
                                Some(Err(error)) => {
                                    self.state.append_main_log(&format!("feishu event failed: {error:#}"))?;
                                }
                                None => {
                                    self.state.append_main_log("feishu event stream ended")?;
                                    feishu_ended = true;
                                }
                            }
                        }
                    }
                } else {
                    tokio::select! {
                        _ = tokio::signal::ctrl_c() => break,
                        _ = tokio::time::sleep_until(sleep_until) => {}
                    }
                }
                if feishu_ended {
                    if let Some(mut stream) = feishu_stream.take() {
                        stream.close().await;
                    }
                    next_feishu_retry =
                        tokio::time::Instant::now() + Duration::from_secs(30);
                }
            }
            Ok::<(), anyhow::Error>(())
        }
        .await;
        if let Some(mut stream) = feishu_stream {
            stream.close().await;
        }
        result
    }

    pub async fn run_agent(&self, prompt: &str, read_only: bool) -> Result<String> {
        let runner = runner::from_settings(&self.settings);
        let result = runner
            .run(
                AgentRun {
                    prompt: prompt.to_string(),
                    cwd: self.settings.checkout.clone(),
                    env: self.settings.agent.environment(),
                    model: self.settings.agent.model.clone(),
                    read_only,
                    timeout: if read_only {
                        self.settings.agent_timeout_read_only()
                    } else {
                        self.settings.agent_timeout_implement()
                    },
                },
                &self.settings.agent,
            )
            .await?;
        if !result.ok {
            anyhow::bail!(
                "agent exited {:?} (timed_out={}): {}",
                result.exit_code,
                result.timed_out,
                result.stderr.trim()
            );
        }
        Ok(result.text().to_string())
    }

    pub async fn execute_triage(&mut self, trigger: Trigger) -> Result<ProcessOutcome> {
        if self.state.read_triage(&trigger.id)?.is_some() {
            return Err(anyhow!("trigger already triaged: {}", trigger.id));
        }
        let outcome = self.workflow.process(trigger).await?;
        self.after_process(outcome.clone()).await?;
        Ok(outcome)
    }

    async fn poll_github(&mut self, initial: bool) -> Result<PollSummary> {
        let Some(github) = &self.github else {
            return Ok(PollSummary::default());
        };
        let poll = github.poll().await?;
        self.state.append_main_log(&format!(
            "github polled {} open candidate(s) as {}",
            poll.triggers.len(),
            poll.own_login
        ))?;
        let mut state = self
            .state
            .read_meta::<GithubState>("github")?
            .unwrap_or_default();
        let first = initial && !state.initialized;
        let baseline = first
            && self.settings.github.baseline_on_first_run
            && !self.settings.github.triage_open_issues;
        let mut summary = PollSummary {
            github_polled: poll.triggers.len(),
            ..PollSummary::default()
        };
        for trigger in poll.triggers {
            if baseline {
                self.store.skip(&trigger.id, "baseline")?;
                self.state.mark_seen(&trigger.id)?;
                summary.github_skipped += 1;
                continue;
            }
            if self.state.read_triage(&trigger.id)?.is_some() {
                summary.github_skipped += 1;
                continue;
            }
            let key = trigger.id.clone();
            match self.claim(&trigger)? {
                Some(_attempt) => {
                    match self.workflow.process(trigger).await {
                        Ok(outcome) => {
                            // The authoritative mark comes first: if the process dies while writing
                            // the file mirror, the event must not be replayed.
                            self.store.complete(&key)?;
                            self.after_process(outcome).await?;
                            summary.github_processed += 1;
                        }
                        Err(error) => {
                            self.store.fail(&key, &format!("{error:#}"))?;
                            summary.errors += 1;
                            self.state
                                .append_main_log(&format!("github trigger failed: {error:#}"))?;
                        }
                    }
                }
                None => {
                    summary.github_skipped += 1;
                }
            }
        }
        state.initialized = true;
        state.own_login = poll.own_login;
        state.last_poll = Some(Utc::now());
        self.state.save_meta("github", &state)?;
        Ok(summary)
    }

    pub async fn process_trigger(&mut self, trigger: Trigger) -> bool {
        self.process_trigger_result(trigger).await.is_ok()
    }

    async fn process_trigger_result(&mut self, trigger: Trigger) -> Result<()> {
        if self.state.read_triage(&trigger.id)?.is_some() {
            return Ok(());
        }
        let key = trigger.id.clone();
        if self.claim(&trigger)?.is_none() {
            return Ok(());
        }
        match self.workflow.process(trigger).await {
            Ok(outcome) => {
                self.store.complete(&key)?;
                self.after_process(outcome).await?;
                Ok(())
            }
            Err(error) => {
                self.store.fail(&key, &format!("{error:#}"))?;
                Err(error)
            }
        }
    }

    /// Claim an event before any side effect.
    ///
    /// `None` means someone else owns it or it is already finished, and the caller must do nothing:
    /// that is what stops a redelivery from producing a second reply.
    fn claim(&mut self, trigger: &Trigger) -> Result<Option<u32>> {
        match self
            .store
            .reserve(&trigger.id, trigger.source.as_str(), &trigger.id)?
        {
            Reserve::Granted { attempt } => {
                self.store.record_audit(&AuditEntry {
                    at: Utc::now(),
                    event: "event.reserved".to_string(),
                    trigger_id: Some(trigger.id.clone()),
                    actor: Some(trigger.actor.clone()),
                    outcome: "reserved".to_string(),
                    detail: Some(format!("attempt {attempt}")),
                })?;
                Ok(Some(attempt))
            }
            Reserve::AlreadyDone => Ok(None),
            Reserve::InFlight => {
                self.state.append_main_log(&format!(
                    "event already in flight, not started again: {}",
                    trigger.id
                ))?;
                Ok(None)
            }
            Reserve::Exhausted {
                attempts,
                last_error,
            } => {
                self.state.append_main_log(&format!(
                    "event gave up after {attempts} attempts and needs a person: {} ({})",
                    trigger.id,
                    last_error.unwrap_or_else(|| "no error recorded".to_string())
                ))?;
                Ok(None)
            }
        }
    }

    async fn after_process(&self, outcome: ProcessOutcome) -> Result<()> {
        // The file mirror keeps `cat meta/seen.json` meaningful; SQLite remains the record that
        // decides whether an event runs again.
        self.state.mark_seen(&outcome.triage.trigger_id)?;
        self.store.record_audit(&AuditEntry {
            at: Utc::now(),
            event: "triage.completed".to_string(),
            trigger_id: Some(outcome.triage.trigger_id.clone()),
            actor: Some(outcome.triage.actor.clone()),
            outcome: "done".to_string(),
            detail: Some(format!(
                "category={} decision={} ticket={:?}",
                outcome.triage.verdict.category.as_str(),
                outcome.triage.verdict.decision.as_str(),
                outcome.ticket.as_ref().map(|ticket| ticket.id.clone())
            )),
        })?;
        if let Some(ticket) = &outcome.ticket {
            self.state.append_ticket_log(
                &ticket.id,
                &format!(
                    "state={:?} implemented={}",
                    ticket.state, outcome.implemented
                ),
            )?;
        }
        Ok(())
    }

    async fn prune_keynotes(&self) -> Result<()> {
        if !self.settings.keynotes.enabled {
            return Ok(());
        }
        let last = self.state.read_meta::<DateTime<Utc>>("keynotes-prune")?;
        let now = Utc::now();
        if self.keynotes.due_for_prune(last, now)? {
            let report = self.keynotes.prune(false, now)?;
            self.state.save_meta("keynotes-prune", &now)?;
            self.state.append_main_log(&format!(
                "keynotes pruned: before={} after={} merged={} promoted={} archived={}",
                report.before_lines,
                report.after_lines,
                report.merged,
                report.promoted.len(),
                report.archived.len()
            ))?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn poll_summary_round_trips() {
        let summary = PollSummary {
            github_polled: 1,
            github_processed: 1,
            ..PollSummary::default()
        };
        let json = serde_json::to_string(&summary).unwrap();
        assert!(json.contains("githubProcessed"));
        let parsed: PollSummary = serde_json::from_str(&json).unwrap();
        assert_eq!(parsed.github_processed, 1);
    }
}
