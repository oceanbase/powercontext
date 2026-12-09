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
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use anyhow::{bail, Context, Result};
use chrono::{DateTime, NaiveDateTime, Utc};
use serde::{Deserialize, Serialize};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt};
use tokio::process::Command;
use tokio::sync::watch;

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

/// The environment a controller-side git command needs, with the controller's secrets removed.
///
/// Git calls run because of files an agent wrote, so they must not inherit `LARK_*`,
/// `GITHUB_TOKEN`, `POWERCONTEXT_TOKEN` or anything else outside this list. Credentials for a
/// push or fetch are added separately from the agent's allowlisted environment.
pub fn git_environment(
    extra: Option<&BTreeMap<OsString, OsString>>,
) -> BTreeMap<OsString, OsString> {
    const KEEP: &[&str] = &[
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "TZ",
        "SHELL",
        "SystemRoot",
        "SYSTEMROOT",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "COMSPEC",
        "PATHEXT",
        "WINDIR",
        "SSH_AUTH_SOCK",
    ];
    let mut environment: BTreeMap<OsString, OsString> = std::env::vars_os()
        .filter(|(key, _)| {
            let key = key.to_string_lossy();
            KEEP.iter().any(|keep| key.eq_ignore_ascii_case(keep))
        })
        .collect();
    if let Some(extra) = extra {
        environment.extend(
            extra
                .iter()
                .map(|(key, value)| (key.clone(), value.clone())),
        );
    }
    environment
}

/// The process that owns one writable agent attempt.
///
/// The lease lives inside the worktree so it travels with the attempt, and it is removed when the
/// run ends. A controller killed with SIGKILL leaves it behind; recovery reads it, kills that
/// process group, and only then starts a replacement. A lease that cannot be read or that has no
/// pid is treated as unsafe, and recovery refuses to resume.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AttemptLease {
    pub pid: u32,
    pub program: String,
    pub started_at: DateTime<Utc>,
}

pub fn attempt_lease_path(cwd: &Path) -> PathBuf {
    cwd.join(".pc-mate").join("attempt.json")
}

async fn write_attempt_lease(path: &Path, lease: &AttemptLease) -> Result<()> {
    if let Some(parent) = path.parent() {
        tokio::fs::create_dir_all(parent).await?;
    }
    tokio::fs::write(path, serde_json::to_vec(lease)?).await?;
    Ok(())
}

/// Kill a process and, on Windows, its descendants. On Unix the agent is spawned as its own
/// process-group leader, so the negative pid reaches descendants that inherited its pipes.
pub fn terminate_tree(pid: u32) {
    #[cfg(unix)]
    {
        if pid == 0 {
            return;
        }
        let pid = pid as i32;
        // SAFETY: kill(2) takes plain integers and touches no memory. The negative pid reaches the
        // process group the agent was spawned into; the positive pid is a fallback for a target
        // that is not a group leader.
        unsafe {
            libc::kill(-pid, libc::SIGKILL);
            libc::kill(pid, libc::SIGKILL);
        }
    }
    #[cfg(windows)]
    {
        let _ = std::process::Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/T", "/F"])
            .status();
    }
}

pub fn process_alive(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    #[cfg(unix)]
    {
        // SAFETY: as above; signal 0 only performs the permission and existence check.
        let result = unsafe { libc::kill(pid as i32, 0) };
        if result == 0 {
            return true;
        }
        return std::io::Error::last_os_error().raw_os_error() == Some(libc::EPERM);
    }
    #[cfg(windows)]
    {
        let output = std::process::Command::new("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/NH"])
            .output();
        let Ok(output) = output else {
            return false;
        };
        let text = String::from_utf8_lossy(&output.stdout);
        let pid = pid.to_string();
        return text
            .lines()
            .any(|line| line.split_whitespace().nth(1) == Some(pid.as_str()));
    }
    #[allow(unreachable_code)]
    false
}

/// Whether any process in the attempt's process group is still alive.
///
/// The group leader can exit while a descendant keeps the group, the inherited pipes or the
/// worktree alive. Checking only the leader would release the worktree while that descendant
/// still writes to it. On Unix the negative pid names the whole group; on Windows there is no
/// process group, so this falls back to the leader check and the documented `taskkill /T`
/// limitation applies.
pub fn process_group_alive(pgid: u32) -> bool {
    if pgid == 0 {
        return false;
    }
    #[cfg(unix)]
    {
        // SAFETY: as above; signal 0 only performs the permission and existence check.
        let result = unsafe { libc::kill(-(pgid as i32), 0) };
        if result == 0 {
            return true;
        }
        return std::io::Error::last_os_error().raw_os_error() == Some(libc::EPERM);
    }
    #[cfg(windows)]
    {
        process_alive(pgid)
    }
    #[allow(unreachable_code)]
    false
}

/// Whether the attempt named by `pid` is still running, including descendants that outlived
/// their process-group leader.
pub fn attempt_alive(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    process_alive(pid) || process_group_alive(pid)
}

/// Kill the attempt recorded in the worktree and prove it is gone.
///
/// `None` means there was no lease at all. `Some(pid)` means the lease named a process (possibly
/// already dead) and the lease has been removed. An unreadable lease, a missing pid, or a process
/// that is still alive after the kill is an error: the caller must not start a replacement.
pub async fn fence_attempt(cwd: &Path) -> Result<Option<u32>> {
    let path = attempt_lease_path(cwd);
    let bytes = match tokio::fs::read(&path).await {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => {
            return Err(error)
                .with_context(|| format!("read the attempt lease {}", path.display()));
        }
    };
    let lease: AttemptLease = serde_json::from_slice(&bytes)
        .with_context(|| format!("parse the attempt lease {}", path.display()))?;
    if lease.pid == 0 {
        bail!(
            "the attempt lease {} has no pid; refusing to resume",
            path.display()
        );
    }
    if attempt_alive(lease.pid) {
        terminate_tree(lease.pid);
        for _ in 0..50 {
            if !attempt_alive(lease.pid) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        if attempt_alive(lease.pid) {
            bail!(
                "the previous attempt process group {} is still alive after termination; refusing to resume",
                lease.pid
            );
        }
    }
    tokio::fs::remove_file(&path)
        .await
        .with_context(|| format!("remove the attempt lease {}", path.display()))?;
    Ok(Some(lease.pid))
}

/// How much of one stream is kept. The tail is what holds a final `result` line.
const MAX_OUTPUT_BYTES: usize = 8 * 1024 * 1024;

/// How long to wait for inherited pipes to close after the direct child exits.
const PIPE_DRAIN: Duration = Duration::from_secs(1);

async fn read_bounded<R: AsyncRead + Unpin>(mut reader: R) -> Vec<u8> {
    let mut output = Vec::new();
    let mut chunk = [0u8; 16 * 1024];
    loop {
        match reader.read(&mut chunk).await {
            Ok(0) | Err(_) => break,
            Ok(read) => {
                output.extend_from_slice(&chunk[..read]);
                // Trim in batches so a 200 MB stream costs linear copying, not one drain per read.
                if output.len() > MAX_OUTPUT_BYTES * 2 {
                    let excess = output.len() - MAX_OUTPUT_BYTES;
                    output.drain(..excess);
                }
            }
        }
    }
    if output.len() > MAX_OUTPUT_BYTES {
        let excess = output.len() - MAX_OUTPUT_BYTES;
        output.drain(..excess);
    }
    output
}

/// One command stream that can be drained more than once without polling a finished task.
///
/// A `JoinHandle` panics when it is polled after it returned its value. The first drain can
/// finish the stdout reader while the descendant that inherited stderr keeps the other stream
/// open; the timeout then cancels the drain. The next drain must reuse the completed result and
/// wait only for the stream that is still open.
struct StreamReader {
    task: tokio::task::JoinHandle<()>,
    slot: Arc<Mutex<Option<Vec<u8>>>>,
    ready: watch::Receiver<bool>,
    done: bool,
    bytes: Vec<u8>,
}

impl StreamReader {
    fn spawn<R: AsyncRead + Unpin + Send + 'static>(reader: R) -> Self {
        let slot = Arc::new(Mutex::new(None));
        let (tx, ready) = watch::channel(false);
        let task_slot = Arc::clone(&slot);
        let task = tokio::spawn(async move {
            let bytes = read_bounded(reader).await;
            *task_slot.lock().expect("stream slot") = Some(bytes);
            let _ = tx.send(true);
        });
        Self {
            task,
            slot,
            ready,
            done: false,
            bytes: Vec::new(),
        }
    }

    /// Wait for this stream to end unless it already did.
    ///
    /// Cancelling this future is safe: the reader task publishes its bytes independently, so a
    /// later call finds them instead of polling a completed handle.
    async fn drain(&mut self) {
        if self.done {
            return;
        }
        loop {
            if let Some(bytes) = self.slot.lock().expect("stream slot").take() {
                self.bytes = bytes;
                self.done = true;
                return;
            }
            if self.ready.changed().await.is_err() {
                if let Some(bytes) = self.slot.lock().expect("stream slot").take() {
                    self.bytes = bytes;
                }
                self.done = true;
                return;
            }
        }
    }

    /// Abort a stream that is still open and collect its end.
    async fn stop(&mut self) {
        if self.done {
            return;
        }
        self.task.abort();
        let _ = (&mut self.task).await;
        if let Some(bytes) = self.slot.lock().expect("stream slot").take() {
            self.bytes = bytes;
        }
        self.done = true;
    }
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
    run_command_inner(program, args, cwd, env, stdin, timeout, None).await
}

/// Run an agent command and leave a durable attempt lease while it is alive.
pub async fn run_command_with_lease(
    program: &str,
    args: &[String],
    cwd: &Path,
    env: Option<&BTreeMap<OsString, OsString>>,
    stdin: Option<&str>,
    timeout: Duration,
    lease: &Path,
) -> Result<CommandOutput> {
    run_command_inner(program, args, cwd, env, stdin, timeout, Some(lease)).await
}

async fn run_command_inner(
    program: &str,
    args: &[String],
    cwd: &Path,
    env: Option<&BTreeMap<OsString, OsString>>,
    stdin: Option<&str>,
    timeout: Duration,
    lease: Option<&Path>,
) -> Result<CommandOutput> {
    let spawned_at = Utc::now();
    if let Some(path) = lease {
        let pending = AttemptLease {
            pid: 0,
            program: program.to_string(),
            started_at: spawned_at,
        };
        write_attempt_lease(path, &pending).await?;
    }
    let mut command = Command::new(program);
    command
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    #[cfg(unix)]
    command.process_group(0);
    apply_env(&mut command, env);
    let mut child = match command
        .spawn()
        .with_context(|| format!("spawn {program} {}", args.join(" ")))
    {
        Ok(child) => child,
        Err(error) => {
            if let Some(path) = lease {
                let _ = tokio::fs::remove_file(path).await;
            }
            return Err(error);
        }
    };
    let pid = child.id().unwrap_or(0);
    if let Some(path) = lease {
        let running = AttemptLease {
            pid,
            program: program.to_string(),
            started_at: spawned_at,
        };
        write_attempt_lease(path, &running).await?;
    }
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
    let stdout = child
        .stdout
        .take()
        .context("capture the command's stdout")?;
    let stderr = child
        .stderr
        .take()
        .context("capture the command's stderr")?;
    let mut stdout = StreamReader::spawn(stdout);
    let mut stderr = StreamReader::spawn(stderr);
    let result = tokio::time::timeout(timeout, child.wait()).await;
    // Abort the writer as soon as the wait ends. Killing the direct child does not close the pipe
    // when a descendant inherited it, so awaiting a blocked `write_all` would push the deadline out
    // by however long that descendant lives.
    if let Some(writer) = writer {
        writer.abort();
        let _ = writer.await;
    }
    let output = match result {
        Ok(Ok(status)) => {
            // The direct child exited. A descendant may still hold the pipes open; drain what is
            // there, then end the process group instead of waiting for it to finish on its own.
            // The second drain happens after the group is gone, so it can collect output the
            // descendant was still holding.
            if tokio::time::timeout(PIPE_DRAIN, async {
                stdout.drain().await;
                stderr.drain().await;
            })
            .await
            .is_err()
            {
                terminate_tree(pid);
                let _ = tokio::time::timeout(PIPE_DRAIN, async {
                    stdout.drain().await;
                    stderr.drain().await;
                })
                .await;
            }
            if !stdout.done || !stderr.done {
                stdout.stop().await;
                stderr.stop().await;
            }
            Ok(CommandOutput {
                status: status.code(),
                stdout: String::from_utf8_lossy(&stdout.bytes).into_owned(),
                stderr: String::from_utf8_lossy(&stderr.bytes).into_owned(),
                timed_out: false,
            })
        }
        Ok(Err(error)) => {
            stdout.stop().await;
            stderr.stop().await;
            Err(error).context("wait for command")
        }
        Err(_) => {
            stdout.stop().await;
            stderr.stop().await;
            Ok(CommandOutput {
                status: None,
                stdout: String::new(),
                stderr: format!("command timed out after {}s", timeout.as_secs()),
                timed_out: true,
            })
        }
    };
    let mut killed_cleanly = true;
    // A dead leader is not evidence that the attempt stopped: a descendant in the same process
    // group may still be alive and writing. End the group after every run, including a successful
    // one, and only release the lease once no member is left.
    terminate_tree(pid);
    if output.as_ref().is_ok_and(|value| value.timed_out) {
        // The wait future was cancelled by the deadline, so the direct child is still ours to
        // reap. Until `wait` reaps it, `kill(pid, 0)` sees a zombie and reports it alive.
        let _ = tokio::time::timeout(Duration::from_secs(5), child.wait()).await;
        // Do not hand the worktree to another attempt while this one may still be writing. The
        // lease stays behind when the process cannot be proven dead, so recovery fences it.
        for _ in 0..50 {
            if !attempt_alive(pid) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        killed_cleanly = !attempt_alive(pid);
    } else if pid != 0 {
        for _ in 0..50 {
            if !attempt_alive(pid) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        killed_cleanly = !attempt_alive(pid);
    }
    if let Some(path) = lease {
        if killed_cleanly {
            let _ = tokio::fs::remove_file(path).await;
        }
    }
    if !killed_cleanly {
        return Err(anyhow::anyhow!(
            "the agent process group {pid} is still alive after termination; the attempt lease was left \
             in place so recovery can fence it before reusing the worktree"
        ));
    }
    output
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

    #[test]
    fn git_environment_keeps_controller_secrets_out() {
        std::env::set_var("PC_MATE_TEST_BOT_SECRET", "do-not-inherit");
        let environment = git_environment(None);
        assert!(
            !environment
                .keys()
                .any(|key| key == std::ffi::OsStr::new("PC_MATE_TEST_BOT_SECRET")),
            "a git call must not inherit the controller's secrets"
        );
        std::env::remove_var("PC_MATE_TEST_BOT_SECRET");

        let mut extra = BTreeMap::new();
        extra.insert(OsString::from("GITHUB_TOKEN"), OsString::from("agent"));
        assert_eq!(
            git_environment(Some(&extra)).get(std::ffi::OsStr::new("GITHUB_TOKEN")),
            Some(&OsString::from("agent")),
            "the agent's allowlisted credentials are the only ones added"
        );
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

    #[cfg(unix)]
    #[tokio::test]
    async fn a_child_that_leaves_a_grandchild_holding_the_pipe_returns_quickly() {
        let marker = format!("pc-mate-grandchild-{}", std::process::id());
        let started = std::time::Instant::now();
        let output = run_command(
            "sh",
            &[
                "-c".to_string(),
                format!("sleep 601 & echo started # {marker}"),
            ],
            Path::new("."),
            None,
            None,
            Duration::from_secs(30),
        )
        .await
        .expect("spawn sh");
        assert!(!output.timed_out, "the direct child exited");
        assert!(output.stdout.contains("started"));
        assert!(
            started.elapsed() < Duration::from_secs(4),
            "a descendant holding the pipe must not push the wait out"
        );
        let remaining = std::process::Command::new("pgrep")
            .args(["-f", &marker])
            .output()
            .expect("run pgrep");
        assert!(
            String::from_utf8_lossy(&remaining.stdout).trim().is_empty(),
            "the descendant was killed with the group"
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_drained_stream_is_not_polled_again_after_the_other_stream_holds_the_pipe() {
        // `echo` closes stdout immediately, while the background `sleep` keeps stderr open. The
        // first drain finishes stdout and then times out on stderr; the retry must reuse the
        // finished stdout reader instead of polling its handle a second time.
        let output = run_command(
            "/bin/sh",
            &[
                "-c".to_string(),
                "sleep 10 >/dev/null & echo done; exit 0".to_string(),
            ],
            Path::new("."),
            None,
            None,
            Duration::from_secs(10),
        )
        .await
        .expect("spawn sh");
        assert!(!output.timed_out, "the direct child exited");
        assert_eq!(output.stdout.trim(), "done");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_run_that_floods_stdout_keeps_its_tail() {
        let output = run_command(
            "sh",
            &[
                "-c".to_string(),
                "head -c 209715200 /dev/zero | tr '\\0' x; printf '{\"result\":\"tail\"}\\n'"
                    .to_string(),
            ],
            Path::new("."),
            None,
            None,
            Duration::from_secs(60),
        )
        .await
        .expect("spawn sh");
        assert!(!output.timed_out);
        assert!(output.stdout.ends_with("{\"result\":\"tail\"}\n"));
        assert!(
            output.stdout.len() <= MAX_OUTPUT_BYTES,
            "the head of a flooded stream is dropped, not buffered"
        );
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

    #[cfg(unix)]
    #[tokio::test]
    async fn a_timed_out_leased_run_kills_its_process_group() {
        let temp = tempfile::tempdir().expect("temp dir");
        let pid_file = temp.path().join("descendant.pid");
        let lease = attempt_lease_path(temp.path());
        let script = format!("sleep 600 & echo $! > {}; wait", pid_file.to_string_lossy());
        let output = run_command_with_lease(
            "/bin/sh",
            &["-c".to_string(), script],
            temp.path(),
            None,
            None,
            Duration::from_millis(500),
            &lease,
        )
        .await
        .expect("spawn sh");
        assert!(output.timed_out, "the run must hit the deadline");

        let descendant: u32 = std::fs::read_to_string(&pid_file)
            .expect("the descendant pid was written")
            .trim()
            .parse()
            .expect("a pid");
        for _ in 0..50 {
            if !process_alive(descendant) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        assert!(
            !process_alive(descendant),
            "the background descendant survived the timeout"
        );
        assert!(
            !lease.exists(),
            "a cleanly terminated attempt must not leave a lease"
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn fencing_kills_the_recorded_process_and_removes_the_lease() {
        let temp = tempfile::tempdir().expect("temp dir");
        // The shell exits at once, so `sleep` is reparented and is no longer our own child: a
        // zombie of the test process would keep `kill -0` succeeding.
        let output = std::process::Command::new("/bin/sh")
            .args(["-c", "sleep 600 >/dev/null 2>&1 & echo $!"])
            .output()
            .expect("spawn sh");
        let pid: u32 = String::from_utf8_lossy(&output.stdout)
            .trim()
            .parse()
            .expect("a pid");
        let lease = attempt_lease_path(temp.path());
        std::fs::create_dir_all(lease.parent().expect("lease parent")).expect("lease dir");
        std::fs::write(
            &lease,
            serde_json::to_vec(&AttemptLease {
                pid,
                program: "sleep".to_string(),
                started_at: Utc::now(),
            })
            .expect("serialize the lease"),
        )
        .expect("write the lease");
        assert!(process_alive(pid), "the recorded process must be running");

        let fenced = fence_attempt(temp.path()).await.expect("fence the attempt");
        assert_eq!(fenced, Some(pid));
        assert!(!process_alive(pid), "the recorded process must be dead");
        assert!(!lease.exists(), "the lease is removed after fencing");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn fencing_finds_a_descendant_after_its_group_leader_exited() {
        use std::os::unix::process::CommandExt;

        let temp = tempfile::tempdir().expect("temp dir");
        let heartbeat = temp.path().join("heartbeat");
        let script = format!(
            "(while true; do echo x >> {}; sleep 0.05; done) >/dev/null 2>&1 & exit 0",
            heartbeat.to_string_lossy()
        );
        let mut leader = std::process::Command::new("/bin/sh");
        leader
            .args(["-c", &script])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .process_group(0);
        let mut leader = leader.spawn().expect("spawn the group leader");
        let pid = leader.id();
        leader.wait().expect("the leader exits at once");
        for _ in 0..50 {
            if heartbeat
                .metadata()
                .is_ok_and(|metadata| metadata.len() > 0)
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let before_fencing = heartbeat
            .metadata()
            .expect("the descendant wrote a heartbeat")
            .len();
        assert!(before_fencing > 0, "the descendant must have written");
        assert!(!process_alive(pid), "the leader is gone");
        assert!(
            process_group_alive(pid),
            "the descendant still holds the process group"
        );

        let lease = attempt_lease_path(temp.path());
        std::fs::create_dir_all(lease.parent().expect("lease parent")).expect("lease dir");
        std::fs::write(
            &lease,
            serde_json::to_vec(&AttemptLease {
                pid,
                program: "sh".to_string(),
                started_at: Utc::now(),
            })
            .expect("serialize the lease"),
        )
        .expect("write the lease");

        // Exercise a write between the first observation and fencing, as can happen under load.
        for _ in 0..50 {
            if heartbeat
                .metadata()
                .is_ok_and(|metadata| metadata.len() > before_fencing)
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let wrote_before_fencing = heartbeat
            .metadata()
            .is_ok_and(|metadata| metadata.len() > before_fencing);
        let fenced = fence_attempt(temp.path()).await.expect("fence the attempt");
        assert_eq!(fenced, Some(pid));
        assert!(
            wrote_before_fencing,
            "the descendant must be able to write before fencing starts"
        );
        assert!(!lease.exists(), "the lease is removed after fencing");
        assert!(
            !process_group_alive(pid),
            "the descendant group must be gone before the lease is released"
        );
        // Writes made between the initial observation and termination are legitimate. The
        // guarantee is that no write happens after fencing has completed.
        let after_fencing = heartbeat
            .metadata()
            .expect("the heartbeat remains after fencing")
            .len();
        tokio::time::sleep(Duration::from_millis(300)).await;
        let after = heartbeat
            .metadata()
            .map(|metadata| metadata.len())
            .unwrap_or(0);
        assert_eq!(
            after_fencing, after,
            "the descendant kept writing to the worktree after fencing"
        );
    }

    #[tokio::test]
    async fn an_unreadable_or_pidless_lease_refuses_to_resume() {
        let temp = tempfile::tempdir().expect("temp dir");
        let lease = attempt_lease_path(temp.path());
        std::fs::create_dir_all(lease.parent().expect("lease parent")).expect("lease dir");

        std::fs::write(&lease, b"{not json").expect("write a broken lease");
        assert!(
            fence_attempt(temp.path()).await.is_err(),
            "a lease that cannot be parsed must not be treated as absent"
        );
        assert!(lease.exists(), "a refused lease is left in place");

        std::fs::write(
            &lease,
            serde_json::to_vec(&AttemptLease {
                pid: 0,
                program: "codex".to_string(),
                started_at: Utc::now(),
            })
            .expect("serialize the lease"),
        )
        .expect("write a pidless lease");
        assert!(
            fence_attempt(temp.path()).await.is_err(),
            "a lease written before the spawn has no pid and must refuse"
        );
        assert!(lease.exists(), "a refused lease is left in place");
    }
}
