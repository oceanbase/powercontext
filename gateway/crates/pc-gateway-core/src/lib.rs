// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Gateway model execution, plain context replay and configured privacy scans.
//! Disabled calls perform no check RPCs. Enforcing input is checked before recall;
//! Core checks the rendered recalled block, and output is checked before delivery.
//! Content scans carry no execution credential, expiry or dependency revalidation.

mod capture;
pub use capture::CaptureStats;
mod capture_coverage;
mod disambiguation;
mod executor;
mod gate_client;
mod http_gate_client;
mod lifecycle;
mod prefix_store;
mod replay_cache;
pub mod replay_epoch;
mod transcript;
mod turn;
use pc_gateway_protocol::turn_message;
mod uds_gate_client;

pub use executor::*;
pub use gate_client::*;
pub use http_gate_client::*;
pub use lifecycle::*;
pub use prefix_store::{
    PrefixBudget, PrefixEntry, PrefixOutput, SharedMemoryBudget, PREFIX_TTL_MS,
    UPSTREAM_SESSION_HEADER,
};
pub use replay_cache::message_anchor;
pub use transcript::source_token_limit;
pub use turn::TurnCounterSnapshot;
pub use uds_gate_client::*;

mod evidence;
