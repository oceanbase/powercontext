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
            read_only_timeout_seconds: 300,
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
    /// Actors allowed to resolve a case or approve a public write.
    pub maintainers: Vec<String>,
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
            triage_open_issues: true,
            app_id: 0,
            installation_id: 0,
            private_key_path: PathBuf::new(),
            api_base: "https://api.github.com".into(),
            bot_login: String::new(),
            write_mode: GithubWriteMode::Off,
            maintainers: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum GithubWriteMode {
    /// M1: no GitHub issue, comment or label may be created.
    Off,
    /// M2: every GitHub write is an approved pending action.
    Approved,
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
    pub categories: Vec<IntentCategory>,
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
            categories: vec![
                IntentCategory::BugReport,
                IntentCategory::FeatureRequest,
                IntentCategory::Question,
            ],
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
}

impl Default for OperatorConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            branch_prefix: "pc-mate/".into(),
            push: true,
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
}

impl Default for SupervisorConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            batch_window_seconds: 45,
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
        if self.feishu.enabled && self.feishu.chats.is_empty() && !self.feishu.direct_messages {
            bail!("feishu is enabled but neither chats nor directMessages is configured");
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

    pub fn state_path(&self) -> PathBuf {
        self.state_dir.clone()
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
# SQLite under stateDir is the recovery source; JSON/Markdown files are readable mirrors.
stateDir: "{state_dir}"
checkout: "{checkout}"

agent:
  # claude | codex | opencode. `opencode` cannot restrict its own tools, so it only works with
  # `pc-mate run --write`; every read-only path refuses it.
  kind: codex
  binary: ""                  # empty uses the agent's own name on PATH
  model: ""                   # empty uses the agent's own default
  extraArgs: []
  readOnlyTimeoutSeconds: 300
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
  triageOpenIssues: true
  appId: 0
  installationId: 0
  privateKeyPath: ""
  apiBase: https://api.github.com
  botLogin: ""
  writeMode: off               # off | approved
  maintainers: []

# M2 GitHub writes are requested here. This chat holds the exact text and the approval token,
# so it must be a private maintainer channel, not a public community group.
feishu:
  enabled: false
  cli: lark-cli
  chats: []
  directMessages: true
  botId: ""
  appId: ""
  allowed: []
  maintainers: []
  approvalChat: ""

powercontext:
  enabled: false
  baseUrl: http://127.0.0.1:8000
  scopeId: ""
  tokenEnv: POWERCONTEXT_TOKEN
  maxBytes: 8000
  includeCode: false
  includeDocuments: true  # set false for a Server without the knowledge-base plugin
  timeoutSeconds: 30

triage:
  enabled: true
  mode: observe              # observe | response | auto
  categories: [bug_report, feature_request, question]
  autoLabel: false
  allowCommunity: true
  maxReplyChars: 4000
  guidelines: ""
  websiteUrls:
    - https://powercontext.oceanbase.io/
  websiteRefreshHours: 24
  websiteMaxChars: 20000
  keynotesSummaryEntries: 20

proposal:
  enabled: true

operator:
  # An accepted bug/feature runs the agent with write access inside its own Git worktree under
  # `stateDir/work/<case>`, never in the shared checkout. The controller commits the result and
  # keeps it local: push, pull request and merge stay manual. Only `triage.mode: auto` reaches it.
  enabled: true
  branchPrefix: pc-mate/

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
}
