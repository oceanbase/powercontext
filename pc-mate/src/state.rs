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
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use anyhow::{Context, Result};
use chrono::{DateTime, Duration, Utc};
use fs2::FileExt;
use serde::de::DeserializeOwned;
use serde::Serialize;

use crate::model::{short_hash, Ticket, TriageRecord};

#[derive(Debug)]
pub struct StateStore {
    root: PathBuf,
    seen: Mutex<BTreeMap<String, String>>,
}

impl StateStore {
    pub fn open(root: impl Into<PathBuf>) -> Result<Self> {
        let root = root.into();
        for dir in [
            "triage",
            "tickets",
            "cases",
            "meta",
            "logs",
            "keynotes",
            "site-cache",
            "tmp",
        ] {
            fs::create_dir_all(root.join(dir))
                .with_context(|| format!("create state directory {}", root.join(dir).display()))?;
        }
        let seen = load_seen(&root).unwrap_or_default();
        Ok(Self {
            root,
            seen: Mutex::new(seen),
        })
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    pub fn ticket_dir(&self, ticket_id: &str) -> PathBuf {
        self.root.join("tickets").join(ticket_id)
    }

    pub fn ticket_path(&self, ticket_id: &str) -> PathBuf {
        self.ticket_dir(ticket_id).join("ticket.json")
    }

    pub fn ticket_log_path(&self, ticket_id: &str) -> PathBuf {
        self.ticket_dir(ticket_id).join("log.md")
    }

    pub fn triage_path(&self, trigger_id: &str) -> PathBuf {
        self.root
            .join("triage")
            .join(format!("{}.json", short_hash(trigger_id)))
    }

    pub fn triage_log_path(&self, trigger_id: &str) -> PathBuf {
        self.root
            .join("triage")
            .join(format!("{}.log.md", short_hash(trigger_id)))
    }

    pub fn save_triage(&self, record: &TriageRecord) -> Result<()> {
        self.write_json(&self.triage_path(&record.trigger_id), record)
    }

    pub fn read_triage(&self, trigger_id: &str) -> Result<Option<TriageRecord>> {
        let path = self.triage_path(trigger_id);
        if !path.is_file() {
            return Ok(None);
        }
        Ok(Some(read_json(&path)?))
    }

    pub fn list_triage(&self) -> Result<Vec<TriageRecord>> {
        let mut records = Vec::new();
        let dir = self.root.join("triage");
        let entries = match fs::read_dir(&dir) {
            Ok(entries) => entries,
            Err(_) => return Ok(records),
        };
        for entry in entries.flatten() {
            let path = entry.path();
            if path.extension().and_then(|value| value.to_str()) != Some("json") {
                continue;
            }
            if let Ok(record) = read_json::<TriageRecord>(&path) {
                records.push(record);
            }
        }
        records.sort_by_key(|record| std::cmp::Reverse(record.at));
        Ok(records)
    }

    pub fn save_ticket(&self, ticket: &Ticket) -> Result<()> {
        let dir = self.ticket_dir(&ticket.id);
        fs::create_dir_all(&dir)
            .with_context(|| format!("create ticket directory {}", dir.display()))?;
        self.write_json(&dir.join("ticket.json"), ticket)
    }

    pub fn read_ticket(&self, ticket_id: &str) -> Result<Option<Ticket>> {
        let path = self.ticket_path(ticket_id);
        if !path.is_file() {
            return Ok(None);
        }
        Ok(Some(read_json(&path)?))
    }

    pub fn list_tickets(&self) -> Result<Vec<Ticket>> {
        let mut tickets = Vec::new();
        let entries = match fs::read_dir(self.root.join("tickets")) {
            Ok(entries) => entries,
            Err(_) => return Ok(tickets),
        };
        for entry in entries.flatten() {
            let path = entry.path().join("ticket.json");
            if !path.is_file() {
                continue;
            }
            if let Ok(ticket) = read_json::<Ticket>(&path) {
                tickets.push(ticket);
            }
        }
        tickets.sort_by_key(|ticket| std::cmp::Reverse(ticket.updated_at));
        Ok(tickets)
    }

    pub fn write_text(&self, path: &Path, text: &str) -> Result<()> {
        atomic_write(path, text.as_bytes())
    }

    pub fn read_text(&self, path: &Path) -> Result<Option<String>> {
        match fs::read_to_string(path) {
            Ok(text) => Ok(Some(text)),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(None),
            Err(error) => Err(error).with_context(|| format!("read {}", path.display())),
        }
    }

    pub fn append_ticket_log(&self, ticket_id: &str, line: &str) -> Result<()> {
        let path = self.ticket_log_path(ticket_id);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        append_line(&path, &format!("{} {line}\n", Utc::now().to_rfc3339()))
    }

    pub fn append_triage_log(&self, trigger_id: &str, line: &str) -> Result<()> {
        let path = self.triage_log_path(trigger_id);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        append_line(&path, &format!("{} {line}\n", Utc::now().to_rfc3339()))
    }

    pub fn append_main_log(&self, line: &str) -> Result<()> {
        let path = self.root.join("logs").join("main.log");
        // The daemon's durable log has no supervisor-side rotation, so keep one previous file and
        // bound the active one instead of letting an unattended process grow it forever.
        append_rotated(
            &path,
            &format!("{} {line}\n", Utc::now().to_rfc3339()),
            MAIN_LOG_MAX_BYTES,
        )
    }

    pub fn save_meta<T: Serialize>(&self, name: &str, value: &T) -> Result<()> {
        let path = self.root.join("meta").join(format!("{name}.json"));
        self.write_json(&path, value)
    }

    pub fn read_meta<T: DeserializeOwned>(&self, name: &str) -> Result<Option<T>> {
        let path = self.root.join("meta").join(format!("{name}.json"));
        if !path.is_file() {
            return Ok(None);
        }
        Ok(Some(read_json(&path)?))
    }

    pub fn meta_exists(&self, name: &str) -> bool {
        self.root
            .join("meta")
            .join(format!("{name}.json"))
            .is_file()
    }

    pub fn is_seen(&self, key: &str) -> bool {
        self.seen
            .lock()
            .map(|seen| seen.contains_key(key))
            .unwrap_or(false)
    }

    pub fn mark_seen(&self, key: &str) -> Result<()> {
        let mut seen = match self.seen.lock() {
            Ok(seen) => seen,
            Err(poisoned) => poisoned.into_inner(),
        };
        seen.insert(key.to_string(), Utc::now().to_rfc3339());
        let cutoff = Utc::now() - Duration::days(45);
        seen.retain(|_, value| {
            DateTime::parse_from_rfc3339(value)
                .map(|at| at.with_timezone(&Utc) >= cutoff)
                .unwrap_or(true)
        });
        let path = self.root.join("meta").join("seen.json");
        self.write_json(&path, &*seen)
    }

    pub fn write_json<T: Serialize>(&self, path: &Path, value: &T) -> Result<()> {
        let bytes = serde_json::to_vec_pretty(value)?;
        atomic_write(path, &bytes)
    }

    pub fn lock(&self) -> Result<StateLock> {
        let path = self.root.join("poll.lock");
        let mut file = OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .truncate(false)
            .open(&path)
            .with_context(|| format!("open {}", path.display()))?;
        file.try_lock_exclusive()
            .with_context(|| format!("another pc-mate process holds {}", path.display()))?;
        file.set_len(0)?;
        writeln!(file, "pid={}", std::process::id())?;
        file.flush()?;
        Ok(StateLock { file })
    }
}

pub struct StateLock {
    file: File,
}

impl Drop for StateLock {
    fn drop(&mut self) {
        let _ = self.file.unlock();
    }
}

fn load_seen(root: &Path) -> Result<BTreeMap<String, String>> {
    let path = root.join("meta").join("seen.json");
    if !path.is_file() {
        return Ok(BTreeMap::new());
    }
    read_json(&path)
}

pub fn read_json<T: DeserializeOwned>(path: &Path) -> Result<T> {
    let text = fs::read_to_string(path).with_context(|| format!("read {}", path.display()))?;
    serde_json::from_str(&text).with_context(|| format!("parse JSON {}", path.display()))
}

pub fn atomic_write(path: &Path, bytes: &[u8]) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let nonce = format!(
        "{}.{}.tmp",
        std::process::id(),
        Utc::now().timestamp_nanos_opt().unwrap_or_default()
    );
    let temp = path.with_extension(nonce);
    fs::write(&temp, bytes).with_context(|| format!("write {}", temp.display()))?;
    match fs::rename(&temp, path) {
        Ok(()) => Ok(()),
        Err(error) if path.exists() => {
            fs::remove_file(path).ok();
            fs::rename(&temp, path)
                .with_context(|| format!("replace {} after rename failed: {error}", path.display()))
        }
        Err(error) => {
            let _ = fs::remove_file(&temp);
            Err(error).with_context(|| format!("rename into {}", path.display()))
        }
    }
}

fn append_line(path: &Path, line: &str) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let mut file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .with_context(|| format!("append {}", path.display()))?;
    file.write_all(line.as_bytes())?;
    Ok(())
}

const MAIN_LOG_MAX_BYTES: u64 = 8 * 1024 * 1024;

fn append_rotated(path: &Path, line: &str, max_bytes: u64) -> Result<()> {
    if fs::metadata(path)
        .map(|metadata| metadata.len() >= max_bytes)
        .unwrap_or(false)
    {
        let rotated = path.with_extension("log.1");
        let _ = fs::remove_file(&rotated);
        fs::rename(path, &rotated).with_context(|| format!("rotate {}", path.display()))?;
    }
    append_line(path, line)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn writes_and_reads_tickets() {
        let dir = tempfile::tempdir().unwrap();
        let state = StateStore::open(dir.path().join("state")).unwrap();
        let trigger = crate::model::Trigger::github(
            "owner/repo",
            1,
            "title",
            "body",
            "alice",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            None,
            None,
        );
        let verdict = crate::model::TriageVerdict {
            category: crate::model::TriageCategory::BugReport,
            decision: crate::model::TriageDecision::Implement,
            title: "Fix it".into(),
            priority: crate::model::Priority::High,
            confidence: 0.9,
            evidence: Default::default(),
            analysis: "analysis".into(),
            plan: "plan".into(),
            reply: "reply".into(),
            labels: vec![],
            reason: String::new(),
        };
        let ticket = Ticket::new(trigger, verdict);
        state.save_ticket(&ticket).unwrap();
        let loaded = state.read_ticket(&ticket.id).unwrap().unwrap();
        assert_eq!(loaded.id, ticket.id);
        assert_eq!(state.list_tickets().unwrap().len(), 1);
    }

    #[test]
    fn seen_keys_survive_reopen() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("state");
        {
            let state = StateStore::open(&root).unwrap();
            state.mark_seen("github:issue:1").unwrap();
            assert!(state.is_seen("github:issue:1"));
        }
        let state = StateStore::open(&root).unwrap();
        assert!(state.is_seen("github:issue:1"));
    }

    #[test]
    fn the_main_log_keeps_one_previous_file() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("main.log");
        let rotated = path.with_extension("log.1");

        append_rotated(&path, "first\n", 4).unwrap();
        append_rotated(&path, "second\n", 4).unwrap();
        assert_eq!(fs::read_to_string(&rotated).unwrap(), "first\n");
        assert_eq!(fs::read_to_string(&path).unwrap(), "second\n");

        append_rotated(&path, "third\n", 4).unwrap();
        assert_eq!(fs::read_to_string(&rotated).unwrap(), "second\n");
        assert_eq!(fs::read_to_string(&path).unwrap(), "third\n");
    }
}
