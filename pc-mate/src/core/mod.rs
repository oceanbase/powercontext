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

//! The domain core, ported from `smallnest/superagent`.
//!
//! The pipeline is `Trigger -> Intake -> Eval -> Decision -> Mandate ->
//! Ticket -> Assignment -> WorkerReport -> Outbox`. Every aggregate is
//! persisted through [`ports::Repository`], so the same domain code runs in a
//! test against memory and in the service against SQLite.

pub mod assignments;
pub mod ctx;
pub mod engine;
pub mod errors;
pub mod evals;
pub mod ids;
pub mod intake;
pub mod model;
pub mod ports;
pub mod reasons;
pub mod replies;
#[cfg(test)]
mod tests;
pub mod tickets;

pub use engine::Engine;
pub use errors::{CoreError, CoreResult};
pub use model::{Mandate, Strength, Ticket};
pub use ports::{
    AssessmentOutcome, Assessor, Candidate, Executor, GateResult, Outbox, Policy, Repository,
    SourceScope,
};
