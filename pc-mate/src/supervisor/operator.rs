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

use std::collections::VecDeque;
use std::sync::Mutex;

use crate::kernel::contracts::Operator;
use crate::kernel::entities::{Delegation, DelegationStage, WorkItem};
use crate::kernel::workitems::stage_for;

/// The operator of the supervisor.
#[derive(Default)]
pub struct WorktreeOperator {
    queued: Mutex<VecDeque<(WorkItem, Delegation)>>,
}

impl WorktreeOperator {
    /// The delegation that waits to run, oldest first.
    pub fn take(&self) -> Option<(WorkItem, Delegation)> {
        self.queued.lock().ok()?.pop_front()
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
