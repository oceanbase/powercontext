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

/// Give the child exactly `env`, or hand it the parent environment when `None`.
///
/// `Some(empty)` must not fall back to inheriting: an operator who empties `agent.envAllowlist`
/// is asking for no credentials, and the earlier branch gave the child every secret in the
/// controller instead. `None` is the explicit "inherit" case and stays available for commands that
/// genuinely need the ambient environment.
pub fn apply_env(command: &mut Command, env: Option<&BTreeMap<OsString, OsString>>) {
    let Some(env) = env else {
        return;
    };
    command.env_clear();
    command.envs(env);
}

/// Run a program and collect its output.
///
/// `env` is the child's whole environment: `Some` replaces it, `None` inherits the parent's.
pub async fn run_command(
    program: &str,
    args: &[String],
    cwd: &Path,
    env: Option<&BTreeMap<OsString, OsString>>,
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
    apply_env(&mut command, env);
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
    // Abort the writer as soon as the wait ends. Killing the direct child does not close the pipe
    // when a descendant inherited it, so awaiting a blocked `write_all` would push the deadline out
    // by however long that descendant lives.
    if let Some(writer) = writer {
        writer.abort();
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

/// The first prose paragraph of a text.
///
/// Headings, list items and fenced code are structure, not prose, so they are passed over: an
/// answer that opens with `## Answer` still carries its answer in the lines below the heading.
/// The paragraph ends at the first blank line, and the result is truncated for a summary.
pub fn first_prose_paragraph(text: &str) -> Option<String> {
    let mut paragraph: Vec<&str> = Vec::new();
    let mut fenced = false;
    for line in text.lines() {
        let trimmed = line.trim();
        if trimmed.starts_with("```") {
            fenced = !fenced;
            continue;
        }
        if fenced {
            continue;
        }
        if trimmed.is_empty() {
            if !paragraph.is_empty() {
                break;
            }
            continue;
        }
        if trimmed.starts_with('#') || is_list_item(trimmed) {
            continue;
        }
        paragraph.push(trimmed);
    }
    if paragraph.is_empty() {
        return None;
    }
    Some(truncate_chars(&paragraph.join("\n"), 400))
}

/// Whether a line is a list item rather than prose.
fn is_list_item(line: &str) -> bool {
    if let Some(rest) = line.strip_prefix("- ").or_else(|| line.strip_prefix("* ")) {
        return !rest.trim().is_empty();
    }
    let digits: String = line.chars().take_while(char::is_ascii_digit).collect();
    !digits.is_empty() && line[digits.len()..].starts_with(". ")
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
            None,
            Some(&input),
            Duration::from_millis(200),
        )
        .await
        .expect("spawn sh");
        assert!(output.timed_out);
    }

    #[cfg(windows)]
    #[tokio::test]
    async fn an_empty_environment_still_starts_a_child_on_windows() {
        // Clearing the map must not make the child unstartable: the loader resolves `cmd` from the
        // parent's search path, not from the child's environment.
        let empty = BTreeMap::new();
        let output = run_command(
            "cmd",
            &["/C".to_string(), "echo hi".to_string()],
            Path::new("."),
            Some(&empty),
            None,
            Duration::from_secs(10),
        )
        .await
        .expect("spawn cmd");
        assert!(
            output.success(),
            "empty environment failed to start: {}",
            output.combined()
        );
        assert_eq!(output.stdout.trim(), "hi");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn an_empty_map_clears_the_environment_instead_of_inheriting_it() {
        // `sh` resolves its own path, so this works even with no PATH in the child.
        let mut child_only = BTreeMap::new();
        child_only.insert(
            OsString::from("PC_MATE_CHILD_ONLY"),
            OsString::from("passed"),
        );
        let output = run_command(
            "/bin/sh",
            &[
                "-c".to_string(),
                "echo \"${HOME:-absent} ${PC_MATE_CHILD_ONLY:-missing}\"".to_string(),
            ],
            Path::new("."),
            Some(&child_only),
            None,
            Duration::from_secs(10),
        )
        .await
        .expect("spawn sh");
        assert_eq!(
            output.stdout.trim(),
            "absent passed",
            "a supplied map must be the child's whole environment"
        );

        let empty = BTreeMap::new();
        let cleared = run_command(
            "/bin/sh",
            &["-c".to_string(), "echo \"${HOME:-absent}\"".to_string()],
            Path::new("."),
            Some(&empty),
            None,
            Duration::from_secs(10),
        )
        .await
        .expect("spawn sh");
        assert_eq!(
            cleared.stdout.trim(),
            "absent",
            "an empty allowlist must not inherit the parent environment"
        );

        let inherited = run_command(
            "/bin/sh",
            &["-c".to_string(), "echo \"${HOME:+present}\"".to_string()],
            Path::new("."),
            None,
            None,
            Duration::from_secs(10),
        )
        .await
        .expect("spawn sh");
        assert_eq!(
            inherited.stdout.trim(),
            "present",
            "None must keep inheriting"
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_descendant_holding_stdin_does_not_extend_the_deadline() {
        // The direct child exits at once, but the background `sleep` keeps the stdin pipe open, so
        // the prompt write stays blocked. Awaiting that writer used to outlive the timeout.
        let input = "x".repeat(1_000_000);
        let started = std::time::Instant::now();
        let output = run_command(
            "/bin/sh",
            &[
                "-c".to_string(),
                "sleep 15 >/dev/null 2>&1 & exit 0".to_string(),
            ],
            Path::new("."),
            None,
            Some(&input),
            Duration::from_secs(5),
        )
        .await
        .expect("spawn sh");
        let elapsed = started.elapsed();
        assert!(!output.timed_out, "the direct child finished on its own");
        assert!(
            elapsed < Duration::from_secs(5),
            "the writer delayed the result for {elapsed:?}"
        );
    }
}
