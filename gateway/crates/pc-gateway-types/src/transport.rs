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

// Adapted for independent Gateway routes from experimental commit b81c01f4f.

//! Content-free facts observed between an admitted send and upstream body EOF.

use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ModelProtocol {
    Http,
    Websocket,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TransportStage {
    Upgrade,
    WritingRequest,
    AwaitingFirstEvent,
    AwaitingHeaders,
    Streaming,
    Complete,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HttpFallback {
    UpgradeNoHeaders,
    UpgradeRefused,
    InvalidUpgrade,
    UpgradeTimeout,
    UpgradeFailed,
    RecentRefusal,
    NotEligible,
    Capacity,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TransportFailure {
    WriteFailed,
    PingFailed,
    PeerClose,
    UnexpectedEof,
    ReadIo,
    ProtocolError,
    UnexpectedFrame,
    InvalidJson,
    InvalidEvent,
    WriteTimeout,
    FirstEventTimeout,
    HeaderTimeout,
    IdleTimeout,
    HttpConnect,
    HttpRequest,
    HttpBody,
    ForwardTimeout,
    MissingTerminal,
    Capacity,
}

/// Last observation, including on future destruction. Does not decide retries or delivery.
#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize, Deserialize)]
pub struct TransportEvidence {
    pub stage: TransportStage,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub protocol: Option<ModelProtocol>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub failure: Option<TransportFailure>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fallback: Option<HttpFallback>,
    pub upgrade_attempts: u8,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reused: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub incremental: Option<bool>,
    /// Process-local connection sequence. Contains no peer or network identifiers.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub socket_tag: Option<u32>,
    /// Transport start to local write completion, never proof of provider receipt.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub write_completed_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub first_event_ms: Option<u64>,
    pub pings_sent: u32,
    pub pongs_received: u32,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub close_code: Option<u16>,
}
