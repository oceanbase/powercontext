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

use std::collections::BTreeMap;
use std::ffi::OsString;
use std::path::Path;
use std::process::Stdio;
use std::time::Duration;

use anyhow::{Context, Result};
use chrono::{DateTime, NaiveDateTime, Utc};
use tokio::io::AsyncWriteExt;
use tokio::process::Command;

#[derive(Debug, Clone)]
pub struct CommandOutput {
    pub status: Option<i32>,
    pub stdout: String,
    pub stderr: String,
    pub timed_out: bool,
}

impl CommandOutput {
    pub fn success(&self) -> bool {
        self.status == Some(0) && !self.timed_out
    }

    pub fn combined(&self) -> String {
        match (self.stdout.trim(), self.stderr.trim()) {
            ("", "") => String::new(),
            ("", stderr) => stderr.to_string(),
            (stdout, "") => stdout.to_string(),
            (stdout, stderr) => format!("{stdout}\n{stderr}"),
        }
    }
}

pub async fn run_command(
    program: &str,
    args: &[String],
    cwd: &Path,
    env: &BTreeMap<OsString, OsString>,
    stdin: Option<&str>,
    timeout: Duration,
) -> Result<CommandOutput> {
    let mut command = Command::new(program);
    command
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    if env.is_empty() {
        command.envs(env);
    } else {
        command.env_clear().envs(env);
    }
    let mut child = command
        .spawn()
        .with_context(|| format!("spawn {program} {}", args.join(" ")))?;
    // Feed stdin concurrently. Writing the whole prompt before waiting let a child that stops
    // reading stdin block this future indefinitely, with the timeout not yet started.
    let writer = child.stdin.take().map(|mut input| {
        let text = stdin.map(str::to_owned);
        tokio::spawn(async move {
            if let Some(text) = text {
                let _ = input.write_all(text.as_bytes()).await;
            }
            let _ = input.shutdown().await;
        })
    });
    let result = tokio::time::timeout(timeout, child.wait_with_output()).await;
    // On timeout the child is killed when the wait future is dropped, which closes the pipe and
    // releases the writer.
    if let Some(writer) = writer {
        let _ = writer.await;
    }
    match result {
        Ok(Ok(output)) => Ok(CommandOutput {
            status: output.status.code(),
            stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
            stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
            timed_out: false,
        }),
        Ok(Err(error)) => Err(error).context("wait for command"),
        Err(_) => Ok(CommandOutput {
            status: None,
            stdout: String::new(),
            stderr: format!("command timed out after {}s", timeout.as_secs()),
            timed_out: true,
        }),
    }
}

pub async fn run_shell(
    command: &str,
    cwd: &Path,
    env: &BTreeMap<OsString, OsString>,
    timeout: Duration,
) -> Result<CommandOutput> {
    #[cfg(windows)]
    {
        run_command(
            "cmd",
            &["/C".to_string(), command.to_string()],
            cwd,
            env,
            None,
            timeout,
        )
        .await
    }
    #[cfg(not(windows))]
    {
        run_command(
            "sh",
            &["-c".to_string(), command.to_string()],
            cwd,
            env,
            None,
            timeout,
        )
        .await
    }
}

pub fn parse_time(value: &str) -> DateTime<Utc> {
    if let Ok(parsed) = DateTime::parse_from_rfc3339(value) {
        return parsed.with_timezone(&Utc);
    }
    for format in ["%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"] {
        if let Ok(parsed) = NaiveDateTime::parse_from_str(value, format) {
            return parsed.and_utc();
        }
    }
    if let Ok(epoch) = value.parse::<i64>() {
        let millis = if epoch > 10_000_000_000 {
            epoch
        } else {
            epoch * 1000
        };
        if let Some(parsed) = DateTime::from_timestamp_millis(millis) {
            return parsed;
        }
    }
    Utc::now()
}

/// Drop a leading `@bot` token. The mention decides routing; it is not part of the command.
///
/// A Feishu group message reaches the parser with a leading `@PC-Mate` mention, while a GitHub
/// comment carries no mention at all, so both shapes are normalized here before a strict command
/// match. The mention is not removed from the model context, only from the text parsed as a command.
pub fn strip_leading_mention(text: &str) -> &str {
    let trimmed = text.trim_start();
    if let Some(position) = trimmed.find(char::is_whitespace) {
        if trimmed.starts_with('@') || trimmed.starts_with('＠') {
            return trimmed[position..].trim_start();
        }
    } else if trimmed.starts_with('@') || trimmed.starts_with('＠') {
        return "";
    }
    trimmed
}

pub fn truncate_chars(text: &str, max: usize) -> String {
    if text.chars().count() <= max {
        return text.to_string();
    }
    let keep = max.saturating_sub(1);
    let mut output: String = text.chars().take(keep).collect();
    output.push('…');
    output
}

pub fn quote_untrusted(text: &str, max_chars: usize) -> String {
    let text = truncate_chars(text.trim(), max_chars);
    if text.is_empty() {
        return "> (empty)".to_string();
    }
    text.lines()
        .map(|line| format!("> {line}"))
        .collect::<Vec<_>>()
        .join("\n")
}

pub fn slug(text: &str, max: usize) -> String {
    let mut result = String::new();
    let mut previous_dash = false;
    for ch in text.chars() {
        if ch.is_ascii_alphanumeric() {
            result.push(ch.to_ascii_lowercase());
            previous_dash = false;
        } else if !previous_dash && !result.is_empty() {
            result.push('-');
            previous_dash = true;
        }
        if result.len() >= max {
            break;
        }
    }
    result.trim_matches('-').to_string()
}

pub fn normalize_ws(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

pub fn format_error(output: &CommandOutput) -> String {
    let combined = output.combined();
    if combined.trim().is_empty() {
        format!("exit status {:?}", output.status)
    } else {
        truncate_chars(&combined, 1200)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn truncation_is_unicode_safe() {
        assert_eq!(truncate_chars("一二三四", 3), "一二…");
        assert_eq!(truncate_chars("abc", 3), "abc");
    }

    #[test]
    fn slug_is_git_safe() {
        assert_eq!(
            slug("Fix: startup crash / upgrade", 40),
            "fix-startup-crash-upgrade"
        );
        assert_eq!(slug("中文标题", 40), "");
    }

    #[test]
    fn parses_epoch_milliseconds() {
        let parsed = parse_time("1790000000000");
        assert!(parsed.timestamp_millis() > 1_700_000_000_000);
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_child_that_ignores_stdin_still_times_out() {
        // A prompt larger than the pipe buffer used to block before the timeout started.
        let input = "x".repeat(1_000_000);
        let output = run_command(
            "sh",
            &["-c".to_string(), "sleep 5".to_string()],
            Path::new("."),
            &BTreeMap::new(),
            Some(&input),
            Duration::from_millis(200),
        )
        .await
        .expect("spawn sh");
        assert!(output.timed_out);
    }
}
