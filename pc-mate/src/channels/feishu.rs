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
use std::process::Stdio;
use std::time::Duration;

use anyhow::{anyhow, Context, Result};
use chrono::Utc;
use serde_json::Value;
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::process::{Child, Command};
use tokio::sync::mpsc;

use crate::config::{FeishuConfig, Settings};
use crate::domain::{short_hash, InboundEvent};
use crate::util::{apply_env, format_error, parse_time, run_command};

#[derive(Clone)]
pub struct FeishuSource {
    config: FeishuConfig,
    env: BTreeMap<OsString, OsString>,
    checkout: std::path::PathBuf,
}

pub struct FeishuEventStream {
    child: Child,
    receiver: mpsc::Receiver<Result<InboundEvent>>,
}

impl FeishuSource {
    pub fn from_settings(settings: &Settings) -> Self {
        // The lark-cli needs its app credentials but not the rest of the process environment.
        // Keep the agent's base allowlist and add only LARK_/FEISHU_ variables.
        let mut env = crate::config::AgentConfig::default().environment();
        env.retain(|key, _| {
            let name = key.to_string_lossy().to_ascii_uppercase();
            !name.starts_with("ANTHROPIC_")
                && !name.starts_with("OPENAI_")
                && !name.starts_with("CLAUDE_")
                && !name.starts_with("CODEX_")
        });
        for (key, value) in std::env::vars_os() {
            let name = key.to_string_lossy().to_ascii_uppercase();
            if name.starts_with("LARK_") || name.starts_with("FEISHU_") {
                env.insert(key, value);
            }
        }
        Self {
            config: settings.feishu.clone(),
            env,
            checkout: settings.checkout.clone(),
        }
    }

    pub fn new(
        config: FeishuConfig,
        env: BTreeMap<OsString, OsString>,
        checkout: std::path::PathBuf,
    ) -> Self {
        Self {
            config,
            env,
            checkout,
        }
    }

    pub async fn start(&self) -> Result<FeishuEventStream> {
        let mut command = Command::new(&self.config.cli);
        command
            .args(["event", "consume", "im.message.receive_v1", "--as", "bot"])
            .current_dir(&self.checkout)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        // The consumer is long-lived, so it must not inherit the controller's environment: the
        // model-provider keys `from_settings` filters out would otherwise stay reachable for the
        // whole process lifetime. `apply_env` clears before applying, exactly like the reply path.
        apply_env(&mut command, Some(&self.env));
        let mut child = command
            .spawn()
            .with_context(|| format!("spawn {} event consume", self.config.cli))?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| anyhow!("lark-cli stdout unavailable"))?;
        let stderr = child
            .stderr
            .take()
            .ok_or_else(|| anyhow!("lark-cli stderr unavailable"))?;
        let config = self.config.clone();
        let (sender, receiver) = mpsc::channel(64);
        tokio::spawn(async move {
            let mut lines = BufReader::new(stdout).lines();
            loop {
                match lines.next_line().await {
                    Ok(Some(line)) => {
                        let trimmed = line.trim();
                        if trimmed.is_empty() {
                            continue;
                        }
                        match serde_json::from_str::<Value>(trimmed) {
                            Ok(value) => {
                                if let Some(trigger) = parse_event(&value, &config) {
                                    if sender.send(Ok(trigger)).await.is_err() {
                                        break;
                                    }
                                }
                            }
                            Err(error) => {
                                tracing::debug!(
                                    target: "pc_mate::feishu",
                                    "ignored non-JSON event line: {error}"
                                );
                            }
                        }
                    }
                    Ok(None) => break,
                    Err(error) => {
                        let _ = sender.send(Err(anyhow!(error))).await;
                        break;
                    }
                }
            }
        });
        tokio::spawn(async move {
            let mut lines = BufReader::new(stderr).lines();
            while let Ok(Some(line)) = lines.next_line().await {
                tracing::debug!(target: "pc_mate::feishu", "{line}");
            }
        });
        Ok(FeishuEventStream { child, receiver })
    }

    pub async fn reply(&self, trigger: &InboundEvent, text: &str) -> Result<Option<String>> {
        self.reply_to_message(&trigger.channel, &trigger.id, &trigger.actor, text, false)
            .await
    }

    pub async fn reply_issue_result(
        &self,
        channel: &crate::domain::Channel,
        requester: &str,
        id: &str,
        text: &str,
    ) -> Result<Option<String>> {
        // The person who asked is mentioned, as an ordinary group reply does. A topic group would
        // otherwise get an unaddressed status message that nobody connects to their request.
        self.reply_to_message(channel, id, requester, text, channel.thread_id.is_some())
            .await
    }

    async fn reply_to_message(
        &self,
        channel: &crate::domain::Channel,
        event_id: &str,
        actor: &str,
        text: &str,
        in_thread: bool,
    ) -> Result<Option<String>> {
        let message_id = channel
            .message_id
            .as_deref()
            .ok_or_else(|| anyhow!("Feishu trigger has no message id"))?;
        let key = short_hash(&format!("{event_id}:{text}"));
        let args = reply_args(channel.direct, actor, message_id, &key);
        let body = reply_body(channel.direct, actor, text, &key, in_thread);
        let output = run_command(
            &self.config.cli,
            &args,
            &self.checkout,
            Some(&self.env),
            Some(&body),
            Duration::from_secs(60),
        )
        .await
        .context("send Feishu reply")?;
        if !output.success() {
            anyhow::bail!("lark-cli reply failed: {}", format_error(&output));
        }
        let id = serde_json::from_str::<Value>(output.stdout.trim())
            .ok()
            .and_then(|value| {
                value
                    .get("message_id")
                    .or_else(|| value.get("data").and_then(|data| data.get("message_id")))
                    .and_then(|value| value.as_str())
                    .map(str::to_string)
            });
        Ok(id)
    }

    /// Acknowledge a group mention without waiting for the model or sending a new message.
    pub async fn acknowledge_mention(&self, message_id: &str) -> Result<()> {
        let args = vec![
            "api".into(),
            "POST".into(),
            format!("/open-apis/im/v1/messages/{message_id}/reactions"),
            "--as".into(),
            "bot".into(),
            "--data".into(),
            "-".into(),
        ];
        let body = serde_json::json!({"reaction_type": {"emoji_type": "MeMeMe"}}).to_string();
        let output = run_command(
            &self.config.cli,
            &args,
            &self.checkout,
            Some(&self.env),
            Some(&body),
            Duration::from_secs(10),
        )
        .await
        .context("send Feishu mention reaction")?;
        if !output.success() {
            anyhow::bail!("Feishu mention reaction failed");
        }
        Ok(())
    }

    /// Download an image belonging to a particular Feishu message into a private scratch directory.
    pub(crate) async fn download_message_image(
        &self,
        message_id: &str,
        image_key: &str,
        directory: &std::path::Path,
        index: usize,
    ) -> Result<std::path::PathBuf> {
        const MAX_IMAGE_BYTES: u64 = 10 * 1024 * 1024;
        let name = format!("incoming-{index}.png");
        let args = vec![
            "im".into(),
            "+messages-resources-download".into(),
            "--message-id".into(),
            message_id.into(),
            "--file-key".into(),
            image_key.into(),
            "--type".into(),
            "image".into(),
            "--as".into(),
            "bot".into(),
            "--output".into(),
            name.clone(),
        ];
        let output = run_command(
            &self.config.cli,
            &args,
            directory,
            Some(&self.env),
            None,
            Duration::from_secs(30),
        )
        .await
        .context("download Feishu image")?;
        if !output.success() {
            anyhow::bail!("Feishu image download failed");
        }
        let path = directory.join(name);
        let metadata = tokio::fs::metadata(&path).await?;
        if !metadata.is_file() || metadata.len() == 0 || metadata.len() > MAX_IMAGE_BYTES {
            anyhow::bail!("Feishu image has an unsupported size");
        }
        use tokio::io::AsyncReadExt;
        let mut file = tokio::fs::File::open(&path).await?;
        let mut header = [0; 12];
        let count = file.read(&mut header).await?;
        let bytes = &header[..count];
        let extension = if bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
            "png"
        } else if bytes.starts_with(b"\xff\xd8\xff") {
            "jpg"
        } else if bytes.starts_with(b"GIF87a") || bytes.starts_with(b"GIF89a") {
            "gif"
        } else if bytes.len() >= 12 && bytes.starts_with(b"RIFF") && &bytes[8..12] == b"WEBP" {
            "webp"
        } else {
            anyhow::bail!("Feishu image has an unsupported format");
        };
        drop(file);
        let final_path = directory.join(format!("image-{index}.{extension}"));
        tokio::fs::rename(path, &final_path).await?;
        Ok(final_path)
    }

    /// Send an approval request to the configured maintainer chat. This is not a GitHub write and
    /// does not require the GitHub approval it is asking for.
    pub async fn send_to_chat(&self, chat_id: &str, text: &str) -> Result<Option<String>> {
        let key = short_hash(&format!("approval:{chat_id}:{text}"));
        let args = chat_args(chat_id);
        let body = chat_body(chat_id, text, &key);
        let output = run_command(
            &self.config.cli,
            &args,
            &self.checkout,
            Some(&self.env),
            Some(&body),
            Duration::from_secs(60),
        )
        .await
        .context("send Feishu approval request")?;
        if !output.success() {
            anyhow::bail!("lark-cli send failed: {}", format_error(&output));
        }
        let id = serde_json::from_str::<Value>(output.stdout.trim())
            .ok()
            .and_then(|value| {
                value
                    .get("message_id")
                    .or_else(|| value.get("data").and_then(|data| data.get("message_id")))
                    .and_then(|value| value.as_str())
                    .map(str::to_string)
            });
        Ok(id)
    }
}

impl FeishuEventStream {
    pub async fn next(&mut self) -> Option<Result<InboundEvent>> {
        self.receiver.recv().await
    }

    pub async fn close(&mut self) {
        self.child.stdin.take();
        match tokio::time::timeout(Duration::from_secs(5), self.child.wait()).await {
            Ok(_) => {}
            Err(_) => {
                let _ = self.child.start_kill();
                let _ = self.child.wait().await;
            }
        }
    }
}

impl Drop for FeishuEventStream {
    fn drop(&mut self) {
        let _ = self.child.start_kill();
    }
}

/// The payload itself must never be an argv value: a leading `@path` would be expanded by the CLI
/// into a file read. Use the generic API with `--data -` so the body arrives on stdin; the shortcut
/// flags such as `--markdown -` are not stdin markers and would publish the literal dash.
fn reply_args(_direct: bool, _actor: &str, message_id: &str, _key: &str) -> Vec<String> {
    // Replying to the original message works in a group and in a direct chat, and it needs no
    // `receive_id`. A direct reply used to be addressed with the trigger's actor, which is empty
    // when the queued message has no work item, so the send was rejected and retried for ever.
    vec![
        "api".into(),
        "POST".into(),
        format!("/open-apis/im/v1/messages/{message_id}/reply"),
        "--as".into(),
        "bot".into(),
        "--data".into(),
        "-".into(),
    ]
}

fn reply_body(direct: bool, actor: &str, text: &str, key: &str, in_thread: bool) -> String {
    let markdown = serde_json::json!({"tag": "md", "text": protect_identifiers(text)});
    let actor = actor.trim();
    let paragraphs = if !direct && !actor.is_empty() && !actor.eq_ignore_ascii_case("all") {
        // Feishu requires a Markdown node to occupy its own paragraph.
        serde_json::json!([[{"tag": "at", "user_id": actor}], [markdown]])
    } else {
        serde_json::json!([[markdown]])
    };
    let content = serde_json::json!({"zh_cn": {"content": paragraphs}}).to_string();
    let mut body = serde_json::json!({
        "msg_type": "post",
        "content": content,
        "uuid": format!("pc-mate-{key}"),
    });
    // Group responses must land in the chat timeline. Feishu's reply_in_thread=true hides the
    // response in a side thread, which users experience as "the bot did not answer".
    if in_thread {
        body["reply_in_thread"] = Value::Bool(true);
    }
    body.to_string()
}

/// Write an identifier that contains an underscore as a code span.
///
/// Feishu renders the markdown of a `post` message itself, and its renderer reads an underscore
/// inside a word as the start of an emphasis: `scope_id` arrives as "scope_" followed by "id",
/// with the underscore gone. A code span is the one form that renderer keeps literal, so the
/// identifier is written as one.
///
/// Only an underscore between two word characters is treated as part of an identifier. An
/// underscore at the edge of a word is markdown emphasis, which the model may have meant, and
/// text that is already code, a fenced block, a link label or part of a URL is left as it is.
fn protect_identifiers(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::with_capacity(text.len());
    let mut index = 0;
    while index < chars.len() {
        // Code is copied as it is: a fenced block and a code span both hold the text verbatim.
        if chars[index] == '`' {
            let fence = chars[index..].iter().take_while(|ch| **ch == '`').count();
            let mut scan = index + fence;
            let mut end = chars.len();
            while scan < chars.len() {
                if chars[scan] == '`' {
                    let run = chars[scan..].iter().take_while(|ch| **ch == '`').count();
                    if run >= fence {
                        end = scan + fence;
                        break;
                    }
                    scan += run;
                    continue;
                }
                scan += 1;
            }
            out.extend(&chars[index..end]);
            index = end;
            continue;
        }
        if chars[index].is_alphanumeric() || chars[index] == '_' {
            let start = index;
            while index < chars.len() && is_identifier_char(chars[index]) {
                index += 1;
            }
            // A trailing dot or dash belongs to the sentence, not to the identifier.
            let mut core_end = index;
            while core_end > start && (chars[core_end - 1] == '.' || chars[core_end - 1] == '-') {
                core_end -= 1;
            }
            let core: String = chars[start..core_end].iter().collect();
            let suffix: String = chars[core_end..index].iter().collect();
            if has_intraword_underscore(&core) && !in_a_url(&out) && !is_link_label(&chars, index) {
                out.push('`');
                out.push_str(&core);
                out.push('`');
            } else {
                out.push_str(&core);
            }
            out.push_str(&suffix);
            continue;
        }
        out.push(chars[index]);
        index += 1;
    }
    out
}

/// Whether a character can be part of an identifier.
fn is_identifier_char(ch: char) -> bool {
    ch.is_alphanumeric() || ch == '_' || ch == '.' || ch == '-'
}

/// Whether the identifier carries an underscore between two word characters.
fn has_intraword_underscore(core: &str) -> bool {
    let chars: Vec<char> = core.chars().collect();
    chars.iter().enumerate().any(|(index, ch)| {
        *ch == '_'
            && index > 0
            && index + 1 < chars.len()
            && chars[index - 1].is_alphanumeric()
            && chars[index + 1].is_alphanumeric()
    })
}

/// Whether the text written so far ends inside a URL.
fn in_a_url(out: &str) -> bool {
    out.rsplit(|ch: char| ch.is_whitespace())
        .next()
        .is_some_and(|token| token.contains("://"))
}

/// Whether the identifier is the label of a link, which the markdown owns.
fn is_link_label(chars: &[char], index: usize) -> bool {
    chars.get(index) == Some(&']') && chars.get(index + 1) == Some(&'(')
}

fn chat_args(_chat_id: &str) -> Vec<String> {
    vec![
        "api".into(),
        "POST".into(),
        "/open-apis/im/v1/messages".into(),
        "--as".into(),
        "bot".into(),
        "--params".into(),
        "{\"receive_id_type\":\"chat_id\"}".into(),
        "--data".into(),
        "-".into(),
    ]
}

fn chat_body(chat_id: &str, text: &str, key: &str) -> String {
    serde_json::json!({
        "receive_id": chat_id,
        "msg_type": "text",
        "content": serde_json::json!({"text": text}).to_string(),
        "uuid": format!("pc-mate-{key}"),
    })
    .to_string()
}

pub fn parse_event(value: &Value, config: &FeishuConfig) -> Option<InboundEvent> {
    let event = value.get("event").unwrap_or(value);
    let message = event.get("message").unwrap_or(event);
    let sender = event.get("sender").or_else(|| message.get("sender"));

    let sender_type = sender
        .and_then(|sender| sender.get("sender_type"))
        .or_else(|| message.get("sender_type"))
        .and_then(Value::as_str)
        .unwrap_or("");
    if matches!(sender_type.to_ascii_lowercase().as_str(), "bot" | "app") {
        return None;
    }
    let sender_id = sender
        .and_then(|sender| sender.get("sender_id"))
        .and_then(|id| id.get("open_id").or_else(|| id.get("user_id")))
        .and_then(Value::as_str)
        .or_else(|| message.get("sender_id").and_then(Value::as_str))
        .unwrap_or("")
        .to_string();
    if sender_id.is_empty() {
        return None;
    }
    if !config.bot_id.is_empty() && sender_id.eq_ignore_ascii_case(&config.bot_id) {
        return None;
    }
    if !config.app_id.is_empty() && sender_id.eq_ignore_ascii_case(&config.app_id) {
        return None;
    }
    let chat_id = message.get("chat_id").and_then(Value::as_str)?;
    let chat_type = message
        .get("chat_type")
        .and_then(Value::as_str)
        .unwrap_or("");
    let direct = chat_type.eq_ignore_ascii_case("p2p");
    let open_group = chat_type.eq_ignore_ascii_case("group")
        && (config.all_group_members || config.is_task_chat(chat_id));
    if !config.allowed.is_empty()
        && !open_group
        && !config
            .allowed
            .iter()
            .any(|allowed| allowed.eq_ignore_ascii_case(&sender_id))
    {
        return None;
    }

    let approval_chat = !config.approval_chat.trim().is_empty()
        && chat_id.eq_ignore_ascii_case(config.approval_chat.trim());
    if !direct {
        if !open_group
            && !config
                .chats
                .iter()
                .any(|chat| chat.chat_id.eq_ignore_ascii_case(chat_id))
            && !approval_chat
        {
            return None;
        }
    } else if !config.direct_messages {
        return None;
    }
    if message
        .get("message_type")
        .and_then(Value::as_str)
        // lark-cli renders rich-text posts to plain text, including messages in topic groups.
        .map(|kind| !matches!(kind, "text" | "post" | "image"))
        .unwrap_or(false)
    {
        return None;
    }

    let message_id = message
        .get("message_id")
        .or_else(|| event.get("message_id"))
        .and_then(Value::as_str)?;
    let raw = extract_text(message.get("content").or_else(|| event.get("content")));
    if message.get("message_type").and_then(Value::as_str) == Some("image")
        && !crate::feishu_images::has_image_marker(&raw)
    {
        return None;
    }
    let mentions = message
        .get("mentions")
        .or_else(|| event.get("mentions"))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    // Without a configured bot identity there is no way to tell the bot's mention from a mention of
    // any other group member, so the mention path fails closed. Direct messages do not depend on it.
    let bot_identity = !config.bot_id.is_empty() || !config.app_id.is_empty();
    let mentioned = bot_identity
        && mentions.iter().any(|mention| {
            let id = mention_id(mention).unwrap_or("");
            (!config.bot_id.is_empty() && id.eq_ignore_ascii_case(&config.bot_id))
                || (!config.app_id.is_empty() && id.eq_ignore_ascii_case(&config.app_id))
        });
    // Structured mention metadata is authoritative when the transport sends it: a mention that
    // identifies another user means the message was addressed to that user, not to this bot. Some
    // transports (notably `lark-cli event consume`) flatten the callback and drop the `mentions`
    // array, and only for those is the configured display name the evidence. The name must stand
    // alone in the text, so `@ClawBotHelper` is not read as a mention of `ClawBot`.
    let display_mention = if mentions.is_empty() {
        find_exact_mention(&raw, config.bot_name.trim())
    } else {
        None
    };
    let addressed_by_display_name = bot_identity && display_mention.is_some();
    let root_id = message
        .get("root_id")
        .or_else(|| event.get("root_id"))
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty() && !direct)
        .map(str::to_string);
    let topic_id = message
        .get("thread_id")
        .or_else(|| event.get("thread_id"))
        .and_then(Value::as_str)
        .filter(|id| !id.is_empty() && !direct)
        .map(str::to_string)
        // Some callbacks omit the native topic id on replies. The root is still stable; the app
        // admits it only when the bot was previously addressed on that conversation.
        .or_else(|| root_id.as_ref().map(|root| format!("root:{root}")));
    // The application checks that this topic was activated before storing or processing an
    // unaddressed candidate. Other group messages never enter the pipeline.
    let topic_candidate = config.topic_followups && topic_id.is_some() && !approval_chat;
    if !direct && !mentioned && !addressed_by_display_name && !approval_chat && !topic_candidate {
        return None;
    }

    // The command is read from the message with the bot's own structured mention removed, before
    // `@_user_1` becomes a display name. Expanding first breaks parsing whenever that name has a
    // space: `@PC Mate 确认写入 …` loses only `@PC` and the rest is sent to model triage.
    let command = mentions.iter().fold(raw.clone(), |text, mention| {
        if !is_bot_mention(mention, config, bot_identity) {
            return text;
        }
        if let Some(key) = mention
            .get("key")
            .and_then(Value::as_str)
            .filter(|key| !key.is_empty())
        {
            if text.contains(key) {
                return text.replace(key, "");
            }
        }
        // Processed CLI events already expanded the leading mention into the display name.
        if let Some(name) = mention.get("name").and_then(Value::as_str) {
            if let Some(rest) = text.trim_start().strip_prefix(&format!("@{name}")) {
                if rest.starts_with(char::is_whitespace) {
                    return rest.trim_start().to_owned();
                }
            }
        }
        text
    });
    // Flattened events have no structured mention to strip, so the exact text mention goes here.
    let command = if let Some((start, end)) = display_mention {
        let mut text = command.to_string();
        text.replace_range(start..end, "");
        text.trim_start().to_string()
    } else {
        command
    };
    if !direct
        && !mentioned
        && approval_chat
        && crate::approvals::parse_approval(&command).is_none()
        && crate::case::parse_confirmation(&command).is_none()
    {
        return None;
    }
    let mut text = raw;
    for mention in &mentions {
        let Some(key) = mention.get("key").and_then(Value::as_str) else {
            continue;
        };
        let name = mention.get("name").and_then(Value::as_str).unwrap_or("bot");
        text = text.replace(key, &format!("@{name}"));
    }
    let text = text.trim().to_string();
    if text.is_empty() {
        return None;
    }
    if !direct {
        // A mention that carries no id cannot be resolved to a user, so its name is the only
        // evidence available; a mention that identifies another user is evidence against.
        let addressed_by_mention_name = bot_identity
            && mentions.iter().any(|mention| {
                if is_bot_mention(mention, config, bot_identity) || mention_id(mention).is_some() {
                    return false;
                }
                mention
                    .get("name")
                    .and_then(Value::as_str)
                    .map(|name| {
                        !name.trim().is_empty() && find_exact_mention(&text, name).is_some()
                    })
                    .unwrap_or(false)
            });
        if !mentioned
            && !addressed_by_mention_name
            && !addressed_by_display_name
            && !approval_chat
            && !topic_candidate
        {
            return None;
        }
    }

    let created = message
        .get("create_time")
        .or_else(|| event.get("create_time"))
        .map(|value| match value {
            Value::String(value) => value.clone(),
            Value::Number(value) => value.to_string(),
            _ => String::new(),
        })
        .unwrap_or_default();
    let at = if created.is_empty() {
        Utc::now()
    } else {
        parse_time(&created)
    };
    let url = message
        .get("message_app_link")
        .or_else(|| event.get("message_app_link"))
        .and_then(Value::as_str)
        .map(str::to_string);
    let mut trigger = InboundEvent::feishu(
        chat_id,
        message_id,
        &sender_id,
        &text,
        at,
        direct,
        direct || mentioned || addressed_by_display_name,
        url,
        root_id,
        Some(command.trim().to_string()).filter(|command| !command.is_empty()),
    );
    trigger.meta["feishu_group"] = Value::Bool(chat_type.eq_ignore_ascii_case("group"));
    if config.topic_followups {
        if let Some(topic_id) = topic_id {
            // Explicit requests and implicit conversation never share an active work item. In
            // particular, another participant's reply cannot steer an authorized coding task.
            let route = if trigger.addressed {
                "request"
            } else {
                "followup"
            };
            let root = trigger.channel.thread_id.as_deref().unwrap_or(message_id);
            trigger.channel.conversation_id = Some(format!("{chat_id}#{root}#{sender_id}#{route}"));
            trigger.channel.topic_id = Some(topic_id);
            trigger.threads = vec![crate::kernel::entities::ConversationRef::for_channel(
                &trigger.channel,
            )];
            trigger.meta["topic_followup"] = Value::Bool(!trigger.addressed);
        }
    }
    Some(trigger)
}

/// Whether this mention names the bot itself.
fn is_bot_mention(mention: &Value, config: &FeishuConfig, bot_identity: bool) -> bool {
    if !bot_identity {
        return false;
    }
    let id = mention_id(mention).unwrap_or("");
    (!config.bot_id.is_empty() && id.eq_ignore_ascii_case(&config.bot_id))
        || (!config.app_id.is_empty() && id.eq_ignore_ascii_case(&config.app_id))
}

/// The byte range of an exact `@name` mention in the text.
///
/// The name has to stand alone: a longer word that starts with the name (`@ClawBotHelper`) is not
/// a mention of `ClawBot`, and a name inside a word (`mail@ClawBot`) is not a mention either.
fn find_exact_mention(text: &str, name: &str) -> Option<(usize, usize)> {
    let name = name.trim();
    if name.is_empty() {
        return None;
    }
    let expected: Vec<char> = name.chars().flat_map(char::to_lowercase).collect();
    let name_length = name.chars().count();
    if expected.is_empty() {
        return None;
    }
    let chars: Vec<(usize, char)> = text.char_indices().collect();
    for (index, (offset, ch)) in chars.iter().enumerate() {
        if *ch != '@' {
            continue;
        }
        if index > 0 && is_name_char(chars[index - 1].1) {
            continue;
        }
        let rest: Vec<char> = chars[index + 1..]
            .iter()
            .flat_map(|(_, ch)| ch.to_lowercase())
            .collect();
        if rest.len() < expected.len() || rest[..expected.len()] != expected[..] {
            continue;
        }
        let after = index + 1 + name_length;
        if chars
            .get(after)
            .map(|(_, ch)| is_name_char(*ch))
            .unwrap_or(false)
        {
            continue;
        }
        let end = chars
            .get(after)
            .map(|(offset, _)| *offset)
            .unwrap_or(text.len());
        return Some((*offset, end));
    }
    None
}

/// Whether a character can continue a name.
fn is_name_char(ch: char) -> bool {
    ch.is_ascii_alphanumeric() || ch == '_' || ch == '-'
}

fn mention_id(mention: &Value) -> Option<&str> {
    mention.get("id").and_then(Value::as_str).or_else(|| {
        mention
            .get("id")
            .and_then(|id| {
                id.get("open_id")
                    .or_else(|| id.get("user_id"))
                    .or_else(|| id.get("union_id"))
            })
            .and_then(Value::as_str)
            .or_else(|| mention.get("open_id").and_then(Value::as_str))
    })
}

fn extract_text(content: Option<&Value>) -> String {
    let Some(content) = content else {
        return String::new();
    };
    match content {
        Value::String(text) => {
            let trimmed = text.trim();
            if trimmed.starts_with('{') {
                if let Ok(value) = serde_json::from_str::<Value>(trimmed) {
                    return extract_text(Some(&value));
                }
            }
            text.clone()
        }
        Value::Object(map) => {
            if let Some(text) = map.get("text").and_then(Value::as_str) {
                return text.to_string();
            }
            if let Some(key) = map.get("image_key").and_then(Value::as_str) {
                return format!("![Image]({key})");
            }
            if let Some(content) = map.get("content") {
                return extract_text(Some(content));
            }
            for locale in ["zh_cn", "en_us", "ja_jp"] {
                if let Some(content) = map.get(locale) {
                    return extract_text(Some(content));
                }
            }
            String::new()
        }
        Value::Array(values) => values
            .iter()
            .map(|value| extract_text(Some(value)))
            .filter(|text| !text.is_empty())
            .collect::<Vec<_>>()
            .join(" "),
        _ => String::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config() -> FeishuConfig {
        let mut config = FeishuConfig::default();
        config.bot_id = "ou_bot".into();
        config.chats = vec![crate::config::FeishuChat {
            chat_id: "oc_team".into(),
            name: "team".into(),
        }];
        config
    }

    #[test]
    fn flattened_group_event_with_display_name_only_is_accepted() {
        let mut config = config();
        config.bot_name = "ClawBot".into();
        let event = serde_json::json!({
            "type": "im.message.receive_v1",
            "chat_id": "oc_team",
            "chat_type": "group",
            "message_type": "text",
            "message_id": "om_flat",
            "sender_id": "ou_alice",
            "content": "@ClawBot hello",
            "create_time": "1790000000000"
        });
        let trigger = parse_event(&event, &config).unwrap();
        assert_eq!(trigger.command_text(), "hello");
        assert!(trigger.addressed);
    }

    #[test]
    fn a_flattened_topic_post_requires_a_bot_mention() {
        let mut config = config();
        config.all_group_members = true;
        config.allowed = vec!["ou_maintainer".into()];
        config.bot_name = "PC-Mate".into();
        let mut event = serde_json::json!({
            "type": "im.message.receive_v1",
            "message_id": "om_topic",
            "sender_id": "ou_member",
            "sender_type": "user",
            "chat_id": "oc_topic",
            "chat_type": "group",
            "message_type": "post",
            "thread_id": "omt_topic",
            "content": "@PC-Mate how do I deploy PowerContext?",
            "mentions": [{"id": "ou_bot", "name": "PC-Mate"}]
        });

        let trigger = parse_event(&event, &config).expect("the topic mention is received");
        assert!(trigger.addressed);
        assert_eq!(trigger.command_text(), "how do I deploy PowerContext?");

        event["mentions"][0]["id"] = serde_json::json!("ou_other");
        assert!(parse_event(&event, &config).is_none());

        event["mentions"] = serde_json::json!([]);
        event["content"] = serde_json::json!("a topic without a mention");
        assert!(parse_event(&event, &config).is_none());

        event["message_type"] = serde_json::json!("image");
        event["content"] = serde_json::json!("@PC-Mate image");
        assert!(parse_event(&event, &config).is_none());
    }

    #[test]
    fn rich_posts_and_topic_image_followups_keep_their_message_images() {
        let mut config = config();
        config.all_group_members = true;
        config.topic_followups = true;
        let mut event = serde_json::json!({
            "message_id": "om_root", "sender_id": "ou_alice", "sender_type": "user",
            "chat_id": "oc_topic", "chat_type": "group", "message_type": "post",
            "thread_id": "omt_topic", "mentions": [{"id": "ou_bot", "name": "PC-Mate"}],
            "content": {"content": [[{"tag": "text", "text": "Please review"},
                {"tag": "img", "image_key": "img_root"}]]}
        });
        let root = parse_event(&event, &config).expect("post is admitted");
        assert!(root.text.contains("Please review"));
        assert!(root.text.contains("![Image](img_root)"));
        assert_eq!(crate::feishu_images::event_images(&root).len(), 1);

        event["message_id"] = serde_json::json!("om_reply");
        event["root_id"] = serde_json::json!("om_root");
        event["message_type"] = serde_json::json!("image");
        event["mentions"] = serde_json::json!([]);
        event["content"] = serde_json::json!("{\"image_key\":\"img_followup\"}");
        let followup = parse_event(&event, &config).expect("topic image is a followup candidate");
        assert_eq!(followup.text, "![Image](img_followup)");
        assert_eq!(followup.meta["topic_followup"], true);
        assert_eq!(crate::feishu_images::event_images(&followup).len(), 1);

        event["thread_id"] = serde_json::Value::Null;
        event["root_id"] = serde_json::Value::Null;
        assert!(parse_event(&event, &config).is_none());
    }

    #[test]
    fn enabled_topic_followups_are_separate_from_addressed_requests() {
        let mut config = config();
        config.all_group_members = true;
        config.topic_followups = true;
        config.bot_name = "PC-Mate".into();
        let mut event = serde_json::json!({
            "message_id": "om_root", "sender_id": "ou_alice", "sender_type": "user",
            "chat_id": "oc_topic", "chat_type": "group", "message_type": "post",
            "thread_id": "omt_topic", "content": "@PC-Mate how does it work?",
            "mentions": [{"id": "ou_bot", "name": "PC-Mate"}]
        });
        let request = parse_event(&event, &config).unwrap();
        assert!(request.addressed);
        assert_eq!(request.channel.topic_id.as_deref(), Some("omt_topic"));
        event["message_id"] = serde_json::json!("om_reply");
        event["root_id"] = serde_json::json!("om_root");
        event["content"] = serde_json::json!("And how about TLS? 🙂");
        event["mentions"] = serde_json::json!([]);
        let followup = parse_event(&event, &config).unwrap();
        assert!(!followup.addressed);
        assert_ne!(request.thread(), followup.thread());
        assert_eq!(followup.channel.thread_id.as_deref(), Some("om_root"));
        assert_eq!(followup.meta["topic_followup"], true);
        event["thread_id"] = serde_json::Value::Null;
        let without_native_id = parse_event(&event, &config).unwrap();
        assert_eq!(without_native_id.thread(), followup.thread());
        assert_eq!(
            without_native_id.channel.topic_id.as_deref(),
            Some("root:om_root")
        );
        event["root_id"] = serde_json::Value::Null;
        assert!(parse_event(&event, &config).is_none());
    }

    #[test]
    fn a_display_name_that_continues_into_another_word_is_not_a_mention() {
        let mut config = config();
        config.bot_name = "ClawBot".into();
        let event = serde_json::json!({
            "type": "im.message.receive_v1",
            "chat_id": "oc_team",
            "chat_type": "group",
            "message_type": "text",
            "message_id": "om_prefix",
            "sender_id": "ou_alice",
            "content": "@ClawBotHelper hello",
            "create_time": "1790000000000"
        });
        assert!(
            parse_event(&event, &config).is_none(),
            "a longer name that starts with the bot name is not a mention of it"
        );
    }

    #[test]
    fn a_structured_mention_of_another_user_is_not_a_mention_of_the_bot() {
        let mut config = config();
        config.bot_name = "ClawBot".into();
        let event = serde_json::json!({
            "type": "im.message.receive_v1",
            "chat_id": "oc_team",
            "chat_type": "group",
            "message_type": "text",
            "message_id": "om_other",
            "sender_id": "ou_alice",
            "content": "@ClawBot hello",
            "mentions": [{"id": "ou_other", "name": "ClawBot"}],
            "create_time": "1790000000000"
        });
        assert!(
            parse_event(&event, &config).is_none(),
            "structured mention metadata that names another user wins over the display name"
        );
    }

    #[test]
    fn direct_message_is_accepted_without_mention() {
        let event = serde_json::json!({
            "event": {
                "sender": {"sender_id": {"open_id": "ou_alice"}, "sender_type": "user"},
                "message": {
                    "message_id": "om_1",
                    "chat_id": "oc_dm",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": "{\"text\":\"hello\"}",
                    "create_time": "1790000000000"
                }
            }
        });
        let trigger = parse_event(&event, &config()).unwrap();
        assert_eq!(trigger.actor, "ou_alice");
        assert_eq!(trigger.text, "hello");
        assert!(trigger.channel.direct);
    }

    #[test]
    fn compact_group_event_matches_the_configured_bot_id() {
        let mut event = serde_json::json!({
            "message_id":"om_1", "sender_id":"ou_alice", "sender_type":"user",
            "chat_id":"oc_team", "chat_type":"group", "message_type":"text",
            "content":"@PC Mate 确认写入 act_1 abc", "mentions":[{"id":"ou_bot","name":"PC Mate"}]
        });
        let trigger = parse_event(&event, &config()).unwrap();
        assert!(trigger.addressed);
        assert_eq!(trigger.command_text(), "确认写入 act_1 abc");
        event["mentions"][0]["id"] = serde_json::json!("ou_other");
        assert!(parse_event(&event, &config()).is_none());
    }

    #[test]
    fn group_message_requires_a_mention() {
        let event = serde_json::json!({
            "event": {
                "sender": {"sender_id": {"open_id": "ou_alice"}, "sender_type": "user"},
                "message": {
                    "message_id": "om_2",
                    "chat_id": "oc_team",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": "plain update",
                    "create_time": "1790000000000"
                }
            }
        });
        assert!(parse_event(&event, &config()).is_none());
    }

    #[test]
    fn all_group_members_admits_mentions_without_enabling_direct_messages() {
        let mut config = config();
        config.allowed = vec!["ou_maintainer".into()];
        config.direct_messages = false;
        let mut event = serde_json::json!({
            "message_id": "om_question", "sender_id": "ou_member", "sender_type": "user",
            "chat_id": "oc_another_group", "chat_type": "group", "message_type": "text",
            "content": "@PC-Mate how does this work?", "mentions": [{"id": "ou_bot"}]
        });
        assert!(parse_event(&event, &config).is_none());

        config.all_group_members = true;
        let trigger = parse_event(&event, &config).expect("a group member may address the bot");
        assert_eq!(trigger.actor, "ou_member");
        assert!(trigger.addressed);

        config.bot_name = "PC-Mate".into();
        event["mentions"] = serde_json::Value::Null;
        assert!(
            parse_event(&event, &config).is_some(),
            "flattened events can identify the bot by its display name"
        );
        event["content"] = serde_json::json!("plain update");
        event["mentions"] = serde_json::json!([]);
        assert!(
            parse_event(&event, &config).is_none(),
            "a group remark is not a request"
        );
        event["chat_type"] = serde_json::json!("p2p");
        assert!(
            parse_event(&event, &config).is_none(),
            "direct messages remain disabled"
        );
        event["chat_type"] = serde_json::json!("group");
        event["sender_type"] = serde_json::json!("bot");
        assert!(
            parse_event(&event, &config).is_none(),
            "bot messages remain ignored"
        );
    }

    #[test]
    fn a_task_group_accepts_members_without_opening_other_chats_or_direct_messages() {
        let mut config = config();
        config.allowed = vec!["ou_maintainer".into()];
        config.direct_messages = false;
        config.task_chats = vec!["oc_selected".into()];
        let mut event = serde_json::json!({
            "message_id": "om_request", "sender_id": "ou_member", "sender_type": "user",
            "chat_id": "oc_selected", "chat_type": "group", "message_type": "text",
            "content": "@PC-Mate fix this", "mentions": [{"id": "ou_bot"}]
        });
        let trigger = parse_event(&event, &config).expect("selected group member is admitted");
        assert!(trigger.addressed);
        assert_eq!(trigger.meta["feishu_group"], true);
        event["chat_id"] = serde_json::json!("oc_other");
        assert!(parse_event(&event, &config).is_none());
        event["chat_id"] = serde_json::json!("oc_selected");
        event["chat_type"] = serde_json::json!("p2p");
        assert!(parse_event(&event, &config).is_none());
    }

    #[test]
    fn mention_is_replaced_by_a_readable_name() {
        let event = serde_json::json!({
            "event": {
                "sender": {"sender_id": {"open_id": "ou_alice"}, "sender_type": "user"},
                "message": {
                    "message_id": "om_3",
                    "chat_id": "oc_team",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": "{\"text\":\"@_user_1 please check\"}",
                    "mentions": [
                        {"key":"@_user_1","id":{"open_id":"ou_bot"},"name":"PC-Mate"}
                    ],
                    "create_time": "1790000000000"
                }
            }
        });
        let trigger = parse_event(&event, &config()).unwrap();
        assert_eq!(trigger.text, "@PC-Mate please check");
    }

    #[test]
    fn a_command_survives_a_bot_name_containing_spaces() {
        // `strip_leading_mention` removes one `@token`, so expanding `@_user_1` into `@PC Mate`
        // first left `Mate 确认写入 …` and sent a real command to model triage.
        let event = serde_json::json!({
            "event": {
                "sender": {"sender_id": {"open_id": "ou_alice"}, "sender_type": "user"},
                "message": {
                    "message_id": "om_spaced",
                    "chat_id": "oc_team",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": "{\"text\":\"@_user_1 确认写入 act_1 0a1b2c3d4e5f\"}",
                    "mentions": [
                        {"key":"@_user_1","id":{"open_id":"ou_bot"},"name":"PC Mate"}
                    ],
                    "create_time": "1790000000000"
                }
            }
        });

        let trigger = parse_event(&event, &config()).unwrap();

        assert_eq!(trigger.command_text(), "确认写入 act_1 0a1b2c3d4e5f");
        // The model still reads the readable name: only command routing drops the mention.
        assert_eq!(trigger.text, "@PC Mate 确认写入 act_1 0a1b2c3d4e5f");
    }

    #[test]
    fn a_group_mention_without_a_bot_identity_is_ignored() {
        let mut config = config();
        config.bot_id.clear();
        config.app_id.clear();
        let event = serde_json::json!({
            "event": {
                "sender": {"sender_id": {"open_id": "ou_alice"}, "sender_type": "user"},
                "message": {
                    "message_id": "om_alice",
                    "chat_id": "oc_team",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": "{\"text\":\"@_user_1 hello\"}",
                    "mentions": [
                        {"key":"@_user_1","id":{"open_id":"ou_alice"},"name":"Alice"}
                    ],
                    "create_time": "1790000000000"
                }
            }
        });
        assert!(
            parse_event(&event, &config).is_none(),
            "an unidentifiable mention must not admit a group message"
        );
    }

    #[test]
    fn a_direct_message_still_works_without_a_bot_identity() {
        let mut config = config();
        config.bot_id.clear();
        config.app_id.clear();
        let event = serde_json::json!({
            "event": {
                "sender": {"sender_id": {"open_id": "ou_alice"}, "sender_type": "user"},
                "message": {
                    "message_id": "om_dm",
                    "chat_id": "oc_dm",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": "{\"text\":\"hello\"}",
                    "create_time": "1790000000000"
                }
            }
        });
        assert!(parse_event(&event, &config).is_some());
    }

    #[test]
    fn bot_messages_are_ignored() {
        let event = serde_json::json!({
            "event": {
                "sender": {"sender_id": {"open_id": "ou_bot"}, "sender_type": "bot"},
                "message": {
                    "message_id": "om_4",
                    "chat_id": "oc_team",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": "self"
                }
            }
        });
        assert!(parse_event(&event, &config()).is_none());
    }

    #[test]
    fn the_approval_chat_is_accepted_without_a_mention() {
        let mut config = config();
        config.approval_chat = "oc_approvals".into();
        let event = serde_json::json!({
            "event": {
                "sender": {"sender_id": {"open_id": "ou_alice"}, "sender_type": "user"},
                "message": {
                    "message_id": "om_5",
                    "chat_id": "oc_approvals",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": "{\"text\":\"确认写入 act_1 0a1b2c3d4e5f\"}",
                    "create_time": "1790000000000"
                }
            }
        });
        let trigger = parse_event(&event, &config).unwrap();
        assert_eq!(trigger.text, "确认写入 act_1 0a1b2c3d4e5f");
        assert_eq!(trigger.channel.chat_id.as_deref(), Some("oc_approvals"));
        let mut chatter = event;
        chatter["event"]["message"]["content"] = serde_json::json!({"text":"internal discussion"});
        assert!(parse_event(&chatter, &config).is_none());
    }

    #[test]
    fn a_mentioned_group_approval_is_parsed_from_the_incoming_message() {
        let event = serde_json::json!({
            "event": {
                "sender": {"sender_id": {"open_id": "ou_alice"}, "sender_type": "user"},
                "message": {
                    "message_id": "om_6",
                    "chat_id": "oc_team",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": "{\"text\":\"@_user_1 确认写入 act_1 0a1b2c3d4e5f\"}",
                    "mentions": [
                        {"key":"@_user_1","id":{"open_id":"ou_bot"},"name":"PC-Mate"}
                    ],
                    "create_time": "1790000000000"
                }
            }
        });
        let trigger = parse_event(&event, &config()).unwrap();
        assert_eq!(trigger.text, "@PC-Mate 确认写入 act_1 0a1b2c3d4e5f");
        // The command text has the bot's mention removed before the name is expanded, so routing
        // never depends on what that display name happens to look like.
        assert_eq!(
            trigger.message.as_deref(),
            Some("确认写入 act_1 0a1b2c3d4e5f")
        );
        assert_eq!(trigger.command_text(), "确认写入 act_1 0a1b2c3d4e5f");
        let approval = crate::approvals::parse_approval(trigger.command_text()).unwrap();
        assert_eq!(approval.action_id, "act_1");
    }

    #[test]
    fn reply_payloads_are_read_from_stdin_not_argv() {
        let reply = reply_args(false, "ou_alice", "om_3", "key");
        let data = reply.iter().position(|arg| arg == "--data").unwrap();
        assert_eq!(reply[data + 1], "-");

        let chat = chat_args("oc_approvals");
        let data = chat.iter().position(|arg| arg == "--data").unwrap();
        assert_eq!(chat[data + 1], "-");

        let body = reply_body(false, "ou_alice", "hello **world**", "key", false);
        let parsed: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(parsed["msg_type"], "post");
        assert!(parsed["reply_in_thread"].is_null());

        // A direct reply needs no `receive_id`: it answers the original message, which works
        // even when the queued reply has no work item and therefore no actor.
        let direct = reply_args(true, "", "om_direct", "key");
        assert!(direct
            .iter()
            .any(|arg| arg == "/open-apis/im/v1/messages/om_direct/reply"));
        let direct_body = reply_body(true, "", "hello", "key", false);
        let parsed: serde_json::Value = serde_json::from_str(&direct_body).unwrap();
        assert!(parsed.get("receive_id").is_none());
    }

    #[test]
    fn group_replies_mention_the_recipient_without_combining_nodes_with_markdown() {
        let body: Value = serde_json::from_str(&reply_body(
            false,
            "ou_alice",
            "hello **world**",
            "key",
            false,
        ))
        .unwrap();
        let content: Value = serde_json::from_str(body["content"].as_str().unwrap()).unwrap();
        assert_eq!(content["zh_cn"]["content"][0][0]["tag"], "at");
        assert_eq!(content["zh_cn"]["content"][0][0]["user_id"], "ou_alice");
        assert_eq!(content["zh_cn"]["content"][1][0]["tag"], "md");
        assert_eq!(content["zh_cn"]["content"][1][0]["text"], "hello **world**");

        for (direct, actor) in [(true, "ou_alice"), (false, ""), (false, "all")] {
            let body: Value =
                serde_json::from_str(&reply_body(direct, actor, "hello", "key", false)).unwrap();
            let content: Value = serde_json::from_str(body["content"].as_str().unwrap()).unwrap();
            assert_eq!(content["zh_cn"]["content"][0][0]["tag"], "md");
            assert_eq!(content["zh_cn"]["content"].as_array().unwrap().len(), 1);
        }
    }

    #[test]
    fn an_identifier_with_an_underscore_is_written_as_code() {
        assert_eq!(
            protect_identifiers("every operation carries a scope_id"),
            "every operation carries a `scope_id`"
        );
        assert_eq!(
            protect_identifiers("the reference is ARTIFACT_ID@REVISION"),
            "the reference is `ARTIFACT_ID`@REVISION"
        );
        assert_eq!(
            protect_identifiers("see README_CN.md for the Chinese page."),
            "see `README_CN.md` for the Chinese page."
        );
    }

    #[test]
    fn an_underscore_that_may_be_emphasis_is_left_alone() {
        assert_eq!(
            protect_identifiers("this is _emphasis_"),
            "this is _emphasis_"
        );
        assert_eq!(
            protect_identifiers("this is __emphasis__"),
            "this is __emphasis__"
        );
        assert_eq!(
            protect_identifiers("this is **strong**"),
            "this is **strong**"
        );
    }

    #[test]
    fn code_a_link_and_a_url_are_left_alone() {
        assert_eq!(
            protect_identifiers("the field `scope_id` is already code"),
            "the field `scope_id` is already code"
        );
        assert_eq!(
            protect_identifiers("```\nscope_id = 1\n```"),
            "```\nscope_id = 1\n```"
        );
        assert_eq!(
            protect_identifiers("[scope_id](https://example.com)"),
            "[scope_id](https://example.com)"
        );
        assert_eq!(
            protect_identifiers("https://example.com/a_b"),
            "https://example.com/a_b"
        );
    }

    #[test]
    fn the_reply_carries_the_protected_identifier() {
        let body = reply_body(false, "ou_alice", "use scope_id", "key", false);
        let parsed: serde_json::Value = serde_json::from_str(&body).unwrap();
        let content = parsed["content"].as_str().unwrap();
        assert!(content.contains("`scope_id`"), "content was {content}");
    }
}
