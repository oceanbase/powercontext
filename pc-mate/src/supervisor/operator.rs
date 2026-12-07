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

//! The delegations that wait to run.
//!
//! The kernel hands the operator a work_item and its delegation; the operator does not run them
//! itself, because a run takes minutes and the loop that started it must not wait. The supervisor
//! takes the queued delegations and runs them, one at a time.

use std::collections::{HashSet, VecDeque};
use std::sync::Mutex;

use crate::kernel::contracts::Operator;
use crate::kernel::entities::{Delegation, DelegationStage, WorkItem};
use crate::kernel::workitems::stage_for;

/// The operator of the supervisor.
#[derive(Default)]
pub struct WorktreeOperator {
    queued: Mutex<VecDeque<(WorkItem, Delegation)>>,
    running: Mutex<HashSet<String>>,
}

impl WorktreeOperator {
    /// The delegation that waits to run, oldest first.
    pub fn take(&self) -> Option<(WorkItem, Delegation)> {
        let mut queued = self.queued.lock().ok()?;
        let mut running = self.running.lock().ok()?;
        let position = queued
            .iter()
            .position(|(item, _)| !running.contains(&item.id))?;
        let next = queued.remove(position)?;
        running.insert(next.0.id.clone());
        Some(next)
    }

    /// Put a delegation back at the front because no run slot was free.
    ///
    /// `take` also marks the work item as running; that mark is removed here so the item stays
    /// eligible for the next free slot.
    pub fn requeue_front(&self, (work_item, delegation): (WorkItem, Delegation)) {
        self.running
            .lock()
            .expect("running work")
            .remove(&work_item.id);
        if let Ok(mut queued) = self.queued.lock() {
            queued.push_front((work_item, delegation));
        }
    }

    pub fn has_work_for(&self, work_item_id: &str) -> bool {
        let queued = self.queued.lock().expect("operator queue");
        queued.iter().any(|(item, _)| item.id == work_item_id)
            || self
                .running
                .lock()
                .expect("running work")
                .contains(work_item_id)
    }

    pub fn finished(&self, work_item_id: &str) {
        self.running
            .lock()
            .expect("running work")
            .remove(work_item_id);
    }

    /// How many delegations wait.
    pub fn len(&self) -> usize {
        self.queued.lock().map(|queued| queued.len()).unwrap_or(0)
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

impl Operator for WorktreeOperator {
    fn start(&self, work_item: &WorkItem, delegation: &Delegation) {
        if let Ok(mut queued) = self.queued.lock() {
            queued.push_back((work_item.clone(), delegation.clone()));
        }
    }

    fn deliver(&self, work_item: &WorkItem, delegation: &Delegation) {
        // The inputs are already on the work_item, so the next run of the delegation reads them. A
        // running delegation is not restarted for them.
        let _ = (work_item, delegation);
    }

    fn stop(&self, work_item: &WorkItem, delegation: &Delegation, reason: &str) {
        let _ = (work_item, delegation, reason);
        if let Ok(mut queued) = self.queued.lock() {
            queued.retain(|(queued_work_item, queued_delegation)| {
                queued_work_item.id != work_item.id || queued_delegation.id != delegation.id
            });
        }
    }
}

/// The stage an delegation runs under.
///
/// A authority that may write runs in a worktree of its own; every other delegation reads the
/// shared checkout and may not change it.
pub fn stage_of(work_item: &WorkItem, writable: bool) -> DelegationStage {
    stage_for(&work_item.authority, writable)
}
