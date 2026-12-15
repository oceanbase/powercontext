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
use sha2::{Digest, Sha256};

use crate::agent_cli::{self, AgentRun};
use crate::approvals::{parse_approval, ActionTarget, ApprovalInput};
use crate::case::{
    case_key, mentioned_case, parse_confirmation, Case, Confirmation, ConfirmationAttempt,
};
use crate::casework::Workflow;
use crate::channels::github::WriteOutcome;
use crate::channels::{FeishuEventStream, FeishuSource, GithubSource};
use crate::config::Settings;
use crate::domain::{InboundEvent, IntentMode, Source};
use crate::feishu_topics::TopicStore;
use crate::kernel::contracts::DeliveryMessage;
use crate::keynotes::KeynotesManager;
use crate::runtime_state::StateStore;
use crate::store::{AuditEntry, IssueReservation, Reserve, Store};
use crate::supervisor::Supervisor;

/// How many times a queued reply is tried before it is dropped.
const MAX_DELIVERY_ATTEMPTS: u32 = 5;

/// What a delivery attempt actually did.
///
/// A reply that the installation is not allowed to send is settled, not delivered: retrying it
/// would never reach the conversation, and calling it a delivery would misreport the state of
/// the work item to whoever reads the log.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ReplyOutcome {
    /// The reply reached its conversation.
    Delivered,
    /// The reply was not allowed to be sent, and will not be tried again.
    Withheld,
}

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
    supervisor: Arc<Supervisor>,
    github: Option<GithubSource>,
    feishu_source: Option<FeishuSource>,
    topics: TopicStore,
    /// The last recovery line written to the main log, so an unchanged snapshot is not repeated.
    recovery_signature: Option<String>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct GithubState {
    initialized: bool,
    #[serde(default)]
    repository: String,
    #[serde(default)]
    cursors: std::collections::BTreeMap<u64, crate::channels::github::CommentCursor>,
    own_login: String,
    last_poll: Option<DateTime<Utc>>,
    #[serde(default)]
    tracking_since: Option<DateTime<Utc>>,
}

/// Resolve on Ctrl-C or, on Unix, SIGTERM. A container or service manager stops the daemon with
/// SIGTERM, and that must run the same orderly shutdown as an interrupt.
#[cfg(unix)]
async fn shutdown_requested(terminate: &mut Option<tokio::signal::unix::Signal>) {
    let terminate_signal = terminate.as_mut().expect("registered SIGTERM handler");
    tokio::select! {
        _ = tokio::signal::ctrl_c() => {}
        _ = terminate_signal.recv() => {}
    }
}

#[cfg(not(unix))]
async fn shutdown_requested(_: &mut Option<()>) {
    let _ = tokio::signal::ctrl_c().await;
}

impl App {
    pub fn new(settings: Settings) -> Result<Self> {
        let runner = agent_cli::from_settings(&settings);
        Self::build(settings, runner)
    }

    #[cfg(test)]
    pub fn with_runner(
        settings: Settings,
        runner: Arc<dyn crate::agent_cli::AgentRunner>,
    ) -> Result<Self> {
        Self::build(settings, runner)
    }

    fn build(settings: Settings, runner: Arc<dyn crate::agent_cli::AgentRunner>) -> Result<Self> {
        let settings = Arc::new(settings);
        let state = Arc::new(StateStore::open(settings.state_path())?);
        let store = Arc::new(Store::open(&settings.state_path().join("state.db"))?);
        let keynotes = Arc::new(KeynotesManager::from_settings(&settings));
        let workflow = Workflow::new(settings.clone(), state.clone(), store.clone());
        // The supervisor is the pipeline: it takes the messages in, decides what they mean and
        // runs the work. The workflow keeps the duties the supervisor does not have, which are
        // the approval notices for public writes.
        let supervisor = Arc::new(Supervisor::new(
            settings.clone(),
            state.clone(),
            store.clone(),
            keynotes.clone(),
            runner,
        ));
        let github = settings
            .github
            .enabled
            .then(|| GithubSource::from_settings(&settings));
        let feishu_source = settings
            .feishu
            .enabled
            .then(|| FeishuSource::from_settings(&settings));
        let topics = TopicStore::new(state.root());
        Ok(Self {
            settings,
            state,
            store,
            keynotes,
            workflow,
            supervisor,
            github,
            feishu_source,
            topics,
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
        if let Err(error) = self.supervisor.recover_after_restart().await {
            self.state
                .append_main_log(&format!("startup recovery failed: {error:#}"))?;
        }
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
        // The supervisor's round runs after the ingress, so a message that arrived in this pass is
        // assessed as soon as its batch window is over.
        if let Err(error) = self.supervisor_tick().await {
            self.state
                .append_main_log(&format!("supervisor round failed: {error:#}"))?;
            summary.errors += 1;
        }
        if let Err(error) = self.prune_keynotes().await {
            summary.errors += 1;
            self.state
                .append_main_log(&format!("keynotes prune failed: {error:#}"))?;
        }
        Ok(summary)
    }

    /// One round of the supervisor's loop, and the delivery of what it answered.
    ///
    /// A round assesses the batches whose quiet period is over, runs the delegations that wait,
    /// starts the re-checks that are due, and sends the responses that were queued.
    async fn supervisor_tick(&mut self) -> Result<()> {
        let summary = self.supervisor.tick().await?;
        if summary.assessed > 0
            || summary.ran > 0
            || summary.followed_up > 0
            || summary.reviewed > 0
        {
            self.state.append_main_log(&format!(
                "supervisor: assessed={} ran={} followed_up={} reviewed={}",
                summary.assessed, summary.ran, summary.followed_up, summary.reviewed
            ))?;
        }
        self.deliver_pending().await?;
        self.workflow.retry_approval_notices().await?;
        self.workflow.deliver_issue_results().await?;
        Ok(())
    }

    /// Send the responses the supervisor queued.
    ///
    /// A reply that fails stays queued, so the next round tries again: a delivery that did not
    /// happen is not a reply that happened.
    async fn deliver_pending(&mut self) -> Result<usize> {
        let messages = self.supervisor.pending_replies();
        let mut delivered = 0;
        for message in messages {
            match self.deliver(&message).await {
                Ok(ReplyOutcome::Delivered) => {
                    self.supervisor.mark_sent(&message.id)?;
                    // Topic history is a derived cache. A failure to update it must not make an
                    // already delivered reply pending again or prevent other replies from sending.
                    if self
                        .topics
                        .record_reply(&message.channel, &message.id, &message.text)
                        .is_err()
                    {
                        let _ = self
                            .state
                            .append_main_log("could not record delivered topic reply");
                    }
                    delivered += 1;
                    self.state.append_main_log(&format!(
                        "reply {} delivered to {}{}",
                        message.id,
                        message.channel.source.as_str(),
                        message
                            .work_item_id
                            .as_ref()
                            .map(|id| format!(" for work_item {id}"))
                            .unwrap_or_default()
                    ))?;
                }
                Ok(ReplyOutcome::Withheld) => {
                    // The reply is settled either way: this installation is not allowed to write
                    // there, so a retry would never deliver it. It is not a delivery, and the log
                    // must not claim one.
                    self.supervisor.mark_sent(&message.id)?;
                    self.state.append_main_log(&format!(
                        "reply {} withheld for {}{}",
                        message.id,
                        message.channel.source.as_str(),
                        message
                            .work_item_id
                            .as_ref()
                            .map(|id| format!(" for work_item {id}"))
                            .unwrap_or_default()
                    ))?;
                }
                Err(error) => {
                    let attempts = self.supervisor.record_delivery_failure(&message.id)?;
                    if attempts >= MAX_DELIVERY_ATTEMPTS {
                        // A rejected recipient or an empty address will not improve by retrying.
                        // Stop the loop and keep the failure in the log.
                        self.supervisor.drop_reply(&message.id)?;
                        self.state.append_main_log(&format!(
                            "reply {} dropped after {attempts} failed deliveries: {error:#}",
                            message.id
                        ))?;
                    } else {
                        self.state.append_main_log(&format!(
                            "reply {} could not be delivered (attempt {attempts}): {error:#}",
                            message.id
                        ))?;
                    }
                }
            }
        }
        Ok(delivered)
    }

    /// Deliver one queued message to the conversation it belongs to.
    async fn deliver(&self, message: &DeliveryMessage) -> Result<ReplyOutcome> {
        match message.channel.source {
            Source::Github => self.queue_github_comment(message).await,
            Source::Feishu => {
                let trigger = self.trigger_of(message);
                FeishuSource::from_settings(&self.settings)
                    .reply(&trigger, &message.text)
                    .await?;
                Ok(ReplyOutcome::Delivered)
            }
        }
    }

    /// The message a queued reply answers.
    ///
    /// Find the sender of the message named by the queued reply's channel.
    fn trigger_of(&self, message: &DeliveryMessage) -> InboundEvent {
        // The queued channel identifies the actual message being answered. It can belong to a
        // later participant rather than the work item's original requester.
        if let Some(trigger) = message
            .channel
            .message_id
            .as_deref()
            .and_then(|id| {
                self.supervisor
                    .inbound(&format!("feishu:{id}"))
                    .ok()
                    .flatten()
            })
            .filter(|trigger| trigger.human && trigger.channel.chat_id == message.channel.chat_id)
        {
            return trigger;
        }
        if let Some(work_item) = message
            .work_item_id
            .as_deref()
            .and_then(|id| self.supervisor.work_item(id))
            .filter(|work_item| {
                work_item.trigger.channel.message_id == message.channel.message_id
                    && work_item.trigger.channel.chat_id == message.channel.chat_id
            })
        {
            return work_item.trigger;
        }
        let channel = message.channel.clone();
        InboundEvent::feishu(
            channel.chat_id.as_deref().unwrap_or_default(),
            channel.message_id.as_deref().unwrap_or_default(),
            "",
            "",
            Utc::now(),
            channel.direct,
            false,
            None,
            None,
            None,
        )
    }

    /// Queue a GitHub comment as an action that waits for approval.
    ///
    /// A public write is a write: it waits for the approval the installation asks for, exactly as
    /// a comment from the older pipeline did.
    async fn queue_github_comment(&self, message: &DeliveryMessage) -> Result<ReplyOutcome> {
        if !matches!(
            self.settings.github.write_mode,
            crate::config::GithubWriteMode::Approved
        ) {
            self.state.append_main_log(&format!(
                "GitHub reply withheld for {}: github.writeMode is off",
                message.id
            ))?;
            return Ok(ReplyOutcome::Withheld);
        }
        let (Some(repository), Some(number)) = (
            message.channel.repository.as_deref(),
            message.channel.number,
        ) else {
            self.state.append_main_log(&format!(
                "GitHub reply withheld for {}: no repository or issue number",
                message.id
            ))?;
            return Ok(ReplyOutcome::Withheld);
        };
        let now = Utc::now();
        let key = case_key(&message.channel);
        let case = match self.store.load_case(&key)? {
            Some(case) => case,
            None => crate::case::Case::new(&key, now),
        };
        let id = format!(
            "act-comment-{}",
            crate::domain::short_hash(&format!("{}:{}", case.id, message.id))
        );
        let action = crate::approvals::PendingAction::new(
            id,
            &case.id,
            case.version,
            crate::approvals::ActionTarget::GithubComment {
                repository: repository.to_string(),
                number,
            },
            crate::casework::bounded_action_text(&message.text),
            now,
        );
        if let Some(existing) = self.store.load_action(&action.id)? {
            if existing.content_hash == action.content_hash
                && existing.case_version == action.case_version
            {
                return Ok(ReplyOutcome::Delivered);
            }
        }
        self.store.commit_case_and_action(&case, Some(&action))?;
        self.workflow.notify_approval(&action).await;
        Ok(ReplyOutcome::Delivered)
    }

    pub async fn run_forever(&mut self) -> Result<()> {
        if self.github.is_none() && self.feishu_source.is_none() {
            return Err(anyhow!(
                "no sources enabled; enable github or feishu in settings"
            ));
        }
        let _lock = self.state.lock()?;
        if let Err(error) = self.supervisor.recover_after_restart().await {
            self.state
                .append_main_log(&format!("startup recovery failed: {error:#}"))?;
        }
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
        // A round now runs in the background; this clock is what makes a reply queued by an
        // assessment go out without waiting for the rest of the batch.
        let mut next_delivery = tokio::time::Instant::now();
        // The supervisor's round runs on its own clock. The clock is shorter than the quiet
        // period, so a burst is assessed as soon as its period is over instead of waiting for
        // the next round of a clock as long as the period itself.
        let supervisor_interval =
            Duration::from_secs(self.settings.supervisor.batch_window_seconds.clamp(5, 3600) / 3);
        let mut next_supervisor = tokio::time::Instant::now();
        #[cfg(unix)]
        let mut terminate = Some(tokio::signal::unix::signal(
            tokio::signal::unix::SignalKind::terminate(),
        )?);
        #[cfg(not(unix))]
        let mut terminate = None;
        let result = async {
            loop {
                let now = tokio::time::Instant::now();
                if now >= next_delivery {
                    if let Err(error) = self.deliver_pending().await {
                        self.state
                            .append_main_log(&format!("reply delivery failed: {error:#}"))?;
                    }
                    next_delivery = tokio::time::Instant::now() + Duration::from_secs(1);
                }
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
                    if let Err(error) = self.workflow.deliver_issue_results().await {
                        self.state.append_main_log(&format!("reply delivery failed: {error:#}"))?;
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
                if now >= next_supervisor {
                    // Never await a round here: triage and implementation take minutes, and the
                    // Feishu stream, deterministic commands and shutdown must stay responsive.
                    self.supervisor.start_round();
                    next_supervisor = tokio::time::Instant::now() + supervisor_interval;
                }
                let mut sleep_until = last_prune + Duration::from_secs(6 * 3600);
                if self.github.is_some() {
                    sleep_until = sleep_until.min(next_github);
                }
                if self.feishu_source.is_some() && feishu_stream.is_none() {
                    sleep_until = sleep_until.min(next_feishu_retry);
                }
                sleep_until = sleep_until.min(next_supervisor);
                sleep_until = sleep_until.min(next_delivery);
                let mut feishu_ended = false;
                if let Some(stream) = feishu_stream.as_mut() {
                    tokio::select! {
                        _ = shutdown_requested(&mut terminate) => break,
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
                        _ = shutdown_requested(&mut terminate) => break,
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
        if result.is_ok() {
            self.state
                .append_main_log("stopped: shutdown signal received")?;
        }
        result
    }

    /// Run the agent read-only in the shared checkout.
    ///
    /// The write path is [`App::run_agent_in_worktree`]: no agent writes to the shared checkout.
    pub async fn run_agent(&self, prompt: &str) -> Result<String> {
        let runner = agent_cli::from_settings(&self.settings);
        let result = runner
            .run(
                AgentRun {
                    prompt: prompt.to_string(),
                    cwd: self.settings.checkout.clone(),
                    images: Vec::new(),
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
        let case_id = format!("manual-{}", crate::domain::short_hash(prompt));
        let mut record = crate::worktree::prepare(
            &self.settings.checkout,
            &self.settings.state_path(),
            &case_id,
            "manual run",
            &self.settings.operator.branch_prefix,
            self.settings.git.base_branch.as_deref(),
            &self.settings.git.remote,
        )
        .await?;
        let runner = agent_cli::from_settings(&self.settings);
        let result = runner
            .run(
                AgentRun {
                    prompt: prompt.to_string(),
                    cwd: record.directory.clone(),
                    images: Vec::new(),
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
            &self.settings.checkout,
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

    /// Run the four-way intent analysis on one message, without the rest of the loop.
    ///
    /// This is the dry run a person asks for: what would pc-mate make of this message? It opens
    /// no work_item, changes no code and answers nobody.
    pub async fn execute_triage(
        &mut self,
        trigger: InboundEvent,
    ) -> Result<crate::supervisor::IntentOutcome> {
        let _lock = self.state.lock()?;
        let verdict = self.supervisor.triage_once(&trigger).await?;
        let record = crate::domain::IntentRecord {
            trigger_id: trigger.id.clone(),
            source: trigger.source,
            actor: trigger.actor.clone(),
            url: trigger.url.clone(),
            at: Utc::now(),
            verdict: verdict.clone(),
            mode: self.settings.triage.mode,
            replied: false,
            reply_id: None,
            work_item_id: None,
            implemented: false,
        };
        self.state.save_triage(&record)?;
        self.state.append_triage_log(
            &trigger.id,
            &format!(
                "category={} decision={} confidence={:.2} reason={}",
                verdict.category.as_str(),
                verdict.decision.as_str(),
                verdict.confidence,
                verdict.reason
            ),
        )?;
        Ok(crate::supervisor::IntentOutcome { triage: record })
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
        // The poll carries every open issue's cursor (or the committed value on a `304`), so
        // replacing the map is also how a closed issue leaves it.
        state.cursors = poll.cursors;
        if blocked_issues.is_empty() {
            state.last_poll = Some(started);
        }
        self.state.save_meta("github", &state)?;
        Ok(summary)
    }

    pub async fn process_trigger(&mut self, trigger: InboundEvent) -> bool {
        self.process_trigger_result(trigger).await.unwrap_or(false)
    }

    /// Handle one message. `Ok(true)` means work was done, `Ok(false)` that the event was skipped.
    async fn process_trigger_result(&mut self, mut trigger: InboundEvent) -> Result<bool> {
        let topic_followup = trigger
            .meta
            .get("topic_followup")
            .and_then(serde_json::Value::as_bool)
            .unwrap_or(false);
        // Do not even reserve unrelated group messages: the topic must first be addressed to the bot.
        if topic_followup && !self.topics.is_active(&trigger.channel)? {
            // A topic may already have been addressed before topic tracking was enabled. Its
            // original root message is durable, so it can be activated without reading unrelated
            // conversations from Feishu.
            let original = match trigger.channel.thread_id.as_deref() {
                Some(root) => self.supervisor.inbound(&format!("feishu:{root}"))?,
                None => None,
            };
            match original {
                Some(mut original)
                    if original.addressed
                        && original.channel.chat_id == trigger.channel.chat_id
                        && original.at >= Utc::now() - chrono::Duration::days(30) =>
                {
                    original.channel.topic_id = trigger.channel.topic_id.clone();
                    self.topics.record_inbound(&original)?;
                }
                _ => return Ok(false),
            }
        }
        // Taking a message in is `Store::reserve` alone. The readable triage mirror is written by a delivery
        // that may then have failed, so treating the mirror as "already handled" would strand a
        // failed reply forever: the reservation, not the file, decides whether work happens.
        let key = trigger.id.clone();
        if self.claim(&trigger)?.is_none() {
            return Ok(false);
        }
        if trigger.source == Source::Feishu && !trigger.channel.direct && trigger.addressed {
            if let (Some(source), Some(message_id)) = (
                self.feishu_source.clone(),
                trigger.channel.message_id.clone(),
            ) {
                let state = self.state.clone();
                tokio::spawn(async move {
                    if source.acknowledge_mention(&message_id).await.is_err() {
                        let _ = state.append_main_log("Feishu mention reaction failed");
                    }
                });
            }
        }
        // A confirmation or an approval is a deterministic command and is applied without a model.
        // A model deciding whether a problem is resolved is exactly what RFC 2919 excludes.
        match if topic_followup {
            Ok(false)
        } else {
            self.handle_command(&trigger).await
        } {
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
        if !trigger.addressed && !topic_followup {
            self.state
                .append_main_log(&format!("ignored unaddressed message: {}", trigger.id))?;
            self.store
                .skip(&key, trigger.source.as_str(), &trigger.id, "unaddressed")?;
            self.state.mark_seen(&trigger.id)?;
            return Ok(false);
        }
        // The switch has to stop the work, not just the wish to do it. Reads on `enabled` were
        // missing entirely, so `enabled: false` still ran the model and its responses. The event is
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
        match self.topics.record_inbound(&trigger) {
            Ok(Some(context)) => trigger.meta["topic_context"] = serde_json::Value::String(context),
            Ok(None) => {}
            Err(error) => {
                self.store.fail(&key, &format!("{error:#}"))?;
                return Err(error);
            }
        }
        // The message is the supervisor's business now. It takes the message in, applies the
        // authority, and works on it in its own time: the reply comes later, from the work_item the
        // assessment opened. The event is complete once the message is stored, because the work
        // it started is tracked by the work_item, not by the event.
        let trigger_id = trigger.id.clone();
        let actor = trigger.actor.clone();
        let source = trigger.source;
        match self.supervisor.receive(trigger) {
            Ok(crate::kernel::ingress::ReceiveResult::Stored) => {
                self.store.complete(&key)?;
                self.state.mark_seen(&trigger_id)?;
                let _ = self.store.record_audit(&AuditEntry {
                    at: Utc::now(),
                    event: "supervisor.ingress".to_string(),
                    trigger_id: Some(trigger_id.clone()),
                    actor: Some(actor.clone()),
                    outcome: "taken".to_string(),
                    detail: None,
                });
                Ok(true)
            }
            Ok(crate::kernel::ingress::ReceiveResult::Duplicate) => {
                self.store.complete(&key)?;
                Ok(false)
            }
            Ok(crate::kernel::ingress::ReceiveResult::Filtered) => {
                self.store
                    .skip(&key, source.as_str(), &trigger_id, "source off")?;
                Ok(false)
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
    fn claim(&mut self, trigger: &InboundEvent) -> Result<Option<u32>> {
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

    // ---------------------------------------------------------------- deterministic commands

    /// Apply a typed command instead of asking a model what to do.
    ///
    /// Both commands are exact-match on purpose: a fuzzy reading of a resolution phrase would let
    /// chatter resolve a problem, and a fuzzy reading of an approval phrase would let a sentence
    /// approve a publication.
    ///
    /// The text is `InboundEvent::command_text` — the message the actor sent — because the assembled
    /// triage context puts an issue title and a `Latest comment by …` header in front of the comment,
    /// and a command that is only recognised at offset zero would never match there. A leading bot
    /// mention is dropped for the same reason.
    ///
    /// `observe` is enforced here and not only in `Workflow::process_with_case`: a resolution or an
    /// approval is a side effect too, and the mode is a property of the installation, not of the
    /// message that arrives. The command is logged instead of applied so the operator can see what
    /// was declined.
    async fn handle_command(&self, trigger: &InboundEvent) -> Result<bool> {
        let text = trigger.command_text();
        if trigger.source == Source::Feishu {
            if let Some(request) = crate::issue_request::parse(text) {
                self.request_issue(trigger, request).await?;
                return Ok(true);
            }
        }
        let command = match (parse_confirmation(text), parse_approval(text)) {
            (Some(attempt), _) => Command::Confirmation(attempt),
            (None, Some(approval)) => Command::Approval(approval),
            (None, None) => return Ok(false),
        };
        if matches!(self.settings.triage.mode, IntentMode::Observe) {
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

    /// Publish exactly the issue explicitly requested in an authorized group.
    async fn request_issue(
        &self,
        trigger: &InboundEvent,
        request: std::result::Result<crate::issue_request::IssueRequest, &'static str>,
    ) -> Result<()> {
        let english = crate::issue_request::uses_english(trigger.command_text());
        let permitted = self.settings.github.issue_auto_create
            && self.settings.triage.enabled
            && self.settings.triage.mode != IntentMode::Observe
            && matches!(
                self.settings.github.write_mode,
                crate::config::GithubWriteMode::Approved
            )
            && !trigger.channel.direct
            && trigger
                .meta
                .get("feishu_group")
                .and_then(serde_json::Value::as_bool)
                == Some(true)
            && trigger
                .channel
                .chat_id
                .as_deref()
                .is_some_and(|chat| self.settings.feishu.is_task_chat(chat))
            && crate::supervisor::authority::AuthorityGate::new(&self.settings)
                .allows_feishu_request(trigger);
        if !permitted {
            self.reply(
                trigger,
                if english {
                    "Automatic issue creation is not enabled for this group."
                } else {
                    "当前群未开放自动创建 Issue，或者自动创建功能尚未启用。"
                },
            )
            .await?;
            return Ok(());
        }
        let request = match request {
            Ok(request) => request,
            Err(help) => {
                self.reply(trigger, help).await?;
                return Ok(());
            }
        };
        let Some(github) = self.github.as_ref() else {
            self.reply(
                trigger,
                if english {
                    "GitHub is not enabled, so the issue cannot be created."
                } else {
                    "GitHub 未启用，无法创建 Issue。"
                },
            )
            .await?;
            return Ok(());
        };
        let repository = self.settings.github.repository.trim();
        let mut digest = Sha256::new();
        for part in [repository, request.title.as_str(), request.body.as_str()] {
            digest.update((part.len() as u64).to_be_bytes());
            digest.update(part.as_bytes());
        }
        let hash = hex::encode(digest.finalize());
        let (status, remote_id) = match self.store.reserve_issue(&hash, &trigger.id, Utc::now())? {
            IssueReservation::Started => {
                let (status, remote_id) = match github
                    .create_issue(repository, &request.title, &request.body)
                    .await
                {
                    WriteOutcome::Sent { remote_id } => ("sent", remote_id),
                    WriteOutcome::Failed { .. } => ("failed", None),
                    WriteOutcome::Unknown { .. } => ("unknown", None),
                };
                self.store
                    .finish_issue(&hash, status, remote_id.as_deref(), Utc::now())?;
                let _ = self.store.record_audit(&AuditEntry {
                    at: Utc::now(),
                    event: "issue.auto_create".into(),
                    trigger_id: Some(trigger.id.clone()),
                    actor: Some(trigger.actor.clone()),
                    outcome: status.into(),
                    detail: Some(format!("request={}", &hash[..12])),
                });
                (status.to_string(), remote_id)
            }
            IssueReservation::Existing { status, remote_id } => (status, remote_id),
        };
        let reply = match (status.as_str(), english) {
            ("sent", true) => format!(
                "Issue created: {}",
                remote_id.as_deref().unwrap_or("submitted to GitHub")
            ),
            ("sent", false) => format!(
                "Issue 已创建：{}",
                remote_id.as_deref().unwrap_or("已提交到 GitHub")
            ),
            ("failed", true) => {
                "Issue creation failed. Check the service, then send a new request.".into()
            }
            ("failed", false) => "Issue 创建失败。请检查服务状态后重新发送创建请求。".into(),
            (_, true) => {
                "The issue creation result is unknown. I will not retry; please check GitHub first."
                    .into()
            }
            (_, false) => {
                "Issue 的创建结果暂时无法确认，我不会重复提交；请先到 GitHub 检查。".into()
            }
        };
        self.reply(trigger, &reply).await?;
        Ok(())
    }

    /// Record a resolution. The only path that can set a case to `resolved` (RFC 2919 L216).
    async fn confirm(&self, trigger: &InboundEvent, attempt: ConfirmationAttempt) -> Result<()> {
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
    async fn approve(&self, trigger: &InboundEvent, approval: ApprovalInput) -> Result<()> {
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
        if matches!(
            &action.target,
            ActionTarget::GithubIssue {
                origin: Some(_),
                ..
            }
        ) && (trigger.source != Source::Feishu
            || trigger.channel.chat_id.as_deref() != self.settings.approval_chat())
        {
            self.reply(trigger, "请在配置的飞书审批会话中确认这项写入。")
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
        if let Err(error) = self.workflow.deliver_issue_results().await {
            self.state
                .append_main_log(&format!("reply delivery failed: {error:#}"))?;
        }
        Ok(())
    }

    async fn send_action(&self, action: &crate::approvals::PendingAction) -> WriteOutcome {
        let Some(github) = self.github.as_ref() else {
            return WriteOutcome::Failed {
                error: "github is not enabled".into(),
            };
        };
        match &action.target {
            ActionTarget::GithubIssue {
                repository, title, ..
            } => {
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
    fn lookup_case(&self, trigger: &InboundEvent) -> Result<Option<Case>> {
        // A case number routes the message. It must come from what the actor typed, not from the
        // assembled title/body context, or a number quoted in the issue body could outrank the
        // command in the comment.
        if let Some(id) = mentioned_case(trigger.command_text()) {
            return self.store.load_case_by_id(&id);
        }
        self.store.load_case(&case_key(&trigger.channel))
    }

    fn is_maintainer(&self, trigger: &InboundEvent) -> bool {
        let configured = match trigger.source {
            Source::Github => &self.settings.github.maintainers,
            Source::Feishu => &self.settings.feishu.maintainers,
        };
        configured
            .iter()
            .any(|actor| actor.eq_ignore_ascii_case(trigger.actor.trim()))
    }

    async fn reply(&self, trigger: &InboundEvent, text: &str) -> Result<()> {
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
        // The keynotes file is the offline fallback; an installation that keeps its memory in
        // PowerContext has nothing here to prune.
        if !self.settings.keynotes.enabled || self.settings.powercontext.enabled {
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
    use crate::agent_cli::{AgentResult, AgentRunner};
    use crate::approvals::{ActionStatus, PendingAction};
    use crate::store::EventStatus;

    /// A runner that answers without a model and counts how often it was asked.
    struct StubRunner {
        calls: Arc<AtomicUsize>,
        answer: String,
    }

    /// A model that fails every call, the way a missing binary does.
    struct FailingRunner {
        calls: Arc<AtomicUsize>,
    }

    struct TopicRunner {
        prompts: Arc<std::sync::Mutex<Vec<String>>>,
    }

    struct ReplyRoutingRunner;

    #[derive(Default)]
    struct ImageRunner {
        observed: std::sync::Mutex<Vec<(String, Vec<std::path::PathBuf>)>>,
    }

    #[async_trait::async_trait]
    impl AgentRunner for ImageRunner {
        fn name(&self) -> &'static str {
            "image-test"
        }
        async fn available(&self) -> bool {
            true
        }
        async fn run(
            &self,
            run: crate::agent_cli::AgentRun,
            _: &crate::config::AgentConfig,
        ) -> Result<AgentResult> {
            for path in &run.images {
                assert!(std::fs::read(path).unwrap().starts_with(b"\xff\xd8\xff"));
            }
            let answer = if run.prompt.contains("# Incoming feedback triage") {
                r#"{"category":"question","decision":"answer","confidence":0.9,"title":"Image","reply":"Checking"}"#
            } else {
                "The screenshot shows a dashboard."
            };
            self.observed.lock().unwrap().push((run.prompt, run.images));
            Ok(AgentResult {
                ok: true,
                exit_code: Some(0),
                final_text: answer.into(),
                ..AgentResult::default()
            })
        }
    }

    #[async_trait::async_trait]
    impl AgentRunner for ReplyRoutingRunner {
        fn name(&self) -> &'static str {
            "reply-routing-test"
        }
        async fn available(&self) -> bool {
            true
        }
        async fn run(
            &self,
            run: crate::agent_cli::AgentRun,
            _: &crate::config::AgentConfig,
        ) -> Result<AgentResult> {
            let answer = if run.prompt.starts_with("# Incoming feedback triage") {
                if run.prompt.contains("What about TLS?") {
                    r#"{"category":"bug_report","decision":"needs_info","confidence":0.5,"reply":"Please provide the version."}"#
                } else {
                    r#"{"category":"question","decision":"answer","confidence":0.9,"title":"Deploy","reply":"Checking"}"#
                }
            } else {
                "Read the deployment guide."
            };
            Ok(AgentResult {
                ok: true,
                exit_code: Some(0),
                final_text: answer.to_string(),
                ..AgentResult::default()
            })
        }
    }

    #[async_trait::async_trait]
    impl AgentRunner for TopicRunner {
        fn name(&self) -> &'static str {
            "topic-test"
        }
        async fn available(&self) -> bool {
            true
        }
        async fn run(
            &self,
            run: crate::agent_cli::AgentRun,
            _agent: &crate::config::AgentConfig,
        ) -> Result<AgentResult> {
            assert!(run.read_only);
            self.prompts.lock().unwrap().push(run.prompt.clone());
            let answer = if run.prompt.contains("# Incoming feedback triage") {
                r#"{"category":"question","decision":"answer","confidence":0.9,"title":"Explain TLS","reply":"Checking"}"#
            } else {
                "You can enable TLS 🙂"
            };
            Ok(AgentResult {
                ok: true,
                exit_code: Some(0),
                final_text: answer.to_string(),
                ..AgentResult::default()
            })
        }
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
            _run: crate::agent_cli::AgentRun,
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
    impl AgentRunner for FailingRunner {
        fn name(&self) -> &'static str {
            "failing"
        }

        async fn available(&self) -> bool {
            true
        }

        async fn run(
            &self,
            _run: crate::agent_cli::AgentRun,
            _agent: &crate::config::AgentConfig,
        ) -> Result<AgentResult> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Err(anyhow::anyhow!("agent binary not found"))
        }
    }

    fn settings_in(temp: &tempfile::TempDir) -> Settings {
        Settings {
            state_dir: temp.path().join("state"),
            checkout: temp.path().to_path_buf(),
            ..Settings::default()
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn direct_issue_requests_are_scoped_and_duplicate_messages_reuse_the_result() {
        use std::io::{BufRead, BufReader, Read, Write};
        use std::net::TcpListener;
        use std::os::unix::fs::PermissionsExt;

        let temp = tempfile::tempdir().unwrap();
        let cli = temp.path().join("fake-lark");
        std::fs::write(
            &cli,
            r##"#!/bin/sh
dir=$(/usr/bin/dirname "$0")
message=$(/usr/bin/basename "$(/usr/bin/dirname "$3")")
case "$3" in
  */reply) /bin/cat > "$dir/reply-$message.json" ;;
  *) /bin/cat > /dev/null ;;
esac
printf '%s' '{"code":0}'
"##,
        )
        .unwrap();
        std::fs::set_permissions(&cli, std::fs::Permissions::from_mode(0o700)).unwrap();

        // Use the repository's loopback-only test key, never a production credential.
        let fixture = include_str!("../../tests/fixtures/loopback_test_ca.pem");
        let (_, key) = fixture
            .split_once("-----BEGIN RSA PRIVATE KEY-----")
            .unwrap();
        let key_path = temp.path().join("test-key.pem");
        std::fs::write(&key_path, format!("-----BEGIN RSA PRIVATE KEY-----{key}")).unwrap();

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let api_base = format!("http://{}", listener.local_addr().unwrap());
        let (sent, received) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let mut paths = Vec::new();
            for index in 0..2 {
                let (mut socket, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(socket.try_clone().unwrap());
                let mut first = String::new();
                reader.read_line(&mut first).unwrap();
                let mut length = 0;
                loop {
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    if line == "\r\n" || line.is_empty() {
                        break;
                    }
                    if let Some((name, value)) = line.split_once(':') {
                        if name.eq_ignore_ascii_case("content-length") {
                            length = value.trim().parse::<usize>().unwrap();
                        }
                    }
                }
                let mut body = vec![0; length];
                reader.read_exact(&mut body).unwrap();
                paths.push((first, body));
                let response = if index == 0 {
                    serde_json::json!({
                        "token": "test-installation-token",
                        "expires_at": (Utc::now() + chrono::Duration::minutes(30)).to_rfc3339(),
                        "permissions": {"issues":"write", "metadata":"read"},
                        "repositories": [{"full_name":"example/project"}]
                    })
                } else {
                    serde_json::json!({"html_url":"https://example.test/project/issues/1"})
                }
                .to_string();
                write!(
                    socket,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    response.len(),
                    response
                )
                .unwrap();
            }
            sent.send(paths).unwrap();
        });

        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.cli = cli.to_string_lossy().into_owned();
        settings.feishu.all_group_members = true;
        settings.feishu.bot_id = "ou_bot".into();
        settings.feishu.task_chats = vec!["oc_selected".into()];
        settings.triage.mode = IntentMode::Response;
        settings.github.enabled = true;
        settings.github.repository = "example/project".into();
        settings.github.api_base = api_base;
        settings.github.app_id = 1;
        settings.github.installation_id = 1;
        settings.github.private_key_path = key_path;
        settings.github.write_mode = crate::config::GithubWriteMode::Approved;
        settings.github.issue_auto_create = true;
        let config = settings.feishu.clone();
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: Arc::new(AtomicUsize::new(0)),
                answer: String::new(),
            }),
        )
        .unwrap();
        let mut event = serde_json::json!({
            "chat_id":"oc_other", "chat_type":"group", "message_id":"om_denied",
            "sender_id":"ou_member", "sender_type":"user", "message_type":"text",
            "content":"@pc-mate 创建 issue\n标题：登录失败\n内容：登录后报错。",
            "mentions":[{"id":"ou_bot","name":"pc-mate"}]
        });
        let denied = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(denied).await.unwrap());
        event["message_id"] = serde_json::json!("om_denied_en");
        event["content"] =
            serde_json::json!("@pc-mate create issue\nTitle: Failure\nBody: Details");
        let denied = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(denied).await.unwrap());
        assert!(
            std::fs::read_to_string(temp.path().join("reply-om_denied_en.json"))
                .unwrap()
                .contains("not enabled")
        );
        event["chat_id"] = serde_json::json!("oc_selected");
        event["message_id"] = serde_json::json!("om_first");
        event["content"] =
            serde_json::json!("@pc-mate 创建 issue\n标题：登录失败\n内容：登录后报错。");
        let first = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(first).await.unwrap());
        let calls = received.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(calls[0].0.contains("/app/installations/1/access_tokens"));
        assert!(calls[1].0.contains("/repos/example/project/issues"));
        let body: serde_json::Value = serde_json::from_slice(&calls[1].1).unwrap();
        assert_eq!(body["title"], "登录失败");
        assert_eq!(body["body"], "登录后报错。");

        event["message_id"] = serde_json::json!("om_duplicate");
        event["sender_id"] = serde_json::json!("ou_another_member");
        let duplicate = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(duplicate).await.unwrap());
        let response =
            std::fs::read_to_string(temp.path().join("reply-om_duplicate.json")).unwrap();
        assert!(response.contains("https://example.test/project/issues/1"));
        event["message_id"] = serde_json::json!("om_duplicate_en");
        event["content"] =
            serde_json::json!("@pc-mate create issue\nTitle: 登录失败\nBody: 登录后报错。");
        let duplicate_en = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(duplicate_en).await.unwrap());
        let response =
            std::fs::read_to_string(temp.path().join("reply-om_duplicate_en.json")).unwrap();
        assert!(response.contains("Issue created:"));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn topic_images_reach_both_assessment_stages_and_stay_in_their_topic() {
        use std::os::unix::fs::PermissionsExt;

        let temp = tempfile::tempdir().unwrap();
        let cli = temp.path().join("fake-lark");
        std::fs::write(
            &cli,
            r##"#!/bin/sh
if [ "$1" = im ]; then
  id= key= out=
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --message-id) shift; id=$1 ;;
      --file-key) shift; key=$1 ;;
      --output) shift; out=$1 ;;
    esac
    shift
  done
  [ "$id" = om_root ] && [ "$key" = img_root ] || exit 1
  printf '\377\330\377\340fake' > "$out"
fi
printf '%s' '{"code":0,"data":{"message_id":"om_bot"}}'
"##,
        )
        .unwrap();
        std::fs::set_permissions(&cli, std::fs::Permissions::from_mode(0o700)).unwrap();
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.cli = cli.to_string_lossy().into_owned();
        settings.feishu.all_group_members = true;
        settings.feishu.topic_followups = true;
        settings.feishu.bot_id = "ou_bot".into();
        settings.feishu.allowed = vec!["ou_alice".into()];
        settings.triage.enabled = true;
        settings.triage.mode = IntentMode::Response;
        settings.triage.website_urls.clear();
        settings.supervisor.batch_window_seconds = 0;
        settings.keynotes.enabled = false;
        let config = settings.feishu.clone();
        let runner = Arc::new(ImageRunner::default());
        let mut app = App::with_runner(settings, runner.clone()).unwrap();
        let mut event = serde_json::json!({
            "chat_id": "oc_group", "chat_type": "group", "thread_id": "omt_topic",
            "message_id": "om_root", "sender_id": "ou_alice", "sender_type": "user",
            "message_type": "post", "content": "@pc-mate Review ![Image](img_root)",
            "mentions": [{"id": "ou_bot", "name": "pc-mate"}]
        });
        assert!(app
            .process_trigger_result(crate::channels::feishu::parse_event(&event, &config).unwrap())
            .await
            .unwrap());
        event["message_id"] = serde_json::json!("om_followup");
        event["sender_id"] = serde_json::json!("ou_bob");
        event["root_id"] = serde_json::json!("om_root");
        event["content"] = serde_json::json!("What does the screenshot show?");
        event["mentions"] = serde_json::json!([]);
        assert!(app
            .process_trigger_result(crate::channels::feishu::parse_event(&event, &config).unwrap())
            .await
            .unwrap());

        event["message_id"] = serde_json::json!("om_other");
        event["root_id"] = serde_json::Value::Null;
        event["thread_id"] = serde_json::json!("omt_other");
        event["content"] = serde_json::json!("@pc-mate Unrelated question");
        event["mentions"] = serde_json::json!([{"id": "ou_bot", "name": "pc-mate"}]);
        assert!(app
            .process_trigger_result(crate::channels::feishu::parse_event(&event, &config).unwrap())
            .await
            .unwrap());

        for _ in 0..250 {
            app.supervisor.tick().await.unwrap();
            if app.supervisor.pending_replies().len() == 3 {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert_eq!(
            app.supervisor.pending_replies().len(),
            3,
            "observed agent calls: {:?}",
            runner
                .observed
                .lock()
                .unwrap()
                .iter()
                .map(|(prompt, paths)| (prompt.lines().next(), paths.len()))
                .collect::<Vec<_>>()
        );
        let observed = runner.observed.lock().unwrap();
        for needle in [
            "Review ![Image](img_root)",
            "What does the screenshot show?",
        ] {
            assert!(observed
                .iter()
                .any(|(prompt, paths)| prompt.contains(needle)
                    && prompt.contains("# Incoming feedback triage")
                    && paths.len() == 1));
            assert!(observed
                .iter()
                .any(|(prompt, paths)| prompt.contains(needle)
                    && prompt.contains("# Answer a maintenance request")
                    && paths.len() == 1));
        }
        assert!(observed
            .iter()
            .any(|(prompt, paths)| prompt.contains("Unrelated question") && paths.is_empty()));
        assert!(observed
            .iter()
            .flat_map(|(_, paths)| paths)
            .all(|path| !path.exists()));
    }

    #[tokio::test]
    async fn topic_followups_share_context_without_accepting_unrelated_groups_or_commands() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.all_group_members = true;
        settings.feishu.topic_followups = true;
        settings.feishu.bot_id = "ou_bot".into();
        settings.feishu.allowed = vec!["ou_alice".into()];
        settings.triage.enabled = true;
        settings.triage.mode = IntentMode::Response;
        let config = settings.feishu.clone();
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: Arc::new(AtomicUsize::new(0)),
                answer: String::new(),
            }),
        )
        .unwrap();
        let mut event = serde_json::json!({
            "chat_id": "oc_group", "chat_type": "group", "thread_id": "omt_topic",
            "message_id": "om_root", "sender_id": "ou_alice", "sender_type": "user",
            "message_type": "post", "content": "@pc-mate How do I deploy?",
            "mentions": [{"id": "ou_bot", "name": "pc-mate"}]
        });
        let root = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(root.clone()).await.unwrap());
        app.topics
            .record_reply(&root.channel, "reply-1", "Read the guide 🙂")
            .unwrap();

        event["message_id"] = serde_json::json!("om_followup");
        event["sender_id"] = serde_json::json!("ou_bob");
        event["root_id"] = serde_json::json!("om_root");
        event["thread_id"] = serde_json::Value::Null;
        event["content"] = serde_json::json!("What about TLS?");
        event["mentions"] = serde_json::json!([]);
        let followup = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(followup.clone()).await.unwrap());
        let saved = app.supervisor.inbound(&followup.id).unwrap().unwrap();
        let context = saved.meta["topic_context"].as_str().unwrap();
        assert!(context.contains("How do I deploy?"));
        assert!(context.contains("Read the guide 🙂"));
        assert!(!context.contains("What about TLS?"));
        assert!(!app.process_trigger_result(followup).await.unwrap());

        event["message_id"] = serde_json::json!("om_other");
        event["thread_id"] = serde_json::json!("omt_other");
        event["root_id"] = serde_json::json!("om_unknown");
        let unrelated = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(!app.process_trigger_result(unrelated.clone()).await.unwrap());
        assert!(app.store.status(&unrelated.id).unwrap().is_none());

        event["message_id"] = serde_json::json!("om_command");
        event["thread_id"] = serde_json::json!("omt_topic");
        event["root_id"] = serde_json::json!("om_root");
        event["content"] = serde_json::json!("确认写入 act_1 abc");
        let command = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(command.clone()).await.unwrap());
        assert!(
            app.supervisor.inbound(&command.id).unwrap().is_some(),
            "unaddressed topic text must not execute a command"
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn sharing_a_link_after_an_old_image_asks_for_intent_without_starting_work() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.cli = "/bin/true".into();
        settings.feishu.all_group_members = true;
        settings.feishu.topic_followups = true;
        settings.feishu.bot_id = "ou_bot".into();
        settings.feishu.allowed = vec!["ou_alice".into()];
        settings.triage.enabled = true;
        settings.triage.mode = IntentMode::Response;
        settings.triage.website_urls.clear();
        settings.supervisor.batch_window_seconds = 0;
        settings.keynotes.enabled = false;
        let config = settings.feishu.clone();
        let calls = Arc::new(AtomicUsize::new(0));
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: calls.clone(),
                answer: r#"{"category":"feature_request","decision":"implement","plan":"wrong","reply":"Implementing the screenshot"}"#.into(),
            }),
        )
        .unwrap();
        let mut earlier = InboundEvent::feishu(
            "oc_group",
            "om_root",
            "ou_alice",
            "看看旧截图 ![Image](img_old)",
            Utc::now(),
            false,
            true,
            None,
            None,
            None,
        );
        earlier.channel.topic_id = Some("omt_topic".into());
        app.topics.record_inbound(&earlier).unwrap();
        let event = serde_json::json!({
            "chat_id":"oc_group", "chat_type":"group", "thread_id":"omt_topic",
            "root_id":"om_root", "message_id":"om_link", "sender_id":"ou_alice",
            "sender_type":"user", "message_type":"post",
            "content":"@pc-mate https://github.com/example/project/issues/42",
            "mentions":[{"id":"ou_bot", "name":"pc-mate"}]
        });
        let trigger = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(trigger).await.unwrap());
        app.supervisor.tick().await.unwrap();

        let pending = app.supervisor.pending_replies();
        assert_eq!(pending.len(), 1);
        assert!(pending[0].text.contains("你希望我如何处理这个链接"));
        assert!(pending[0].work_item_id.is_none());
        assert_eq!(calls.load(Ordering::SeqCst), 0);
    }

    #[tokio::test]
    async fn previously_addressed_topic_can_continue_after_enabling_followups() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.all_group_members = true;
        settings.feishu.bot_id = "ou_bot".into();
        settings.triage.enabled = true;
        settings.triage.mode = IntentMode::Response;
        let runner = || {
            Arc::new(StubRunner {
                calls: Arc::new(AtomicUsize::new(0)),
                answer: String::new(),
            })
        };
        let mut app = App::with_runner(settings.clone(), runner()).unwrap();
        let mut event = serde_json::json!({
            "chat_id": "oc_group", "chat_type": "group", "thread_id": "omt_topic",
            "message_id": "om_root", "sender_id": "ou_alice", "sender_type": "user",
            "message_type": "post", "content": "@pc-mate How do I deploy?",
            "mentions": [{"id": "ou_bot", "name": "pc-mate"}]
        });
        let root = crate::channels::feishu::parse_event(&event, &settings.feishu).unwrap();
        assert!(app.process_trigger_result(root).await.unwrap());
        drop(app);
        settings.feishu.topic_followups = true;
        let mut app = App::with_runner(settings.clone(), runner()).unwrap();
        event["message_id"] = serde_json::json!("om_followup");
        event["root_id"] = serde_json::json!("om_root");
        event["sender_id"] = serde_json::json!("ou_bob");
        event["content"] = serde_json::json!("What about TLS?");
        event["mentions"] = serde_json::json!([]);
        let followup = crate::channels::feishu::parse_event(&event, &settings.feishu).unwrap();
        assert!(app.process_trigger_result(followup.clone()).await.unwrap());
        assert!(
            app.supervisor.inbound(&followup.id).unwrap().unwrap().meta["topic_context"]
                .as_str()
                .unwrap()
                .contains("How do I deploy?")
        );
    }

    #[tokio::test]
    async fn an_unmentioned_topic_question_reaches_a_read_only_contextual_answer() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.all_group_members = true;
        settings.feishu.topic_followups = true;
        settings.feishu.bot_id = "ou_bot".into();
        settings.feishu.allowed = vec!["ou_alice".into()];
        settings.triage.enabled = true;
        settings.triage.mode = IntentMode::Response;
        settings.triage.website_urls.clear();
        settings.supervisor.batch_window_seconds = 0;
        settings.keynotes.enabled = false;
        let config = settings.feishu.clone();
        let prompts = Arc::new(std::sync::Mutex::new(Vec::new()));
        let mut app = App::with_runner(
            settings,
            Arc::new(TopicRunner {
                prompts: prompts.clone(),
            }),
        )
        .unwrap();
        let mut root = InboundEvent::feishu(
            "oc_group",
            "om_root",
            "ou_alice",
            "How do I deploy?",
            Utc::now(),
            false,
            true,
            None,
            None,
            None,
        );
        root.channel.topic_id = Some("omt_topic".into());
        app.topics.record_inbound(&root).unwrap();
        app.topics
            .record_reply(&root.channel, "reply-1", "Use the guide.")
            .unwrap();
        let event = serde_json::json!({
            "chat_id": "oc_group", "chat_type": "group", "thread_id": "omt_topic", "root_id": "om_root",
            "message_id": "om_followup", "sender_id": "ou_bob", "sender_type": "user",
            "message_type": "text", "content": "What about TLS?"
        });
        let followup = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(followup).await.unwrap());
        app.supervisor.tick().await.unwrap();
        for _ in 0..200 {
            if app
                .supervisor
                .pending_replies()
                .iter()
                .any(|reply| reply.text.contains("TLS 🙂"))
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert!(app
            .supervisor
            .pending_replies()
            .iter()
            .any(|reply| reply.text.contains("TLS 🙂")));
        let prompts = prompts.lock().unwrap();
        assert!(prompts.len() >= 2);
        assert!(prompts
            .iter()
            .all(|prompt| prompt.contains("How do I deploy?")
                && prompt.contains("Use the guide.")
                && prompt.contains("What about TLS?")));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn mentions_get_a_nonblocking_reaction_and_topic_replies_mention_the_right_person() {
        use std::os::unix::fs::PermissionsExt;

        let temp = tempfile::tempdir().unwrap();
        let cli = temp.path().join("fake-lark-cli");
        std::fs::write(
            &cli,
            r##"#!/bin/sh
dir=$(/usr/bin/dirname "$0")
message=$(/usr/bin/basename "$(/usr/bin/dirname "$3")")
case "$3" in
  */reactions)
    printf '%s\n' "$message" >> "$dir/reactions.log"
    /bin/cat > "$dir/reaction-$message.json"
    /bin/sleep 2
    /usr/bin/touch "$dir/reaction-finished"
    ;;
  */reply) /bin/cat > "$dir/reply-$message.json" ;;
esac
printf '%s' '{"code":0}'
"##,
        )
        .unwrap();
        std::fs::set_permissions(&cli, std::fs::Permissions::from_mode(0o700)).unwrap();

        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.cli = cli.to_string_lossy().into_owned();
        settings.feishu.all_group_members = true;
        settings.feishu.topic_followups = true;
        settings.feishu.bot_id = "ou_bot".into();
        settings.feishu.allowed = vec!["ou_alice".into()];
        settings.triage.enabled = true;
        settings.triage.mode = IntentMode::Response;
        settings.triage.website_urls.clear();
        settings.supervisor.batch_window_seconds = 0;
        settings.keynotes.enabled = false;
        let config = settings.feishu.clone();
        let mut app = App::with_runner(settings, Arc::new(ReplyRoutingRunner)).unwrap();

        let mut event = serde_json::json!({
            "chat_id": "oc_group", "chat_type": "group", "thread_id": "omt_topic",
            "message_id": "om_alice", "sender_id": "ou_alice", "sender_type": "user",
            "message_type": "post", "content": "@pc-mate How do I deploy?",
            "mentions": [{"id": "ou_bot", "name": "pc-mate"}]
        });
        let root = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(root.clone()).await.unwrap());
        assert!(!temp.path().join("reaction-finished").exists());
        assert!(!app.process_trigger_result(root).await.unwrap());

        event["message_id"] = serde_json::json!("om_bob");
        event["root_id"] = serde_json::json!("om_alice");
        event["sender_id"] = serde_json::json!("ou_bob");
        event["message_type"] = serde_json::json!("text");
        event["content"] = serde_json::json!("What about TLS?");
        event["mentions"] = serde_json::json!([]);
        let followup = crate::channels::feishu::parse_event(&event, &config).unwrap();
        assert!(app.process_trigger_result(followup.clone()).await.unwrap());
        app.supervisor.tick().await.unwrap();
        for _ in 0..200 {
            if app.supervisor.pending_replies().len() == 2 {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let pending = app.supervisor.pending_replies();
        assert_eq!(pending.len(), 2);
        let alice_work_item = pending
            .iter()
            .find(|message| message.channel.message_id.as_deref() == Some("om_alice"))
            .and_then(|message| message.work_item_id.clone())
            .unwrap();

        // A reply addressed to Bob must not inherit Alice from an associated work item.
        let reply_to_bob = DeliveryMessage {
            id: "routing-test".into(),
            channel: followup.channel,
            text: "Please provide the version.".into(),
            kind: crate::kernel::contracts::ResponseKind::Response,
            work_item_id: Some(alice_work_item),
        };
        assert_eq!(
            app.deliver(&reply_to_bob).await.unwrap(),
            ReplyOutcome::Delivered
        );
        assert_eq!(app.deliver_pending().await.unwrap(), 2);

        for (message, user) in [("om_alice", "ou_alice"), ("om_bob", "ou_bob")] {
            let body: serde_json::Value = serde_json::from_str(
                &std::fs::read_to_string(temp.path().join(format!("reply-{message}.json")))
                    .unwrap(),
            )
            .unwrap();
            let content: serde_json::Value =
                serde_json::from_str(body["content"].as_str().unwrap()).unwrap();
            assert_eq!(content["zh_cn"]["content"][0][0]["user_id"], user);
        }
        for _ in 0..200 {
            if temp.path().join("reaction-finished").exists() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let reaction: serde_json::Value = serde_json::from_str(
            &std::fs::read_to_string(temp.path().join("reaction-om_alice.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(reaction["reaction_type"]["emoji_type"], "MeMeMe");
        assert!(temp.path().join("reaction-finished").exists());
        assert_eq!(
            std::fs::read_to_string(temp.path().join("reactions.log"))
                .unwrap()
                .lines()
                .count(),
            1
        );
        assert!(!temp.path().join("reaction-om_bob.json").exists());
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_failed_mention_reaction_does_not_stop_the_answer() {
        use std::os::unix::fs::PermissionsExt;

        let temp = tempfile::tempdir().unwrap();
        let cli = temp.path().join("fake-lark-cli");
        std::fs::write(
            &cli,
            "#!/bin/sh\ncase \"$3\" in */reactions) exit 1;; esac\n/bin/cat > /dev/null\nprintf '%s' '{\"code\":0}'\n",
        )
        .unwrap();
        std::fs::set_permissions(&cli, std::fs::Permissions::from_mode(0o700)).unwrap();
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.cli = cli.to_string_lossy().into_owned();
        settings.feishu.allowed = vec!["ou_alice".into()];
        settings.triage.enabled = true;
        settings.triage.mode = IntentMode::Response;
        settings.triage.website_urls.clear();
        settings.supervisor.batch_window_seconds = 0;
        settings.keynotes.enabled = false;
        let mut app = App::with_runner(settings, Arc::new(ReplyRoutingRunner)).unwrap();
        let trigger = InboundEvent::feishu(
            "oc_group",
            "om_alice",
            "ou_alice",
            "How do I deploy?",
            Utc::now(),
            false,
            true,
            None,
            None,
            None,
        );
        assert!(app.process_trigger_result(trigger).await.unwrap());
        app.supervisor.tick().await.unwrap();
        for _ in 0..200 {
            if !app.supervisor.pending_replies().is_empty() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert_eq!(app.deliver_pending().await.unwrap(), 1);
        assert!(app.supervisor.pending_replies().is_empty());
        let log = app.state.root().join("logs").join("main.log");
        for _ in 0..100 {
            if std::fs::read_to_string(&log)
                .unwrap_or_default()
                .contains("Feishu mention reaction failed")
            {
                return;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        panic!("failed reaction was not recorded");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_delivered_reply_is_settled_even_when_topic_history_cannot_be_read() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.cli = "/usr/bin/true".into();
        settings.feishu.allowed = vec!["ou_alice".into()];
        settings.feishu.topic_followups = true;
        settings.triage.mode = IntentMode::Response;
        settings.supervisor.batch_window_seconds = 0;
        let topic_dir = settings.state_path().join("feishu-topics");
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: Arc::new(AtomicUsize::new(0)),
                answer: r#"{"category":"bug_report","decision":"decline","confidence":0.9,"reply":"This request is out of scope."}"#.to_string(),
            }),
        )
        .unwrap();
        let mut trigger = InboundEvent::feishu(
            "oc_topic",
            "om_root",
            "ou_alice",
            "Is this issue supported?",
            Utc::now(),
            false,
            true,
            None,
            None,
            None,
        );
        trigger.channel.topic_id = Some("omt_topic".into());
        assert!(app.process_trigger_result(trigger).await.unwrap());
        app.supervisor.tick().await.unwrap();
        assert_eq!(app.supervisor.pending_replies().len(), 1);

        let history = std::fs::read_dir(topic_dir)
            .unwrap()
            .next()
            .unwrap()
            .unwrap()
            .path();
        std::fs::write(history, "invalid history").unwrap();
        assert_eq!(app.deliver_pending().await.unwrap(), 1);
        assert!(app.supervisor.pending_replies().is_empty());
    }

    #[tokio::test]
    async fn a_disabled_triage_switch_stops_before_the_model() {
        // `triage.enabled: false` used to change nothing: the workflow still called the model and
        // sent responses. The switch has to stop the work, not just sit in the configuration.
        let temp = tempfile::tempdir().unwrap();
        let calls = Arc::new(AtomicUsize::new(0));
        let mut settings = settings_in(&temp);
        settings.triage.enabled = false;
        settings.triage.mode = IntentMode::Response;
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
        let trigger = InboundEvent::github(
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
        settings.triage.mode = IntentMode::Response;
        settings.feishu.approval_chat = "oc_approvals".into();
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: calls.clone(),
                answer: r#"{"category":"other","decision":"ignore"}"#.to_string(),
            }),
        )
        .unwrap();
        let trigger = InboundEvent::feishu(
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
        settings.github.enabled = true;
        settings.github.allowed = vec!["bob".to_string()];
        settings.triage.mode = IntentMode::Response;
        settings
            .triage
            .intents
            .retain(|intent| matches!(intent.name.as_str(), "question" | "other"));
        // Approved writes make an unfiltered reply queue a real action, so this test fails if the
        // category policy is not applied before the reply path.
        settings.github.write_mode = crate::config::GithubWriteMode::Approved;
        // The batch is assessed at once: this test is about the category policy, not about waiting.
        settings.supervisor.batch_window_seconds = 0;
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: calls.clone(),
                answer: r#"{"category":"bug_report","decision":"implement","confidence":0.9,"reply":"working on it","plan":"edit src/lib.rs"}"#
                    .to_string(),
            }),
        )
        .unwrap();
        let trigger = InboundEvent::github(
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
        assert!(processed, "the message is taken in");
        app.supervisor_tick().await.unwrap();

        assert_eq!(calls.load(Ordering::SeqCst), 1, "the intent analysis ran");
        assert!(
            app.supervisor.pending_replies().is_empty(),
            "a category this installation does not act on is not answered"
        );
        assert!(app.store().open_actions().unwrap().is_empty());
    }

    #[tokio::test]
    async fn a_withheld_github_reply_is_not_logged_as_a_delivery() {
        // `writeMode: off` means this installation does not write to GitHub. The reply is
        // settled, but it never arrived, so the log must not claim it did: an operator reading
        // "delivered to github" would believe the requester was answered.
        let temp = tempfile::tempdir().unwrap();
        let calls = Arc::new(AtomicUsize::new(0));
        let mut settings = settings_in(&temp);
        settings.github.enabled = true;
        settings.github.allowed = vec!["bob".to_string()];
        settings.github.write_mode = crate::config::GithubWriteMode::Off;
        settings.operator.enabled = false;
        settings.triage.mode = IntentMode::Response;
        settings.supervisor.batch_window_seconds = 0;
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: calls.clone(),
                answer: r#"{"category":"bug_report","decision":"decline","confidence":0.2,"reply":"That is not this repository's problem."}"#
                    .to_string(),
            }),
        )
        .unwrap();
        let trigger = InboundEvent::github(
            "oceanbase/powercontext",
            21,
            "How do I start?",
            "body",
            "bob",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            Some(12),
            Some("how do I start?".to_string()),
        );

        let processed = app.process_trigger_result(trigger).await.unwrap();
        assert!(processed, "the message is taken in");
        app.supervisor_tick().await.unwrap();

        let log = std::fs::read_to_string(temp.path().join("state").join("logs").join("main.log"))
            .unwrap_or_default();
        assert!(
            log.contains("withheld for github"),
            "the log names the reply as withheld: {log}"
        );
        assert!(
            !log.contains("delivered to github"),
            "a reply that never arrived is not a delivery: {log}"
        );
    }

    #[tokio::test]
    async fn a_reply_that_could_not_be_delivered_is_tried_again() {
        // The shape of a delivery that wrote its readable mirror and then failed to send: a reply
        // that did not go out is still owed, so the mailbox keeps it and the next round tries again.
        let temp = tempfile::tempdir().unwrap();
        let calls = Arc::new(AtomicUsize::new(0));
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.cli = "pc-mate-no-such-cli".to_string();
        settings.feishu.allowed = vec!["ou_alice".to_string()];
        settings.triage.mode = IntentMode::Response;
        settings.supervisor.batch_window_seconds = 0;
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: calls.clone(),
                answer: r#"{"category":"bug_report","decision":"decline","confidence":0.2,"reply":"That is not this repository's problem."}"#
                    .to_string(),
            }),
        )
        .unwrap();
        let trigger = InboundEvent::feishu(
            "oc_team",
            "om_1",
            "ou_alice",
            "Is this a bug in this repository?",
            Utc::now(),
            true,
            true,
            None,
            None,
            None,
        );

        assert!(app.process_trigger_result(trigger.clone()).await.unwrap());
        app.supervisor_tick().await.unwrap();

        let pending = app.supervisor.pending_replies();
        assert_eq!(pending.len(), 1, "the reply is still owed");
        assert!(pending[0].text.contains("not this repository"));
        // The readable mirror exists, and it does not stand in for the reply that never went out.
        assert!(app.state().read_triage(&trigger.id).unwrap().is_some());
        assert_eq!(
            app.store().status(&trigger.id).unwrap().map(|(s, _)| s),
            Some(EventStatus::Done)
        );
    }

    #[tokio::test]
    async fn observe_mode_declines_a_typed_approval() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.triage.mode = IntentMode::Observe;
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
                origin: None,
                requester: None,
                english: false,
            },
            "body",
            Utc::now(),
        );
        app.store().save_action(&action).unwrap();
        let trigger = InboundEvent::github(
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

    #[cfg(unix)]
    #[tokio::test]
    async fn an_unlisted_group_member_cannot_approve_an_issue_write() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.triage.mode = IntentMode::Response;
        settings.feishu.enabled = true;
        settings.feishu.all_group_members = true;
        settings.feishu.allowed = vec!["ou_maintainer".into()];
        settings.feishu.maintainers = vec!["ou_maintainer".into()];
        settings.feishu.bot_id = "ou_bot".into();
        settings.feishu.cli = "/usr/bin/true".into();
        let mut app = App::new(settings.clone()).unwrap();
        let case = Case::new("feishu:oc_group", Utc::now());
        app.store().save_case(&case).unwrap();
        let action = PendingAction::new(
            "act_1",
            &case.id,
            case.version,
            crate::approvals::ActionTarget::GithubIssue {
                repository: "oceanbase/powercontext".into(),
                title: "Fix startup".into(),
                origin: None,
                requester: None,
                english: false,
            },
            "body",
            Utc::now(),
        );
        app.store().save_action(&action).unwrap();
        let event = serde_json::json!({
            "message_id": "om_approval", "sender_id": "ou_member", "sender_type": "user",
            "chat_id": "oc_group", "chat_type": "group", "message_type": "text",
            "content": format!("@_user_1 确认写入 {} {}", action.id, action.token()),
            "mentions": [{"key": "@_user_1", "id": "ou_bot", "name": "PC-Mate"}]
        });
        let trigger = crate::channels::feishu::parse_event(&event, &settings.feishu)
            .expect("the group member's mention is received");

        assert!(app.process_trigger_result(trigger).await.unwrap());
        assert_eq!(
            app.store().load_action(&action.id).unwrap().unwrap().status,
            ActionStatus::Pending,
            "opening group questions must not grant approval authority"
        );
    }

    #[test]
    fn a_command_is_read_from_the_message_not_the_assembled_context() {
        // `GithubSource::poll` builds this: the issue title, its body, and the comment under a header.
        let body =
            "body\n\nLatest comment by @alice at 2026-11-30T00:00:00Z:\n确认写入 act_1 deadbeef";
        let trigger = InboundEvent::github(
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
        let trigger = InboundEvent::feishu(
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
        let trigger = InboundEvent::github(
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

    #[cfg(unix)]
    #[tokio::test]
    async fn explicit_feishu_issue_request_creates_once_and_replies_to_the_thread() {
        use std::io::{BufRead, BufReader, Read, Write};
        use std::os::unix::fs::PermissionsExt;

        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.github.enabled = true;
        settings.github.repository = "oceanbase/powercontext".into();
        settings.github.api_base = format!("http://{}", listener.local_addr().unwrap());
        settings.github.write_mode = crate::config::GithubWriteMode::Approved;
        settings.feishu.enabled = true;
        settings.feishu.allowed = vec!["ou_alice".into(), "ou_maintainer".into()];
        settings.feishu.maintainers = vec!["ou_maintainer".into()];
        let cli = temp.path().join("lark-cli");
        std::fs::write(
            &cli,
            r#"#!/bin/sh
body=$(cat)
case "$body" in
  *'"reply_in_thread":true'*)
    if [ ! -f retried ]; then
      touch retried
      exit 1
    fi
    ;;
esac
printf '%s\n%s\n' "$*" "$body" >> feishu.log
"#,
        )
        .unwrap();
        std::fs::set_permissions(&cli, std::fs::Permissions::from_mode(0o755)).unwrap();
        settings.feishu.cli = cli.to_string_lossy().into_owned();
        settings.feishu.approval_chat = "oc_approvals".into();
        settings.triage.mode = IntentMode::Response;
        settings.supervisor.batch_window_seconds = 0;
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: Arc::new(AtomicUsize::new(0)),
                answer: r#"{"category":"feature_request","decision":"file_issue","title":"Read Feishu screenshots","issueBody":"Support screenshot feedback in Feishu.","reply":"I will create an issue."}"#.into(),
            }),
        )
        .unwrap();
        let trigger = InboundEvent::feishu(
            "oc_feedback",
            "om_request",
            "ou_alice",
            "把你不支持看截图的这个事，创建一个新 issue。",
            Utc::now(),
            false,
            true,
            None,
            Some("om_root".into()),
            None,
        );
        assert!(app.process_trigger_result(trigger.clone()).await.unwrap());
        app.supervisor.tick().await.unwrap();
        assert!(!app.process_trigger_result(trigger.clone()).await.unwrap());
        let actions = app.store.open_actions().unwrap();
        assert_eq!(actions.len(), 1);
        assert_eq!(actions[0].status, ActionStatus::Pending);
        assert_eq!(actions[0].content, "Support screenshot feedback in Feishu.");
        assert!(actions[0]
            .target
            .describe()
            .contains("Read Feishu screenshots"));
        let replies = app.supervisor.pending_replies();
        assert_eq!(replies.len(), 1);
        assert_eq!(replies[0].channel, trigger.channel);
        assert!(replies[0].text.contains("待审批"));
        assert!(!replies[0].text.contains("I will create"));
        app.deliver_pending().await.unwrap();
        app.workflow.retry_approval_notices().await.unwrap();
        let feishu_log = temp.path().join("feishu.log");
        let before_approval = std::fs::read_to_string(&feishu_log).unwrap();
        assert!(before_approval.contains("oc_approvals"));
        assert!(before_approval.contains("Support screenshot feedback in Feishu."));

        listener.set_nonblocking(true).unwrap();
        assert_eq!(
            listener.accept().unwrap_err().kind(),
            std::io::ErrorKind::WouldBlock
        );
        app.github.as_ref().unwrap().cache_test_token().await;
        let issue_url = "https://github.com/oceanbase/powercontext/issues/42";
        let approve_text = format!("确认写入 {} {}", actions[0].id, actions[0].token());
        let approval_message = |id, actor, chat| {
            InboundEvent::feishu(
                chat,
                id,
                actor,
                &approve_text,
                Utc::now(),
                false,
                false,
                None,
                None,
                None,
            )
        };
        assert!(app
            .process_trigger_result(approval_message(
                "om_wrong_chat",
                "ou_maintainer",
                "oc_feedback"
            ))
            .await
            .unwrap());
        assert!(app
            .process_trigger_result(approval_message(
                "om_wrong_user",
                "ou_alice",
                "oc_approvals"
            ))
            .await
            .unwrap());
        assert_eq!(
            app.store
                .load_action(&actions[0].id)
                .unwrap()
                .unwrap()
                .status,
            ActionStatus::Pending
        );
        assert_eq!(
            listener.accept().unwrap_err().kind(),
            std::io::ErrorKind::WouldBlock
        );

        let server = tokio::net::TcpListener::from_std(listener).unwrap();
        let request = async {
            let (socket, _) = server.accept().await.unwrap();
            let socket = socket.into_std().unwrap();
            tokio::task::spawn_blocking(move || {
                socket.set_nonblocking(false).unwrap();
                socket
                    .set_read_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                let mut reader = BufReader::new(socket);
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                assert!(line.starts_with("POST /repos/oceanbase/powercontext/issues "));
                let mut length = None;
                loop {
                    line.clear();
                    reader.read_line(&mut line).unwrap();
                    if line.trim().is_empty() {
                        break;
                    }
                    if let Some(value) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                        length = Some(value.trim().parse::<usize>().unwrap());
                    }
                }
                let mut body = vec![0; length.unwrap()];
                reader.read_exact(&mut body).unwrap();
                assert_eq!(
                    serde_json::from_slice::<serde_json::Value>(&body).unwrap(),
                    serde_json::json!({
                        "title": "Read Feishu screenshots",
                        "body": "Support screenshot feedback in Feishu.",
                    })
                );
                let body = serde_json::json!({"html_url": issue_url}).to_string();
                write!(
                    reader.get_mut(),
                    "HTTP/1.1 201 Created\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                )
                .unwrap();
            })
            .await
            .unwrap();
        };
        let approval = approval_message("om_approve", "ou_maintainer", "oc_approvals");
        let (_, result) = tokio::time::timeout(Duration::from_secs(5), async {
            tokio::join!(request, app.process_trigger_result(approval.clone()))
        })
        .await
        .unwrap();
        assert!(result.unwrap());
        assert!(temp.path().join("retried").is_file());
        assert_eq!(app.store.outstanding_issue_results().unwrap().len(), 1);
        assert!(!app.process_trigger_result(approval).await.unwrap());
        let repeated = approval_message("om_repeat", "ou_maintainer", "oc_approvals");
        assert!(
            tokio::time::timeout(Duration::from_secs(2), app.process_trigger_result(repeated))
                .await
                .unwrap()
                .unwrap()
        );
        app.workflow.deliver_issue_results().await.unwrap();
        let log = std::fs::read_to_string(feishu_log).unwrap();
        let result_reply = log
            .lines()
            .find_map(|line| {
                let payload = serde_json::from_str::<serde_json::Value>(line).ok()?;
                (payload["reply_in_thread"] == true).then_some(payload)
            })
            .expect("the result goes to the original thread");
        assert!(result_reply["content"]
            .as_str()
            .unwrap()
            .contains(issue_url));
        assert_eq!(log.matches(r#""reply_in_thread":true"#).count(), 1);
        assert!(log.contains("/open-apis/im/v1/messages/om_request/reply"));
        let action = app.store.load_action(&actions[0].id).unwrap().unwrap();
        assert_eq!(action.status, ActionStatus::Sent);
        assert_eq!(action.remote_id.as_deref(), Some(issue_url));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_resolved_conversation_still_drafts_a_new_english_issue_request() {
        use std::os::unix::fs::PermissionsExt;

        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.github.enabled = true;
        settings.github.repository = "oceanbase/powercontext".into();
        settings.github.write_mode = crate::config::GithubWriteMode::Approved;
        settings.feishu.enabled = true;
        settings.feishu.allowed = vec!["ou_alice".into(), "ou_maintainer".into()];
        settings.feishu.maintainers = vec!["ou_maintainer".into()];
        let cli = temp.path().join("lark-cli");
        std::fs::write(
            &cli,
            r#"#!/bin/sh
body=$(cat)
printf '%s\n' "$body" >> feishu.log
"#,
        )
        .unwrap();
        std::fs::set_permissions(&cli, std::fs::Permissions::from_mode(0o755)).unwrap();
        settings.feishu.cli = cli.to_string_lossy().into_owned();
        settings.feishu.approval_chat = "oc_approvals".into();
        settings.triage.mode = IntentMode::Response;
        settings.supervisor.batch_window_seconds = 0;
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: Arc::new(AtomicUsize::new(0)),
                answer: r#"{"category":"feature_request","decision":"file_issue","title":"Read Feishu screenshots","issueBody":"Support screenshot feedback in Feishu.","reply":"I will create an issue."}"#.into(),
            }),
        )
        .unwrap();
        let trigger = InboundEvent::feishu(
            "oc_feedback",
            "om_request",
            "ou_alice",
            "create an issue for screenshot support",
            Utc::now(),
            false,
            true,
            None,
            Some("om_root".into()),
            None,
        );
        // The conversation already has a resolved case. A new report must reopen it instead of
        // being refused, and the earlier resolution stays readable.
        let key = crate::case::case_key(&trigger.channel);
        let now = Utc::now();
        let mut case = Case::new(&key, now);
        case.transition(crate::case::CaseState::Investigating, None, now)
            .unwrap();
        case.resolve(
            Confirmation {
                confirmer: "ou_maintainer".into(),
                confirmed_at: now,
                verification: "1.6.0 / linux-amd64".into(),
                statement: "the earlier problem is fixed".into(),
                evidence: "https://example.test/messages/1".into(),
                case_version: case.version,
            },
            now,
        )
        .unwrap();
        app.store().save_case(&case).unwrap();

        assert!(app.process_trigger_result(trigger.clone()).await.unwrap());
        app.supervisor.tick().await.unwrap();

        let reopened = app.store().load_case(&key).unwrap().expect("case");
        assert_eq!(reopened.state, crate::case::CaseState::Investigating);
        assert_eq!(reopened.confirmations.len(), 1);
        let actions = app.store.open_actions().unwrap();
        assert_eq!(actions.len(), 1);
        let ActionTarget::GithubIssue {
            requester, english, ..
        } = &actions[0].target
        else {
            panic!("an issue draft is the pending action");
        };
        assert_eq!(requester.as_deref(), Some("ou_alice"));
        assert!(*english, "the request language is kept with the action");
        let replies = app.supervisor.pending_replies();
        assert_eq!(replies.len(), 1);
        assert!(replies[0].text.contains("waits for approval"));

        let mut failed = actions[0].clone();
        failed.mark_failed(Utc::now());
        app.store().save_action(&failed).unwrap();
        app.workflow.deliver_issue_results().await.unwrap();
        let log = std::fs::read_to_string(temp.path().join("feishu.log")).unwrap();
        let payload: serde_json::Value = serde_json::from_str(log.lines().last().unwrap()).unwrap();
        let content = payload["content"].as_str().unwrap();
        assert!(content.contains("Creating the GitHub issue failed"));
        assert!(
            content.contains("ou_alice"),
            "the result mentions the person who asked"
        );
    }

    #[tokio::test]
    async fn an_answered_question_leaves_a_case_that_can_be_resolved() {
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.github.enabled = true;
        settings.github.allowed = vec!["alice".to_string()];
        settings.triage.mode = IntentMode::Auto;
        settings.supervisor.batch_window_seconds = 0;
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: Arc::new(AtomicUsize::new(0)),
                answer: r#"{"category":"question","decision":"answer","confidence":0.9,"reply":"Run make install."}"#
                    .to_string(),
            }),
        )
        .unwrap();
        let trigger = InboundEvent::github(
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
        app.supervisor_tick().await.unwrap();
        // The worker answers in the background; wait for its answer.
        for _ in 0..100 {
            if !app.supervisor.pending_replies().is_empty() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }

        let pending = app.supervisor.pending_replies();
        assert_eq!(pending.len(), 1, "the answer is owed to the person");
        assert!(pending[0].text.contains("make install"));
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
        settings.triage.mode = IntentMode::Response;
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
        let trigger = InboundEvent::feishu(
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
    async fn a_message_that_was_taken_in_is_not_answered_twice() {
        let temp = tempfile::tempdir().unwrap();
        let calls = Arc::new(AtomicUsize::new(0));
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.cli = "pc-mate-no-such-cli".to_string();
        settings.feishu.allowed = vec!["ou_alice".to_string()];
        settings.triage.mode = IntentMode::Response;
        settings.supervisor.batch_window_seconds = 0;
        let mut app = App::with_runner(
            settings,
            Arc::new(StubRunner {
                calls: calls.clone(),
                answer: r#"{"category":"bug_report","decision":"decline","confidence":0.2,"reply":"That is not this repository's problem."}"#
                    .to_string(),
            }),
        )
        .unwrap();
        let trigger = InboundEvent::feishu(
            "oc_team",
            "om_1",
            "ou_alice",
            "Is this a bug in this repository?",
            Utc::now(),
            true,
            true,
            None,
            None,
            None,
        );

        assert!(app.process_trigger_result(trigger.clone()).await.unwrap());
        app.supervisor_tick().await.unwrap();

        // The same message delivered again is the same message: one answer, not two.
        let again = app.process_trigger_result(trigger.clone()).await.unwrap();
        assert!(!again, "a redelivery does nothing");
        app.supervisor_tick().await.unwrap();
        assert_eq!(
            app.supervisor.pending_replies().len(),
            1,
            "the message is answered once"
        );
    }

    #[tokio::test]
    async fn an_answer_does_not_reopen_a_resolved_case() {
        // A resolved problem that is reported again is a new report, but the confirmation that
        // closed it stays the record of the resolution; the pipeline must not walk it back.
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.feishu.enabled = true;
        settings.feishu.cli = "pc-mate-no-such-cli".to_string();
        settings.feishu.allowed = vec!["ou_alice".to_string()];
        settings.triage.mode = IntentMode::Response;
        settings.supervisor.batch_window_seconds = 0;
        let mut app = App::new(settings).unwrap();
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
        app.store().save_case(&resolved).unwrap();
        let trigger = InboundEvent::feishu(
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

        assert!(app.process_trigger_result(trigger.clone()).await.unwrap());
        app.supervisor_tick().await.unwrap();

        let stored = app
            .store()
            .load_case(&case_key(&trigger.channel))
            .unwrap()
            .expect("the resolved case");
        assert_eq!(stored.state, crate::case::CaseState::Resolved);
        assert_eq!(stored.version, resolved.version, "no version bump");
    }

    #[tokio::test]
    async fn a_failed_assessment_answers_nobody() {
        // A model that fails is a controller failure, not a verdict. It must not become a public
        // "analysis failed" comment, and it must not be reported as handled.
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.github.enabled = true;
        settings.github.allowed = vec!["alice".to_string()];
        settings.triage.mode = IntentMode::Auto;
        settings.supervisor.batch_window_seconds = 0;
        let mut app = App::with_runner(
            settings,
            Arc::new(FailingRunner {
                calls: Arc::new(AtomicUsize::new(0)),
            }),
        )
        .unwrap();
        let trigger = InboundEvent::github(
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

        assert!(app.process_trigger_result(trigger.clone()).await.unwrap());
        app.supervisor_tick().await.unwrap();

        assert!(
            app.supervisor.pending_replies().is_empty(),
            "a failed assessment answers nobody"
        );
        assert!(
            app.store().open_actions().unwrap().is_empty(),
            "a failed assessment must not queue or publish a comment"
        );
        let log =
            std::fs::read_to_string(app.state().root().join("logs").join("main.log")).unwrap();
        assert!(
            log.contains("assessment of"),
            "the failure is visible in the log: {log}"
        );
    }

    #[tokio::test]
    async fn a_terminal_cancellation_stores_its_reply_once() {
        // The cancellation and the explanation are one transaction. A redelivered approval is
        // answered from the stored reply instead of trying to cancel a second time.
        let temp = tempfile::tempdir().unwrap();
        let mut settings = settings_in(&temp);
        settings.triage.mode = IntentMode::Response;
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
                origin: None,
                requester: None,
                english: false,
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
        let trigger = InboundEvent::github(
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
        use crate::approvals::{ActionTarget, PendingAction};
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
                origin: None,
                requester: None,
                english: false,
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

        let github = InboundEvent::github(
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

        let feishu = InboundEvent::feishu(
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
