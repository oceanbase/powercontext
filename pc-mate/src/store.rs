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
//! so a redelivery cannot produce a second reply or a second work_item.

use std::path::Path;
use std::sync::Mutex;
use std::time::Duration;

use anyhow::{Context, Result};
use chrono::{DateTime, Utc};
use rusqlite::{params, Connection, OptionalExtension, Transaction};

use crate::approvals::{ActionStatus, PendingAction};
use crate::case::{Case, CaseState, Confirmation, FactKind, LinkedFact};

/// How long a reservation may stand before another attempt may take it over. Long enough to cover a
/// model run, short enough that a crashed event is not stuck for hours.
pub const STALE_RESERVATION: Duration = Duration::from_secs(30 * 60);

/// Wait for a competing writer instead of failing the caller on the first lock conflict.
const BUSY_TIMEOUT: Duration = Duration::from_secs(10);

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

CREATE TABLE IF NOT EXISTS approval_notices (
    action_id TEXT NOT NULL,
    action_updated_at TEXT NOT NULL,
    chat TEXT NOT NULL,
    -- The approval request and the creation result are different deliveries for the same action.
    -- Keying by the action alone let one receipt overwrite the other, so both kept being retried.
    PRIMARY KEY (action_id, chat)
);

CREATE TABLE IF NOT EXISTS command_replies (
    event_key TEXT PRIMARY KEY,
    body TEXT NOT NULL
);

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

-- The case record (RFC 2919 L230). A delivery is remembered in `events`; a problem lives here, so a
-- follow-up message can still find what it is following up on.
CREATE TABLE IF NOT EXISTS cases (
    key            TEXT PRIMARY KEY,
    id             TEXT NOT NULL UNIQUE,
    state          TEXT NOT NULL,
    version        INTEGER NOT NULL,
    owner          TEXT,
    next_step      TEXT,
    waiting_reason TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cases_state ON cases (state);

-- Linked platform facts (L231). A closed issue or a merged pull request is progress, never a
-- resolution, so recording one here never touches `cases.state`.
CREATE TABLE IF NOT EXISTS case_facts (
    case_id     TEXT NOT NULL,
    reference   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    state       TEXT NOT NULL,
    PRIMARY KEY (case_id, reference)
);

-- Confirmations are append-only history (L218): a correction is a new row, never an edit.
CREATE TABLE IF NOT EXISTS case_confirmations (
    case_id      TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    confirmer    TEXT NOT NULL,
    confirmed_at TEXT NOT NULL,
    verification TEXT NOT NULL,
    statement    TEXT NOT NULL,
    evidence     TEXT NOT NULL,
    case_version INTEGER NOT NULL,
    PRIMARY KEY (case_id, seq)
);

-- Side effects that leave the process (L232). `content_hash` is what an approval binds: the approver
-- names the text they read, so editing the text afterwards invalidates the approval.
CREATE TABLE IF NOT EXISTS pending_actions (
    id                    TEXT PRIMARY KEY,
    case_id               TEXT NOT NULL,
    target                TEXT NOT NULL,
    content               TEXT NOT NULL,
    content_hash          TEXT NOT NULL,
    case_version          INTEGER NOT NULL,
    status                TEXT NOT NULL,
    approved_by           TEXT,
    approved_hash         TEXT,
    approved_case_version INTEGER,
    remote_id             TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_actions_case ON pending_actions (case_id, status);

-- Direct issue requests reserve their content hash before any GitHub request leaves. A crash
-- while sending remains indeterminate, so a redelivery must not publish a second issue.
CREATE TABLE IF NOT EXISTS automatic_issues (
    request_hash TEXT PRIMARY KEY,
    trigger_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('sending', 'sent', 'failed', 'unknown')),
    remote_id TEXT,
    updated_at TEXT NOT NULL
);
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
    /// Someone already did this. Running it again would duplicate a reply or a work_item.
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

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum IssueReservation {
    Started,
    Existing {
        status: String,
        remote_id: Option<String>,
    },
}

pub struct Store {
    conn: Mutex<Connection>,
}

impl Store {
    /// Reserve a direct issue before sending it. An indeterminate write is never retried; a
    /// definite failure may be retried only when a person sends a new request.
    pub fn reserve_issue(
        &self,
        hash: &str,
        trigger_id: &str,
        now: DateTime<Utc>,
    ) -> Result<IssueReservation> {
        let mut conn = self.lock()?;
        let transaction = conn.transaction()?;
        let inserted = transaction.execute(
            "INSERT OR IGNORE INTO automatic_issues (request_hash,trigger_id,status,updated_at) VALUES (?1,?2,'sending',?3)",
            params![hash, trigger_id, now.to_rfc3339()],
        )?;
        let retried = if inserted == 0 {
            transaction.execute(
                "UPDATE automatic_issues SET trigger_id=?2,status='sending',remote_id=NULL,updated_at=?3 WHERE request_hash=?1 AND status='failed' AND trigger_id!=?2",
                params![hash, trigger_id, now.to_rfc3339()],
            )?
        } else {
            0
        };
        let result = if inserted == 1 || retried == 1 {
            IssueReservation::Started
        } else {
            let (status, remote_id) = transaction.query_row(
                "SELECT status,remote_id FROM automatic_issues WHERE request_hash=?1",
                params![hash],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )?;
            IssueReservation::Existing { status, remote_id }
        };
        transaction.commit()?;
        Ok(result)
    }

    /// Settle the one attempt that owns the reservation.
    pub fn finish_issue(
        &self,
        hash: &str,
        status: &str,
        remote_id: Option<&str>,
        now: DateTime<Utc>,
    ) -> Result<()> {
        anyhow::ensure!(
            matches!(status, "sent" | "failed" | "unknown"),
            "invalid issue result"
        );
        let changed = self.lock()?.execute(
            "UPDATE automatic_issues SET status=?2,remote_id=?3,updated_at=?4 WHERE request_hash=?1 AND status='sending'",
            params![hash, status, remote_id, now.to_rfc3339()],
        )?;
        anyhow::ensure!(changed == 1, "issue reservation is not sending");
        Ok(())
    }

    pub fn open(path: &Path) -> Result<Self> {
        if let Some(parent) = path
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
        {
            std::fs::create_dir_all(parent)
                .with_context(|| format!("create {}", parent.display()))?;
        }
        let conn = Connection::open(path).with_context(|| format!("open {}", path.display()))?;
        // WAL readers and writers still contend for the write lock. Without a busy timeout a
        // concurrent poll and prune surfaces `database is locked` to the caller, and the daemon
        // loop treats that as fatal.
        conn.busy_timeout(BUSY_TIMEOUT)?;
        let _ = conn.pragma_update(None, "journal_mode", "WAL");
        conn.pragma_update(None, "foreign_keys", "ON")?;
        conn.execute_batch(SCHEMA)
            .with_context(|| format!("apply schema to {}", path.display()))?;
        ensure_pending_action_columns(&conn)?;
        ensure_approval_notice_key(&conn)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    pub fn open_in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory()?;
        conn.execute_batch(SCHEMA)?;
        ensure_pending_action_columns(&conn)?;
        ensure_approval_notice_key(&conn)?;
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

    /// Persist an intentionally skipped event.
    ///
    /// Baselined triggers were never reserved, so an UPDATE-only path would silently do nothing on
    /// a fresh database and the next poll would admit the same historical events as work.
    pub fn skip(&self, key: &str, source: &str, trigger_id: &str, reason: &str) -> Result<()> {
        let conn = self.lock()?;
        let now = Utc::now().to_rfc3339();
        conn.execute(
            "INSERT OR IGNORE INTO events
             (key, source, trigger_id, status, attempts, reserved_at, updated_at)
             VALUES (?1, ?2, ?3, 'skipped', 0, ?4, ?4)",
            params![key, source, trigger_id, now],
        )?;
        conn.execute(
            "UPDATE events SET status = 'skipped', last_error = ?2, updated_at = ?3
             WHERE key = ?1 AND status != 'done'",
            params![key, reason, now],
        )?;
        Ok(())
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

    // ---------------------------------------------------------------- cases

    pub fn load_case(&self, key: &str) -> Result<Option<Case>> {
        self.load_case_where("key", key)
    }

    /// Read a case by the number a reporter typed. Routing only — it authorizes nothing.
    pub fn load_case_by_id(&self, id: &str) -> Result<Option<Case>> {
        self.load_case_where("id", id)
    }

    fn load_case_where(&self, column: &str, value: &str) -> Result<Option<Case>> {
        let conn = self.lock()?;
        type CaseRow = (
            String,
            String,
            String,
            u64,
            Option<String>,
            Option<String>,
            Option<String>,
            String,
            String,
        );
        let row: Option<CaseRow> = conn
            .query_row(
                &format!(
                    "SELECT key, id, state, version, owner, next_step, waiting_reason, created_at,
                            updated_at
                     FROM cases WHERE {column} = ?1"
                ),
                params![value],
                |row| {
                    Ok((
                        row.get(0)?,
                        row.get(1)?,
                        row.get(2)?,
                        row.get(3)?,
                        row.get(4)?,
                        row.get(5)?,
                        row.get(6)?,
                        row.get(7)?,
                        row.get(8)?,
                    ))
                },
            )
            .optional()?;
        let Some((
            key,
            id,
            state,
            version,
            owner,
            next_step,
            waiting_reason,
            created_at,
            updated_at,
        )) = row
        else {
            return Ok(None);
        };
        let state = CaseState::parse(&state)
            .with_context(|| format!("case {id} holds an unknown state {state:?}"))?;
        let mut facts = Vec::new();
        {
            let mut statement = conn.prepare(
                "SELECT reference, kind, observed_at, state FROM case_facts
                 WHERE case_id = ?1 ORDER BY reference",
            )?;
            let rows = statement.query_map(params![id], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                ))
            })?;
            for row in rows {
                let (reference, kind, observed_at, state) = row?;
                let kind = FactKind::parse(&kind)
                    .with_context(|| format!("case {id} holds an unknown fact kind {kind:?}"))?;
                facts.push(LinkedFact {
                    kind,
                    reference,
                    observed_at: parse_db_time(&observed_at)?,
                    state,
                });
            }
        }
        let mut confirmations = Vec::new();
        {
            let mut statement = conn.prepare(
                "SELECT confirmer, confirmed_at, verification, statement, evidence, case_version
                 FROM case_confirmations WHERE case_id = ?1 ORDER BY seq",
            )?;
            let rows = statement.query_map(params![id], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, String>(4)?,
                    row.get::<_, u64>(5)?,
                ))
            })?;
            for row in rows {
                let (confirmer, confirmed_at, verification, statement, evidence, case_version) =
                    row?;
                confirmations.push(Confirmation {
                    confirmer,
                    confirmed_at: parse_db_time(&confirmed_at)?,
                    verification,
                    statement,
                    evidence,
                    case_version,
                });
            }
        }
        Ok(Some(Case {
            id,
            key,
            state,
            version,
            owner,
            next_step,
            waiting_reason,
            confirmations,
            facts,
            created_at: parse_db_time(&created_at)?,
            updated_at: parse_db_time(&updated_at)?,
        }))
    }

    pub fn command_reply(&self, event_key: &str) -> Result<Option<String>> {
        Ok(self
            .lock()?
            .query_row(
                "SELECT body FROM command_replies WHERE event_key = ?1",
                [event_key],
                |row| row.get(0),
            )
            .optional()?)
    }

    pub fn commit_resolution(
        &self,
        case: &Case,
        event: &str,
        audit: &AuditEntry,
    ) -> Result<String> {
        let mut conn = self.lock()?;
        let tx = conn.transaction()?;
        write_case(&tx, case)?;
        let cancelled = tx.execute(
            "UPDATE pending_actions SET status='cancelled', updated_at=?1
              WHERE case_id=?2 AND status IN ('pending','approved','failed')",
            params![audit.at.to_rfc3339(), case.id],
        )?;
        let body = format!("已记录确认并将 {} 标记为已解决。验证条件与证据已保存。已撤回 {cancelled} 个未发送动作。", case.id);
        write_command_result(&tx, event, &body, audit)?;
        tx.commit()?;
        Ok(body)
    }

    pub fn commit_action_result(
        &self,
        action: &PendingAction,
        event: &str,
        body: &str,
        audit: &AuditEntry,
    ) -> Result<()> {
        let mut conn = self.lock()?;
        let tx = conn.transaction()?;
        write_action(&tx, action)?;
        write_command_result(&tx, event, body, audit)?;
        tx.commit()?;
        Ok(())
    }

    /// Persist a cancellation together with the reply that explains it, in one transaction.
    ///
    /// A cancellation is the whole answer: without the stored reply, a redelivered approval would
    /// find a `cancelled` action and answer "cannot cancel" instead of replaying the explanation
    /// the reviewer already saw.
    pub fn commit_action_cancellation(
        &self,
        action: &PendingAction,
        event: &str,
        body: &str,
        audit: &AuditEntry,
    ) -> Result<()> {
        let mut conn = self.lock()?;
        let tx = conn.transaction()?;
        write_action(&tx, action)?;
        write_command_result(&tx, event, body, audit)?;
        tx.commit()?;
        Ok(())
    }

    pub fn save_case(&self, case: &Case) -> Result<()> {
        self.commit_case_and_action(case, None)
    }

    /// Write the case and its pending action in one transaction (RFC 2919 L235).
    ///
    /// The two belong together: a stored case whose action was lost asks a reviewer to approve
    /// something that no longer exists, and an action whose case was lost cannot be checked against
    /// the version the reviewer saw.
    pub fn commit_case_and_action(
        &self,
        case: &Case,
        action: Option<&PendingAction>,
    ) -> Result<()> {
        let mut conn = self.lock()?;
        let transaction = conn.transaction()?;
        write_case(&transaction, case)?;
        if let Some(action) = action {
            write_action(&transaction, action)?;
        }
        transaction.commit()?;
        Ok(())
    }

    /// Case counts by state, for `status`. The state names come from the database, so a stored state
    /// this build does not know still shows up instead of being silently dropped.
    pub fn case_states(&self) -> Result<Vec<(String, u64)>> {
        let conn = self.lock()?;
        let mut statement =
            conn.prepare("SELECT state, COUNT(*) FROM cases GROUP BY state ORDER BY state")?;
        let rows = statement.query_map([], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, u64>(1)?))
        })?;
        let mut counts = Vec::new();
        for row in rows {
            counts.push(row?);
        }
        Ok(counts)
    }

    pub fn action_states(&self) -> Result<Vec<(String, u64)>> {
        let conn = self.lock()?;
        let mut statement = conn.prepare(
            "SELECT status, COUNT(*) FROM pending_actions GROUP BY status ORDER BY status",
        )?;
        let rows = statement.query_map([], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, u64>(1)?))
        })?;
        let mut counts = Vec::new();
        for row in rows {
            counts.push(row?);
        }
        Ok(counts)
    }

    // ---------------------------------------------------------------- pending actions

    pub fn save_action(&self, action: &PendingAction) -> Result<()> {
        let mut conn = self.lock()?;
        let transaction = conn.transaction()?;
        write_action(&transaction, action)?;
        transaction.commit()?;
        Ok(())
    }

    pub fn load_action(&self, id: &str) -> Result<Option<PendingAction>> {
        let conn = self.lock()?;
        let mut statement = conn.prepare(&format!(
            "SELECT {ACTION_COLUMNS} FROM pending_actions WHERE id = ?1"
        ))?;
        let mut rows = statement.query(params![id])?;
        match rows.next()? {
            Some(row) => Ok(Some(read_action(row)?)),
            None => Ok(None),
        }
    }

    /// Retire every not-yet-sent action of a case, and report how many were retired.
    ///
    /// A resolved problem must not keep a half-open offer to publish an issue: leaving it `pending`
    /// means `status` counts it forever and the stored text stays approvable.
    pub fn cancel_actions_for_case(&self, case_id: &str, now: DateTime<Utc>) -> Result<usize> {
        let mut cancelled = 0;
        for mut action in self.actions_for_case(case_id)? {
            if action.cancel(now).is_ok() {
                self.save_action(&action)?;
                cancelled += 1;
            }
        }
        Ok(cancelled)
    }

    pub fn actions_for_case(&self, case_id: &str) -> Result<Vec<PendingAction>> {
        let conn = self.lock()?;
        let mut statement = conn.prepare(&format!(
            "SELECT {ACTION_COLUMNS} FROM pending_actions WHERE case_id = ?1 ORDER BY created_at, id"
        ))?;
        let mut rows = statement.query(params![case_id])?;
        let mut actions = Vec::new();
        while let Some(row) = rows.next()? {
            actions.push(read_action(row)?);
        }
        Ok(actions)
    }

    pub fn outstanding_notices(&self, chat: &str) -> Result<Vec<PendingAction>> {
        let conn = self.lock()?;
        let mut stmt = conn.prepare(&format!("SELECT {ACTION_COLUMNS} FROM pending_actions a
            WHERE status IN ('pending','failed')
              AND EXISTS (SELECT 1 FROM cases c WHERE c.id=a.case_id AND c.version=a.case_version AND c.state!='resolved')
              AND NOT EXISTS (SELECT 1 FROM approval_notices n WHERE n.action_id=a.id AND n.chat=?1 AND n.action_updated_at=a.updated_at)
            ORDER BY created_at,id"))?;
        let mut rows = stmt.query([chat])?;
        let mut actions = Vec::new();
        while let Some(row) = rows.next()? {
            actions.push(read_action(row)?);
        }
        Ok(actions)
    }

    pub fn outstanding_issue_results(&self) -> Result<Vec<PendingAction>> {
        let conn = self.lock()?;
        let mut stmt = conn.prepare(&format!("SELECT {ACTION_COLUMNS} FROM pending_actions a
            WHERE id GLOB 'act-feishu-issue-*' AND status IN ('sent','failed','unknown','cancelled')
              AND NOT EXISTS (SELECT 1 FROM approval_notices n
                WHERE n.action_id=a.id AND n.chat='issue-result' AND n.action_updated_at=a.updated_at)
            ORDER BY created_at,id"))?;
        let mut rows = stmt.query([])?;
        let mut actions = Vec::new();
        while let Some(row) = rows.next()? {
            actions.push(read_action(row)?);
        }
        Ok(actions)
    }

    pub fn record_notice(&self, action: &PendingAction, chat: &str) -> Result<()> {
        self.lock()?.execute("INSERT OR REPLACE INTO approval_notices(action_id,action_updated_at,chat) VALUES (?1,?2,?3)",
              params![action.id, action.updated_at.to_rfc3339(), chat])?;
        Ok(())
    }

    /// Actions a restart must account for: not sent, not confirmed sent, not given up on.
    pub fn open_actions(&self) -> Result<Vec<PendingAction>> {
        let conn = self.lock()?;
        let mut statement = conn.prepare(&format!(
            "SELECT {ACTION_COLUMNS} FROM pending_actions
             WHERE status IN ('pending', 'approved', 'sending', 'unknown') ORDER BY created_at, id"
        ))?;
        let mut rows = statement.query([])?;
        let mut actions = Vec::new();
        while let Some(row) = rows.next()? {
            actions.push(read_action(row)?);
        }
        Ok(actions)
    }

    pub fn record_audit(&self, entry: &AuditEntry) -> Result<()> {
        let conn = self.lock()?;
        write_audit(&conn, entry)?;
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

const ACTION_COLUMNS: &str = "id, case_id, target, content, content_hash, case_version, status, \
                              approved_by, approved_hash, approved_case_version, remote_id, \
                              created_at, updated_at";

fn parse_db_time(raw: &str) -> Result<DateTime<Utc>> {
    DateTime::parse_from_rfc3339(raw)
        .map(|at| at.with_timezone(&Utc))
        .with_context(|| format!("parse stored timestamp {raw:?}"))
}

fn write_command_result(
    tx: &Transaction<'_>,
    event: &str,
    body: &str,
    audit: &AuditEntry,
) -> Result<()> {
    tx.execute(
        "INSERT INTO command_replies(event_key, body) VALUES (?1, ?2)",
        params![event, body],
    )?;
    write_audit(tx, audit)
}

fn write_audit(conn: &Connection, entry: &AuditEntry) -> Result<()> {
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

fn write_case(transaction: &Transaction<'_>, case: &Case) -> Result<()> {
    let changed = transaction.execute(
        "INSERT INTO cases (key, id, state, version, owner, next_step, waiting_reason, created_at, updated_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)
         ON CONFLICT (key) DO UPDATE SET
            id = excluded.id,
            state = excluded.state,
            version = excluded.version,
            owner = excluded.owner,
            next_step = excluded.next_step,
            waiting_reason = excluded.waiting_reason,
            updated_at = excluded.updated_at
         WHERE cases.version <= excluded.version",
        params![
            case.key,
            case.id,
            case.state.as_str(),
            case.version,
            case.owner,
            case.next_step,
            case.waiting_reason,
            case.created_at.to_rfc3339(),
            case.updated_at.to_rfc3339()
        ],
    )?;
    anyhow::ensure!(
        changed == 1,
        "case {} advanced past version {}",
        case.id,
        case.version
    );
    // Facts and confirmations are rewritten from the in-memory case, which only ever appends to
    // them. Rewriting keeps the two views from drifting and loses nothing: the domain model has no
    // operation that removes a confirmation or a fact.
    transaction.execute(
        "DELETE FROM case_facts WHERE case_id = ?1",
        params![case.id],
    )?;
    for fact in &case.facts {
        transaction.execute(
            "INSERT INTO case_facts (case_id, reference, kind, observed_at, state)
             VALUES (?1, ?2, ?3, ?4, ?5)",
            params![
                case.id,
                fact.reference,
                fact.kind.as_str(),
                fact.observed_at.to_rfc3339(),
                fact.state
            ],
        )?;
    }
    transaction.execute(
        "DELETE FROM case_confirmations WHERE case_id = ?1",
        params![case.id],
    )?;
    for (seq, confirmation) in case.confirmations.iter().enumerate() {
        transaction.execute(
            "INSERT INTO case_confirmations
                (case_id, seq, confirmer, confirmed_at, verification, statement, evidence, case_version)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![
                case.id,
                seq as i64,
                confirmation.confirmer,
                confirmation.confirmed_at.to_rfc3339(),
                confirmation.verification,
                confirmation.statement,
                confirmation.evidence,
                confirmation.case_version
            ],
        )?;
    }
    Ok(())
}

fn write_action(transaction: &Transaction<'_>, action: &PendingAction) -> Result<()> {
    let target = serde_json::to_string(&action.target).context("serialize action target")?;
    transaction.execute(
        "INSERT INTO pending_actions
            (id, case_id, target, content, content_hash, case_version, status, approved_by,
             approved_hash, approved_case_version, remote_id, created_at, updated_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13)
         ON CONFLICT (id) DO UPDATE SET
            target = excluded.target,
            content = excluded.content,
            content_hash = excluded.content_hash,
            case_version = excluded.case_version,
            status = excluded.status,
            approved_by = excluded.approved_by,
            approved_hash = excluded.approved_hash,
            approved_case_version = excluded.approved_case_version,
            remote_id = excluded.remote_id,
            updated_at = excluded.updated_at",
        params![
            action.id,
            action.case_id,
            target,
            action.content,
            action.content_hash,
            action.case_version,
            action.status.as_str(),
            action.approved_by,
            action.approved_hash,
            action.approved_case_version,
            action.remote_id,
            action.created_at.to_rfc3339(),
            action.updated_at.to_rfc3339()
        ],
    )?;
    Ok(())
}

fn read_action(row: &rusqlite::Row<'_>) -> Result<PendingAction> {
    let target: String = row.get(2)?;
    let status: String = row.get(6)?;
    let id: String = row.get(0)?;
    Ok(PendingAction {
        id: id.clone(),
        case_id: row.get(1)?,
        target: serde_json::from_str(&target)
            .with_context(|| format!("action {id} holds an unreadable target"))?,
        content: row.get(3)?,
        content_hash: row.get(4)?,
        case_version: row.get(5)?,
        status: ActionStatus::parse(&status)
            .with_context(|| format!("action {id} holds an unknown status {status:?}"))?,
        approved_by: row.get(7)?,
        approved_hash: row.get(8)?,
        approved_case_version: row.get(9)?,
        remote_id: row.get(10)?,
        created_at: parse_db_time(&row.get::<_, String>(11)?)?,
        updated_at: parse_db_time(&row.get::<_, String>(12)?)?,
    })
}

fn ensure_pending_action_columns(conn: &Connection) -> Result<()> {
    let mut statement = conn.prepare("PRAGMA table_info(pending_actions)")?;
    let mut rows = statement.query([])?;
    let mut has_case_version = false;
    while let Some(row) = rows.next()? {
        let name: String = row.get(1)?;
        if name == "case_version" {
            has_case_version = true;
        }
    }
    if !has_case_version {
        // An action written before the version binding cannot be tied to the state a reviewer saw.
        // Defaulting to 0 makes it stale instead of silently approvable.
        conn.execute(
            "ALTER TABLE pending_actions ADD COLUMN case_version INTEGER NOT NULL DEFAULT 0",
            [],
        )?;
    }
    Ok(())
}

fn ensure_approval_notice_key(conn: &Connection) -> Result<()> {
    // The first schema keyed a receipt by `action_id` alone. An existing database keeps that table,
    // so rebuild it once with the composite key the two deliveries need.
    let mut statement = conn.prepare("PRAGMA table_info(approval_notices)")?;
    let mut rows = statement.query([])?;
    let mut key_columns = 0;
    while let Some(row) = rows.next()? {
        let position: i64 = row.get(5)?;
        if position > 0 {
            key_columns += 1;
        }
    }
    drop(rows);
    drop(statement);
    if key_columns >= 2 {
        return Ok(());
    }
    // The receipts move through a temporary table, so the whole rebuild is one transaction: an
    // interrupted upgrade leaves either the old table and its rows or the new table and its rows,
    // never an empty table whose receipts were stranded in a temporary one. A leftover temporary
    // table from an earlier attempt is dropped first so the retry can run.
    let transaction = conn.unchecked_transaction()?;
    transaction.execute_batch(
        "DROP TABLE IF EXISTS approval_notices_composite;
         CREATE TABLE approval_notices_composite (
            action_id TEXT NOT NULL,
            action_updated_at TEXT NOT NULL,
            chat TEXT NOT NULL,
            PRIMARY KEY (action_id, chat)
         );
         INSERT OR REPLACE INTO approval_notices_composite(action_id, action_updated_at, chat)
            SELECT action_id, action_updated_at, chat FROM approval_notices;
         DROP TABLE approval_notices;
         ALTER TABLE approval_notices_composite RENAME TO approval_notices;",
    )?;
    transaction.commit()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn direct_issue_reservations_do_not_repeat_a_sent_or_uncertain_write() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("state.db");
        let store = Store::open(&path).unwrap();
        let now = Utc::now();
        assert_eq!(
            store.reserve_issue("a", "event-1", now).unwrap(),
            IssueReservation::Started
        );
        drop(store);
        let store = Store::open(&path).unwrap();
        assert_eq!(
            store.reserve_issue("a", "event-2", now).unwrap(),
            IssueReservation::Existing {
                status: "sending".into(),
                remote_id: None,
            }
        );
        store.finish_issue("a", "unknown", None, now).unwrap();
        assert_eq!(
            store.reserve_issue("a", "event-3", now).unwrap(),
            IssueReservation::Existing {
                status: "unknown".into(),
                remote_id: None,
            }
        );
        assert_eq!(
            store.reserve_issue("b", "event-4", now).unwrap(),
            IssueReservation::Started
        );
        store
            .finish_issue("b", "sent", Some("https://example.test/issues/1"), now)
            .unwrap();
        assert_eq!(
            store.reserve_issue("b", "event-5", now).unwrap(),
            IssueReservation::Existing {
                status: "sent".into(),
                remote_id: Some("https://example.test/issues/1".into()),
            }
        );
        assert_eq!(
            store.reserve_issue("c", "event-6", now).unwrap(),
            IssueReservation::Started
        );
        store.finish_issue("c", "failed", None, now).unwrap();
        assert!(matches!(
            store.reserve_issue("c", "event-6", now).unwrap(),
            IssueReservation::Existing { .. }
        ));
        assert_eq!(
            store.reserve_issue("c", "event-7", now).unwrap(),
            IssueReservation::Started
        );
    }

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
    fn a_baselined_event_is_persisted_without_a_reservation() {
        let store = Store::open_in_memory().unwrap();
        store
            .skip("github:o/r:1", "github", "github:o/r:1", "baseline")
            .unwrap();
        assert_eq!(
            store.status("github:o/r:1").unwrap().map(|(s, _)| s),
            Some(EventStatus::Skipped)
        );
        assert_eq!(
            store
                .reserve("github:o/r:1", "github", "github:o/r:1")
                .unwrap(),
            Reserve::AlreadyDone
        );
    }

    #[test]
    fn a_skipped_event_is_not_reported_as_unfinished() {
        let store = Store::open_in_memory().unwrap();
        store.reserve("k1", "github", "t1").unwrap();
        store.skip("k1", "github", "t1", "baseline").unwrap();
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

    #[test]
    fn a_case_survives_a_restart_with_its_facts_and_confirmations() {
        use crate::case::{CaseState, FactKind, LinkedFact};
        let store = Store::open_in_memory().unwrap();
        let now = Utc::now();
        let mut case = Case::new("github:oceanbase/powercontext#42", now);
        case.transition(CaseState::Investigating, None, now)
            .expect("investigate");
        case.record_fact(
            LinkedFact {
                kind: FactKind::PullRequestMerged,
                reference: "oceanbase/powercontext#2919".to_string(),
                observed_at: now,
                state: "merged".to_string(),
            },
            now,
        )
        .expect("record fact");
        store.save_case(&case).unwrap();

        let mut loaded = store.load_case(&case.key).unwrap().expect("case");
        assert_eq!(loaded.state, CaseState::Investigating);
        // A merged pull request is stored, and it changed nothing.
        assert_eq!(loaded.facts.len(), 1);
        assert_eq!(loaded.facts[0].reference, "oceanbase/powercontext#2919");

        let version = loaded.version;
        loaded
            .resolve(
                crate::case::Confirmation {
                    confirmer: "ou_maintainer".to_string(),
                    confirmed_at: now,
                    verification: "1.6.0 / linux-amd64".to_string(),
                    statement: "starts cleanly now".to_string(),
                    evidence: "om_42".to_string(),
                    case_version: version,
                },
                now,
            )
            .expect("resolve");
        let command_id = "message-42";
        let reply = store
            .commit_resolution(
                &loaded,
                command_id,
                &AuditEntry {
                    at: now,
                    event: "case.resolved".into(),
                    trigger_id: Some(command_id.into()),
                    actor: Some("ou_maintainer".into()),
                    outcome: "resolved".into(),
                    detail: None,
                },
            )
            .unwrap();
        assert_eq!(store.command_reply(command_id).unwrap(), Some(reply));
        assert!(store.save_case(&case).is_err());

        let reloaded = store.load_case_by_id(&case.id).unwrap().expect("case");
        assert_eq!(reloaded.state, CaseState::Resolved);
        assert_eq!(reloaded.confirmations.len(), 1);
        assert_eq!(
            reloaded.confirmations[0].verification,
            "1.6.0 / linux-amd64"
        );
        // The fact is still there: resolving does not erase what the platform reported.
        assert_eq!(reloaded.facts.len(), 1);
    }

    #[test]
    fn a_case_and_its_pending_action_are_written_together() {
        use crate::approvals::{ActionTarget, PendingAction};
        let store = Store::open_in_memory().unwrap();
        let now = Utc::now();
        let case = Case::new("github:oceanbase/powercontext#42", now);
        let action = PendingAction::new(
            "act_1",
            &case.id,
            1,
            ActionTarget::GithubIssue {
                repository: "oceanbase/powercontext".to_string(),
                title: "startup fails after upgrade".to_string(),
                origin: None,
                requester: None,
                english: false,
            },
            "body",
            now,
        );
        store.commit_case_and_action(&case, Some(&action)).unwrap();
        assert!(store.load_case(&case.key).unwrap().is_some());
        let stored = store.load_action("act_1").unwrap().expect("action");
        // The approval binding is the content digest, not the id: an id survives an edit.
        assert_eq!(stored.content_hash, action.content_hash);
        assert_eq!(stored.token(), action.token());
        assert_eq!(store.actions_for_case(&case.id).unwrap().len(), 1);
        assert_eq!(
            store.outstanding_notices("moderators").unwrap(),
            vec![stored.clone()]
        );
        store.record_notice(&stored, "moderators").unwrap();
        assert!(store.outstanding_notices("moderators").unwrap().is_empty());
        assert_eq!(
            store.outstanding_notices("new-moderators").unwrap(),
            vec![stored]
        );
    }

    #[test]
    fn pre_upgrade_actions_keep_their_token_and_approval_after_a_restart() {
        use crate::approvals::{approval_token, content_hash, ActionStatus};
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("state.db");
        let legacy_target = r#"{"kind":"github_issue","repository":"oceanbase/powercontext","title":"startup fails"}"#;
        let envelope = format!("CASE-1\n1\n{legacy_target}\nbody");
        let token = approval_token(&envelope);
        let digest = content_hash(&envelope);
        let now = Utc::now();
        {
            let store = Store::open(&path).unwrap();
            let conn = store.lock().unwrap();
            for (id, status, approved_hash) in [
                ("act-pending", "pending", None),
                ("act-approved", "approved", Some(digest.clone())),
            ] {
                conn.execute(
                    "INSERT INTO pending_actions
                        (id, case_id, target, content, content_hash, case_version, status,
                         approved_by, approved_hash, approved_case_version, remote_id,
                         created_at, updated_at)
                     VALUES (?1, 'CASE-1', ?2, 'body', ?3, 1, ?4, ?5, ?6, ?7, NULL, ?8, ?8)",
                    params![
                        id,
                        legacy_target,
                        content_hash("body"),
                        status,
                        approved_hash.as_ref().map(|_| "ou_maintainer"),
                        approved_hash,
                        approved_hash.as_ref().map(|_| 1_i64),
                        now.to_rfc3339(),
                    ],
                )
                .unwrap();
            }
        }
        let store = Store::open(&path).unwrap();
        let pending = store.load_action("act-pending").unwrap().expect("pending");
        assert_eq!(pending.status, ActionStatus::Pending);
        assert_eq!(pending.token(), token, "the pending token is unchanged");
        let approved = store
            .load_action("act-approved")
            .unwrap()
            .expect("approved");
        assert_eq!(
            approved.ready_to_send(),
            Ok(()),
            "an already-approved write is still approved"
        );
    }

    #[test]
    fn approval_and_result_receipts_are_recorded_independently() {
        use crate::approvals::{ActionTarget, PendingAction};
        use chrono::Duration;
        let store = Store::open_in_memory().unwrap();
        let now = Utc::now();
        let case = Case::new("feishu:oc_group#om_root", now);
        let mut action = PendingAction::new(
            "act-feishu-issue-1",
            &case.id,
            1,
            ActionTarget::GithubIssue {
                repository: "oceanbase/powercontext".to_string(),
                title: "t".to_string(),
                origin: Some(crate::domain::Channel::feishu("oc_group", "om_root", false)),
                requester: Some("ou_alice".to_string()),
                english: false,
            },
            "body",
            now,
        );
        store.commit_case_and_action(&case, Some(&action)).unwrap();
        let failed_at = now + Duration::seconds(1);
        action.mark_failed(failed_at);
        store.save_action(&action).unwrap();
        store.record_notice(&action, "issue-result").unwrap();
        assert!(store.outstanding_issue_results().unwrap().is_empty());
        store.record_notice(&action, "oc_approvals").unwrap();
        // The approval receipt must not overwrite the result receipt, or the result is delivered
        // again on every poll after it succeeded.
        assert!(store.outstanding_issue_results().unwrap().is_empty());
        assert!(store
            .outstanding_notices("oc_approvals")
            .unwrap()
            .is_empty());
    }

    #[test]
    fn an_existing_single_key_notice_table_is_rebuilt_and_keeps_its_receipts() {
        use crate::approvals::{ActionTarget, PendingAction};
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("state.db");
        let now = Utc::now();
        {
            let conn = Connection::open(&path).unwrap();
            conn.execute_batch(
                "PRAGMA journal_mode=WAL;
                 CREATE TABLE approval_notices (
                    action_id TEXT PRIMARY KEY,
                    action_updated_at TEXT NOT NULL,
                    chat TEXT NOT NULL
                 );
                 -- A leftover temporary table from an upgrade that was interrupted before the
                 -- transaction was in place must not stop the retry.
                 CREATE TABLE approval_notices_composite (action_id TEXT PRIMARY KEY);",
            )
            .unwrap();
            conn.execute(
                "INSERT INTO approval_notices(action_id, action_updated_at, chat)
                 VALUES ('act-feishu-issue-2', ?1, 'oc_approvals')",
                params![now.to_rfc3339()],
            )
            .unwrap();
        }
        let store = Store::open(&path).unwrap();
        let receipts: i64 = store
            .lock()
            .unwrap()
            .query_row("SELECT COUNT(*) FROM approval_notices", [], |row| {
                row.get(0)
            })
            .unwrap();
        assert_eq!(receipts, 1, "the existing receipt survives the upgrade");
        let action = PendingAction::new(
            "act-feishu-issue-2",
            "CASE-2",
            1,
            ActionTarget::GithubIssue {
                repository: "oceanbase/powercontext".to_string(),
                title: "t".to_string(),
                origin: None,
                requester: None,
                english: false,
            },
            "body",
            now,
        );
        store
            .record_notice(&action, "issue-result")
            .expect("the rebuilt table keys a receipt by the destination as well");
        let receipts: i64 = store
            .lock()
            .unwrap()
            .query_row("SELECT COUNT(*) FROM approval_notices", [], |row| {
                row.get(0)
            })
            .unwrap();
        assert_eq!(receipts, 2);
    }

    #[test]
    fn only_unfinished_actions_are_reported_after_a_restart() {
        use crate::approvals::{ActionTarget, PendingAction};
        let store = Store::open_in_memory().unwrap();
        let now = Utc::now();
        let target = ActionTarget::GithubIssue {
            repository: "oceanbase/powercontext".to_string(),
            title: "t".to_string(),
            origin: None,
            requester: None,
            english: false,
        };
        let mut sent = PendingAction::new("act_sent", "CASE-1", 1, target.clone(), "sent", now);
        let token = sent.token();
        sent.approve("ou_maintainer", &token, 1, now).unwrap();
        sent.mark_sent(Some("https://example/1"), now);
        store.save_action(&sent).unwrap();

        let mut unknown =
            PendingAction::new("act_unknown", "CASE-1", 1, target.clone(), "lost", now);
        let token = unknown.token();
        unknown.approve("ou_maintainer", &token, 1, now).unwrap();
        unknown.mark_unknown(now);
        store.save_action(&unknown).unwrap();

        let pending = PendingAction::new("act_pending", "CASE-1", 1, target, "waiting", now);
        store.save_action(&pending).unwrap();

        let open: Vec<String> = store
            .open_actions()
            .unwrap()
            .into_iter()
            .map(|action| action.id)
            .collect();
        // A sent action is finished. An unknown outcome and an unapproved one both need pending_question.
        assert_eq!(
            open,
            vec!["act_pending".to_string(), "act_unknown".to_string()]
        );
    }

    #[test]
    fn resolving_a_case_retires_its_unpublished_actions_and_keeps_what_was_sent() {
        use crate::approvals::{ActionStatus, ActionTarget, PendingAction};
        let store = Store::open_in_memory().unwrap();
        let now = Utc::now();
        let target = ActionTarget::GithubIssue {
            repository: "oceanbase/powercontext".to_string(),
            title: "startup fails".to_string(),
            origin: None,
            requester: None,
            english: false,
        };
        let pending = PendingAction::new("act_p", "CASE-1", 1, target.clone(), "waiting", now);
        store.save_action(&pending).unwrap();
        let mut sent = PendingAction::new("act_s", "CASE-1", 1, target, "sent", now);
        sent.approve("alice", &sent.token(), 1, now).unwrap();
        sent.mark_sent(Some("https://example/1"), now);
        store.save_action(&sent).unwrap();

        assert_eq!(store.cancel_actions_for_case("CASE-1", now).unwrap(), 1);
        assert_eq!(
            store.load_action("act_p").unwrap().unwrap().status,
            ActionStatus::Cancelled
        );
        // What already left the process keeps its outcome; only real cancellations are silent.
        assert_eq!(
            store.load_action("act_s").unwrap().unwrap().status,
            ActionStatus::Sent
        );
        // A cancelled action is no longer open work, so `status` stops counting it.
        assert!(store.open_actions().unwrap().is_empty());
    }
}
