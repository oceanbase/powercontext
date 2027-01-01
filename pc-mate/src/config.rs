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

use std::collections::{BTreeMap, BTreeSet};
use std::ffi::OsString;
use std::path::{Path, PathBuf};

use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};

use crate::domain::IntentCategory;
use crate::domain::IntentMode;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum AgentKind {
    Claude,
    Codex,
    Opencode,
}

impl AgentKind {
    pub fn program(self) -> &'static str {
        match self {
            Self::Claude => "claude",
            Self::Codex => "codex",
            Self::Opencode => "opencode",
        }
    }

    pub fn as_str(self) -> &'static str {
        self.program()
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct AgentConfig {
    pub kind: AgentKind,
    pub binary: Option<String>,
    pub model: Option<String>,
    pub extra_args: Vec<String>,
    pub read_only_timeout_seconds: u64,
    pub implement_timeout_minutes: u64,
    pub dangerous_permissions: bool,
    pub env_allowlist: Vec<String>,
    pub env_passthrough_prefixes: Vec<String>,
}

impl Default for AgentConfig {
    fn default() -> Self {
        Self {
            kind: AgentKind::Codex,
            binary: None,
            model: None,
            extra_args: Vec::new(),
            read_only_timeout_seconds: 600,
            implement_timeout_minutes: 60,
            dangerous_permissions: false,
            env_allowlist: vec![
                "PATH".into(),
                "HOME".into(),
                "USER".into(),
                "TMPDIR".into(),
                "TEMP".into(),
                "TMP".into(),
                "LANG".into(),
                "LC_ALL".into(),
                "TERM".into(),
                "SHELL".into(),
                "USERPROFILE".into(),
                "APPDATA".into(),
                "LOCALAPPDATA".into(),
                "WSL_INTEROP".into(),
                "WSL_DISTRO_NAME".into(),
                "WSLENV".into(),
                "ComSpec".into(),
                "SystemRoot".into(),
                "PATHEXT".into(),
                "RUSTUP_HOME".into(),
                "CARGO_HOME".into(),
            ],
            env_passthrough_prefixes: vec![
                "ANTHROPIC_".into(),
                "OPENAI_".into(),
                "CLAUDE_".into(),
                "CODEX_".into(),
            ],
        }
    }
}

impl AgentConfig {
    pub fn program(&self) -> String {
        self.binary
            .clone()
            .filter(|value| !value.trim().is_empty())
            .unwrap_or_else(|| self.kind.program().to_string())
    }

    pub fn environment(&self) -> BTreeMap<OsString, OsString> {
        std::env::vars_os()
            .filter(|(name, _)| self.passes_allowlist(&name.to_string_lossy()))
            .collect()
    }

    /// Whether one variable may reach the child process.
    ///
    /// It is an allowlist, not a denylist: anything not named here stays in the parent, so a new
    /// secret in the environment is excluded by default instead of leaking by default.
    pub fn passes_allowlist(&self, key: &str) -> bool {
        let exact = self
            .env_allowlist
            .iter()
            .any(|allowed| allowed.eq_ignore_ascii_case(key));
        let prefixed = self.env_passthrough_prefixes.iter().any(|prefix| {
            key.to_ascii_uppercase()
                .starts_with(&prefix.to_ascii_uppercase())
        });
        exact || prefixed
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct GithubConfig {
    pub enabled: bool,
    pub repository: String,
    pub poll_seconds: u64,
    pub allowed: Vec<String>,
    pub ignore_labels: Vec<String>,
    pub baseline_on_first_run: bool,
    pub max_open_issues: usize,
    pub triage_open_issues: bool,
    /// M2 credentials. Empty values keep GitHub read-only.
    pub app_id: u64,
    pub installation_id: u64,
    pub private_key_path: PathBuf,
    pub api_base: String,
    pub bot_login: String,
    pub write_mode: GithubWriteMode,
    /// Allow explicitly requested issues from task chats without per-issue approval.
    pub issue_auto_create: bool,
    /// Also track accepted implementation requests from those chats as issues.
    pub issue_auto_track: bool,
    /// Actors allowed to resolve a case or approve a public write.
    pub maintainers: Vec<String>,
    /// The pull request a finished implementation opens, and the review loop around it.
    pub pull_request: PullRequestConfig,
}

impl Default for GithubConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            repository: String::new(),
            poll_seconds: 60,
            allowed: Vec::new(),
            ignore_labels: vec!["wontfix".into(), "duplicate".into(), "invalid".into()],
            baseline_on_first_run: true,
            max_open_issues: 50,
            triage_open_issues: false,
            app_id: 0,
            installation_id: 0,
            private_key_path: PathBuf::new(),
            api_base: "https://api.github.com".into(),
            bot_login: String::new(),
            write_mode: GithubWriteMode::Off,
            issue_auto_create: false,
            issue_auto_track: false,
            maintainers: Vec::new(),
            pull_request: PullRequestConfig::default(),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum GithubWriteMode {
    /// M1: no GitHub issue, comment or label may be created.
    Off,
    /// M2: GitHub writes use pending approval, except when issueAutoCreate is explicitly enabled.
    Approved,
}

/// The pull request a finished implementation opens, and the review loop around it.
///
/// The switch is the operator's: without it an implementation ends at a pushed branch, and
/// with it the implementation opens a pull request of its own and asks a reviewer to look at
/// it. The pull request is not an approved pending action like the issue and comment writes:
/// the switch and the submitter account are the authorization, because a pull request that
/// waits for a second person is not the automation this is.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct PullRequestConfig {
    /// When true a finished implementation opens a pull request.
    pub enabled: bool,
    /// The account the pull request is opened as.
    ///
    /// GitHub requires the submitter and the invited reviewers to be different accounts.
    pub submitter: String,
    /// The environment variable holding a token for the submitter account.
    ///
    /// Empty uses the GitHub App installation token, which speaks for the App bot; then
    /// `submitter` has to be `github.botLogin`.
    pub submitter_token_env: String,
    /// Accounts invited to review the pull request.
    #[serde(alias = "reviewer", deserialize_with = "deserialize_reviewers")]
    pub reviewers: Vec<String>,
    /// Total implementation rounds, including the initial run.
    pub max_review_rounds: u32,
    /// How long until the review is looked at again, in seconds.
    pub review_poll_seconds: u64,
}

impl Default for PullRequestConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            submitter: String::new(),
            submitter_token_env: String::new(),
            reviewers: Vec::new(),
            max_review_rounds: 3,
            review_poll_seconds: 300,
        }
    }
}

impl PullRequestConfig {
    pub(crate) fn submitter_token(&self) -> Result<Option<String>> {
        let variable = self.submitter_token_env.trim();
        if variable.is_empty() {
            return Ok(None);
        }
        let token = std::env::var(variable)
            .with_context(|| format!("github.pullRequest.submitterTokenEnv requires {variable}"))?;
        if token.trim().is_empty() {
            bail!("github.pullRequest.submitterTokenEnv variable {variable} is empty");
        }
        Ok(Some(token.trim().to_string()))
    }
}

fn deserialize_reviewers<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> std::result::Result<Vec<String>, D::Error> {
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum Reviewers {
        List(Vec<String>),
        Login(String),
    }
    Ok(match Reviewers::deserialize(deserializer)? {
        Reviewers::List(logins) => logins,
        Reviewers::Login(login) if login.trim().is_empty() => Vec::new(),
        Reviewers::Login(login) => vec![login],
    })
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct FeishuChat {
    pub chat_id: String,
    pub name: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct FeishuConfig {
    pub enabled: bool,
    pub cli: String,
    pub chats: Vec<FeishuChat>,
    /// Accept mentions from any member of a group the bot has joined.
    pub all_group_members: bool,
    /// Group chat IDs whose members may request implementation by mentioning the bot.
    pub task_chats: Vec<String>,
    /// Continue a topic conversation after the bot has been mentioned in it.
    pub topic_followups: bool,
    pub direct_messages: bool,
    pub bot_id: String,
    pub app_id: String,
    /// Bot display name used to recognise a group mention when the event source
    /// flattens the payload and drops Feishu's structured `mentions` array.
    pub bot_name: String,
    pub allowed: Vec<String>,
    /// Feishu open_id values allowed to resolve cases and approve writes.
    pub maintainers: Vec<String>,
    /// Chat that receives approval requests for GitHub writes.
    pub approval_chat: String,
}

impl Default for FeishuConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            cli: "lark-cli".into(),
            chats: Vec::new(),
            all_group_members: false,
            task_chats: Vec::new(),
            topic_followups: false,
            direct_messages: true,
            bot_id: String::new(),
            app_id: String::new(),
            bot_name: String::new(),
            allowed: Vec::new(),
            maintainers: Vec::new(),
            approval_chat: String::new(),
        }
    }
}

impl FeishuConfig {
    pub fn is_task_chat(&self, chat_id: &str) -> bool {
        self.task_chats
            .iter()
            .any(|task_chat| task_chat.eq_ignore_ascii_case(chat_id))
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct PowerContextConfig {
    pub enabled: bool,
    pub base_url: String,
    pub scope_id: String,
    pub token_env: String,
    /// The Scope pc-mate keeps its own operational memory in. Empty reuses `scope_id`.
    pub memory_scope_id: String,
    /// The environment variable holding the principal for the memory Scope. Empty reuses
    /// `token_env`; that principal then needs `scope.contribute` on the memory Scope.
    pub memory_token_env: String,
    pub max_bytes: usize,
    pub include_code: bool,
    pub include_documents: bool,
    pub timeout_seconds: u64,
}

impl Default for PowerContextConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            base_url: "http://127.0.0.1:8000".into(),
            scope_id: String::new(),
            token_env: "POWERCONTEXT_TOKEN".into(),
            memory_scope_id: String::new(),
            memory_token_env: String::new(),
            max_bytes: 8000,
            include_code: false,
            include_documents: true,
            timeout_seconds: 30,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct TriageConfig {
    /// The operator's brake on automatic triage. `false` stops the model call and every side effect
    /// it leads to (labels, responses, queued actions), while typed confirmations and approvals still
    /// work because they are commands, not triage.
    pub enabled: bool,
    pub mode: IntentMode,
    /// The intents the classifier may answer with.
    ///
    /// The vocabulary is configuration, not code: an operator adds an intent here and the
    /// prompt offers it, without a line of Rust changing. An intent this build cannot act on
    /// yet is treated like `other`, so a new entry is safe to add before the code that handles
    /// it exists.
    pub intents: Vec<IntentSpec>,
    /// Kept for compatibility. The supervisor replaced the pipeline that queued the label, so
    /// this switch no longer has an effect.
    pub auto_label: bool,
    pub allow_community: bool,
    pub max_reply_chars: usize,
    pub guidelines: String,
    pub website_urls: Vec<String>,
    pub website_refresh_hours: u64,
    pub website_max_chars: usize,
    /// How many operational-memory entries the prompts read. The field name is historical; the
    /// entries come from PowerContext when it is enabled.
    pub keynotes_summary_entries: usize,
}

impl Default for TriageConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            mode: IntentMode::Observe,
            intents: IntentSpec::defaults(),
            auto_label: false,
            allow_community: true,
            max_reply_chars: 4000,
            guidelines: String::new(),
            website_urls: vec!["https://powercontext.oceanbase.io/".into()],
            website_refresh_hours: 24,
            website_max_chars: 20_000,
            keynotes_summary_entries: 20,
        }
    }
}

/// One intent the classifier may answer with.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct IntentSpec {
    /// The name the model writes, for example `bug_report`.
    pub name: String,
    /// What the intent covers. The prompt shows this text to the model, so it is the whole
    /// definition of the intent.
    pub description: String,
}

impl IntentSpec {
    /// The intents every installation starts with.
    pub fn defaults() -> Vec<IntentSpec> {
        vec![
            IntentSpec {
                name: "bug_report".into(),
                description: "broken behavior, crash, regression, wrong output, error log, or an unexpected edge case in this project".into(),
            },
            IntentSpec {
                name: "feature_request".into(),
                description: "a new capability, enhancement, configuration option, integration, or ergonomics improvement".into(),
            },
            IntentSpec {
                name: "question".into(),
                description: "a general usage, setup, configuration, or documentation question that should be answered from the repository and official materials".into(),
            },
            IntentSpec {
                name: "other".into(),
                description: "chatter, praise, off-topic remarks, spam, or noise".into(),
            },
        ]
    }
}

impl TriageConfig {
    /// The intent names the classifier may use, in the order the prompt lists them.
    pub fn intent_names(&self) -> Vec<&str> {
        self.intents
            .iter()
            .map(|intent| intent.name.trim())
            .filter(|name| !name.is_empty())
            .collect()
    }

    /// Whether this installation acts on a kind of intent.
    ///
    /// `other` is never acted on: it is the answer for noise.
    pub fn handles(&self, category: IntentCategory) -> bool {
        category != IntentCategory::Other && self.knows_intent(category.as_str())
    }

    /// Whether an intent name is in the configured vocabulary.
    pub fn knows_intent(&self, name: &str) -> bool {
        let name = name.trim();
        !name.is_empty() && self.intents.iter().any(|intent| intent.name.trim() == name)
    }
}

/// The switch that used to stop the pipeline before any code was touched.
///
/// The supervisor replaced the proposal stage: the work_item's read-only stage answers in prose and
/// `operator.enabled` decides whether the write stage runs. The switch is kept so an existing
/// configuration file still loads, but it no longer has an effect.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct ProposalConfig {
    /// Kept for compatibility; `operator.enabled` is the switch that matters now.
    pub enabled: bool,
}

impl Default for ProposalConfig {
    fn default() -> Self {
        Self { enabled: true }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct KeynotesConfig {
    pub enabled: bool,
    pub file: String,
    pub max_lines: usize,
    pub prune_interval_days: u64,
    pub stale_days: u64,
    pub promote_threshold: usize,
    pub promote_to: String,
    pub record_after_implementation: bool,
}

impl Default for KeynotesConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            file: "keynotes.md".into(),
            max_lines: 220,
            prune_interval_days: 7,
            stale_days: 90,
            promote_threshold: 3,
            promote_to: "AGENTS.md".into(),
            record_after_implementation: true,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct GitConfig {
    pub remote: String,
    pub base_branch: Option<String>,
}

impl Default for GitConfig {
    fn default() -> Self {
        Self {
            remote: "origin".into(),
            base_branch: None,
        }
    }
}

/// The code-execution stage: the agent that implements an accepted task.
///
/// The agent runs with write access, so it needs a directory of its own. The controller gives every
/// case a Git worktree under `stateDir/work` and a branch off the configured base, and the shared
/// checkout stays read-only for the whole pipeline. The controller commits the result and keeps it
/// local: pushing, opening a pull request and merging stay with a person.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct OperatorConfig {
    /// When false an accepted task stops after the read-only proposal, as before.
    pub enabled: bool,
    /// Prefix of the branch the worktree is created on, for example `pc-mate/`.
    pub branch_prefix: String,
    /// Whether the branch is pushed to the remote before its worktree is removed.
    ///
    /// The work only exists in the worktree until it is pushed, so a cleanup that drops it loses
    /// it. The push is what makes the removal safe.
    pub push: bool,
    /// The most implementation runs that may execute at the same time. Further queued work waits
    /// in FIFO order. `0` is rejected by `Settings::validate`.
    pub max_concurrent_runs: usize,
}

impl Default for OperatorConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            branch_prefix: "pc-mate/".into(),
            push: true,
            max_concurrent_runs: 1,
        }
    }
}

/// The supervisor's own settings: how long a thread's messages wait before they are assessed
/// together.
///
/// Consecutive messages about one problem are one problem. The window is the quiet period after
/// which the burst is assumed to be over; a longer window reads better and answers slower.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct SupervisorConfig {
    /// When false the supervisor does not assess anything on its own.
    pub enabled: bool,
    /// The quiet period, in seconds, before a thread's queued messages are assessed together.
    pub batch_window_seconds: u64,
    /// The most assessments that may run at the same time. `0` is rejected by
    /// `Settings::validate`.
    pub max_concurrent_assessments: usize,
}

impl Default for SupervisorConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            batch_window_seconds: 45,
            max_concurrent_assessments: 1,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct Settings {
    pub state_dir: PathBuf,
    pub checkout: PathBuf,
    pub agent: AgentConfig,
    pub powercontext: PowerContextConfig,
    pub github: GithubConfig,
    pub feishu: FeishuConfig,
    pub triage: TriageConfig,
    pub proposal: ProposalConfig,
    #[serde(alias = "executor")]
    pub operator: OperatorConfig,
    pub supervisor: SupervisorConfig,
    pub keynotes: KeynotesConfig,
    pub git: GitConfig,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            state_dir: PathBuf::from(".pc-mate"),
            checkout: PathBuf::from("."),
            agent: AgentConfig::default(),
            powercontext: PowerContextConfig::default(),
            github: GithubConfig::default(),
            feishu: FeishuConfig::default(),
            triage: TriageConfig::default(),
            proposal: ProposalConfig::default(),
            operator: OperatorConfig::default(),
            supervisor: SupervisorConfig::default(),
            keynotes: KeynotesConfig::default(),
            git: GitConfig::default(),
        }
    }
}

impl Settings {
    pub fn load(path: &Path) -> Result<Self> {
        let text = std::fs::read_to_string(path)
            .with_context(|| format!("read settings {}", path.display()))?;
        let mut settings: Self = serde_yaml::from_str(&text)
            .with_context(|| format!("parse settings {}", path.display()))?;
        let base = path
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."));
        settings.state_dir = absolutize(base, &settings.state_dir);
        settings.checkout = absolutize(base, &settings.checkout);
        if !settings.github.private_key_path.as_os_str().is_empty() {
            settings.github.private_key_path = absolutize(base, &settings.github.private_key_path);
        }
        settings.normalize_agent();
        settings.validate()?;
        Ok(settings)
    }

    /// Treat a blank agent field as absent.
    ///
    /// Both the generated settings and the example carry `model: ""`, which deserializes as
    /// `Some("")`. Every runner would then pass an explicit empty `-m`/`--model` instead of letting
    /// the agent use its own default, so the very first run after initialization asks the provider
    /// for a model named "".
    fn normalize_agent(&mut self) {
        self.agent.model = self
            .agent
            .model
            .take()
            .filter(|value| !value.trim().is_empty());
        self.agent.binary = self
            .agent
            .binary
            .take()
            .filter(|value| !value.trim().is_empty());
    }

    pub fn validate(&self) -> Result<()> {
        if self.operator.max_concurrent_runs == 0 {
            bail!("operator.maxConcurrentRuns must be at least 1");
        }
        if self.supervisor.max_concurrent_assessments == 0 {
            bail!("supervisor.maxConcurrentAssessments must be at least 1");
        }
        if !self.checkout.is_dir() {
            bail!(
                "checkout directory does not exist: {}",
                self.checkout.display()
            );
        }
        if self.triage.enabled
            && (self.github.enabled || self.feishu.enabled)
            && self.agent.kind == AgentKind::Opencode
        {
            bail!("automatic triage requires a read-only runner; select claude or codex");
        }
        if self.operator.enabled
            && self.triage.mode == IntentMode::Auto
            && self.agent.kind == AgentKind::Opencode
        {
            // The implementation stage gives the agent write access. OpenCode cannot remove its
            // shell tool, so an unattended run would be able to write outside the worktree.
            bail!("the implementation stage requires a runner that confines its writes; select claude or codex");
        }
        if self.github.enabled {
            let repository = self.github.repository.trim();
            if !repository.contains('/') || repository.split('/').count() != 2 {
                bail!("github.repository must be owner/name");
            }
            if self.github.poll_seconds < 15 {
                bail!("github.pollSeconds must be at least 15");
            }
            if self.github.bot_login.trim().is_empty() {
                bail!("github.botLogin must name the App bot login");
            }
            if matches!(self.github.write_mode, GithubWriteMode::Approved) {
                if self.github.app_id == 0 || self.github.installation_id == 0 {
                    bail!("github.appId and github.installationId are required for M2 writes");
                }
                if self.github.private_key_path.as_os_str().is_empty() {
                    bail!("github.privateKeyPath is required for M2 writes");
                }
                if !self.github.private_key_path.is_file() {
                    bail!(
                        "github.privateKeyPath does not exist: {}",
                        self.github.private_key_path.display()
                    );
                }
                if !self.feishu.enabled {
                    bail!("M2 GitHub writes require Feishu for the approval channel");
                }
                if self.feishu.approval_chat.trim().is_empty() {
                    bail!(
                        "feishu.approvalChat must name a private maintainer chat for M2 approvals"
                    );
                }
                if self.feishu.chats.iter().any(|chat| {
                    chat.chat_id
                        .trim()
                        .eq_ignore_ascii_case(self.feishu.approval_chat.trim())
                }) {
                    bail!("feishu.approvalChat must be separate from community chats");
                }
                if self.feishu.maintainers.is_empty() {
                    bail!("feishu.maintainers must name who may approve a public write");
                }
            }
            if self.github.maintainers.is_empty() {
                bail!("github.maintainers must name who may resolve a case");
            }
        }
        self.validate_pull_request()?;
        if self.github.issue_auto_create
            && (!self.github.enabled
                || !matches!(self.github.write_mode, GithubWriteMode::Approved)
                || !self.feishu.enabled)
        {
            bail!(
                "github.issueAutoCreate requires github and feishu, with github.writeMode approved"
            );
        }
        if self.github.issue_auto_track
            && (!self.github.issue_auto_create
                || !self.operator.enabled
                || !self.operator.push
                || !self.github.pull_request.enabled)
        {
            bail!("github.issueAutoTrack requires issueAutoCreate, operator.enabled, operator.push, and github.pullRequest.enabled");
        }
        if self.feishu.enabled
            && self.feishu.chats.is_empty()
            && !self.feishu.all_group_members
            && self.feishu.task_chats.is_empty()
            && !self.feishu.direct_messages
        {
            bail!("feishu is enabled but neither chats nor directMessages is configured");
        }
        if self
            .feishu
            .task_chats
            .iter()
            .any(|chat| chat.trim().is_empty() || chat.trim() != chat)
        {
            bail!(
                "feishu.taskChats must contain non-empty chat IDs without surrounding whitespace"
            );
        }
        if self.feishu.enabled
            && self.feishu.all_group_members
            && self.triage.mode == IntentMode::Auto
        {
            bail!("feishu.allGroupMembers requires observe or response mode so unlisted members cannot start implementation");
        }
        if self.feishu.enabled && self.feishu.maintainers.is_empty() {
            bail!("feishu.maintainers must name who may resolve a case");
        }
        if self.keynotes.max_lines < 40 {
            bail!("keynotes.maxLines must be at least 40");
        }
        if self.keynotes.promote_threshold < 2 {
            bail!("keynotes.promoteThreshold must be at least 2");
        }
        if self.triage.max_reply_chars < 200 {
            bail!("triage.maxReplyChars must be at least 200");
        }
        self.validate_intents()?;
        // The prefix becomes a real branch name, so it has to satisfy the rules git applies to one.
        if self.operator.branch_prefix.trim().is_empty() {
            bail!("operator.branchPrefix must not be empty");
        }
        if self.operator.branch_prefix.contains("..")
            || self.operator.branch_prefix.starts_with('-')
            || self.operator.branch_prefix.ends_with(".lock")
            || self.operator.branch_prefix.chars().any(|ch| {
                ch.is_whitespace() || matches!(ch, '~' | '^' | ':' | '?' | '*' | '[' | '\\' | '@')
            })
        {
            bail!("operator.branchPrefix is not usable as a git branch prefix");
        }
        if self.powercontext.enabled {
            if self.powercontext.scope_id.trim().is_empty() {
                bail!("powercontext.scopeId must name the public read-only Scope");
            }
            if self.powercontext.token_env.trim().is_empty() {
                bail!("powercontext.tokenEnv must name the read-only principal token");
            }
            if !self.powercontext.base_url.starts_with("http://")
                && !self.powercontext.base_url.starts_with("https://")
            {
                bail!("powercontext.baseUrl must be an HTTP(S) URL");
            }
            if !(512..=32768).contains(&self.powercontext.max_bytes) {
                bail!("powercontext.maxBytes must be between 512 and 32768");
            }
        }
        Ok(())
    }

    /// The intent vocabulary has to be usable by a model and by the records.
    fn validate_intents(&self) -> Result<()> {
        if self.triage.intents.is_empty() {
            bail!("triage.intents must name at least one intent");
        }
        let mut seen: Vec<&str> = Vec::new();
        for intent in &self.triage.intents {
            let name = intent.name.trim();
            if name.is_empty() {
                bail!("triage.intents: every intent needs a name");
            }
            if !name
                .chars()
                .all(|ch| ch.is_ascii_lowercase() || ch.is_ascii_digit() || ch == '_')
                || name.starts_with(|ch: char| ch.is_ascii_digit())
            {
                bail!(
                    "triage.intents: {name:?} is not a usable intent name; \
                     use lower-case letters, digits and underscores"
                );
            }
            if seen.contains(&name) {
                bail!("triage.intents: {name:?} is listed twice");
            }
            seen.push(name);
            if intent.description.trim().is_empty() {
                bail!("triage.intents: {name:?} needs a description; it is the whole definition");
            }
        }
        // Without it the model has no way to say that a message is noise.
        if !seen.contains(&"other") {
            bail!("triage.intents must include `other`; it is the answer for noise");
        }
        Ok(())
    }

    pub fn state_path(&self) -> PathBuf {
        self.state_dir.clone()
    }

    /// The pull request settings have to name accounts that can act.
    fn validate_pull_request(&self) -> Result<()> {
        let pull_request = &self.github.pull_request;
        let token_env = pull_request.submitter_token_env.trim();
        if !pull_request.enabled {
            // A named token is a credential of this installation: the same credential reads the
            // issues this installation polls, so a missing or empty variable is a startup
            // mistake even when the pull request stage itself is off.
            if !token_env.is_empty() {
                pull_request.submitter_token()?;
            }
            return Ok(());
        }
        if !self.github.enabled {
            bail!("github.pullRequest.enabled requires github.enabled");
        }
        if !self.operator.enabled {
            bail!("github.pullRequest.enabled requires operator.enabled");
        }
        if !self.operator.push {
            bail!("github.pullRequest.enabled requires operator.push: a pull request needs the branch on the remote");
        }
        let submitter = pull_request.submitter.trim();
        if submitter.is_empty() {
            bail!(
                "github.pullRequest.submitter must name the account the pull request is opened as"
            );
        }
        let mut seen = BTreeSet::new();
        for reviewer in &pull_request.reviewers {
            let reviewer = reviewer.trim();
            if reviewer.is_empty() {
                bail!("github.pullRequest.reviewers must contain non-empty GitHub logins");
            }
            if reviewer.eq_ignore_ascii_case(submitter) {
                bail!("each github.pullRequest.reviewers entry must be a different account than the submitter");
            }
            if !seen.insert(reviewer.to_ascii_lowercase()) {
                bail!("github.pullRequest.reviewers contains duplicate login {reviewer:?}");
            }
        }
        if token_env.is_empty() {
            // Without a token of its own the installation token speaks for the App bot, so the
            // pull request would be the App's and nobody else's.
            let bot_login = self.github.bot_login.trim();
            if !submitter.eq_ignore_ascii_case(bot_login) {
                bail!(
                    "github.pullRequest.submitter is {submitter:?}, but the pull request would be opened as the App bot {bot_login:?}; give the submitter its own token or name the bot"
                );
            }
            if !matches!(self.github.write_mode, GithubWriteMode::Approved) {
                bail!("github.pullRequest needs github.writeMode: approved, or a token of its own");
            }
        } else {
            // The token is the submitter's own credential, so it has to be there before the
            // first pull request rather than at the moment one is opened.
            pull_request.submitter_token()?;
        }
        if pull_request.max_review_rounds == 0 {
            bail!("github.pullRequest.maxReviewRounds must be at least 1");
        }
        if pull_request.review_poll_seconds < 30 {
            bail!("github.pullRequest.reviewPollSeconds must be at least 30");
        }
        Ok(())
    }

    pub fn work_dir(&self) -> PathBuf {
        self.state_dir.join("work")
    }

    pub fn keynotes_path(&self) -> PathBuf {
        let file = Path::new(&self.keynotes.file);
        if file.is_absolute() {
            file.to_path_buf()
        } else {
            self.state_dir.join(file)
        }
    }

    pub fn promote_path(&self) -> PathBuf {
        let file = Path::new(&self.keynotes.promote_to);
        if file.is_absolute() {
            file.to_path_buf()
        } else {
            self.checkout.join(file)
        }
    }

    pub fn website_cache_dir(&self) -> PathBuf {
        self.state_dir.join("site-cache")
    }

    pub fn approval_chat(&self) -> Option<&str> {
        // Explicit, never the first configured public chat: an approval message names the exact
        // text and its token, so it must not fall back to a group where everyone can read it.
        let chat = self.feishu.approval_chat.trim();
        (!chat.is_empty()).then_some(chat)
    }

    pub fn agent_timeout_read_only(&self) -> std::time::Duration {
        std::time::Duration::from_secs(self.agent.read_only_timeout_seconds.max(30))
    }

    pub fn agent_timeout_implement(&self) -> std::time::Duration {
        std::time::Duration::from_secs(self.agent.implement_timeout_minutes.max(1) * 60)
    }
}

fn absolutize(base: &Path, path: &Path) -> PathBuf {
    if path.is_absolute() {
        return path.to_path_buf();
    }
    let joined = base.join(path);
    std::fs::canonicalize(&joined).unwrap_or(joined)
}

pub fn template(checkout: &Path, state_dir: &Path) -> String {
    let checkout = display_path(checkout);
    let state_dir = display_path(state_dir);
    format!(
        r#"# pc-mate settings
# SQLite owns the event ledger, cases, approvals and audit. The supervisor keeps one JSON file
# per work_item, delegation and judgement under stateDir/supervisor; those files are the
# authority for that part of the domain, not a mirror of SQLite.
stateDir: "{state_dir}"
checkout: "{checkout}"

agent:
  # claude | codex | opencode. `opencode` cannot restrict its own tools, so it only works with
  # `pc-mate run --write`; every read-only path refuses it.
  kind: codex
  binary: ""                  # empty uses the agent's own name on PATH
  model: ""                   # empty uses the agent's own default
  extraArgs: []
  readOnlyTimeoutSeconds: 600
  implementTimeoutMinutes: 60
  dangerousPermissions: false
  envAllowlist:
    - PATH
    - HOME
    - USER
    - TMPDIR
    - TEMP
    - TMP
    - LANG
    - LC_ALL
    - TERM
    - SHELL
    - USERPROFILE
    - APPDATA
    - LOCALAPPDATA
    - WSL_INTEROP
    - WSL_DISTRO_NAME
    - WSLENV
    - ComSpec
    - SystemRoot
    - PATHEXT
    - RUSTUP_HOME
    - CARGO_HOME
  envPassthroughPrefixes:
    - ANTHROPIC_
    - OPENAI_
    - CLAUDE_
    - CODEX_

github:
  enabled: false
  repository: owner/name
  pollSeconds: 60
  allowed: []
  ignoreLabels: [wontfix, duplicate, invalid]
  baselineOnFirstRun: true
  maxOpenIssues: 50
  triageOpenIssues: false
  appId: 0
  installationId: 0
  privateKeyPath: ""
  apiBase: https://api.github.com
  botLogin: ""
  writeMode: off               # off | approved
  issueAutoCreate: false       # opt in to direct issue requests from feishu.taskChats
  issueAutoTrack: false        # also file an issue for accepted implementation requests
  maintainers: []
  # The pull request a finished implementation opens, and the review loop around it. The
  # switch and the submitter account are the authorization.
  pullRequest:
    enabled: false
    submitter: ""              # the account the pull request is opened as
    submitterTokenEnv: ""      # the environment variable holding that account's API token
    reviewers: []              # GitHub logins to invite for review
    maxReviewRounds: 3
    reviewPollSeconds: 300     # polls stop after 24 hours awaiting a decision

# M2 GitHub writes are requested here. This chat holds the exact text and the approval token,
# so it must be a private maintainer channel, not a public community group.
feishu:
  enabled: false
  cli: lark-cli
  chats: []
  allGroupMembers: false
  taskChats: []               # group chat IDs where every member may request implementation
  directMessages: true
  botId: ""
  appId: ""
  botName: ""                # exact @name used when the event source drops structured mentions
  allowed: []
  maintainers: []
  approvalChat: ""

powercontext:
  enabled: false
  baseUrl: http://127.0.0.1:8000
  scopeId: ""
  tokenEnv: POWERCONTEXT_TOKEN
  memoryScopeId: ""          # empty reuses scopeId
  memoryTokenEnv: ""         # empty reuses tokenEnv
  maxBytes: 8000
  includeCode: false
  includeDocuments: true  # set false for a Server without the knowledge-base plugin
  timeoutSeconds: 30

triage:
  enabled: true
  mode: observe              # observe | response | auto
  # The intents the classifier may answer with. An intent this build cannot act on yet is
  # answered like `other`, so a new entry is safe to add before the code that handles it exists.
  intents:
    - name: bug_report
      description: broken behavior, crash, regression, wrong output, error log, or an unexpected edge case in this project
    - name: feature_request
      description: a new capability, enhancement, configuration option, integration, or ergonomics improvement
    - name: question
      description: a general usage, setup, configuration, or documentation question that should be answered from the repository and official materials
    - name: other
      description: chatter, praise, off-topic remarks, spam, or noise
  autoLabel: false
  allowCommunity: true
  maxReplyChars: 4000
  guidelines: ""
  websiteUrls:
    - https://powercontext.oceanbase.io/
  websiteRefreshHours: 24
  websiteMaxChars: 20000
  keynotesSummaryEntries: 20

operator:
  # An accepted bug/feature runs the agent with write access inside its own Git worktree under
  # `stateDir/work/<case>`, never in the shared checkout. The controller commits the result,
  # pushes it when `push` is on, and then removes the worktree and local branch.
  enabled: true
  branchPrefix: pc-mate/
  push: true
  maxConcurrentRuns: 1

supervisor:
  enabled: true
  # Quiet period before one thread's queued messages are assessed together.
  batchWindowSeconds: 45
  maxConcurrentAssessments: 1

keynotes:
  enabled: true
  file: keynotes.md
  maxLines: 220
  pruneIntervalDays: 7
  staleDays: 90
  promoteThreshold: 3
  # Written only by a manual `keynotes prune`; the scheduled prune keeps candidates in keynotes.md.
  promoteTo: AGENTS.md
  recordAfterImplementation: true

git:
  remote: origin
  baseBranch: null
"#
    )
}

fn display_path(path: &Path) -> String {
    path.to_string_lossy().replace('\\', "/")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn defaults_are_valid_for_a_real_checkout() {
        let dir = tempfile::tempdir().unwrap();
        let settings = Settings {
            checkout: dir.path().to_path_buf(),
            state_dir: dir.path().join(".pc-mate"),
            ..Settings::default()
        };
        settings.validate().unwrap();
    }

    #[test]
    fn all_feishu_groups_work_without_a_chat_list_but_reject_auto_mode() {
        let dir = tempfile::tempdir().unwrap();
        let mut settings = Settings {
            checkout: dir.path().to_path_buf(),
            state_dir: dir.path().join(".pc-mate"),
            ..Settings::default()
        };
        settings.feishu.enabled = true;
        settings.feishu.all_group_members = true;
        settings.feishu.direct_messages = false;
        settings.feishu.maintainers = vec!["ou_maintainer".into()];
        settings.triage.mode = IntentMode::Response;
        settings
            .validate()
            .expect("all groups need no explicit chat list");

        settings.triage.mode = IntentMode::Auto;
        let error = settings.validate().unwrap_err().to_string();
        assert!(
            error.contains("allGroupMembers"),
            "unexpected error: {error}"
        );
    }

    #[test]
    fn parses_quoted_paths_and_sequences() {
        let dir = tempfile::tempdir().unwrap();
        let checkout = dir.path().join("checkout");
        std::fs::create_dir_all(&checkout).unwrap();
        let settings = dir.path().join("settings.yaml");
        std::fs::write(&settings, template(&checkout, &dir.path().join("state"))).unwrap();
        let parsed = Settings::load(&settings).unwrap();
        assert_eq!(parsed.checkout, checkout);
        assert_eq!(parsed.agent.kind, AgentKind::Codex);
        assert_eq!(parsed.feishu.chats.len(), 0);
    }

    #[test]
    fn a_concurrency_cap_of_zero_is_rejected() {
        let dir = tempfile::tempdir().unwrap();
        let mut settings = Settings {
            checkout: dir.path().to_path_buf(),
            state_dir: dir.path().join(".pc-mate"),
            ..Settings::default()
        };
        settings.supervisor.max_concurrent_assessments = 0;
        let error = settings.validate().unwrap_err().to_string();
        assert!(
            error.contains("maxConcurrentAssessments"),
            "unexpected error: {error}"
        );

        settings.supervisor.max_concurrent_assessments = 1;
        settings.operator.max_concurrent_runs = 0;
        let error = settings.validate().unwrap_err().to_string();
        assert!(
            error.contains("maxConcurrentRuns"),
            "unexpected error: {error}"
        );
    }

    #[test]
    fn automatic_issue_tracking_requires_the_complete_issue_and_pr_pipeline() {
        let dir = tempfile::tempdir().unwrap();
        let mut settings = Settings {
            checkout: dir.path().to_path_buf(),
            state_dir: dir.path().join("state"),
            ..Settings::default()
        };
        settings.github.issue_auto_track = true;
        let error = settings.validate().unwrap_err().to_string();
        assert!(
            error.contains("issueAutoTrack"),
            "unexpected error: {error}"
        );
    }

    #[test]
    fn the_generated_template_names_the_current_sections() {
        let dir = tempfile::tempdir().unwrap();
        let checkout = dir.path().join("checkout");
        std::fs::create_dir_all(&checkout).unwrap();
        let text = template(&checkout, &dir.path().join("state"));
        for expected in [
            "supervisor:",
            "maxConcurrentAssessments: 1",
            "maxConcurrentRuns: 1",
            "push: true",
            "botName:",
            "memoryScopeId:",
            "memoryTokenEnv:",
        ] {
            assert!(text.contains(expected), "template is missing {expected:?}");
        }
        assert!(
            !text.contains("\nproposal:"),
            "the retired proposal section must not be generated"
        );
        let parsed: Settings =
            serde_yaml::from_str(&text).expect("the generated template must parse");
        assert!(!parsed.github.triage_open_issues);
        assert_eq!(parsed.operator.max_concurrent_runs, 1);
        assert_eq!(parsed.supervisor.max_concurrent_assessments, 1);
    }

    #[test]
    fn pull_request_switches_need_the_stages_that_feed_them() {
        let dir = tempfile::tempdir().unwrap();
        let mut settings = Settings {
            checkout: dir.path().to_path_buf(),
            state_dir: dir.path().join(".pc-mate"),
            ..Settings::default()
        };
        settings.github.enabled = true;
        settings.github.repository = "owner/name".into();
        settings.github.bot_login = "bot".into();
        settings.github.maintainers = vec!["alice".into()];
        settings.github.pull_request.enabled = true;
        settings.github.pull_request.submitter = "alice".into();

        settings.github.enabled = false;
        let error = settings.validate().unwrap_err().to_string();
        assert!(error.contains("requires github.enabled"), "{error}");

        settings.github.enabled = true;
        settings.operator.enabled = false;
        let error = settings.validate().unwrap_err().to_string();
        assert!(error.contains("requires operator.enabled"), "{error}");

        settings.operator.enabled = true;
        settings.operator.push = false;
        let error = settings.validate().unwrap_err().to_string();
        assert!(error.contains("requires operator.push"), "{error}");
    }

    #[test]
    fn a_blank_agent_model_is_treated_as_absent() {
        // Both the generated settings and the example write `model: ""`, which deserializes as
        // `Some("")` and would be passed on as an explicit empty `-m/--model`.
        let dir = tempfile::tempdir().unwrap();
        let checkout = dir.path().join("checkout");
        std::fs::create_dir_all(&checkout).unwrap();
        let settings = dir.path().join("settings.yaml");
        let text =
            template(&checkout, &dir.path().join("state")).replace("model: \"\"", "model: \"   \"");
        std::fs::write(&settings, text).unwrap();

        let parsed = Settings::load(&settings).unwrap();

        assert_eq!(parsed.agent.model, None);
        assert_eq!(parsed.agent.binary, None);
    }

    #[test]
    fn a_branch_prefix_that_git_would_refuse_is_rejected_at_load_time() {
        // The prefix becomes a branch name. A setting that only fails when a task runs is a
        // setting the operator cannot see.
        let dir = tempfile::tempdir().unwrap();
        let checkout = dir.path().join("checkout");
        std::fs::create_dir_all(&checkout).unwrap();
        let mut settings = Settings {
            checkout: checkout.clone(),
            state_dir: dir.path().join("state"),
            ..Settings::default()
        };
        settings.operator.branch_prefix = "pc mate/".into();
        let error = settings
            .validate()
            .expect_err("a space is not a branch character");
        assert!(format!("{error:#}").contains("branchPrefix"), "{error:#}");

        settings.operator.branch_prefix = "pc-mate/".into();
        settings.validate().expect("a normal prefix is accepted");
    }

    #[test]
    fn an_unattended_implementation_refuses_a_runner_that_cannot_confine_its_writes() {
        let dir = tempfile::tempdir().unwrap();
        let checkout = dir.path().join("checkout");
        std::fs::create_dir_all(&checkout).unwrap();
        let mut settings = Settings {
            checkout,
            state_dir: dir.path().join("state"),
            ..Settings::default()
        };
        settings.triage.mode = IntentMode::Auto;
        settings.agent.kind = AgentKind::Opencode;
        let error = settings
            .validate()
            .expect_err("an unattended implementation must not run opencode");
        assert!(
            format!("{error:#}").contains("confines its writes"),
            "{error:#}"
        );

        settings.agent.kind = AgentKind::Codex;
        settings.validate().expect("codex confines its writes");
    }
    #[test]
    fn the_environment_is_an_allowlist_not_a_denylist() {
        let agent = AgentConfig::default();
        // The model providers need their credentials.
        assert!(agent.passes_allowlist("ANTHROPIC_API_KEY"));
        assert!(agent.passes_allowlist("OPENAI_API_KEY"));
        // Bot credentials do not reach the model or the tools it can run.
        assert!(!agent.passes_allowlist("GH_TOKEN"));
        assert!(!agent.passes_allowlist("GITHUB_TOKEN"));
        assert!(!agent.passes_allowlist("LARK_APP_SECRET"));
        assert!(!agent.passes_allowlist("FEISHU_TOKEN"));
        assert!(!agent.passes_allowlist("GIT_ASKPASS"));
        // An arbitrary variable is excluded, and so is one that ends in a secret-looking word: this
        // is the property that a denylist would not have.
        assert!(!agent.passes_allowlist("AWS_SECRET_ACCESS_KEY"));
        assert!(!agent.passes_allowlist("SOME_UNLISTED_TOKEN"));
        assert!(!agent.passes_allowlist("LD_PRELOAD"));
    }
    #[test]
    fn the_intent_vocabulary_has_to_be_usable() {
        let dir = tempfile::tempdir().unwrap();
        let checkout = dir.path().join("checkout");
        std::fs::create_dir_all(&checkout).unwrap();
        let mut settings = Settings {
            checkout,
            state_dir: dir.path().join("state"),
            ..Settings::default()
        };

        // An intent without a description is not a definition.
        settings.triage.intents.push(crate::config::IntentSpec {
            name: "performance_regression".into(),
            description: "  ".into(),
        });
        let error = settings
            .validate()
            .expect_err("an intent without a description is unusable");
        assert!(format!("{error:#}").contains("description"), "{error:#}");

        // The same name twice is a mistake the operator has to see.
        settings.triage.intents.pop();
        settings.triage.intents.push(crate::config::IntentSpec {
            name: "question".into(),
            description: "a question".into(),
        });
        let error = settings
            .validate()
            .expect_err("the same intent twice is a mistake");
        assert!(format!("{error:#}").contains("twice"), "{error:#}");

        // A name the model cannot write is not a name.
        settings.triage.intents.pop();
        settings.triage.intents.push(crate::config::IntentSpec {
            name: "Performance Regression".into(),
            description: "a regression".into(),
        });
        let error = settings
            .validate()
            .expect_err("a name with spaces is not writable");
        assert!(format!("{error:#}").contains("intent name"), "{error:#}");

        // Without `other` the model cannot say that a message is noise.
        settings.triage.intents.pop();
        settings
            .triage
            .intents
            .retain(|intent| intent.name != "other");
        let error = settings
            .validate()
            .expect_err("the vocabulary needs the noise answer");
        assert!(format!("{error:#}").contains("other"), "{error:#}");
    }

    #[test]
    fn a_new_intent_is_offered_and_not_yet_handled() {
        let mut settings = Settings::default();
        settings.triage.intents.push(crate::config::IntentSpec {
            name: "performance_regression".into(),
            description: "a change that made something slower".into(),
        });
        assert!(settings.triage.knows_intent("performance_regression"));
        // The kinds this build acts on did not change.
        assert!(settings.triage.handles(IntentCategory::BugReport));
        assert!(settings.triage.handles(IntentCategory::FeatureRequest));
        assert!(settings.triage.handles(IntentCategory::Question));
        assert!(!settings.triage.handles(IntentCategory::Other));
    }

    #[test]
    fn the_pull_request_settings_have_to_name_accounts_that_can_act() {
        let dir = tempfile::tempdir().unwrap();
        let checkout = dir.path().join("checkout");
        std::fs::create_dir_all(&checkout).unwrap();
        let mut settings = Settings {
            checkout,
            state_dir: dir.path().join("state"),
            ..Settings::default()
        };
        settings.github.enabled = true;
        settings.github.repository = "oceanbase/powercontext".into();
        settings.github.bot_login = "pc-mate[bot]".into();
        settings.github.maintainers = vec!["alice".into()];
        settings.github.pull_request.enabled = true;

        // The switch alone opens nothing.
        let error = settings
            .validate()
            .expect_err("a pull request needs the account that opens it");
        assert!(format!("{error:#}").contains("submitter"), "{error:#}");

        // The reviewer may not be the author: GitHub refuses such a review request.
        settings.github.pull_request.submitter = "pc-mate[bot]".into();
        settings.github.pull_request.reviewers = vec!["reviewer-bot".into(), "PC-MATE[bot]".into()];
        let error = settings
            .validate()
            .expect_err("the reviewer may not be the author");
        assert!(
            format!("{error:#}").contains("different account"),
            "{error:#}"
        );

        // Without a token of its own the pull request is the App bot's.
        settings.github.pull_request.reviewers = vec!["reviewer-bot".into(), "maintainer".into()];
        settings.github.pull_request.submitter = "someone-else".into();
        let error = settings
            .validate()
            .expect_err("the pull request would be the bot's, not the submitter's");
        assert!(format!("{error:#}").contains("App bot"), "{error:#}");

        // The submitter's own token makes the pull request the submitter's.
        settings.github.pull_request.submitter = "someone-else".into();
        let token_env = "PC_MATE_TEST_SETTINGS_SUBMITTER_TOKEN";
        settings.github.pull_request.submitter_token_env = token_env.into();
        std::env::remove_var(token_env);
        assert!(settings
            .validate()
            .unwrap_err()
            .to_string()
            .contains(token_env));
        std::env::set_var(token_env, "   ");
        assert!(settings
            .validate()
            .unwrap_err()
            .to_string()
            .contains(token_env));
        std::env::set_var(token_env, "test-token");
        settings
            .validate()
            .expect("the submitter's own token is enough");
        std::env::remove_var(token_env);
        settings
            .github
            .pull_request
            .reviewers
            .push(" Maintainer ".into());
        assert!(settings
            .validate()
            .unwrap_err()
            .to_string()
            .contains("duplicate login"));
    }

    #[test]
    fn a_pull_request_needs_the_branch_on_the_remote() {
        let mut settings = Settings::default();
        settings.github.enabled = true;
        settings.operator.enabled = true;
        settings.operator.push = false;
        settings.github.pull_request.enabled = true;
        let error = settings
            .validate_pull_request()
            .expect_err("a pull request without a push would point at no branch");
        assert!(error.to_string().contains("operator.push"), "{error}");
    }

    #[test]
    fn pull_request_reviewers_load_as_a_list_and_accept_an_existing_single_login() {
        for (yaml, expected) in [
            ("reviewers: [alice, bob]", vec!["alice", "bob"]),
            ("reviewer: alice", vec!["alice"]),
            ("reviewer: ''", vec![]),
            ("{}", vec![]),
        ] {
            let config: PullRequestConfig = serde_yaml::from_str(yaml).unwrap();
            assert_eq!(config.reviewers, expected);
        }
    }

    #[test]
    fn a_named_submitter_token_is_checked_even_when_the_pull_request_stage_is_off() {
        let mut settings = Settings::default();
        settings.github.enabled = true;
        settings.github.repository = "oceanbase/powercontext".into();
        settings.github.bot_login = "pc-mate[bot]".into();
        settings.github.maintainers = vec!["maintainer".into()];
        settings.github.pull_request.enabled = false;
        let token_env = "PC_MATE_TEST_OFF_STAGE_SUBMITTER_TOKEN";
        settings.github.pull_request.submitter_token_env = token_env.into();

        // The credential reads the issues this installation polls, so it is checked at startup
        // even when the pull request stage itself is off.
        std::env::remove_var(token_env);
        let error = settings
            .validate()
            .expect_err("the named token has to be present");
        assert!(format!("{error:#}").contains(token_env), "{error:#}");
        std::env::set_var(token_env, "   ");
        assert!(settings
            .validate()
            .unwrap_err()
            .to_string()
            .contains(token_env));
        std::env::set_var(token_env, "test-token");
        settings.validate().expect("the named token is present");
        std::env::remove_var(token_env);
    }
}
