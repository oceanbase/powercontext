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

use pc_gateway_types::{ContextProtectionCapabilities, CONTEXT_CHECK_BODY_LIMIT};
use serde_json::json;

fn caps(mode: &str, versions: &[&str]) -> serde_json::Value {
    json!({"mode":mode,"enforcing":mode == "enforcing","check_versions":versions,
        "payload_versions":[],"limits":{"payload_bytes":2097152,"capture_batch_sources":128}})
}

#[test]
fn ordinary_capacity_does_not_require_an_old_or_new_approval_contract() {
    let caps: ContextProtectionCapabilities =
        serde_json::from_value(caps("disabled", &[])).unwrap();
    assert_eq!(caps.input_payload_limit(), Some(CONTEXT_CHECK_BODY_LIMIT));
}

#[test]
fn enforcing_needs_current_content_scan_capabilities() {
    let caps: ContextProtectionCapabilities =
        serde_json::from_value(caps("enforcing", &["powercontext.context-check.v1"])).unwrap();
    assert_eq!(caps.input_payload_limit(), None);
}

#[test]
fn unknown_or_missing_mode_is_not_disabled() {
    assert!(serde_json::from_value::<ContextProtectionCapabilities>(caps("unknown", &[])).is_err());
    let mut missing = caps("disabled", &[]);
    missing.as_object_mut().unwrap().remove("mode");
    assert!(serde_json::from_value::<ContextProtectionCapabilities>(missing).is_err());
}
