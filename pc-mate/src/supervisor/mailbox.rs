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

//! The messages that wait to go out.
//!
//! A message is queued before it is sent and stays queued until it is, so a delivery that failed is
//! retried by the next round instead of being lost. The queue is on disk for the same reason the
//! domain is: a process that restarts still owes the answer.

use std::path::{Path, PathBuf};

use crate::kernel::contracts::{DeliveryMessage, DeliveryStatus, Mailbox};
use crate::kernel::failure::{CoreError, CoreResult};
use crate::kernel::keys::key;

/// The mailbox of one installation.
pub struct FileMailbox {
    root: PathBuf,
}

impl FileMailbox {
    pub fn new(state_dir: &Path) -> Self {
        let supervisor = state_dir.join("supervisor");
        let current = supervisor.join("mailbox");
        Self { root: current }
    }

    fn pending_dir(&self) -> PathBuf {
        self.root.join("pending")
    }

    fn sent_dir(&self) -> PathBuf {
        self.root.join("sent")
    }

    fn dropped_dir(&self) -> PathBuf {
        self.root.join("dropped")
    }

    fn attempts_dir(&self) -> PathBuf {
        self.root.join("attempts")
    }

    fn file(&self, dir: PathBuf, id: &str) -> PathBuf {
        dir.join(format!("{}.json", key(&["mailbox", id])))
    }

    /// The messages that wait to go out, oldest first.
    pub fn pending(&self) -> CoreResult<Vec<DeliveryMessage>> {
        let dir = self.pending_dir();
        let entries = match std::fs::read_dir(&dir) {
            Ok(entries) => entries,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
            Err(error) => {
                return Err(CoreError::new("mailbox_read").with("error", error.to_string()))
            }
        };
        let mut messages = Vec::new();
        for entry in entries.flatten() {
            let path = entry.path();
            if path.extension().and_then(|value| value.to_str()) != Some("json") {
                continue;
            }
            // A message that went out but was not removed before a crash must not go out again:
            // the marker is written first, so it is the authority on whether the message was sent.
            if let Some(stem) = path.file_stem().and_then(|value| value.to_str()) {
                if self.sent_dir().join(format!("{stem}.json")).exists()
                    || self.dropped_dir().join(format!("{stem}.json")).exists()
                {
                    continue;
                }
            }
            let Ok(text) = std::fs::read_to_string(&path) else {
                continue;
            };
            if let Ok(message) = serde_json::from_str::<DeliveryMessage>(&text) {
                messages.push(message);
            }
        }
        messages.sort_by(|left, right| left.id.cmp(&right.id));
        Ok(messages)
    }

    /// Record that a message went out, so it is not sent again.
    pub fn mark_sent(&self, id: &str) -> CoreResult<()> {
        let dir = self.sent_dir();
        std::fs::create_dir_all(&dir)
            .map_err(|error| CoreError::new("mailbox_write").with("error", error.to_string()))?;
        crate::runtime_state::atomic_write(&self.file(dir, id), id.as_bytes())
            .map_err(|error| CoreError::new("mailbox_write").with("error", error.to_string()))?;
        // The pending entry is what `pending()` lists; keeping it would send the message again on
        // every round.
        match std::fs::remove_file(self.file(self.pending_dir(), id)) {
            Ok(()) => Ok(()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(error) => Err(CoreError::new("mailbox_write").with("error", error.to_string())),
        }
    }

    /// Count one failed delivery. The count bounds the retry loop when the failure cannot be fixed
    /// by trying again, such as a rejected recipient.
    pub fn record_failure(&self, id: &str) -> CoreResult<u32> {
        let dir = self.attempts_dir();
        std::fs::create_dir_all(&dir)
            .map_err(|error| CoreError::new("mailbox_write").with("error", error.to_string()))?;
        let path = self.file(dir, id);
        let previous = std::fs::read_to_string(&path)
            .ok()
            .and_then(|text| text.trim().parse::<u32>().ok())
            .unwrap_or(0);
        let attempts = previous.saturating_add(1);
        crate::runtime_state::atomic_write(&path, attempts.to_string().as_bytes())
            .map_err(|error| CoreError::new("mailbox_write").with("error", error.to_string()))?;
        Ok(attempts)
    }

    /// Stop retrying a message and keep a marker so `status` reports it as dropped.
    pub fn drop_message(&self, id: &str) -> CoreResult<()> {
        let marker = self.dropped_dir();
        std::fs::create_dir_all(&marker)
            .map_err(|error| CoreError::new("mailbox_write").with("error", error.to_string()))?;
        crate::runtime_state::atomic_write(&self.file(marker, id), id.as_bytes())
            .map_err(|error| CoreError::new("mailbox_write").with("error", error.to_string()))?;
        match std::fs::remove_file(self.file(self.pending_dir(), id)) {
            Ok(()) => Ok(()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(error) => Err(CoreError::new("mailbox_write").with("error", error.to_string())),
        }
    }
}

impl Mailbox for FileMailbox {
    fn send(&self, message: DeliveryMessage) {
        let dir = self.pending_dir();
        if std::fs::create_dir_all(&dir).is_err() {
            return;
        }
        let path = self.file(dir, &message.id);
        if path.exists() {
            return;
        }
        let Ok(bytes) = serde_json::to_vec_pretty(&message) else {
            return;
        };
        let _ = crate::runtime_state::atomic_write(&path, &bytes);
    }

    fn status(&self, id: &str) -> Option<DeliveryStatus> {
        if self.file(self.pending_dir(), id).exists() {
            return Some(DeliveryStatus::Pending);
        }
        if self.file(self.sent_dir(), id).exists() {
            return Some(DeliveryStatus::Sent);
        }
        if self.file(self.dropped_dir(), id).exists() {
            return Some(DeliveryStatus::Dropped);
        }
        None
    }

    fn withdraw(&self, id: &str) {
        let path = self.file(self.pending_dir(), id);
        let _ = std::fs::remove_file(path);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::domain::Channel;
    use crate::kernel::contracts::{DeliveryStatus, ResponseKind};

    fn message(id: &str) -> DeliveryMessage {
        DeliveryMessage {
            id: id.to_string(),
            channel: Channel::feishu("oc_chat", "om_1", false),
            text: "the answer".to_string(),
            kind: ResponseKind::Response,
            work_item_id: None,
        }
    }

    #[test]
    fn a_sent_message_is_not_queued_again() {
        let temp = tempfile::tempdir().unwrap();
        let mailbox = FileMailbox::new(temp.path());
        mailbox.send(message("one"));
        assert_eq!(mailbox.pending().unwrap().len(), 1);

        mailbox.mark_sent("one").expect("mark the message sent");

        assert!(
            mailbox.pending().unwrap().is_empty(),
            "a message that went out is not queued again"
        );
        assert_eq!(mailbox.status("one"), Some(DeliveryStatus::Sent));
    }

    #[test]
    fn a_dropped_message_stops_being_retried_and_is_reported_as_dropped() {
        let temp = tempfile::tempdir().unwrap();
        let mailbox = FileMailbox::new(temp.path());
        mailbox.send(message("one"));
        assert_eq!(mailbox.record_failure("one").unwrap(), 1);
        assert_eq!(mailbox.record_failure("one").unwrap(), 2);
        mailbox.drop_message("one").expect("drop the message");
        assert!(mailbox.pending().unwrap().is_empty());
        assert_eq!(mailbox.status("one"), Some(DeliveryStatus::Dropped));
    }

    #[test]
    fn a_marker_left_by_a_crash_keeps_the_message_out_of_the_queue() {
        let temp = tempfile::tempdir().unwrap();
        let mailbox = FileMailbox::new(temp.path());
        mailbox.send(message("one"));
        // The process died after the marker was written and before the queue entry was removed.
        std::fs::create_dir_all(mailbox.sent_dir()).unwrap();
        std::fs::write(mailbox.file(mailbox.sent_dir(), "one"), b"one").unwrap();

        assert!(
            mailbox.pending().unwrap().is_empty(),
            "the marker says it went out, so it must not go out again"
        );
    }
}
