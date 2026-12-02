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

use crate::case::{
    case_key, mentioned_case, parse_confirmation, Case, Confirmation, ConfirmationAttempt,
};
use crate::config::Settings;
use crate::keynotes::KeynotesManager;
use crate::model::{Source, TriageMode, Trigger};
use crate::outbox::{parse_approval, ActionTarget, ApprovalInput};
use crate::runner::{self, AgentRun};
use crate::sources::github::WriteOutcome;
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

/// A command a person typed, already parsed and not yet applied.
enum Command {
    Confirmation(ConfirmationAttempt),
    Approval(ApprovalInput),
}

impl Command {
    fn name(&self) -> &'static str {
        match self {
            Self::Confirmation(_) => "confirmation",
            Self::Approval(_) => "approval",
        }
    }
}

pub struct App {
    settings: Arc<Settings>,
    state: Arc<StateStore>,
    store: Arc<Store>,
    keynotes: Arc<KeynotesManager>,
    workflow: Workflow,
    github: Option<GithubSource>,
    feishu_source: Option<FeishuSource>,
    /// The last recovery line written to the main log, so an unchanged snapshot is not repeated.
    recovery_signature: Option<String>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct GithubState {
    initialized: bool,
    #[serde(default)]
    repository: String,
    #[serde(default)]
    cursors: std::collections::BTreeMap<u64, crate::sources::github::CommentCursor>,
    own_login: String,
    last_poll: Option<DateTime<Utc>>,
    #[serde(default)]
    tracking_since: Option<DateTime<Utc>>,
}

impl App {
    pub fn new(settings: Settings) -> Result<Self> {
        let runner = runner::from_settings(&settings);
        Self::build(settings, runner)
    }

    #[cfg(test)]
    pub fn with_runner(
        settings: Settings,
        runner: Arc<dyn crate::runner::AgentRunner>,
    ) -> Result<Self> {
        Self::build(settings, runner)
    }

    fn build(settings: Settings, runner: Arc<dyn crate::runner::AgentRunner>) -> Result<Self> {
        let settings = Arc::new(settings);
        let state = Arc::new(StateStore::open(settings.state_path())?);
        let store = Arc::new(Store::open(&settings.state_path().join("state.db"))?);
        let keynotes = Arc::new(KeynotesManager::from_settings(&settings));
        let workflow = Workflow::new(
            settings.clone(),
            state.clone(),
            store.clone(),
            keynotes.clone(),
            runner,
        );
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
            recovery_signature: None,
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
        if let Err(error) = self.report_recovery() {
            self.state
                .append_main_log(&format!("recovery report failed: {error:#}"))?;
        }
        self.workflow.retry_approval_notices().await?;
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
                                        match self.process_trigger_result(trigger).await {
                                            Ok(true) => summary.feishu_processed += 1,
                                            Ok(false) => {}
                                            Err(error) => {
                                                summary.errors += 1;
                                                self.state.append_main_log(&format!("process trigger failed: {error:#}"))?;
                                            }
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
        if let Err(error) = self.report_recovery() {
            self.state
                .append_main_log(&format!("recovery report failed: {error:#}"))?;
        }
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
                    // The persisted `initialized` flag makes this safe on every pass: only the first
                    // poll of a fresh state can enter the baseline branch.
                    // A failed notice is a transient send or SQLite error. It must not take down a
                    // daemon that is otherwise healthy; the next pass retries it.
                    if let Err(error) = self.workflow.retry_approval_notices().await {
                        self.state.append_main_log(&format!(
                            "approval notice retry failed: {error:#}"
                        ))?;
                    }
                    if let Err(error) = self.poll_github(true).await {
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
                let mut sleep_until = last_prune + Duration::from_secs(6 * 3600);
                if self.github.is_some() {
                    sleep_until = sleep_until.min(next_github);
                }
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

    /// Run the agent read-only in the shared checkout.
    ///
    /// The write path is [`App::run_agent_in_worktree`]: no agent writes to the shared checkout.
    pub async fn run_agent(&self, prompt: &str) -> Result<String> {
        let runner = runner::from_settings(&self.settings);
        let result = runner
            .run(
                AgentRun {
                    prompt: prompt.to_string(),
                    cwd: self.settings.checkout.clone(),
                    env: self.settings.agent.environment(),
                    model: self.settings.agent.model.clone(),
                    read_only: true,
                    timeout: self.settings.agent_timeout_read_only(),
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

    /// Run the agent with write access inside a one-off worktree.
    ///
    /// The pipeline's implementation stage and this manual command share one rule: no agent writes
    /// to the shared checkout. The worktree and its branch stay on disk so a person can inspect
    /// what the run produced; `pc-mate worktree remove` removes it afterwards.
    pub async fn run_agent_in_worktree(
        &self,
        prompt: &str,
    ) -> Result<(String, crate::worktree::WorktreeRecord)> {
        let case_id = format!("manual-{}", crate::model::short_hash(prompt));
        let mut record = crate::worktree::prepare(
            &self.settings.checkout,
            &self.settings.state_path(),
            &case_id,
            "manual run",
            &self.settings.executor.branch_prefix,
            self.settings.git.base_branch.as_deref(),
        )
        .await?;
        let runner = runner::from_settings(&self.settings);
        let result = runner
            .run(
                AgentRun {
                    prompt: prompt.to_string(),
                    cwd: record.directory.clone(),
                    env: self.settings.agent.environment(),
                    model: self.settings.agent.model.clone(),
                    read_only: false,
                    timeout: self.settings.agent_timeout_implement(),
                },
                &self.settings.agent,
            )
            .await?;
        // Commit before reporting the failure: a run that failed halfway still owns work worth
        // keeping, and the commit is what makes it reviewable.
        crate::worktree::commit_all(
            &mut record,
            &self.settings.state_path(),
            "pc-mate: manual run",
        )
        .await?;
        if !result.ok {
            anyhow::bail!(
                "agent exited {:?} (timed_out={}): {}\nworktree: {}",
                result.exit_code,
                result.timed_out,
                result.stderr.trim(),
                record.directory.display()
            );
        }
        Ok((result.text().to_string(), record))
    }

    pub async fn execute_triage(&mut self, trigger: Trigger) -> Result<ProcessOutcome> {
        let _lock = self.state.lock()?;
        let key = trigger.id.clone();
        if self.claim(&trigger)?.is_none() {
            return Err(anyhow!("trigger not available for triage: {key}"));
        }
        match self.workflow.process(trigger).await {
            Ok(outcome) => {
                self.store.complete(&key)?;
                self.after_process(outcome.clone()).await?;
                Ok(outcome)
            }
            Err(error) => {
                self.store.fail(&key, &format!("{error:#}"))?;
                Err(error)
            }
        }
    }

    async fn poll_github(&mut self, initial: bool) -> Result<PollSummary> {
        let Some(github) = &self.github else {
            return Ok(PollSummary::default());
        };
        let mut state = self
            .state
            .read_meta::<GithubState>("github")?
            .unwrap_or_default();
        let repository = self.settings.github.repository.trim();
        if !state.repository.is_empty() && !state.repository.eq_ignore_ascii_case(repository) {
            state = GithubState::default();
        }
        state.repository = repository.to_string();
        let started = Utc::now();
        let tracking_since = *state
            .tracking_since
            .get_or_insert(state.last_poll.unwrap_or(started));
        let first = initial && !state.initialized;
        let baseline = first
            && self.settings.github.baseline_on_first_run
            && !self.settings.github.triage_open_issues;
        let mut poll = github
            .poll_after(&state.cursors, first, Some(tracking_since))
            .await?;
        let mut blocked_issues = std::collections::BTreeSet::new();
        let mut summary = PollSummary {
            github_polled: poll.triggers.len(),
            ..PollSummary::default()
        };
        for trigger in poll.triggers {
            let number = trigger
                .channel
                .number
                .expect("GitHub poll returns issue triggers");
            if blocked_issues.contains(&number) {
                continue;
            }
            let key = trigger.id.clone();
            if baseline {
                self.store.skip(
                    &trigger.id,
                    trigger.source.as_str(),
                    &trigger.id,
                    "baseline",
                )?;
                self.state.mark_seen(&trigger.id)?;
                summary.github_skipped += 1;
                continue;
            }
            // One path for both sources: claiming, command handling and the file mirror must not
            // differ between a GitHub poll and a Feishu push, or the two drift apart.
            match self.process_trigger_result(trigger).await {
                Ok(true) => summary.github_processed += 1,
                Ok(false) => {
                    summary.github_skipped += 1;
                    if matches!(
                        self.store.status(&key)?,
                        Some((crate::store::EventStatus::Reserved, _))
                    ) {
                        blocked_issues.insert(number);
                    }
                }
                Err(error) => {
                    blocked_issues.insert(number);
                    summary.errors += 1;
                    self.state
                        .append_main_log(&format!("github trigger failed: {error:#}"))?;
                }
            }
        }
        state.initialized = !first || blocked_issues.is_empty();
        state.own_login = poll.own_login;
        poll.cursors
            .retain(|number, _| !blocked_issues.contains(number));
        state.cursors.extend(poll.cursors);
        if blocked_issues.is_empty() {
            state.last_poll = Some(started);
        }
        self.state.save_meta("github", &state)?;
        Ok(summary)
    }

    pub async fn process_trigger(&mut self, trigger: Trigger) -> bool {
        self.process_trigger_result(trigger).await.unwrap_or(false)
    }

    /// Handle one message. `Ok(true)` means work was done, `Ok(false)` that the event was skipped.
    async fn process_trigger_result(&mut self, trigger: Trigger) -> Result<bool> {
        // Admission is `Store::reserve` alone. The readable triage mirror is written by a delivery
        // that may then have failed, so treating the mirror as "already handled" would strand a
        // failed reply forever: the reservation, not the file, decides whether work happens.
        let key = trigger.id.clone();
        if self.claim(&trigger)?.is_none() {
            return Ok(false);
        }
        // A confirmation or an approval is a deterministic command and is applied without a model.
        // A model deciding whether a problem is resolved is exactly what RFC 2919 excludes.
        match self.handle_command(&trigger).await {
            Ok(true) => {
                // The authoritative mark comes first: if the process dies while writing the file
                // mirror, the event must not be replayed.
                self.store.complete(&key)?;
                self.state.mark_seen(&trigger.id)?;
                return Ok(true);
            }
            Ok(false) => {}
            Err(error) => {
                self.store.fail(&key, &format!("{error:#}"))?;
                return Err(error);
            }
        }
        // The approval chat is admitted without a mention so typed approvals work. Anything else
        // written there is private discussion, not a request addressed to the bot: it must not
        // become model input, a case, or a reply.
        if !trigger.addressed {
            self.state
                .append_main_log(&format!("ignored unaddressed message: {}", trigger.id))?;
            self.store
                .skip(&key, trigger.source.as_str(), &trigger.id, "unaddressed")?;
            self.state.mark_seen(&trigger.id)?;
            return Ok(false);
        }
        // The switch has to stop the work, not just the wish to do it. Reads on `enabled` were
        // missing entirely, so `enabled: false` still ran the model and its replies. The event is
        // recorded as skipped rather than done: nothing was triaged.
        if !self.settings.triage.enabled {
            self.state.append_main_log(&format!(
                "triage is disabled: ignored {} without calling the model",
                trigger.id
            ))?;
            self.store.skip(
                &key,
                trigger.source.as_str(),
                &trigger.id,
                "triage disabled",
            )?;
            self.state.mark_seen(&trigger.id)?;
            return Ok(false);
        }
        match self.workflow.process(trigger).await {
            Ok(outcome) => {
                self.store.complete(&key)?;
                self.after_process(outcome).await?;
                Ok(true)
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

    // ---------------------------------------------------------------- deterministic commands

    /// Apply a typed command instead of asking a model what to do.
    ///
    /// Both commands are exact-match on purpose: a fuzzy reading of a resolution phrase would let
    /// chatter resolve a problem, and a fuzzy reading of an approval phrase would let a sentence
    /// approve a publication.
    ///
    /// The text is `Trigger::command_text` — the message the actor sent — because the assembled
    /// triage context puts an issue title and a `Latest comment by …` header in front of the comment,
    /// and a command that is only recognised at offset zero would never match there. A leading bot
    /// mention is dropped for the same reason.
    ///
    /// `observe` is enforced here and not only in `Workflow::process_with_case`: a resolution or an
    /// approval is a side effect too, and the mode is a property of the installation, not of the
    /// message that arrives. The command is logged instead of applied so the operator can see what
    /// was declined.
    async fn handle_command(&self, trigger: &Trigger) -> Result<bool> {
        let text = trigger.command_text();
        let command = match (parse_confirmation(text), parse_approval(text)) {
            (Some(attempt), _) => Command::Confirmation(attempt),
            (None, Some(approval)) => Command::Approval(approval),
            (None, None) => return Ok(false),
        };
        if matches!(self.settings.triage.mode, TriageMode::Observe) {
            self.state.append_main_log(&format!(
                "observe mode: {} from {} recognised and not applied ({})",
                command.name(),
                trigger.actor,
                trigger.id
            ))?;
            return Ok(true);
        }
        if trigger.human && self.is_maintainer(trigger) {
            if let Some(reply) = self.store.command_reply(&trigger.id)? {
                self.reply(trigger, &reply).await?;
                return Ok(true);
            }
        }
        match command {
            Command::Confirmation(attempt) => self.confirm(trigger, attempt).await?,
            Command::Approval(approval) => self.approve(trigger, approval).await?,
        }
        Ok(true)
    }

    /// Record a resolution. The only path that can set a case to `resolved` (RFC 2919 L216).
    async fn confirm(&self, trigger: &Trigger, attempt: ConfirmationAttempt) -> Result<()> {
        let Some(mut case) = self.lookup_case(trigger)? else {
            self.reply(
                trigger,
                &format!(
                    "没有找到与这条消息关联的问题记录（`{}`）。请在原来的话题中报告问题，或带上问题编号。",
                    case_key(&trigger.channel)
                ),
            )
            .await?;
            return Ok(());
        };
        // A bot resolving a problem is not a confirmation, whatever its text says.
        if !trigger.human {
            self.reply(
                trigger,
                "只有真实用户或维护者的确认才能标记问题已解决，机器人身份不作为确认依据。",
            )
            .await?;
            return Ok(());
        }
        if !self.is_maintainer(trigger) {
            self.reply(trigger, "只有配置的维护者才能确认问题已解决。")
                .await?;
            return Ok(());
        }
        match attempt {
            ConfirmationAttempt::Incomplete(missing) => {
                self.reply(
                    trigger,
                    &format!(
                        "记录 {}（问题版本={}）的解决还需要：{}。补齐后我再确认；在此之前它保持待验证，不会被视为已解决。",
                        case.id,
                        case.version,
                        missing.join("、")
                    ),
                )
                .await?;
            }
            ConfirmationAttempt::Complete(input) => {
                let now = Utc::now();
                let confirmation = Confirmation {
                    confirmer: trigger.actor.clone(),
                    confirmed_at: now,
                    verification: input.verification,
                    statement: input.statement,
                    evidence: input.evidence,
                    case_version: input.case_version,
                };
                match case.resolve(confirmation, now) {
                    Ok(()) => {
                        let body = self.store.commit_resolution(
                            &case,
                            &trigger.id,
                            &AuditEntry {
                                at: now,
                                event: "case.resolved".to_string(),
                                trigger_id: Some(trigger.id.clone()),
                                actor: Some(trigger.actor.clone()),
                                outcome: "resolved".to_string(),
                                detail: Some(format!("case={} version={}", case.id, case.version)),
                            },
                        )?;
                        self.state.append_main_log(&format!(
                            "case resolved by {}: {}",
                            trigger.actor, case.id
                        ))?;
                        self.reply(trigger, &body).await?;
                    }
                    Err(error) => {
                        self.reply(
                            trigger,
                            &format!(
                                "这次确认没有被接受（{}）：{error}。问题保持待验证。",
                                error.code()
                            ),
                        )
                        .await?;
                    }
                }
            }
        }
        Ok(())
    }

    /// Send an approved action. The approval binds the text, so this cannot publish something the
    /// approver did not read (RFC 2919 L208).
    async fn approve(&self, trigger: &Trigger, approval: ApprovalInput) -> Result<()> {
        let Some(mut action) = self.store.load_action(&approval.action_id)? else {
            self.reply(
                trigger,
                &format!(
                    "找不到待发送动作 `{}`。它可能已经被发送或不再等待确认。",
                    approval.action_id
                ),
            )
            .await?;
            return Ok(());
        };
        if !trigger.human {
            self.reply(trigger, "机器人身份不能批准对外发布。").await?;
            return Ok(());
        }
        if !self.is_maintainer(trigger) {
            self.reply(trigger, "只有配置的维护者才能批准对外发布。")
                .await?;
            return Ok(());
        }
        // The text was written for a problem that was open when it was proposed. If the problem has
        // been resolved since, publishing now would open an issue about something already fixed, so
        // the approval is refused and the offer is retired instead of honoured.
        let Some(case) = self.store.load_case_by_id(&action.case_id)? else {
            self.reply(trigger, "这个动作关联的问题记录已不存在，不会对外发布。")
                .await?;
            return Ok(());
        };
        let now = Utc::now();
        if case.is_terminal() {
            // A redelivered approval is answered from the reply stored with the cancellation, so the
            // reviewer sees the same explanation instead of a second "cannot cancel".
            if let Some(reply) = self.store.command_reply(&trigger.id)? {
                self.reply(trigger, &reply).await?;
                return Ok(());
            }
            if let Err(error) = action.cancel(now) {
                self.reply(
                    trigger,
                    &format!(
                        "{} 已标记为已解决，但这个动作当前状态是 {}（{}），不能撤回；没有执行新的发送。",
                        case.id,
                        action.status.as_str(),
                        error.code()
                    ),
                )
                .await?;
                return Ok(());
            }
            let body = format!(
                "{} 已标记为已解决，这个建单动作不再需要，已撤回；没有对外发布任何内容。若问题重现，请重新报告。",
                case.id
            );
            self.store.commit_action_cancellation(
                &action,
                &trigger.id,
                &body,
                &AuditEntry {
                    at: now,
                    event: "action.cancelled".to_string(),
                    trigger_id: Some(trigger.id.clone()),
                    actor: Some(trigger.actor.clone()),
                    outcome: "cancelled".to_string(),
                    detail: Some(format!(
                        "action={} case={} reason=resolved",
                        action.id, case.id
                    )),
                },
            )?;
            self.reply(trigger, &body).await?;
            return Ok(());
        }
        let version = case.version;
        if let Err(error) = action.approve(&trigger.actor, &approval.token, version, now) {
            self.reply(
                trigger,
                &format!(
                    "这次确认没有被接受（{}）：{error}。请审阅当前正文后重新确认。",
                    error.code()
                ),
            )
            .await?;
            return Ok(());
        }
        // The approval is stored before the send, so a crash in between leaves an approved action the
        // recovery sweep reports, rather than a side effect nobody approved.
        self.store.save_action(&action)?;
        self.store.record_audit(&AuditEntry {
            at: now,
            event: "action.approved".to_string(),
            trigger_id: Some(trigger.id.clone()),
            actor: Some(trigger.actor.clone()),
            outcome: "approved".to_string(),
            detail: Some(format!(
                "action={} target={} token={}",
                action.id,
                action.target.describe(),
                action.token()
            )),
        })?;

        if let Err(error) = action.ready_to_send() {
            self.reply(
                trigger,
                &format!(
                    "这个动作不能发送（{}）：{error}。不会对外发布任何内容。",
                    error.code()
                ),
            )
            .await?;
            return Ok(());
        }
        if let Err(error) = action.mark_sending(now) {
            self.reply(
                trigger,
                &format!(
                    "这个动作不能开始发送（{}）：{error}。不会对外发布任何内容。",
                    error.code()
                ),
            )
            .await?;
            return Ok(());
        }
        // Persist the sending marker before the request leaves. If the process dies after GitHub
        // accepts the write but before `mark_sent`, recovery sees `sending` and must reconcile it
        // instead of allowing a second approval to create a duplicate.
        self.store.save_action(&action)?;
        let (outcome, detail, body) = match self.send_action(&action).await {
            WriteOutcome::Sent { remote_id } => {
                action.mark_sent(remote_id.as_deref(), now);
                (
                    "sent",
                    format!(
                        "action={} remote={}",
                        action.id,
                        remote_id.as_deref().unwrap_or("unknown")
                    ),
                    format!(
                        "已按审阅通过的正文执行 {}：{}",
                        action.target.describe(),
                        remote_id.as_deref().unwrap_or("已发送")
                    ),
                )
            }
            WriteOutcome::Failed { error } => {
                action.mark_failed(now);
                (
                    "failed",
                    format!("action={} error={error}", action.id),
                    format!("发送失败，没有对外发布任何内容：{error}。可以稍后重新确认。"),
                )
            }
            WriteOutcome::Unknown { error } => {
                action.mark_unknown(now);
                (
                    "unknown",
                    format!("action={} error={error}", action.id),
                    format!("发送结果未知，不会自动重试：{error}。需要维护者先在 GitHub 对账。"),
                )
            }
        };
        self.store.commit_action_result(
            &action,
            &trigger.id,
            &body,
            &AuditEntry {
                at: now,
                event: format!("action.{outcome}"),
                trigger_id: Some(trigger.id.clone()),
                actor: Some(trigger.actor.clone()),
                outcome: outcome.to_string(),
                detail: Some(detail),
            },
        )?;
        self.reply(trigger, &body).await?;
        Ok(())
    }

    async fn send_action(&self, action: &crate::outbox::PendingAction) -> WriteOutcome {
        let github = GithubSource::from_settings(&self.settings);
        match &action.target {
            ActionTarget::GithubIssue { repository, title } => {
                github
                    .create_issue(repository, title, &action.content)
                    .await
            }
            ActionTarget::GithubComment { repository, number } => {
                github.comment(repository, *number, &action.content).await
            }
            ActionTarget::GithubLabels {
                repository,
                number,
                labels,
            } => github.add_labels(repository, *number, labels).await,
            ActionTarget::ChannelMessage { .. } => WriteOutcome::Failed {
                error: "channel-message actions are not implemented".into(),
            },
        }
    }

    /// Find the case a message refers to: an explicit number wins, the thread is the fallback.
    fn lookup_case(&self, trigger: &Trigger) -> Result<Option<Case>> {
        // A case number routes the message. It must come from what the actor typed, not from the
        // assembled title/body context, or a number quoted in the issue body could outrank the
        // command in the comment.
        if let Some(id) = mentioned_case(trigger.command_text()) {
            return self.store.load_case_by_id(&id);
        }
        self.store.load_case(&case_key(&trigger.channel))
    }

    fn is_maintainer(&self, trigger: &Trigger) -> bool {
        let configured = match trigger.source {
            Source::Github => &self.settings.github.maintainers,
            Source::Feishu => &self.settings.feishu.maintainers,
        };
        configured
            .iter()
            .any(|actor| actor.eq_ignore_ascii_case(trigger.actor.trim()))
    }

    async fn reply(&self, trigger: &Trigger, text: &str) -> Result<()> {
        match trigger.source {
            Source::Github => {
                // A command response is itself a public comment. M2 never posts it without an
                // approval, and the approval request path is the workflow's pending action.
                self.state.append_main_log(&format!(
                    "GitHub command response withheld for {}: {text}",
                    trigger.id
                ))?;
            }
            Source::Feishu => {
                FeishuSource::from_settings(&self.settings)
                    .reply(trigger, text)
                    .await?;
            }
        }
        Ok(())
    }

    /// RFC 2919 L235: after a restart, say what was left unfinished instead of losing it silently.
    ///
    /// An event whose trigger payload was never stored cannot be replayed, so it is reported with the
    /// attempt count for a person. A pending action can be finished by approving it again, which is
    /// why it is named here too.
    fn report_recovery(&mut self) -> Result<()> {
        let unfinished = self.store.unfinished()?;
        let actions = self.store.open_actions()?;
        let events = if unfinished.is_empty() {
            "none".to_string()
        } else {
            unfinished.join(", ")
        };
        let open = if actions.is_empty() {
            "none".to_string()
        } else {
            actions
                .iter()
                .map(|action| format!("{} ({})", action.id, action.status.as_str()))
                .collect::<Vec<_>>()
                .join(", ")
        };
        // Written on change, not on every pass. An action waiting for an approval is a normal resting
        // state, and one identical line per poll would bury every other entry in the log.
        let line = if unfinished.is_empty() && actions.is_empty() {
            None
        } else {
            Some(format!(
                "recovery: {} unfinished event(s) [{events}], {} open action(s) [{open}]",
                unfinished.len(),
                actions.len()
            ))
        };
        if line == self.recovery_signature {
            return Ok(());
        }
        self.recovery_signature = line.clone();
        match line {
            Some(line) => self.state.append_main_log(&line),
            None => Ok(()),
        }
    }

    async fn prune_keynotes(&self) -> Result<()> {
        if !self.settings.keynotes.enabled {
            return Ok(());
        }
        let last = self.state.read_meta::<DateTime<Utc>>("keynotes-prune")?;
        let now = Utc::now();
        if self.keynotes.due_for_prune(last, now)? {
            // The scheduled path may prune state, but it must not edit repository instructions:
            // checkout writes need a person who asked for them.
            let report = self.keynotes.prune_scheduled(now)?;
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
    use std::sync::atomic::{AtomicUsize, Ordering};

    use super::*;
    use crate::outbox::{ActionStatus, PendingAction};
    use crate::runner::{AgentResult, AgentRunner};
    use crate::store::EventStatus;

    /// A runner that answers without a model and counts how often it was asked.
    struct StubRunner {
        calls: Arc<AtomicUsize>,
        answer: String,
    }

    /// Answers triage, then fails the proposal run exactly as a read-only violation would.
    struct FailingProposalRunner {
        calls: Arc<AtomicUsize>,
        answer: String,
    }

    #[async_trait::async_trait]
    impl AgentRunner for StubRunner {
        fn name(&self) -> &'static str {
            "stub"
        }

        async fn available(&self) -> bool {
            true
        }

        async fn run(
            &self,
            _run: crate::runner::AgentRun,
            _agent: &crate::config::AgentConfig,
        ) -> Result<AgentResult> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Ok(AgentResult {
                ok: true,
                exit_code: Some(0),
                final_text: self.answer.clone(),
                ..AgentResult::default()
            })
        }
    }

    #[async_trait::async_trait]
    impl AgentRunner for FailingProposalRunner {
        fn name(&self) -> &'static str {
            "failing-proposal"
        }

        async fn available(&self) -> bool {
            true
        }

        async fn run(
            &self,
            _run: crate::runner::AgentRun,
            _agent: &crate::config::AgentConfig,
        ) -> Result<AgentResult> {
            if self.calls.fetch_add(1, Ordering::SeqCst) == 0 {
                return Ok(AgentResult {
                    ok: true,
                    exit_code: Some(0),
                    final_text: self.answer.clone(),
                    ..AgentResult::default()
                });
            }
            Err(anyhow::anyhow!(
                "checkout changed during a read-only run: M src/secret.rs"
            ))
        }
    }

    fn settings_in(temp: &tempfile::TempDir) -> Settings {
        Settings {
            state_dir: temp.path().join("state"),
            checkout: temp.path().to_path_buf(),
            ..Settings::default()
        }
    }

    #[tokio::test]
    async fn a_disabled_triage_switch_stops_before_the_model() {
        // `triage.enabled: false` used to change nothing: the workflow still called the model and
        // sent replies. The switch has to stop the work, not just sit in the configuration.
        let temp = tempfile::tempdir().unwrap();
        let calls = Arc::new(AtomicUsize::new(0));
        let mut settings = settings_in(&temp);
        settings.triage.enabled = false;
        settings.triage.mode = TriageMode::Reply;
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: calls.clone(),
                answer:
                    r#"{"category":"question","decision":"answer","confidence":0.9,"reply":"hi"}"#
                        .to_string(),
            }),
        )
        .unwrap();
        let trigger = Trigger::github(
            "oceanbase/powercontext",
            8,
            "How do I start?",
            "body",
            "bob",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            Some(12),
            Some("how do I start?".to_string()),
        );

        let processed = app.process_trigger_result(trigger.clone()).await.unwrap();

        assert!(!processed, "a disabled switch processes nothing");
        assert_eq!(
            calls.load(Ordering::SeqCst),
            0,
            "the model must not be called while triage is disabled"
        );
        let status = app.store().status(&trigger.id).unwrap().map(|(s, _)| s);
        assert_eq!(
            status,
            Some(EventStatus::Skipped),
            "nothing was triaged, so the event is skipped rather than done"
        );
    }

    #[tokio::test]
    async fn an_unaddressed_approval_chat_message_never_reaches_the_model() {
        let temp = tempfile::tempdir().unwrap();
        let calls = Arc::new(AtomicUsize::new(0));
        let mut settings = settings_in(&temp);
        settings.triage.mode = TriageMode::Reply;
        settings.feishu.approval_chat = "oc_approvals".into();
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: calls.clone(),
                answer: r#"{"category":"other","decision":"ignore"}"#.to_string(),
            }),
        )
        .unwrap();
        let trigger = Trigger::feishu(
            "oc_approvals",
            "om_private",
            "alice",
            "just discussing the release",
            Utc::now(),
            false,
            false,
            None,
            None,
            None,
        );

        let processed = app.process_trigger_result(trigger.clone()).await.unwrap();

        assert!(!processed);
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert_eq!(
            app.store().status(&trigger.id).unwrap().map(|(s, _)| s),
            Some(EventStatus::Skipped)
        );
    }

    #[tokio::test]
    async fn a_category_outside_the_configured_set_has_no_side_effects() {
        let temp = tempfile::tempdir().unwrap();
        let calls = Arc::new(AtomicUsize::new(0));
        let mut settings = settings_in(&temp);
        settings.triage.mode = TriageMode::Reply;
        settings.triage.categories = vec![crate::model::TriageCategory::Question];
        // Approved writes make an unfiltered reply queue a real action, so this test fails if the
        // category policy is not applied before the reply path.
        settings.github.write_mode = crate::config::GithubWriteMode::Approved;
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: calls.clone(),
                answer: r#"{"category":"bug_report","decision":"implement","confidence":0.9,"reply":"working on it","plan":"edit src/lib.rs"}"#
                    .to_string(),
            }),
        )
        .unwrap();
        let trigger = Trigger::github(
            "oceanbase/powercontext",
            9,
            "Fix startup",
            "body",
            "bob",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            Some(13),
            Some("it crashes".to_string()),
        );

        let processed = app.process_trigger_result(trigger.clone()).await.unwrap();

        assert!(processed, "the event was handled, but filtered");
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        assert!(app.store().open_actions().unwrap().is_empty());
    }

    #[tokio::test]
    async fn a_failed_delivery_is_retried_although_a_mirror_exists() {
        let temp = tempfile::tempdir().unwrap();
        let calls = Arc::new(AtomicUsize::new(0));
        let mut app = App::with_runner(
            settings_in(&temp),
            Arc::new(StubRunner {
                calls: calls.clone(),
                // Nothing actionable, so the retry finishes without a reply or a ticket.
                answer: r#"{"category":"other","decision":"ignore"}"#.to_string(),
            }),
        )
        .unwrap();
        let trigger = Trigger::github(
            "oceanbase/powercontext",
            7,
            "Fix startup",
            "body",
            "bob",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            Some(11),
            Some("still broken".to_string()),
        );

        // The shape of a delivery that wrote its readable mirror and then failed to send: the review
        // reproduced exactly this, and a mirror treated as "already handled" stranded it.
        app.store()
            .reserve(&trigger.id, trigger.source.as_str(), &trigger.id)
            .unwrap();
        app.store().fail(&trigger.id, "send triage reply").unwrap();
        app.state()
            .save_triage(&crate::model::TriageRecord {
                trigger_id: trigger.id.clone(),
                source: trigger.source,
                actor: trigger.actor.clone(),
                url: None,
                at: Utc::now(),
                verdict: crate::model::TriageVerdict {
                    category: crate::model::TriageCategory::Other,
                    decision: crate::model::TriageDecision::Ignore,
                    title: String::new(),
                    priority: crate::model::Priority::default(),
                    confidence: 0.0,
                    evidence: crate::model::Evidence::default(),
                    analysis: String::new(),
                    plan: String::new(),
                    reply: String::new(),
                    labels: Vec::new(),
                    reason: String::new(),
                },
                mode: TriageMode::Reply,
                replied: false,
                reply_id: None,
                ticket_id: None,
                implemented: false,
            })
            .unwrap();

        let processed = app.process_trigger_result(trigger.clone()).await.unwrap();

        assert!(processed, "a failed delivery must be picked up again");
        assert_eq!(calls.load(Ordering::SeqCst), 1, "the workflow must run");
        let status = app.store().status(&trigger.id).unwrap().map(|(s, _)| s);
        assert_eq!(status, Some(EventStatus::Done));
    }

    #[tokio::test]
    async fn observe_mode_declines_a_typed_approval() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.triage.mode = TriageMode::Observe;
        // The actor is a configured maintainer, so nothing but the mode stands between this command
        // and a send. That is what makes the assertion below about the mode rather than about
        // authorization.
        settings.github.maintainers = vec!["alice".to_string()];
        let app = App::new(settings).unwrap();
        // A real case at the version the action was proposed for, so approving it would reach the
        // send path instead of stopping at a missing case.
        let case = crate::case::Case::new("oceanbase/powercontext#1", Utc::now());
        app.store().save_case(&case).unwrap();
        let action = PendingAction::new(
            "act_1",
            &case.id,
            case.version,
            ActionTarget::GithubIssue {
                repository: "oceanbase/powercontext".to_string(),
                title: "Fix startup".to_string(),
            },
            "body",
            Utc::now(),
        );
        app.store().save_action(&action).unwrap();
        let trigger = Trigger::github(
            "oceanbase/powercontext",
            1,
            "Fix startup",
            "body",
            "alice",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            Some(3),
            Some(format!("确认写入 {} {}", action.id, action.token())),
        );

        let handled = app.handle_command(&trigger).await.unwrap();

        assert!(
            handled,
            "the command is recognised, so it is not triage input"
        );
        let after = app.store().load_action(&action.id).unwrap().unwrap();
        assert_eq!(
            after.status,
            ActionStatus::Pending,
            "observe mode must not approve or send anything"
        );
        let log =
            std::fs::read_to_string(app.state().root().join("logs").join("main.log")).unwrap();
        assert!(log.contains("observe mode: approval"));
    }

    #[test]
    fn a_command_is_read_from_the_message_not_the_assembled_context() {
        // `GithubSource::poll` builds this: the issue title, its body, and the comment under a header.
        let body =
            "body\n\nLatest comment by @alice at 2026-11-30T00:00:00Z:\n确认写入 act_1 deadbeef";
        let trigger = Trigger::github(
            "oceanbase/powercontext",
            1,
            "Fix startup",
            body,
            "alice",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            Some(9),
            Some("确认写入 act_1 deadbeef".to_string()),
        );

        assert!(
            parse_approval(&trigger.text).is_none(),
            "the assembled context never starts with the command"
        );
        let parsed = parse_approval(trigger.command_text()).expect("approval");
        assert_eq!(parsed.action_id, "act_1");
    }

    #[test]
    fn a_mention_is_stripped_before_a_strict_command_match() {
        // A group message must mention the bot to reach the parser, so the mention sits in front of
        // the command. Both the trigger and the parser normalize it; neither depends on the other.
        let trigger = Trigger::feishu(
            "oc_chat",
            "om_1",
            "ou_alice",
            "@PC-Mate 确认写入 act_1 deadbeef",
            Utc::now(),
            false,
            true,
            None,
            None,
            None,
        );
        assert_eq!(trigger.command_text(), "确认写入 act_1 deadbeef");
        assert!(parse_approval(trigger.command_text()).is_some());
        assert!(parse_approval(&trigger.text).is_some());
        assert!(parse_approval("@PC-Mate 确认写入 act_1").is_none());
    }

    #[test]
    fn a_case_number_in_the_issue_body_does_not_outrank_the_command() {
        let temp = tempfile::tempdir().unwrap();
        let app = App::new(settings_in(&temp)).unwrap();
        let now = Utc::now();
        let decoy = crate::case::Case::new("oceanbase/powercontext#2", now);
        let desired = crate::case::Case::new("oceanbase/powercontext#1", now);
        app.store().save_case(&decoy).unwrap();
        app.store().save_case(&desired).unwrap();
        let trigger = Trigger::github(
            "oceanbase/powercontext",
            1,
            "Fix startup",
            &format!("body mentions {}", decoy.id),
            "alice",
            now,
            None,
            "2026-11-30T00:00:00Z",
            Some(21),
            Some(format!("{} is still broken", desired.id)),
        );

        let found = app.lookup_case(&trigger).unwrap().expect("case");
        assert_eq!(found.id, desired.id);
    }

    #[tokio::test]
    async fn an_answered_question_leaves_a_resolvable_case() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.triage.mode = TriageMode::Auto;
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: Arc::new(AtomicUsize::new(0)),
                answer: r#"{"category":"question","decision":"answer","confidence":0.9,"reply":"Run make install."}"#
                    .to_string(),
            }),
        )
        .unwrap();
        let trigger = Trigger::github(
            "oceanbase/powercontext",
            1,
            "How do I start?",
            "body",
            "alice",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            Some(22),
            Some("How do I start?".to_string()),
        );

        assert!(app.process_trigger_result(trigger.clone()).await.unwrap());
        let case = app
            .store()
            .load_case(&case_key(&trigger.channel))
            .unwrap()
            .expect("the answered question must leave a case");
        assert_eq!(case.state, crate::case::CaseState::WaitingReporter);
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn redelivery_after_a_failed_confirmation_reply_preserves_the_committed_result() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.triage.mode = TriageMode::Reply;
        settings.feishu.enabled = true;
        settings.feishu.maintainers = vec!["ou_alice".into()];
        settings.feishu.cli = "pc-mate-missing-test-cli".into();
        let now = Utc::now();
        let mut case = Case::new("feishu:oc_dm", now);
        case.transition(crate::case::CaseState::Investigating, None, now)
            .unwrap();
        let text = format!(
            "confirm-resolved caseVersion={} version=1 env=linux result=works evidence=log",
            case.version
        );
        let trigger = Trigger::feishu(
            "oc_dm", "om_1", "ou_alice", &text, now, true, true, None, None, None,
        );
        let mut app = App::new(settings.clone()).unwrap();
        app.store.save_case(&case).unwrap();
        assert!(app.process_trigger_result(trigger.clone()).await.is_err());
        let reply = app.store.command_reply(&trigger.id).unwrap().unwrap();
        assert!(reply.contains("已解决"));
        drop(app);
        settings.feishu.cli = "/usr/bin/true".into();
        let mut restarted = App::new(settings).unwrap();
        assert!(restarted
            .process_trigger_result(trigger.clone())
            .await
            .unwrap());
        assert_eq!(
            restarted.store.command_reply(&trigger.id).unwrap(),
            Some(reply)
        );
        assert_eq!(
            restarted
                .store
                .load_case(&case.key)
                .unwrap()
                .unwrap()
                .confirmations
                .len(),
            1
        );
    }

    #[tokio::test]
    async fn a_failed_feishu_reply_marks_the_event_failed() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.cli = "pc-mate-no-such-cli".to_string();
        settings.triage.mode = TriageMode::Reply;
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: Arc::new(AtomicUsize::new(0)),
                answer: r#"{"category":"question","decision":"answer","confidence":0.9,"reply":"Run make install."}"#
                    .to_string(),
            }),
        )
        .unwrap();
        let trigger = Trigger::feishu(
            "oc_team",
            "om_1",
            "ou_alice",
            "How do I start?",
            Utc::now(),
            true,
            true,
            None,
            None,
            None,
        );

        assert!(app.process_trigger_result(trigger.clone()).await.is_err());
        let status = app.store().status(&trigger.id).unwrap().map(|(s, _)| s);
        assert_eq!(status, Some(EventStatus::Failed));
    }

    #[tokio::test]
    async fn a_failed_reply_does_not_reopen_a_resolved_case() {
        // The insufficient-evidence path moves the case before it sends the reply. If the send
        // fails, the old code still persisted that move, so a resolved problem silently became
        // waiting_reporter again. A failed run must leave the stored case alone.
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.cli = "pc-mate-no-such-cli".to_string();
        settings.triage.mode = TriageMode::Reply;
        let now = Utc::now();
        let mut case = crate::case::Case::new("feishu:oc_dm", now);
        case.transition(crate::case::CaseState::Investigating, None, now)
            .unwrap();
        case.resolve(
            crate::case::Confirmation {
                confirmer: "ou_alice".into(),
                confirmed_at: now,
                verification: "1.6.0".into(),
                statement: "修好了".into(),
                evidence: "om_1".into(),
                case_version: case.version,
            },
            now,
        )
        .unwrap();
        let resolved = case.clone();
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: Arc::new(AtomicUsize::new(0)),
                answer: r#"{"category":"bug_report","decision":"answer","confidence":0.0,"reply":"需要更多信息"}"#
                    .to_string(),
            }),
        )
        .unwrap();
        app.store().save_case(&resolved).unwrap();
        let trigger = Trigger::feishu(
            "oc_dm",
            "om_2",
            "ou_alice",
            "still broken",
            now,
            true,
            true,
            None,
            None,
            None,
        );

        assert!(app.process_trigger_result(trigger.clone()).await.is_err());
        let stored = app
            .store()
            .load_case(&case_key(&trigger.channel))
            .unwrap()
            .expect("the resolved case");
        assert_eq!(stored.state, crate::case::CaseState::Resolved);
        assert_eq!(stored.version, resolved.version, "no version bump");
    }

    #[tokio::test]
    async fn a_runner_error_in_the_proposal_fails_the_event_without_a_reply() {
        // A read-only violation is a controller error, not a model verdict. It must not become a
        // public "analysis failed" comment, and the event must not be recorded as handled.
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.triage.mode = TriageMode::Auto;
        let mut app = App::with_runner(
            settings,
            Arc::new(FailingProposalRunner {
                calls: Arc::new(AtomicUsize::new(0)),
                answer: r#"{"category":"bug_report","decision":"implement","confidence":0.9,"reply":"working on it","plan":"edit src/lib.rs","evidence":{"version":"1.6.0","reproduction":"upgrade","expectedActual":"expected start","logs":"log#L1"}}"#
                    .to_string(),
            }),
        )
        .unwrap();
        let trigger = Trigger::github(
            "oceanbase/powercontext",
            1,
            "Fix startup",
            "body",
            "alice",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            Some(5),
            Some("it crashes".to_string()),
        );

        assert!(app.process_trigger_result(trigger.clone()).await.is_err());
        let status = app.store().status(&trigger.id).unwrap().map(|(s, _)| s);
        assert_eq!(status, Some(EventStatus::Failed));
        assert!(
            app.store().open_actions().unwrap().is_empty(),
            "a failed proposal must not queue or publish a comment"
        );
        assert!(
            app.store()
                .load_case(&case_key(&trigger.channel))
                .unwrap()
                .is_none(),
            "a failed proposal must not advance the case"
        );
    }

    #[tokio::test]
    async fn a_terminal_cancellation_stores_its_reply_once() {
        // The cancellation and the explanation are one transaction. A redelivered approval is
        // answered from the stored reply instead of trying to cancel a second time.
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.triage.mode = TriageMode::Reply;
        settings.github.maintainers = vec!["alice".to_string()];
        let app = App::new(settings).unwrap();
        let now = Utc::now();
        let case = crate::case::Case::new("oceanbase/powercontext#1", now);
        app.store().save_case(&case).unwrap();
        let action = PendingAction::new(
            "act_1",
            &case.id,
            case.version,
            ActionTarget::GithubIssue {
                repository: "oceanbase/powercontext".to_string(),
                title: "Fix startup".to_string(),
            },
            "body",
            now,
        );
        app.store().save_action(&action).unwrap();
        // Resolve after proposing, so the approval arrives at a terminal case.
        let mut case = case;
        case.transition(crate::case::CaseState::Investigating, None, now)
            .unwrap();
        case.resolve(
            crate::case::Confirmation {
                confirmer: "alice".into(),
                confirmed_at: now,
                verification: "1.6.0".into(),
                statement: "修好了".into(),
                evidence: "om_1".into(),
                case_version: case.version,
            },
            now,
        )
        .unwrap();
        app.store().save_case(&case).unwrap();
        let trigger = Trigger::github(
            "oceanbase/powercontext",
            1,
            "Fix startup",
            "body",
            "alice",
            now,
            None,
            "2026-11-30T00:00:00Z",
            Some(6),
            Some(format!("确认写入 {} {}", action.id, action.token())),
        );

        assert!(app.handle_command(&trigger).await.unwrap());
        let reply = app.store().command_reply(&trigger.id).unwrap();
        assert!(
            reply.as_deref().is_some_and(|body| body.contains("已撤回")),
            "the cancellation reply is stored with the action"
        );
        assert_eq!(
            app.store().load_action(&action.id).unwrap().unwrap().status,
            ActionStatus::Cancelled
        );
        assert!(app.handle_command(&trigger).await.unwrap());
        let cancellations = app
            .store()
            .audit_for(&trigger.id)
            .unwrap()
            .into_iter()
            .filter(|entry| entry.event == "action.cancelled")
            .count();
        assert_eq!(cancellations, 1, "a redelivery must not cancel twice");
    }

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

    #[test]
    fn an_unchanged_recovery_snapshot_is_logged_once() {
        use crate::outbox::{ActionTarget, PendingAction};
        let temp = tempfile::tempdir().unwrap();
        let settings = Settings {
            state_dir: temp.path().join("state"),
            checkout: temp.path().to_path_buf(),
            ..Settings::default()
        };
        let mut app = App::new(settings).unwrap();
        let log = app.state().root().join("logs").join("main.log");

        // Nothing outstanding: nothing to report, and nothing written.
        app.report_recovery().unwrap();
        assert!(!log.exists());

        let action = PendingAction::new(
            "act_1",
            "CASE-1",
            1,
            ActionTarget::GithubIssue {
                repository: "oceanbase/powercontext".to_string(),
                title: "Fix startup".to_string(),
            },
            "body",
            Utc::now(),
        );
        app.store().save_action(&action).unwrap();
        app.report_recovery().unwrap();
        let first = std::fs::read_to_string(&log).unwrap();
        assert_eq!(first.lines().count(), 1);
        assert!(first.contains("act_1 (pending)"));

        // A poll that changes nothing must not repeat the line.
        app.report_recovery().unwrap();
        app.report_recovery().unwrap();
        assert_eq!(std::fs::read_to_string(&log).unwrap(), first);

        // A change is worth a new line.
        let mut approved = action.clone();
        approved
            .approve("alice", &action.token(), 1, Utc::now())
            .unwrap();
        app.store().save_action(&approved).unwrap();
        app.report_recovery().unwrap();
        let after = std::fs::read_to_string(&log).unwrap();
        assert_eq!(after.lines().count(), 2);
        assert!(after.contains("act_1 (approved)"));
    }

    #[test]
    fn only_an_actor_on_the_channels_maintainer_list_may_act() {
        use chrono::Utc;

        let temp = tempfile::tempdir().unwrap();
        let settings = Settings {
            state_dir: temp.path().join("state"),
            checkout: temp.path().to_path_buf(),
            github: crate::config::GithubConfig {
                maintainers: vec!["alice".to_string()],
                ..crate::config::GithubConfig::default()
            },
            feishu: crate::config::FeishuConfig {
                maintainers: vec!["ou_alice".to_string()],
                ..crate::config::FeishuConfig::default()
            },
            ..Settings::default()
        };
        let app = App::new(settings).unwrap();

        let github = Trigger::github(
            "oceanbase/powercontext",
            1,
            "title",
            "body",
            "Alice",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            None,
            None,
        );
        assert!(app.is_maintainer(&github));

        let mut outsider = github.clone();
        outsider.actor = "bob".to_string();
        assert!(!app.is_maintainer(&outsider));

        let feishu = Trigger::feishu(
            "oc_chat",
            "om_1",
            "ou_alice",
            "hello",
            Utc::now(),
            false,
            false,
            None,
            None,
            None,
        );
        assert!(app.is_maintainer(&feishu));

        // A Feishu open_id is not a GitHub login, and the lists are not interchangeable.
        let mut cross_channel = github.clone();
        cross_channel.actor = "ou_alice".to_string();
        assert!(!app.is_maintainer(&cross_channel));
    }
}
