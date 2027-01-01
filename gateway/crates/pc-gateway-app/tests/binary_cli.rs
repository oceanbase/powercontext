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

//! Informational arguments must work without Core or configuration.

use std::process::Command;

#[test]
fn version_and_help_do_not_start_the_gateway() {
    for argument in ["--version", "-V", "--help", "-h"] {
        let output = Command::new(env!("CARGO_BIN_EXE_pc-gateway"))
            .arg(argument)
            .env("PC_GATEWAY_LISTEN", "invalid-address")
            .env("PC_GATEWAY_CORE_BASE", "http://127.0.0.1:1")
            .output()
            .unwrap();
        assert!(output.status.success(), "{argument}");
        let text = String::from_utf8(output.stdout).unwrap();
        if argument == "--version" || argument == "-V" {
            assert!(text.starts_with("pc-gateway "));
            assert!(text.contains(
                option_env!("PC_GATEWAY_BUILD_VERSION").unwrap_or(env!("CARGO_PKG_VERSION"))
            ));
            assert!(text.contains(option_env!("PC_GATEWAY_BUILD_COMMIT").unwrap_or("unknown")));
        } else {
            assert!(text.contains("Usage: pc-gateway"));
            assert!(text.contains("subscription-status"));
            assert!(text.contains("PC_GATEWAY_*"));
        }
    }
}

#[test]
fn subscription_status_omits_configuration_values_on_error() {
    use std::ffi::OsStr;
    #[cfg(unix)]
    use std::os::unix::ffi::OsStrExt;

    for channels in [
        OsStr::new(r#"[{"id":"test","adapter":"private-value"}]"#),
        #[cfg(unix)]
        OsStr::from_bytes(b"[{\"id\":\"test\",\"api_key\":\"private-value\xff\"}]"),
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_pc-gateway"))
            .arg("subscription-status")
            .env_clear()
            .env("PC_GATEWAY_CHANNELS", channels)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
        let error = String::from_utf8(output.stderr).unwrap();
        assert!(error.contains("configuration"));
        assert!(!error.contains("private-value"));
    }
}

#[test]
fn timeout_env_rejects_equal_or_inverted_shutdown_budgets_and_non_utf8_values() {
    for (drain, exit) in [("1", Some("1")), ("30", None), ("6", Some("5"))] {
        let mut command = Command::new(env!("CARGO_BIN_EXE_pc-gateway"));
        command
            .env_clear()
            .env("PC_GATEWAY_LISTEN", "127.0.0.1:0")
            .env("PC_GATEWAY_CORE_BASE", "http://127.0.0.1:1")
            .env("PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS", drain);
        if let Some(exit) = exit {
            command.env("PC_GATEWAY_SHUTDOWN_EXIT_SECONDS", exit);
        }
        let output = command.output().unwrap();
        assert_eq!(output.status.code(), Some(2), "drain={drain} exit={exit:?}");
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            stderr.contains("PC_GATEWAY_SHUTDOWN_EXIT_SECONDS"),
            "{stderr}"
        );
    }

    #[cfg(unix)]
    {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;

        for name in [
            "PC_GATEWAY_UPSTREAM_TIMEOUT_SECONDS",
            "PC_GATEWAY_REQUEST_TIMEOUT_SECONDS",
            "PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS",
            "PC_GATEWAY_SHUTDOWN_EXIT_SECONDS",
        ] {
            let output = Command::new(env!("CARGO_BIN_EXE_pc-gateway"))
                .env_clear()
                .env("PC_GATEWAY_LISTEN", "127.0.0.1:0")
                .env("PC_GATEWAY_CORE_BASE", "http://127.0.0.1:1")
                .env(name, OsStr::from_bytes(b"\xff"))
                .output()
                .unwrap();
            assert_eq!(output.status.code(), Some(2), "{name}");
            let stderr = String::from_utf8_lossy(&output.stderr);
            assert!(stderr.contains(name), "{stderr}");
        }
    }
}

#[test]
fn invalid_upstream_deadlines_reject_startup_without_echoing_the_value() {
    for value in ["0", "86401", "1.5", "invalid-value"] {
        let output = Command::new(env!("CARGO_BIN_EXE_pc-gateway"))
            .env_clear()
            .env("PC_GATEWAY_LISTEN", "127.0.0.1:0")
            .env("PC_GATEWAY_CORE_BASE", "http://127.0.0.1:1")
            .env("PC_GATEWAY_UPSTREAM_TIMEOUT_SECONDS", value)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains("PC_GATEWAY_UPSTREAM_TIMEOUT_SECONDS"));
        assert!(!stderr.contains("invalid-value"));
    }
}
