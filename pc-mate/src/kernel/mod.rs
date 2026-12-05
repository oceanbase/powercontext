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

//! The domain kernel: the aggregates and the single pipeline that drives them.
//!
//! The pipeline is `InboundEvent -> Ingress -> Judgement -> Ruling -> Authority ->
//! WorkItem -> Delegation -> DelegationReport -> Mailbox`. Every aggregate is
//! persisted through [`contracts::Storage`], so the same domain code runs in a
//! test against memory and in the service against SQLite.

pub mod contracts;
pub mod ctx;
pub mod delegations;
pub mod entities;
pub mod failure;
pub mod ingress;
pub mod judgements;
pub mod keys;
pub mod pipeline;
pub mod rationale;
pub mod responses;
#[cfg(test)]
mod tests;
pub mod workitems;

pub use contracts::{
    EvidenceScope, GateDecision, Gatekeeper, Mailbox, Operator, ReviewOutcome, Reviewer, Storage,
    Suggestion,
};
pub use entities::{Authority, AuthorityLevel, WorkItem};
pub use failure::{CoreError, CoreResult};
pub use pipeline::Pipeline;
