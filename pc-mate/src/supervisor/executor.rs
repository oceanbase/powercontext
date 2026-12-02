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

//! The assignments that wait to run.
//!
//! The core hands the executor a ticket and its assignment; the executor does not run them
//! itself, because a run takes minutes and the loop that started it must not wait. The supervisor
//! takes the queued assignments and runs them, one at a time.

use std::collections::VecDeque;
use std::sync::Mutex;

use crate::core::model::{Assignment, AssignmentStage, Ticket};
use crate::core::ports::Executor;
use crate::core::tickets::stage_for;

/// The executor of the supervisor.
#[derive(Default)]
pub struct WorktreeExecutor {
    queued: Mutex<VecDeque<(Ticket, Assignment)>>,
}

impl WorktreeExecutor {
    /// The assignment that waits to run, oldest first.
    pub fn take(&self) -> Option<(Ticket, Assignment)> {
        self.queued.lock().ok()?.pop_front()
    }

    /// How many assignments wait.
    pub fn len(&self) -> usize {
        self.queued.lock().map(|queued| queued.len()).unwrap_or(0)
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

impl Executor for WorktreeExecutor {
    fn start(&self, ticket: &Ticket, assignment: &Assignment) {
        if let Ok(mut queued) = self.queued.lock() {
            queued.push_back((ticket.clone(), assignment.clone()));
        }
    }

    fn deliver(&self, ticket: &Ticket, assignment: &Assignment) {
        // The inputs are already on the ticket, so the next run of the assignment reads them. A
        // running assignment is not restarted for them.
        let _ = (ticket, assignment);
    }

    fn stop(&self, ticket: &Ticket, assignment: &Assignment, reason: &str) {
        let _ = (ticket, assignment, reason);
        if let Ok(mut queued) = self.queued.lock() {
            queued.retain(|(queued_ticket, queued_assignment)| {
                queued_ticket.id != ticket.id || queued_assignment.id != assignment.id
            });
        }
    }
}

/// The stage an assignment runs under.
///
/// A mandate that may write runs in a worktree of its own; every other assignment reads the
/// shared checkout and may not change it.
pub fn stage_of(ticket: &Ticket, writable: bool) -> AssignmentStage {
    stage_for(&ticket.mandate, writable)
}
