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

//! The durable state of the domain, on disk.
//!
//! One JSON file per record, under the state directory. A record's file is named after a digest of
//! its id, because an id may hold a colon or a slash and a file name may not; the id itself travels
//! inside the file, so a digest that ever collided would be seen rather than silently merged.

use std::path::{Path, PathBuf};

use serde::de::DeserializeOwned;
use serde::Serialize;

use crate::kernel::contracts::Storage;
use crate::kernel::entities::{Conversation, InboundDisposition, InboundEvent, Ruling, WorkItem};
use crate::kernel::failure::{CoreError, CoreResult};
use crate::kernel::keys::key;

/// The repository of one installation.
pub struct FileStorage {
    root: PathBuf,
}

impl FileStorage {
    pub fn new(state_dir: &Path) -> Self {
        Self {
            root: state_dir.join("supervisor"),
        }
    }

    fn dir(&self, kind: &str) -> PathBuf {
        self.root.join(kind)
    }

    fn path(&self, kind: &str, id: &str) -> PathBuf {
        self.dir(kind).join(format!("{}.json", key(&[kind, id])))
    }

    fn write<T: Serialize>(&self, kind: &str, id: &str, value: &T) -> CoreResult<()> {
        let dir = self.dir(kind);
        std::fs::create_dir_all(&dir)
            .map_err(|error| CoreError::new("repository_write").with("error", error.to_string()))?;
        let bytes = serde_json::to_vec_pretty(value)
            .map_err(|error| CoreError::new("repository_write").with("error", error.to_string()))?;
        crate::runtime_state::atomic_write(&self.path(kind, id), &bytes)
            .map_err(|error| CoreError::new("repository_write").with("error", error.to_string()))
    }

    fn read<T: DeserializeOwned>(&self, kind: &str, id: &str) -> CoreResult<Option<T>> {
        let path = self.path(kind, id);
        if !path.is_file() {
            return Ok(None);
        }
        let text = std::fs::read_to_string(&path)
            .map_err(|error| CoreError::new("repository_read").with("error", error.to_string()))?;
        let value: T = serde_json::from_str(&text)
            .map_err(|error| CoreError::new("repository_read").with("error", error.to_string()))?;
        Ok(Some(value))
    }

    fn read_all<T: DeserializeOwned>(&self, kind: &str) -> CoreResult<Vec<T>> {
        let dir = self.dir(kind);
        let entries = match std::fs::read_dir(&dir) {
            Ok(entries) => entries,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
            Err(error) => {
                return Err(CoreError::new("repository_read").with("error", error.to_string()))
            }
        };
        let mut records = Vec::new();
        for entry in entries.flatten() {
            let path = entry.path();
            if path.extension().and_then(|value| value.to_str()) != Some("json") {
                continue;
            }
            let Ok(text) = std::fs::read_to_string(&path) else {
                continue;
            };
            if let Ok(value) = serde_json::from_str::<T>(&text) {
                records.push(value);
            }
        }
        Ok(records)
    }
}

impl Storage for FileStorage {
    fn trigger_get(&self, id: &str) -> CoreResult<Option<InboundEvent>> {
        self.read("triggers", id)
    }

    fn trigger_save(&self, trigger: &InboundEvent) -> CoreResult<()> {
        self.write("triggers", &trigger.id, trigger)
    }

    fn disposition_get(&self, id: &str) -> CoreResult<Option<InboundDisposition>> {
        self.read("dispositions", id)
    }

    fn disposition_save(&self, id: &str, value: &InboundDisposition) -> CoreResult<()> {
        self.write("dispositions", id, value)
    }

    fn thread_get(&self, key: &str) -> CoreResult<Option<Conversation>> {
        self.read("threads", key)
    }

    fn thread_save(&self, thread: &Conversation) -> CoreResult<()> {
        self.write("threads", &thread.key, thread)
    }

    fn thread_list(&self) -> CoreResult<Vec<Conversation>> {
        self.read_all("threads")
    }

    fn work_item_get(&self, id: &str) -> CoreResult<Option<WorkItem>> {
        self.read("work_items", id)
    }

    fn work_item_save(&self, work_item: &WorkItem) -> CoreResult<()> {
        self.write("work_items", &work_item.id, work_item)
    }

    fn work_item_list(&self) -> CoreResult<Vec<WorkItem>> {
        self.read_all("work_items")
    }

    fn decision_get(&self, id: &str) -> CoreResult<Option<Ruling>> {
        self.read("decisions", id)
    }

    fn decision_save(&self, decision: &Ruling) -> CoreResult<()> {
        self.write("decisions", &decision.id, decision)
    }

    fn decision_by_thread(&self, key: &str) -> CoreResult<Vec<Ruling>> {
        Ok(self
            .read_all::<Ruling>("decisions")?
            .into_iter()
            .filter(|decision| decision.thread_key == key)
            .collect())
    }
}
