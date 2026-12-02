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

use crate::core::errors::{CoreError, CoreResult};
use crate::core::ids::key;
use crate::core::ports::{OutboundMessage, Outbox, ReplyStatus};

/// The outbox of one installation.
pub struct FileOutbox {
    root: PathBuf,
}

impl FileOutbox {
    pub fn new(state_dir: &Path) -> Self {
        Self {
            root: state_dir.join("supervisor").join("outbox"),
        }
    }

    fn pending_dir(&self) -> PathBuf {
        self.root.join("pending")
    }

    fn sent_dir(&self) -> PathBuf {
        self.root.join("sent")
    }

    fn file(&self, dir: PathBuf, id: &str) -> PathBuf {
        dir.join(format!("{}.json", key(&["outbox", id])))
    }

    /// The messages that wait to go out, oldest first.
    pub fn pending(&self) -> CoreResult<Vec<OutboundMessage>> {
        let dir = self.pending_dir();
        let entries = match std::fs::read_dir(&dir) {
            Ok(entries) => entries,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
            Err(error) => {
                return Err(CoreError::new("outbox_read").with("error", error.to_string()))
            }
        };
        let mut messages = Vec::new();
        for entry in entries.flatten() {
            let path = entry.path();
            if path.extension().and_then(|value| value.to_str()) != Some("json") {
                continue;
            }
            let Ok(text) = std::fs::read_to_string(&path) else {
                continue;
            };
            if let Ok(message) = serde_json::from_str::<OutboundMessage>(&text) {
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
            .map_err(|error| CoreError::new("outbox_write").with("error", error.to_string()))?;
        crate::state::atomic_write(&self.file(dir, id), id.as_bytes())
            .map_err(|error| CoreError::new("outbox_write").with("error", error.to_string()))
    }
}

impl Outbox for FileOutbox {
    fn send(&self, message: OutboundMessage) {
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
        let _ = crate::state::atomic_write(&path, &bytes);
    }

    fn status(&self, id: &str) -> Option<ReplyStatus> {
        if self.file(self.pending_dir(), id).exists() {
            return Some(ReplyStatus::Pending);
        }
        if self.file(self.sent_dir(), id).exists() {
            return Some(ReplyStatus::Sent);
        }
        None
    }

    fn withdraw(&self, id: &str) {
        let path = self.file(self.pending_dir(), id);
        let _ = std::fs::remove_file(path);
    }
}
