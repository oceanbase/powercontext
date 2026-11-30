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

use crate::model::TriageCategory;
use crate::model::TriageMode;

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
                "SSH_AUTH_SOCK".into(),
                "SSH_AGENT_PID".into(),
                "GH_TOKEN".into(),
                "GITHUB_TOKEN".into(),
                "LARK_APP_ID".into(),
                "LARK_APP_SECRET".into(),
            ],
            env_passthrough_prefixes: vec![
                "ANTHROPIC_".into(),
                "OPENAI_".into(),
                "CLAUDE_".into(),
                "CODEX_".into(),
                "GH_".into(),
                "GITHUB_".into(),
                "GIT_".into(),
                "GCM_".into(),
                "LARK_".into(),
                "FEISHU_".into(),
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
    pub cli: String,
    pub poll_seconds: u64,
    pub allowed: Vec<String>,
    pub ignore_labels: Vec<String>,
    pub baseline_on_first_run: bool,
    pub max_open_issues: usize,
    pub triage_open_issues: bool,
}

impl Default for GithubConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            repository: String::new(),
            cli: "gh".into(),
            poll_seconds: 60,
            allowed: Vec::new(),
            ignore_labels: vec!["wontfix".into(), "duplicate".into(), "invalid".into()],
            baseline_on_first_run: true,
            max_open_issues: 50,
            triage_open_issues: true,
        }
    }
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
    pub allowed: Vec<String>,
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
            allowed: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct TriageConfig {
    pub enabled: bool,
    pub mode: TriageMode,
    pub categories: Vec<TriageCategory>,
    pub auto_label: bool,
    pub allow_community: bool,
    pub max_reply_chars: usize,
    pub guidelines: String,
    pub website_urls: Vec<String>,
    pub website_refresh_hours: u64,
    pub website_max_chars: usize,
    pub keynotes_summary_entries: usize,
}

impl Default for TriageConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            mode: TriageMode::Observe,
            categories: vec![
                TriageCategory::BugReport,
                TriageCategory::FeatureRequest,
                TriageCategory::Question,
            ],
            auto_label: true,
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

/// Whether the bot produces an implementation proposal.
///
/// RFC 2919 excludes automatic code changes, merging and pull requests, so there is nothing to
/// configure beyond the switch itself: a proposal is handed to a person and the pipeline ends.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct ProposalConfig {
    /// When false the bot stops after triage and no plan is requested.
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

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct Settings {
    pub state_dir: PathBuf,
    pub checkout: PathBuf,
    pub agent: AgentConfig,
    pub github: GithubConfig,
    pub feishu: FeishuConfig,
    pub triage: TriageConfig,
    pub proposal: ProposalConfig,
    pub keynotes: KeynotesConfig,
    pub git: GitConfig,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            state_dir: PathBuf::from(".pc-maintainer"),
            checkout: PathBuf::from("."),
            agent: AgentConfig::default(),
            github: GithubConfig::default(),
            feishu: FeishuConfig::default(),
            triage: TriageConfig::default(),
            proposal: ProposalConfig::default(),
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
        settings.validate()?;
        Ok(settings)
    }

    pub fn validate(&self) -> Result<()> {
        if !self.checkout.is_dir() {
            bail!(
                "checkout directory does not exist: {}",
                self.checkout.display()
            );
        }
        if self.github.enabled {
            let repository = self.github.repository.trim();
            if !repository.contains('/') || repository.split('/').count() != 2 {
                bail!("github.repository must be owner/name");
            }
            if self.github.poll_seconds < 15 {
                bail!("github.pollSeconds must be at least 15");
            }
        }
        if self.feishu.enabled && self.feishu.chats.is_empty() && !self.feishu.direct_messages {
            bail!("feishu is enabled but neither chats nor directMessages is configured");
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
        r#"# pc-maintainer settings
# All durable state is plain JSON/Markdown under stateDir.
stateDir: "{state_dir}"
checkout: "{checkout}"

agent:
  kind: codex                 # claude | codex | opencode
  binary: ""                  # empty uses the agent's own name on PATH
  model: ""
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
    - GH_TOKEN
    - GITHUB_TOKEN
    - SSH_AUTH_SOCK
    - SSH_AGENT_PID
    - LARK_APP_ID
    - LARK_APP_SECRET
  envPassthroughPrefixes:
    - ANTHROPIC_
    - OPENAI_
    - CLAUDE_
    - CODEX_
    - GH_
    - GITHUB_
    - GIT_
    - GCM_
    - LARK_
    - FEISHU_

github:
  enabled: false
  repository: owner/name
  cli: gh
  pollSeconds: 60
  allowed: []
  ignoreLabels: [wontfix, duplicate, invalid]
  baselineOnFirstRun: true
  maxOpenIssues: 50
  triageOpenIssues: true

feishu:
  enabled: false
  cli: lark-cli
  chats: []
  directMessages: true
  botId: ""
  appId: ""
  allowed: []

triage:
  enabled: true
  mode: observe              # observe | reply | auto
  categories: [bug_report, feature_request, question]
  autoLabel: true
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

keynotes:
  enabled: true
  file: keynotes.md
  maxLines: 220
  pruneIntervalDays: 7
  staleDays: 90
  promoteThreshold: 3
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
            state_dir: dir.path().join(".pc-maintainer"),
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
    fn the_environment_is_an_allowlist_not_a_denylist() {
        let agent = AgentConfig::default();
        // Named secrets pass, by exact name or by their documented prefix.
        assert!(agent.passes_allowlist("GH_TOKEN"));
        assert!(agent.passes_allowlist("gh_token"));
        assert!(agent.passes_allowlist("ANTHROPIC_API_KEY"));
        // An arbitrary variable is excluded, and so is one that ends in a secret-looking word: this
        // is the property that a denylist would not have.
        assert!(!agent.passes_allowlist("AWS_SECRET_ACCESS_KEY"));
        assert!(!agent.passes_allowlist("SOME_UNLISTED_TOKEN"));
        assert!(!agent.passes_allowlist("LD_PRELOAD"));
    }
}
