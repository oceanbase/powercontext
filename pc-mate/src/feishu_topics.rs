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

//! Bounded conversation history for Feishu topics the bot has been asked to join.

use std::fs;
use std::path::{Path, PathBuf};

use anyhow::Result;
use chrono::{DateTime, Duration, Utc};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::domain::{Channel, InboundEvent, Source};
use crate::runtime_state::{atomic_write, read_json};
use crate::util::truncate_chars;

const RETENTION_DAYS: i64 = 30;
const MAX_MESSAGES: usize = 20;
const MAX_MESSAGE_CHARS: usize = 2_000;

#[derive(Debug, Serialize, Deserialize)]
struct TopicHistory {
    chat: String,
    topic: String,
    updated: DateTime<Utc>,
    messages: Vec<TopicMessage>,
}

#[derive(Debug, Serialize, Deserialize)]
struct TopicMessage {
    id: String,
    speaker: String,
    text: String,
}

/// Only the app's event loop mutates this store, so each update includes the last one it wrote.
pub struct TopicStore {
    root: PathBuf,
    last_cleanup: Option<DateTime<Utc>>,
}

impl TopicStore {
    pub fn new(state_dir: &Path) -> Self {
        Self {
            root: state_dir.join("feishu-topics"),
            last_cleanup: None,
        }
    }

    fn identity(channel: &Channel) -> Option<(&str, &str)> {
        if channel.source != Source::Feishu || channel.direct {
            return None;
        }
        channel.topic_id.as_deref()?;
        // The root message is present on replies even when Feishu omits the native thread id.
        // For the root event itself, its own message id is the same stable identity.
        let root = channel
            .thread_id
            .as_deref()
            .or(channel.message_id.as_deref())?;
        Some((channel.chat_id.as_deref()?, root))
    }

    fn path(&self, chat: &str, topic: &str) -> PathBuf {
        let mut hash = Sha256::new();
        hash.update((chat.len() as u64).to_be_bytes());
        hash.update(chat.as_bytes());
        hash.update(topic.as_bytes());
        self.root
            .join(format!("{}.json", hex::encode(hash.finalize())))
    }

    fn load(&self, channel: &Channel, now: DateTime<Utc>) -> Result<Option<TopicHistory>> {
        let Some((chat, topic)) = Self::identity(channel) else {
            return Ok(None);
        };
        let path = self.path(chat, topic);
        let (path, expected) = if path.exists() {
            (path, topic)
        } else if let Some(native) = channel
            .topic_id
            .as_deref()
            .filter(|id| id.starts_with("omt_"))
        {
            // Preserve contexts previously keyed by Feishu's native thread id.
            let legacy = self.path(chat, native);
            if !legacy.exists() {
                return Ok(None);
            }
            (legacy, native)
        } else {
            return Ok(None);
        };
        let mut history: TopicHistory = read_json(&path)?;
        if history.chat != chat
            || history.topic != expected
            || history.updated < now - Duration::days(RETENTION_DAYS)
        {
            return Ok(None);
        }
        history.topic = topic.to_string();
        Ok(Some(history))
    }

    pub fn is_active(&self, channel: &Channel) -> Result<bool> {
        Ok(self.load(channel, Utc::now())?.is_some())
    }

    /// Activate an explicitly addressed topic, or add a participant to an active topic. Returns
    /// the preceding messages as JSON, which callers must quote as untrusted conversation data.
    pub fn record_inbound(&mut self, trigger: &InboundEvent) -> Result<Option<String>> {
        let Some((chat, topic)) = Self::identity(&trigger.channel) else {
            return Ok(None);
        };
        let now = Utc::now();
        let mut history = match self.load(&trigger.channel, now)? {
            Some(history) => history,
            None if trigger.addressed => TopicHistory {
                chat: chat.to_string(),
                topic: topic.to_string(),
                updated: now,
                messages: Vec::new(),
            },
            None => return Ok(None),
        };
        let prior: Vec<_> = history
            .messages
            .iter()
            .take_while(|message| message.id != trigger.id)
            .collect();
        let context = if prior.is_empty() {
            None
        } else {
            Some(serde_json::to_string(&prior)?)
        };
        if !history
            .messages
            .iter()
            .any(|message| message.id == trigger.id)
        {
            history.messages.push(TopicMessage {
                id: trigger.id.clone(),
                speaker: format!("participant {}", trigger.actor),
                text: truncate_chars(&trigger.text, MAX_MESSAGE_CHARS),
            });
        }
        self.save(&mut history, now)?;
        Ok(context)
    }

    /// Record only messages actually delivered by the bot. The delivery id makes retries harmless.
    pub fn record_reply(&mut self, channel: &Channel, id: &str, text: &str) -> Result<()> {
        let now = Utc::now();
        let Some(mut history) = self.load(channel, now)? else {
            return Ok(());
        };
        if !history.messages.iter().any(|message| message.id == id) {
            history.messages.push(TopicMessage {
                id: id.to_string(),
                speaker: "pc-mate".to_string(),
                text: truncate_chars(text, MAX_MESSAGE_CHARS),
            });
        }
        self.save(&mut history, now)
    }

    fn save(&mut self, history: &mut TopicHistory, now: DateTime<Utc>) -> Result<()> {
        history.updated = now;
        if history.messages.len() > MAX_MESSAGES {
            history
                .messages
                .drain(..history.messages.len() - MAX_MESSAGES);
        }
        atomic_write(
            &self.path(&history.chat, &history.topic),
            &serde_json::to_vec(history)?,
        )?;
        if self
            .last_cleanup
            .map(|last| now - last >= Duration::days(1))
            .unwrap_or(true)
        {
            self.cleanup(now)?;
            self.last_cleanup = Some(now);
        }
        Ok(())
    }

    fn cleanup(&self, now: DateTime<Utc>) -> Result<()> {
        for entry in fs::read_dir(&self.root)? {
            let entry = entry?;
            let name = entry.file_name();
            let name = name.to_string_lossy();
            if name.len() != 69
                || !name.ends_with(".json")
                || !name.as_bytes()[..64].iter().all(u8::is_ascii_hexdigit)
            {
                continue;
            }
            let meta = entry.metadata()?;
            let modified: DateTime<Utc> = meta.modified()?.into();
            if meta.is_file() && modified < now - Duration::days(RETENTION_DAYS) {
                fs::remove_file(entry.path())?;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn message(id: &str, actor: &str, topic: &str, addressed: bool, text: &str) -> InboundEvent {
        let mut message = InboundEvent::feishu(
            "chat",
            id,
            actor,
            text,
            Utc::now(),
            false,
            addressed,
            None,
            None,
            None,
        );
        message.channel.topic_id = Some(topic.to_string());
        message.channel.thread_id = Some(format!("root-of-{topic}"));
        message
    }

    #[test]
    fn history_is_isolated_bounded_and_survives_restart() {
        let dir = tempfile::tempdir().unwrap();
        let mut store = TopicStore::new(dir.path());
        let mut first = message("m1", "alice", "topic-1", true, "How do I deploy?");
        assert!(!store.is_active(&first.channel).unwrap());
        assert!(store.record_inbound(&first).unwrap().is_none());
        store
            .record_reply(&first.channel, "reply-1", "Use the documentation 🙂")
            .unwrap();
        let followup = message("m2", "bob", "topic-1", false, "What about TLS?");
        let context = store.record_inbound(&followup).unwrap().unwrap();
        assert!(context.contains("How do I deploy?"));
        assert!(context.contains("Use the documentation 🙂"));
        assert!(!context.contains("What about TLS?"));
        assert!(store
            .record_inbound(&followup)
            .unwrap()
            .unwrap()
            .contains("How do I deploy?"));
        first.channel.topic_id = Some("topic-2".into());
        first.channel.thread_id = Some("root-of-topic-2".into());
        assert!(!store.is_active(&first.channel).unwrap());
        assert!(!TopicStore::new(dir.path())
            .is_active(&first.channel)
            .unwrap());
        let mut restarted = TopicStore::new(dir.path());
        assert!(restarted.is_active(&followup.channel).unwrap());
        for n in 0..25 {
            restarted
                .record_inbound(&message(
                    &format!("later-{n}"),
                    "bob",
                    "topic-1",
                    false,
                    "followup",
                ))
                .unwrap();
        }
        let history = restarted
            .load(&followup.channel, Utc::now())
            .unwrap()
            .unwrap();
        assert_eq!(history.messages.len(), MAX_MESSAGES);
        assert!(!history.messages.iter().any(|item| item.id == "m1"));
    }

    #[test]
    fn expired_context_is_not_used_and_cleanup_only_removes_expired_topic_files() {
        let dir = tempfile::tempdir().unwrap();
        let mut store = TopicStore::new(dir.path());
        let old = message("old", "alice", "old-topic", true, "old question");
        let active = message("new", "bob", "active-topic", true, "new question");
        store.record_inbound(&old).unwrap();
        store.record_inbound(&active).unwrap();
        let old_path = store.path("chat", "root-of-old-topic");
        let mut history: TopicHistory = read_json(&old_path).unwrap();
        history.updated = Utc::now() - Duration::days(31);
        atomic_write(&old_path, &serde_json::to_vec(&history).unwrap()).unwrap();
        let old_time =
            std::time::SystemTime::now() - std::time::Duration::from_secs(31 * 24 * 60 * 60);
        fs::File::open(&old_path)
            .unwrap()
            .set_times(std::fs::FileTimes::new().set_modified(old_time))
            .unwrap();
        let unrelated = store.root.join("unrelated.json");
        fs::write(&unrelated, "not a topic file").unwrap();
        assert!(!store.is_active(&old.channel).unwrap());
        store.cleanup(Utc::now()).unwrap();
        assert!(!old_path.exists());
        assert!(store.is_active(&active.channel).unwrap());
        assert!(unrelated.exists());
    }

    #[test]
    fn history_keyed_by_a_native_thread_id_is_preserved() {
        let dir = tempfile::tempdir().unwrap();
        let mut store = TopicStore::new(dir.path());
        let first = message("m1", "alice", "omt_original", true, "question");
        let old = TopicHistory {
            chat: "chat".into(),
            topic: "omt_original".into(),
            updated: Utc::now(),
            messages: vec![TopicMessage {
                id: first.id.clone(),
                speaker: "alice".into(),
                text: "question".into(),
            }],
        };
        atomic_write(
            &store.path("chat", "omt_original"),
            &serde_json::to_vec(&old).unwrap(),
        )
        .unwrap();
        assert!(store.is_active(&first.channel).unwrap());
        let later = message("m2", "bob", "omt_original", false, "followup");
        assert!(store
            .record_inbound(&later)
            .unwrap()
            .unwrap()
            .contains("question"));
        assert!(store.path("chat", "root-of-omt_original").exists());
    }
}
