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

//! The recovery source of truth.
//!
//! RFC 2919 L210 says the in-memory queue only wakes a worker and that the database, not memory, is
//! what a restart recovers from. The readable files under `stateDir` stay, because `ls` and `cat` are
//! how an operator inspects the service, but they are a mirror: they cannot express "reserved but not
//! finished", and that one distinction is what keeps a crash from replaying a reply.
//!
//! An event is reserved *before* its side effects and marked done *after* them. A row left in
//! `reserved` by a crash is retried once its reservation goes stale; a row in `done` is never retried,
//! so a redelivery cannot produce a second reply or a second ticket.

use std::path::Path;
use std::sync::Mutex;
use std::time::Duration;

use anyhow::{Context, Result};
use chrono::{DateTime, Utc};
use rusqlite::{params, Connection, OptionalExtension};

/// How long a reservation may stand before another attempt may take it over. Long enough to cover a
/// model run, short enough that a crashed event is not stuck for hours.
pub const STALE_RESERVATION: Duration = Duration::from_secs(30 * 60);

/// How often one event may be attempted before it is left for a person.
pub const MAX_ATTEMPTS: u32 = 3;

const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS events (
    key         TEXT PRIMARY KEY,
    source      TEXT NOT NULL,
    trigger_id  TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('reserved', 'done', 'failed', 'skipped')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    reserved_at TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_status ON events (status, reserved_at);

CREATE TABLE IF NOT EXISTS audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    event      TEXT NOT NULL,
    trigger_id TEXT,
    actor      TEXT,
    outcome    TEXT NOT NULL,
    detail     TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_trigger ON audit (trigger_id, at);
"#;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EventStatus {
    Reserved,
    Done,
    Failed,
    Skipped,
}

impl EventStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Reserved => "reserved",
            Self::Done => "done",
            Self::Failed => "failed",
            Self::Skipped => "skipped",
        }
    }

    fn parse(value: &str) -> Option<Self> {
        match value {
            "reserved" => Some(Self::Reserved),
            "done" => Some(Self::Done),
            "failed" => Some(Self::Failed),
            "skipped" => Some(Self::Skipped),
            _ => None,
        }
    }
}

/// Why a reservation was refused.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Reserve {
    /// The caller owns the event and must run the side effects.
    Granted { attempt: u32 },
    /// Someone already did this. Running it again would duplicate a reply or a ticket.
    AlreadyDone,
    /// Another worker holds an unexpired reservation.
    InFlight,
    /// Every allowed attempt failed; a person has to look at it.
    Exhausted {
        attempts: u32,
        last_error: Option<String>,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AuditEntry {
    pub at: DateTime<Utc>,
    pub event: String,
    pub trigger_id: Option<String>,
    pub actor: Option<String>,
    pub outcome: String,
    pub detail: Option<String>,
}

pub struct Store {
    conn: Mutex<Connection>,
}

impl Store {
    pub fn open(path: &Path) -> Result<Self> {
        if let Some(parent) = path
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
        {
            std::fs::create_dir_all(parent)
                .with_context(|| format!("create {}", parent.display()))?;
        }
        let conn = Connection::open(path).with_context(|| format!("open {}", path.display()))?;
        let _ = conn.pragma_update(None, "journal_mode", "WAL");
        conn.pragma_update(None, "foreign_keys", "ON")?;
        conn.execute_batch(SCHEMA)
            .with_context(|| format!("apply schema to {}", path.display()))?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    pub fn open_in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory()?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    /// Claim an event before its side effects run.
    ///
    /// The reservation is the only thing that decides whether work happens, so a crash after the
    /// reply but before `complete` leaves a `reserved` row that becomes retryable — and a crash
    /// before the reply leaves the same row, which is why the side effects must be idempotent or the
    /// retry bounded. `MAX_ATTEMPTS` bounds it and hands the event to a person instead.
    pub fn reserve(&self, key: &str, source: &str, trigger_id: &str) -> Result<Reserve> {
        let conn = self.lock()?;
        let now = Utc::now();
        let stale_before = now - chrono::Duration::from_std(STALE_RESERVATION)?;

        let existing: Option<(String, u32, Option<String>, String)> = conn
            .query_row(
                "SELECT status, attempts, last_error, reserved_at FROM events WHERE key = ?1",
                params![key],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .optional()?;

        match existing {
            None => {
                conn.execute(
                    "INSERT INTO events (key, source, trigger_id, status, attempts, reserved_at, updated_at)
                     VALUES (?1, ?2, ?3, 'reserved', 1, ?4, ?4)",
                    params![key, source, trigger_id, now.to_rfc3339()],
                )?;
                Ok(Reserve::Granted { attempt: 1 })
            }
            Some((status, attempts, last_error, reserved_at)) => {
                let status = EventStatus::parse(&status).unwrap_or(EventStatus::Failed);
                match status {
                    EventStatus::Done | EventStatus::Skipped => Ok(Reserve::AlreadyDone),
                    EventStatus::Reserved => {
                        let reserved = DateTime::parse_from_rfc3339(&reserved_at)
                            .map(|at| at.with_timezone(&Utc))
                            .unwrap_or(now);
                        if reserved > stale_before {
                            return Ok(Reserve::InFlight);
                        }
                        // The previous owner died holding it. Take it over, counting the attempt.
                        if attempts >= MAX_ATTEMPTS {
                            return Ok(Reserve::Exhausted {
                                attempts,
                                last_error,
                            });
                        }
                        conn.execute(
                            "UPDATE events SET status = 'reserved', attempts = attempts + 1,
                             reserved_at = ?2, updated_at = ?2 WHERE key = ?1",
                            params![key, now.to_rfc3339()],
                        )?;
                        Ok(Reserve::Granted {
                            attempt: attempts + 1,
                        })
                    }
                    EventStatus::Failed => {
                        if attempts >= MAX_ATTEMPTS {
                            return Ok(Reserve::Exhausted {
                                attempts,
                                last_error,
                            });
                        }
                        conn.execute(
                            "UPDATE events SET status = 'reserved', attempts = attempts + 1,
                             reserved_at = ?2, updated_at = ?2, last_error = NULL WHERE key = ?1",
                            params![key, now.to_rfc3339()],
                        )?;
                        Ok(Reserve::Granted {
                            attempt: attempts + 1,
                        })
                    }
                }
            }
        }
    }

    pub fn complete(&self, key: &str) -> Result<()> {
        self.set_status(key, EventStatus::Done, None)
    }

    pub fn skip(&self, key: &str, reason: &str) -> Result<()> {
        self.set_status(key, EventStatus::Skipped, Some(reason))
    }

    pub fn fail(&self, key: &str, reason: &str) -> Result<()> {
        self.set_status(key, EventStatus::Failed, Some(reason))
    }

    fn set_status(&self, key: &str, status: EventStatus, error: Option<&str>) -> Result<()> {
        let conn = self.lock()?;
        conn.execute(
            "UPDATE events SET status = ?2, last_error = ?3, updated_at = ?4 WHERE key = ?1",
            params![key, status.as_str(), error, Utc::now().to_rfc3339()],
        )?;
        Ok(())
    }

    pub fn status(&self, key: &str) -> Result<Option<(EventStatus, u32)>> {
        let conn = self.lock()?;
        let row: Option<(String, u32)> = conn
            .query_row(
                "SELECT status, attempts FROM events WHERE key = ?1",
                params![key],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        Ok(row.and_then(|(status, attempts)| {
            EventStatus::parse(&status).map(|status| (status, attempts))
        }))
    }

    /// Events a restart must not silently forget: still reserved, or failed but retryable.
    pub fn unfinished(&self) -> Result<Vec<String>> {
        let conn = self.lock()?;
        let mut statement = conn.prepare(
            "SELECT key FROM events WHERE status = 'reserved' OR (status = 'failed' AND attempts < ?1)
             ORDER BY reserved_at",
        )?;
        let rows = statement.query_map(params![MAX_ATTEMPTS], |row| row.get::<_, String>(0))?;
        let mut keys = Vec::new();
        for row in rows {
            keys.push(row?);
        }
        Ok(keys)
    }

    pub fn record_audit(&self, entry: &AuditEntry) -> Result<()> {
        let conn = self.lock()?;
        conn.execute(
            "INSERT INTO audit (at, event, trigger_id, actor, outcome, detail)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            params![
                entry.at.to_rfc3339(),
                entry.event,
                entry.trigger_id,
                entry.actor,
                entry.outcome,
                entry.detail
            ],
        )?;
        Ok(())
    }

    pub fn audit_for(&self, trigger_id: &str) -> Result<Vec<AuditEntry>> {
        let conn = self.lock()?;
        let mut statement = conn.prepare(
            "SELECT at, event, trigger_id, actor, outcome, detail FROM audit
             WHERE trigger_id = ?1 ORDER BY id",
        )?;
        let rows = statement.query_map(params![trigger_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, Option<String>>(2)?,
                row.get::<_, Option<String>>(3)?,
                row.get::<_, String>(4)?,
                row.get::<_, Option<String>>(5)?,
            ))
        })?;
        let mut entries = Vec::new();
        for row in rows {
            let (at, event, trigger_id, actor, outcome, detail) = row?;
            entries.push(AuditEntry {
                at: DateTime::parse_from_rfc3339(&at)
                    .map(|at| at.with_timezone(&Utc))
                    .unwrap_or_else(|_| Utc::now()),
                event,
                trigger_id,
                actor,
                outcome,
                detail,
            });
        }
        Ok(entries)
    }

    fn lock(&self) -> Result<std::sync::MutexGuard<'_, Connection>> {
        self.conn
            .lock()
            .map_err(|_| anyhow::anyhow!("state database lock poisoned"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_reserved_event_is_not_reserved_twice() {
        let store = Store::open_in_memory().unwrap();
        assert_eq!(
            store.reserve("k1", "github", "t1").unwrap(),
            Reserve::Granted { attempt: 1 }
        );
        // A redelivery while the first attempt is still running must not start a second one.
        assert_eq!(
            store.reserve("k1", "github", "t1").unwrap(),
            Reserve::InFlight
        );
    }

    #[test]
    fn a_finished_event_is_never_rerun() {
        let store = Store::open_in_memory().unwrap();
        store.reserve("k1", "github", "t1").unwrap();
        store.complete("k1").unwrap();
        assert_eq!(
            store.reserve("k1", "github", "t1").unwrap(),
            Reserve::AlreadyDone
        );
        assert_eq!(store.status("k1").unwrap(), Some((EventStatus::Done, 1)));
    }

    #[test]
    fn a_failure_is_retried_until_the_attempt_budget_is_spent() {
        let store = Store::open_in_memory().unwrap();
        assert_eq!(
            store.reserve("k1", "feishu", "t1").unwrap(),
            Reserve::Granted { attempt: 1 }
        );
        store.fail("k1", "transport").unwrap();
        assert_eq!(
            store.reserve("k1", "feishu", "t1").unwrap(),
            Reserve::Granted { attempt: 2 }
        );
        store.fail("k1", "transport").unwrap();
        assert_eq!(
            store.reserve("k1", "feishu", "t1").unwrap(),
            Reserve::Granted { attempt: 3 }
        );
        store.fail("k1", "transport").unwrap();
        // Attempt four is refused rather than looping forever on a poison event.
        assert!(matches!(
            store.reserve("k1", "feishu", "t1").unwrap(),
            Reserve::Exhausted { attempts: 3, .. }
        ));
    }

    #[test]
    fn a_reservation_left_by_a_crash_becomes_retryable() {
        let store = Store::open_in_memory().unwrap();
        store.reserve("k1", "github", "t1").unwrap();
        // Simulate a crash: the row stays reserved, and its reservation is older than the grace.
        {
            let conn = store.conn.lock().unwrap();
            let past = (Utc::now() - chrono::Duration::hours(2)).to_rfc3339();
            conn.execute(
                "UPDATE events SET reserved_at = ?2 WHERE key = ?1",
                params!["k1", past],
            )
            .unwrap();
        }
        assert_eq!(
            store.reserve("k1", "github", "t1").unwrap(),
            Reserve::Granted { attempt: 2 }
        );
    }

    #[test]
    fn a_skipped_event_is_not_reported_as_unfinished() {
        let store = Store::open_in_memory().unwrap();
        store.reserve("k1", "github", "t1").unwrap();
        store.skip("k1", "baseline").unwrap();
        store.reserve("k2", "github", "t2").unwrap();
        assert_eq!(store.unfinished().unwrap(), vec!["k2".to_string()]);
    }

    #[test]
    fn audit_rows_come_back_in_the_order_they_happened() {
        let store = Store::open_in_memory().unwrap();
        for (event, outcome) in [("event.received", "reserved"), ("triage.saved", "done")] {
            store
                .record_audit(&AuditEntry {
                    at: Utc::now(),
                    event: event.to_string(),
                    trigger_id: Some("t1".to_string()),
                    actor: Some("alice".to_string()),
                    outcome: outcome.to_string(),
                    detail: None,
                })
                .unwrap();
        }
        let entries = store.audit_for("t1").unwrap();
        assert_eq!(entries.len(), 2);
        assert_eq!(entries[0].event, "event.received");
        assert_eq!(entries[1].outcome, "done");
    }
}
