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

//! The assessment of a batch of messages.
//!
//! The core asks for an assessment and expects the answer later, because the model call takes
//! longer than a turn of the loop. The assessor therefore keeps the candidate until the
//! supervisor asks for it, and the supervisor runs the four-way intent analysis and decides.
//!
//! A batch is one assessment. Consecutive messages about one problem are read together, so the
//! model sees the whole report and the agent answers it once.

use std::collections::VecDeque;
use std::sync::Mutex;

use crate::core::ports::{Assessor, Candidate};

/// The assessor of the supervisor.
#[derive(Default)]
pub struct TriageAssessor {
    queued: Mutex<VecDeque<Candidate>>,
}

impl TriageAssessor {
    /// The candidate that waits to be assessed, oldest first.
    pub fn take(&self) -> Option<Candidate> {
        self.queued.lock().ok()?.pop_front()
    }

    /// How many candidates wait.
    pub fn len(&self) -> usize {
        self.queued.lock().map(|queued| queued.len()).unwrap_or(0)
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

impl Assessor for TriageAssessor {
    fn request(&self, candidate: &Candidate) {
        if let Ok(mut queued) = self.queued.lock() {
            queued.push_back(candidate.clone());
        }
    }

    fn release(&self, eval_id: &str) {
        if let Ok(mut queued) = self.queued.lock() {
            queued.retain(|candidate| candidate.eval_id != eval_id);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::model::{Strength, Thread, ThreadRef};
    use chrono::Utc;

    fn candidate(eval_id: &str) -> Candidate {
        Candidate {
            eval_id: eval_id.to_string(),
            thread: Thread::new(ThreadRef::new("feishu", "oc_chat"), Utc::now()),
            triggers: Vec::new(),
            strength: Strength::Explicit,
            policy_version: "test".to_string(),
            tickets: Vec::new(),
        }
    }

    #[test]
    fn a_candidate_waits_until_the_supervisor_asks_for_it() {
        let assessor = TriageAssessor::default();
        assessor.request(&candidate("eval-1"));
        assert_eq!(assessor.len(), 1);
        assert_eq!(assessor.take().unwrap().eval_id, "eval-1");
        assert!(assessor.is_empty());
    }

    #[test]
    fn a_released_candidate_is_not_assessed_anymore() {
        let assessor = TriageAssessor::default();
        assessor.request(&candidate("eval-1"));
        assessor.release("eval-1");
        assert!(assessor.is_empty());
    }
}
