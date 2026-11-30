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
use crate::model::{Source, Trigger};
use crate::outbox::{parse_approval, ActionTarget, ApprovalInput};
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
    /// The last recovery line written to the main log, so an unchanged snapshot is not repeated.
    recovery_signature: Option<String>,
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
            // One path for both sources: claiming, command handling and the file mirror must not
            // differ between a GitHub poll and a Feishu push, or the two drift apart.
            match self.process_trigger_result(trigger).await {
                Ok(true) => summary.github_processed += 1,
                Ok(false) => summary.github_skipped += 1,
                Err(error) => {
                    summary.errors += 1;
                    self.state
                        .append_main_log(&format!("github trigger failed: {error:#}"))?;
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

    /// Handle one message. `Ok(true)` means work was done, `Ok(false)` that the event was skipped.
    async fn process_trigger_result(&mut self, trigger: Trigger) -> Result<bool> {
        if self.state.read_triage(&trigger.id)?.is_some() {
            return Ok(false);
        }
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
    /// Both commands are exact-match on purpose: a fuzzy reading of "已解决" would let chatter resolve
    /// a problem, and a fuzzy reading of "确认写入" would let a sentence approve a publication.
    async fn handle_command(&self, trigger: &Trigger) -> Result<bool> {
        if let Some(attempt) = parse_confirmation(&trigger.text) {
            self.confirm(trigger, attempt).await?;
            return Ok(true);
        }
        if let Some(approval) = parse_approval(&trigger.text) {
            self.approve(trigger, approval).await?;
            return Ok(true);
        }
        Ok(false)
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
        match attempt {
            ConfirmationAttempt::Incomplete(missing) => {
                self.reply(
                    trigger,
                    &format!(
                        "记录 {} 的解决还需要：{}。补齐后我再确认；在此之前它保持待验证，不会被视为已解决。",
                        case.id,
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
                    case_version: case.version,
                };
                match case.resolve(confirmation, now) {
                    Ok(()) => {
                        self.store.save_case(&case)?;
                        // A resolved problem keeps no offer to publish. Without this the pending
                        // action stays approvable and `status` counts it for the rest of time.
                        let cancelled = self.store.cancel_actions_for_case(&case.id, now)?;
                        self.store.record_audit(&AuditEntry {
                            at: now,
                            event: "case.resolved".to_string(),
                            trigger_id: Some(trigger.id.clone()),
                            actor: Some(trigger.actor.clone()),
                            outcome: "resolved".to_string(),
                            detail: Some(format!("case={} version={}", case.id, case.version)),
                        })?;
                        self.state.append_main_log(&format!(
                            "case resolved by {}: {}",
                            trigger.actor, case.id
                        ))?;
                        let withdrawn = if cancelled == 0 {
                            String::new()
                        } else {
                            format!("同时撤回了 {cancelled} 个尚未批准的建单动作。")
                        };
                        self.reply(
                            trigger,
                            &format!(
                                "已记录确认并将 {} 标记为已解决。验证条件与证据已保存。{withdrawn}",
                                case.id
                            ),
                        )
                        .await?;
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
            action.cancel(now)?;
            self.store.save_action(&action)?;
            self.store.record_audit(&AuditEntry {
                at: now,
                event: "action.cancelled".to_string(),
                trigger_id: Some(trigger.id.clone()),
                actor: Some(trigger.actor.clone()),
                outcome: "cancelled".to_string(),
                detail: Some(format!(
                    "action={} case={} reason=resolved",
                    action.id, case.id
                )),
            })?;
            self.reply(
                trigger,
                &format!(
                    "{} 已标记为已解决，这个建单动作不再需要，已撤回；没有对外发布任何内容。若问题重现，请重新报告。",
                    case.id
                ),
            )
            .await?;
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

        let ActionTarget::GithubIssue { repository, title } = action.target.clone() else {
            action.mark_failed(now);
            self.store.save_action(&action)?;
            self.reply(
                trigger,
                "这种动作还没有发送实现，已标记为失败；没有对外发布任何内容。",
            )
            .await?;
            return Ok(());
        };
        match GithubSource::from_settings(&self.settings)
            .create_issue(&repository, &title, &action.content)
            .await
        {
            Ok(url) => {
                action.mark_sent(Some(&url), now);
                self.store.save_action(&action)?;
                self.store.record_audit(&AuditEntry {
                    at: now,
                    event: "action.sent".to_string(),
                    trigger_id: Some(trigger.id.clone()),
                    actor: Some(trigger.actor.clone()),
                    outcome: "sent".to_string(),
                    detail: Some(format!("action={} remote={url}", action.id)),
                })?;
                self.reply(trigger, &format!("已按审阅通过的正文创建 issue：{url}"))
                    .await?;
            }
            Err(error) => {
                // A non-zero exit from the CLI means nothing was filed. An indeterminate outcome is a
                // different state and must never be reported as failure or retried blindly.
                action.mark_failed(now);
                self.store.save_action(&action)?;
                self.store.record_audit(&AuditEntry {
                    at: now,
                    event: "action.failed".to_string(),
                    trigger_id: Some(trigger.id.clone()),
                    actor: Some(trigger.actor.clone()),
                    outcome: "failed".to_string(),
                    detail: Some(format!("action={} error={error:#}", action.id)),
                })?;
                self.reply(
                    trigger,
                    &format!(
                        "创建 issue 失败，没有对外发布任何内容：{error:#}。可以稍后重新确认。"
                    ),
                )
                .await?;
            }
        }
        Ok(())
    }

    /// Find the case a message refers to: an explicit number wins, the thread is the fallback.
    fn lookup_case(&self, trigger: &Trigger) -> Result<Option<Case>> {
        if let Some(id) = mentioned_case(&trigger.text) {
            if let Some(case) = self.store.load_case_by_id(&id)? {
                return Ok(Some(case));
            }
        }
        self.store.load_case(&case_key(&trigger.channel))
    }

    async fn reply(&self, trigger: &Trigger, text: &str) -> Result<()> {
        match trigger.source {
            Source::Github => {
                GithubSource::from_settings(&self.settings)
                    .reply(trigger, text)
                    .await?;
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
}
