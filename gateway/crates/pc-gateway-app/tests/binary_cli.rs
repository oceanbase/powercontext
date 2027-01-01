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

//! Informational commands query a running Gateway or work offline, without starting Core.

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
            assert!(text.contains("cache [--json]"));
            assert!(text.contains("subscription-status"));
            assert!(text.contains("PC_GATEWAY_*"));
        }
    }
}

async fn cache_cli(
    status: axum::http::StatusCode,
    metrics: &str,
    args: &[&str],
) -> std::process::Output {
    use axum::{routing::get, Router};

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let body = metrics.to_owned();
    let server = Router::new()
        .route("/unrelated", get(|| async { format!("{LOCAL}# EOF") }))
        .route(
            "/gateway/metrics",
            get(move |headers: axum::http::HeaderMap| async move {
                assert!(!headers.contains_key("authorization"));
                (status, [("location", "/unrelated")], body)
            }),
        );
    let handle = tokio::spawn(async move { axum::serve(listener, server).await.unwrap() });
    let output = tokio::process::Command::new(env!("CARGO_BIN_EXE_pc-gateway"))
        .arg("cache")
        .args(args)
        .env("PC_GATEWAY_LISTEN", format!("0.0.0.0:{port}"))
        .env("HTTP_PROXY", "http://127.0.0.1:1")
        .env("NO_PROXY", "")
        .env("PC_GATEWAY_API_KEY", "not a valid key")
        .output()
        .await
        .unwrap();
    handle.abort();
    output
}

const LOCAL: &str = r#"powercontext_gateway_prepare_total{result="prepared"} 2
powercontext_gateway_prepare_total{result="hit_replay"} 1
powercontext_gateway_prepare_total{result="skipped"} 2
powercontext_gateway_prepare_total{result="empty"} 3
powercontext_gateway_prepare_total{result="failed"} 0
"#;

#[tokio::test]
async fn cache_reports_separate_replays_and_paired_main_provider_usage() {
    let usage = r#"powercontext_gateway_provider_cache_responses_total{purpose="main",population="complete"} 8
powercontext_gateway_provider_cache_responses_total{purpose="main",population="read_known"} 4
powercontext_gateway_provider_cache_responses_total{purpose="main",population="hit"} 2
powercontext_gateway_provider_cache_responses_total{purpose="main",population="paired"} 3
powercontext_gateway_provider_cache_tokens_total{purpose="main",direction="input"} 400
powercontext_gateway_provider_cache_tokens_total{purpose="main",direction="cache_read"} 100
powercontext_gateway_provider_cache_responses_total{purpose="internal",population="hit"} 4
powercontext_gateway_provider_cache_tokens_total{purpose="prefix_extract",direction="input"} 400
powercontext_gateway_delivered_cache_responses_total{population="hit"} 1
powercontext_gateway_cache_responses_total{population="hit"} 6
# EOF
"#;
    let output = cache_cli(
        axum::http::StatusCode::OK,
        &format!("{LOCAL}{usage}"),
        &["--json"],
    )
    .await;
    assert!(output.status.success());
    let data: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(data["local"]["hit_replay"], 1);
    assert_eq!(data["local"]["empty"], 3);
    assert_eq!(data["provider"]["hit_rate"], 0.5);
    assert_eq!(data["provider"]["token_share"], 0.25);
    assert_eq!(data["provider"]["usage_coverage"], 0.375);
}

#[tokio::test]
async fn cache_distinguishes_missing_usage_from_an_explicit_zero() {
    let complete = r#"powercontext_gateway_provider_cache_responses_total{purpose="main",population="complete"} 1"#;
    let output = cache_cli(
        axum::http::StatusCode::OK,
        &format!("{LOCAL}{complete}\n# EOF"),
        &["--json"],
    )
    .await;
    let data: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    let usage = data["provider"].as_object().unwrap();
    assert!(usage["hit_rate"].is_null() && usage["token_share"].is_null());
    assert_eq!(usage["usage_coverage"], 0.0);

    let known = r#"powercontext_gateway_provider_cache_responses_total{purpose="main",population="read_known"} 1"#;
    let output = cache_cli(
        axum::http::StatusCode::OK,
        &format!("{LOCAL}{complete}\n{known}\n# EOF"),
        &[],
    )
    .await;
    assert!(output.status.success());
    let text = String::from_utf8(output.stdout).unwrap();
    assert!(text.contains("0.0% (0 of 1 main responses"));
    assert!(text
        .lines()
        .any(|line| line.starts_with("Cached input") && line.ends_with("unknown")));
}

#[tokio::test]
async fn cache_rejects_wrong_services_and_failed_scrapes_without_printing_their_bodies() {
    use axum::http::StatusCode;
    let valid = format!("{LOCAL}# EOF");
    for (status, body) in [
        (StatusCode::OK, "unrelated service details"),
        (StatusCode::FOUND, valid.as_str()),
        (StatusCode::BAD_GATEWAY, valid.as_str()),
    ] {
        let output = cache_cli(status, body, &["--json"]).await;
        assert!(!output.status.success());
        assert!(output.stdout.is_empty());
        assert!(!String::from_utf8(output.stderr)
            .unwrap()
            .contains("unrelated"));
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
