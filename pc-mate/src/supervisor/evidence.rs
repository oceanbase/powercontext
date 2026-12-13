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

//! Which sources the supervisor reads.

use crate::config::Settings;
use crate::kernel::contracts::{EvidenceScope, ScopeReading};

/// The sources this installation listens to.
pub struct PcMateEvidence {
    feishu: bool,
    github: bool,
}

impl PcMateEvidence {
    pub fn new(settings: &Settings) -> Self {
        Self {
            feishu: settings.feishu.enabled,
            github: settings.github.enabled,
        }
    }
}

impl EvidenceScope for PcMateEvidence {
    fn scope(&self, source: &str, _meta: &serde_json::Value) -> ScopeReading {
        match source {
            "feishu" => {
                if self.feishu {
                    // The bot sits in the chat and hears every message there; whether a message is
                    // addressed to it is the gate's question, not the source's.
                    ScopeReading::Listened {
                        observed: true,
                        row: None,
                    }
                } else {
                    ScopeReading::Refused {
                        reason: "source_off".to_string(),
                    }
                }
            }
            "github" => {
                if self.github {
                    ScopeReading::Listened {
                        observed: true,
                        row: None,
                    }
                } else {
                    ScopeReading::Refused {
                        reason: "source_off".to_string(),
                    }
                }
            }
            _ => ScopeReading::Refused {
                reason: "unsupported".to_string(),
            },
        }
    }
}
