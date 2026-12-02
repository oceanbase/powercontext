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

use crate::core::errors::{CoreError, CoreResult};
use crate::core::ids::key;
use crate::core::model::{Decision, Thread, Ticket, Trigger, TriggerDisposition};
use crate::core::ports::Repository;

/// The repository of one installation.
pub struct FileRepository {
    root: PathBuf,
}

impl FileRepository {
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
        crate::state::atomic_write(&self.path(kind, id), &bytes)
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

impl Repository for FileRepository {
    fn trigger_get(&self, id: &str) -> CoreResult<Option<Trigger>> {
        self.read("triggers", id)
    }

    fn trigger_save(&self, trigger: &Trigger) -> CoreResult<()> {
        self.write("triggers", &trigger.id, trigger)
    }

    fn disposition_get(&self, id: &str) -> CoreResult<Option<TriggerDisposition>> {
        self.read("dispositions", id)
    }

    fn disposition_save(&self, id: &str, value: &TriggerDisposition) -> CoreResult<()> {
        self.write("dispositions", id, value)
    }

    fn thread_get(&self, key: &str) -> CoreResult<Option<Thread>> {
        self.read("threads", key)
    }

    fn thread_save(&self, thread: &Thread) -> CoreResult<()> {
        self.write("threads", &thread.key, thread)
    }

    fn thread_list(&self) -> CoreResult<Vec<Thread>> {
        self.read_all("threads")
    }

    fn ticket_get(&self, id: &str) -> CoreResult<Option<Ticket>> {
        self.read("tickets", id)
    }

    fn ticket_save(&self, ticket: &Ticket) -> CoreResult<()> {
        self.write("tickets", &ticket.id, ticket)
    }

    fn ticket_list(&self) -> CoreResult<Vec<Ticket>> {
        self.read_all("tickets")
    }

    fn decision_get(&self, id: &str) -> CoreResult<Option<Decision>> {
        self.read("decisions", id)
    }

    fn decision_save(&self, decision: &Decision) -> CoreResult<()> {
        self.write("decisions", &decision.id, decision)
    }

    fn decision_by_thread(&self, key: &str) -> CoreResult<Vec<Decision>> {
        Ok(self
            .read_all::<Decision>("decisions")?
            .into_iter()
            .filter(|decision| decision.thread_key == key)
            .collect())
    }
}
