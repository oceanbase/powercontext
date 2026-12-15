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

use pc_mate::config::AgentKind;
use pc_mate::config::Settings;
use pc_mate::domain::IntentMode;

/// The shipped example is the first configuration a new installation sees. Parse it with the real
/// type so a renamed field, an unknown key or a mode spelling that only exists in the docs fails
/// here instead of when a user copies the file.
///
/// `Settings::load` is deliberately not used: it requires `checkout` to exist, and the example
/// carries a placeholder path.
#[test]
fn the_example_settings_match_the_settings_type() {
    let settings: Settings = serde_yaml::from_str(include_str!("../settings.example.yaml"))
        .expect("settings.example.yaml must parse as Settings");

    // A fresh installation must not act on its own.
    assert_eq!(settings.triage.mode, IntentMode::Observe);
    assert_eq!(settings.triage.mode.as_str(), "observe");
    assert_eq!(settings.agent.kind, AgentKind::Codex);
    assert!(settings.supervisor.enabled);
    assert!(settings.operator.push);
    assert_eq!(settings.supervisor.max_concurrent_assessments, 1);
    assert_eq!(settings.operator.max_concurrent_runs, 1);
}
