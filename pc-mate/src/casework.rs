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

use anyhow::Result;

use crate::approvals::{ActionStatus, ActionTarget, PendingAction};
use crate::channels::FeishuSource;
use crate::config::{GithubWriteMode, Settings};
use crate::domain::IntentMode;
use crate::runtime_state::StateStore;
use crate::site::SiteCache;
use crate::store::Store;
use crate::util::truncate_chars;

/// The notices a public write waits for.
///
/// The supervisor owns the pipeline: it takes the messages in, decides what they mean, and runs
/// the work. What is left here is the one thing the supervisor does not decide — whether a GitHub
/// comment may be published. A public write is a write, so it becomes an action that a person
/// approves, and this module keeps asking until the notice arrives.
pub struct Workflow {
    settings: Arc<Settings>,
    state: Arc<StateStore>,
    store: Arc<Store>,
    site: SiteCache,
}

impl Workflow {
    pub fn new(settings: Arc<Settings>, state: Arc<StateStore>, store: Arc<Store>) -> Self {
        Self {
            site: SiteCache::from_settings(&settings),
            settings,
            state,
            store,
        }
    }

    /// The cached context of the configured websites.
    pub async fn refresh_site(&self, force: bool) -> SiteCacheRefresh {
        let context = self.site.context(force).await;
        for warning in &context.warnings {
            let _ = self.state.append_main_log(&format!("site: {warning}"));
        }
        SiteCacheRefresh {
            warnings: context.warnings,
        }
    }

    /// Ask again for the approvals whose notice did not arrive.
    pub async fn retry_approval_notices(&self) -> Result<()> {
        if !self.settings.github.enabled
            || !matches!(self.settings.github.write_mode, GithubWriteMode::Approved)
            || matches!(self.settings.triage.mode, IntentMode::Observe)
            || !self.settings.feishu.enabled
        {
            return Ok(());
        }
        if let Some(chat) = self.settings.approval_chat() {
            for action in self.store.outstanding_notices(chat)? {
                self.notify_approval(&action).await;
            }
        }
        Ok(())
    }

    /// Deliver persisted creation results independently of the maintainer's approval reply.
    pub async fn deliver_issue_results(&self) -> Result<()> {
        if !self.settings.feishu.enabled {
            return Ok(());
        }
        let source = FeishuSource::from_settings(&self.settings);
        let mut delivery_error = None;
        for action in self.store.outstanding_issue_results()? {
            let ActionTarget::GithubIssue {
                origin: Some(origin),
                requester,
                english,
                ..
            } = &action.target
            else {
                continue;
            };
            let text = issue_result_text(action.status, action.remote_id.as_deref(), *english);
            let Some(text) = text else {
                continue;
            };
            let result = source
                .reply_issue_result(
                    origin,
                    requester.as_deref().unwrap_or(""),
                    &action.id,
                    &text,
                )
                .await
                .and_then(|_| self.store.record_notice(&action, "issue-result"));
            if let Err(error) = result {
                delivery_error.get_or_insert(error);
            }
        }
        delivery_error.map_or(Ok(()), Err)
    }

    /// Ask a person to approve one public write.
    pub async fn notify_approval(&self, action: &PendingAction) {
        let Some(chat) = self.settings.approval_chat() else {
            return;
        };
        let result = FeishuSource::from_settings(&self.settings)
            .send_to_chat(chat, &approval_message(action))
            .await
            .and_then(|_| self.store.record_notice(action, chat));
        if let Err(error) = result {
            let _ = self.state.append_main_log(&format!(
                "approval request for {} failed: {error:#}",
                action.id
            ));
        }
    }
}

fn approval_message(action: &PendingAction) -> String {
    format!(
        "待审批 GitHub 写入\n动作：{}\n问题：{}（版本 {}）\n目标：{}\n\n完整正文：\n{}\n\n回复以下整行（不要加引号或反引号）：\n确认写入 {} {}",
        action.id,
        action.case_id,
        action.case_version,
        action.target.describe(),
        action.content.trim(),
        action.id,
        action.token(),
    )
}

/// The approval chat is the review surface, so an action must be short enough to show in full.
/// Truncating here changes what gets published, and the hash binds the truncated text; nothing
/// can be approved that the reviewer could not read.
const MAX_APPROVAL_TEXT_CHARS: usize = 6000;

/// The result notification for a creation attempt, in the language the request was written in.
fn issue_result_text(
    status: ActionStatus,
    remote_id: Option<&str>,
    english: bool,
) -> Option<String> {
    Some(match status {
        ActionStatus::Sent => match (remote_id, english) {
            (Some(url), true) => format!("GitHub issue created: {url}"),
            (Some(url), false) => format!("GitHub Issue 已创建：{url}"),
            (None, true) => "GitHub confirmed the issue, but returned no link.".to_string(),
            (None, false) => "GitHub 已确认创建 Issue，但未返回链接。".to_string(),
        },
        ActionStatus::Failed if english => {
            "Creating the GitHub issue failed. A maintainer will check it.".to_string()
        }
        ActionStatus::Failed => "创建 GitHub Issue 失败，等待维护者处理。".to_string(),
        ActionStatus::Unknown if english => {
            "The GitHub issue result is unknown. A maintainer will verify it.".to_string()
        }
        ActionStatus::Unknown => "GitHub Issue 创建结果未知，等待维护者核对。".to_string(),
        ActionStatus::Cancelled if english => "The GitHub issue request was withdrawn.".to_string(),
        ActionStatus::Cancelled => "GitHub Issue 建单请求已撤回。".to_string(),
        _ => return None,
    })
}

/// The text of an action, bounded so the reviewer can read all of it.
pub fn bounded_action_text(text: &str) -> String {
    if text.chars().count() <= MAX_APPROVAL_TEXT_CHARS {
        return text.to_string();
    }
    const NOTE: &str = "\n\n[pc-mate: text truncated to fit the approval message]";
    let budget = MAX_APPROVAL_TEXT_CHARS.saturating_sub(NOTE.chars().count());
    format!("{}{NOTE}", truncate_chars(text, budget))
}

#[derive(Debug, Clone, Default)]
pub struct SiteCacheRefresh {
    pub warnings: Vec<String>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_result_notification_follows_the_request_language() {
        let url = Some("https://example.test/issues/1");
        assert_eq!(
            issue_result_text(ActionStatus::Sent, url, true).as_deref(),
            Some("GitHub issue created: https://example.test/issues/1")
        );
        assert_eq!(
            issue_result_text(ActionStatus::Sent, url, false).as_deref(),
            Some("GitHub Issue 已创建：https://example.test/issues/1")
        );
        assert_eq!(
            issue_result_text(ActionStatus::Failed, None, true).as_deref(),
            Some("Creating the GitHub issue failed. A maintainer will check it.")
        );
        assert_eq!(
            issue_result_text(ActionStatus::Unknown, None, false).as_deref(),
            Some("GitHub Issue 创建结果未知，等待维护者核对。")
        );
        assert_eq!(issue_result_text(ActionStatus::Pending, None, true), None);
    }
}
