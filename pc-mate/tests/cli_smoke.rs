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

use std::path::Path;
use std::process::Command;

fn binary() -> Command {
    Command::new(env!("CARGO_BIN_EXE_pc-maintainer"))
}

#[test]
fn init_creates_settings_and_readable_state() {
    let temp = tempfile::tempdir().unwrap();
    let output = binary().arg("init").arg(temp.path()).output().unwrap();
    assert!(
        output.status.success(),
        "init failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(temp.path().join("settings.yaml").is_file());
    assert!(temp.path().join(".pc-maintainer/keynotes.md").is_file());
    assert!(temp.path().join(".pc-maintainer/meta").is_dir());

    let settings = temp.path().join("settings.yaml");
    let output = binary()
        .args([
            "status",
            "--settings",
            settings.to_string_lossy().as_ref(),
            "--json",
        ])
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "status failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let value: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(value["tickets"], 0);
    assert_eq!(value["triageRecords"], 0);
    // The case and action records are part of the readable state from the first run, so an operator
    // never has to guess whether the database was created.
    assert_eq!(value["cases"].as_array().map(Vec::len), Some(0));
    assert_eq!(value["pendingActions"].as_array().map(Vec::len), Some(0));
}

#[test]
fn init_applies_the_schema_instead_of_leaving_an_empty_file() {
    let temp = tempfile::tempdir().unwrap();
    assert!(binary()
        .arg("init")
        .arg(temp.path())
        .output()
        .unwrap()
        .status
        .success());
    let database = temp.path().join(".pc-maintainer/state.db");
    let bytes = std::fs::metadata(&database).expect("state.db").len();
    // A zero-byte file looks like a database and answers no query.
    assert!(bytes > 0, "state.db is empty");
}

#[test]
fn logs_requires_an_existing_log_file() {
    let temp = tempfile::tempdir().unwrap();
    let output = binary().arg("init").arg(temp.path()).output().unwrap();
    assert!(output.status.success());
    let settings = temp.path().join("settings.yaml");
    let output = binary()
        .args(["logs", "--settings", settings.to_string_lossy().as_ref()])
        .output()
        .unwrap();
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr).contains("main.log"));
}

#[test]
fn init_refuses_to_overwrite_without_force() {
    let temp = tempfile::tempdir().unwrap();
    assert!(binary()
        .arg("init")
        .arg(temp.path())
        .output()
        .unwrap()
        .status
        .success());
    let output = binary().arg("init").arg(temp.path()).output().unwrap();
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr).contains("--force"));
    assert!(Path::new(&temp.path().join("settings.yaml")).is_file());
}
