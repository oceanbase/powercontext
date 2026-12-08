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

use crate::{AdmittedSend, NotSentReason, RawResponse, SendIndeterminateReason, SendOutcome};
use serde_json::{json, Value};
#[cfg(windows)]
use std::ffi::OsStr;
use std::ffi::OsString;
use std::path::Path;
#[cfg(windows)]
use std::path::PathBuf;
use std::{
    process::Stdio,
    time::{Duration, Instant},
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt};

fn forbidden_override() -> bool {
    [
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ]
    .iter()
    .any(|name| std::env::var_os(name).is_some_and(|v| !v.is_empty()))
}

pub(super) async fn send(executable: &OsString, send: AdmittedSend) -> SendOutcome {
    if forbidden_override() {
        return SendOutcome::NotSent(NotSentReason::RejectedLocally);
    }
    let Ok(request) = serde_json::from_slice::<Value>(&send.payload) else {
        return SendOutcome::NotSent(NotSentReason::RejectedLocally);
    };
    let Some(model) = request["model"].as_str() else {
        return SendOutcome::NotSent(NotSentReason::RejectedLocally);
    };
    let Ok(directory) = tempfile::tempdir() else {
        return SendOutcome::NotSent(NotSentReason::RejectedLocally);
    };
    let status = run(executable, &["auth", "status"], directory.path(), None).await;
    if !status.is_ok_and(|value| value["authMethod"] == "claude.ai" && value["loggedIn"] != false) {
        return SendOutcome::NotSent(NotSentReason::RejectedLocally);
    }
    let start = Instant::now();
    // The admitted JSON is the exact prompt byte sequence, not an unchecked reconstruction.
    // Claude Code owns its internal HTTP and retries. This path is unavailable under enforcing Core.
    let output = run(
        executable,
        &[
            "--print",
            "--output-format",
            "json",
            "--model",
            model,
            "--tools",
            "",
            "--disallowedTools",
            "mcp__*",
            "--strict-mcp-config",
            "--mcp-config",
            "{\"mcpServers\":{}}",
            "--setting-sources",
            "",
            "--safe-mode",
            "--no-session-persistence",
            "--max-turns",
            "1",
        ],
        directory.path(),
        Some(&send.payload),
    )
    .await;
    let Ok(output) = output else {
        return SendOutcome::Indeterminate(SendIndeterminateReason::LostAfterHandoff);
    };
    let Some(text) = output["result"].as_str().filter(|_| {
        output["type"] == "result"
            && output["is_error"] != true
            && output.get("subtype").is_none_or(|value| value == "success")
    }) else {
        return SendOutcome::Indeterminate(SendIndeterminateReason::LostAfterHandoff);
    };
    let finish_reason = match output["stop_reason"].as_str() {
        Some("max_tokens" | "model_context_window_exceeded") => "length",
        Some("end_turn" | "stop_sequence") => "stop",
        None if output["stop_reason"].is_null() => "stop",
        _ => return SendOutcome::Indeterminate(SendIndeterminateReason::LostAfterHandoff),
    };
    let created = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|v| v.as_secs())
        .unwrap_or(0);
    let mut body = json!({"id":format!("claude-cli-{}",uuid::Uuid::new_v4()),"object":"chat.completion","created":created,"model":model,
        "choices":[{"index":0,"message":{"role":"assistant","content":text},"finish_reason":finish_reason}]});
    if let Some(usage) = output["usage"].as_object() {
        let mut normalized = serde_json::Map::new();
        for (source, target) in [
            ("input_tokens", "prompt_tokens"),
            ("output_tokens", "completion_tokens"),
        ] {
            if let Some(value) = usage.get(source) {
                normalized.insert(target.into(), value.clone());
            }
        }
        if let Some(cached) = usage.get("cache_read_input_tokens") {
            normalized.insert(
                "prompt_tokens_details".into(),
                json!({"cached_tokens":cached}),
            );
        }
        if usage.contains_key("cache_read_input_tokens")
            || usage.contains_key("cache_creation_input_tokens")
        {
            let optional = |name: &str| usage.get(name).map_or(Some(0), Value::as_u64);
            let total = usage
                .get("input_tokens")
                .and_then(Value::as_u64)
                .and_then(|input| {
                    input
                        .checked_add(optional("cache_read_input_tokens")?)?
                        .checked_add(optional("cache_creation_input_tokens")?)
                });
            if let Some(total) = total {
                normalized.insert("prompt_tokens".into(), json!(total));
            } else {
                normalized.remove("prompt_tokens");
            }
        }
        if let Some(total) = normalized
            .get("prompt_tokens")
            .and_then(Value::as_u64)
            .and_then(|input| input.checked_add(normalized.get("completion_tokens")?.as_u64()?))
        {
            normalized.insert("total_tokens".into(), json!(total));
        }
        body["usage"] = Value::Object(normalized);
    }
    let Ok(bytes) = serde_json::to_vec(&body) else {
        return SendOutcome::Indeterminate(SendIndeterminateReason::LostAfterHandoff);
    };
    if bytes.len() > pc_gateway_types::CONTEXT_CHECK_BODY_LIMIT {
        return SendOutcome::Indeterminate(SendIndeterminateReason::BufferLimitExceeded);
    }
    SendOutcome::Delivered(RawResponse {
        upstream_payload: None,
        status: 200,
        content_type: "application/json".into(),
        usage: body.get("usage").cloned(),
        body: bytes.into(),
        response_first_byte_ms: None,
        response_complete_ms: Some(start.elapsed().as_millis() as u64),
    })
}

fn resolve_executable(executable: &OsString) -> Result<OsString, ()> {
    #[cfg(windows)]
    {
        let paths = std::env::var_os("PATH").unwrap_or_default();
        let extensions =
            std::env::var_os("PATHEXT").unwrap_or_else(|| ".COM;.EXE;.BAT;.CMD".into());
        let paths: Vec<PathBuf> = std::env::split_paths(&paths).collect();
        let extensions: Vec<OsString> = std::env::split_paths(&extensions)
            .map(|path| path.into_os_string())
            .collect();
        let cwd = std::env::current_dir().map_err(|_| ())?;
        resolve_windows_executable(executable, &cwd, &paths, &extensions)
            .map(PathBuf::into_os_string)
            .ok_or(())
    }
    #[cfg(not(windows))]
    {
        Ok(executable.clone())
    }
}

#[cfg(windows)]
fn resolve_windows_executable(
    executable: &OsStr,
    cwd: &Path,
    paths: &[PathBuf],
    extensions: &[OsString],
) -> Option<PathBuf> {
    let name = Path::new(executable);
    let explicit_location = name
        .parent()
        .is_some_and(|parent| !parent.as_os_str().is_empty());
    let roots: Vec<PathBuf> = if explicit_location {
        vec![PathBuf::new()]
    } else {
        paths.to_vec()
    };
    for root in roots {
        let candidate = if root.as_os_str().is_empty() {
            name.to_path_buf()
        } else {
            root.join(name)
        };
        let absolute = if candidate.is_absolute() {
            candidate
        } else {
            cwd.join(candidate)
        };
        if name.extension().is_some() {
            if absolute.is_file() {
                return Some(absolute);
            }
            continue;
        }
        for extension in extensions {
            let mut with_extension = absolute.clone().into_os_string();
            with_extension.push(extension);
            let with_extension = PathBuf::from(with_extension);
            if with_extension.is_file() {
                return Some(with_extension);
            }
        }
    }
    None
}

struct ProcessGroup {
    #[cfg(unix)]
    id: u32,
    #[cfg(windows)]
    job: isize,
    active: bool,
}

impl ProcessGroup {
    fn new(id: u32) -> Result<Self, ()> {
        #[cfg(unix)]
        {
            Ok(Self { id, active: true })
        }
        #[cfg(windows)]
        {
            use windows_sys::Win32::Foundation::CloseHandle;
            use windows_sys::Win32::System::JobObjects::{
                AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
                SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
                JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
            };
            use windows_sys::Win32::System::Threading::{
                OpenProcess, PROCESS_SET_QUOTA, PROCESS_TERMINATE,
            };

            // SAFETY: all handles are checked and closed on every failure path.
            // The job has no name or inherited attributes. Explicit termination
            // on cancellation also covers descendants that hold stdout open.
            unsafe {
                let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
                if job.is_null() {
                    return Err(());
                }
                let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
                limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                let configured = SetInformationJobObject(
                    job,
                    JobObjectExtendedLimitInformation,
                    &mut limits as *mut _ as *mut _,
                    std::mem::size_of_val(&limits) as u32,
                );
                if configured == 0 {
                    CloseHandle(job);
                    return Err(());
                }
                let process = OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, 0, id);
                if process.is_null() {
                    CloseHandle(job);
                    return Err(());
                }
                let assigned = AssignProcessToJobObject(job, process);
                CloseHandle(process);
                if assigned == 0 {
                    CloseHandle(job);
                    return Err(());
                }
                Ok(Self {
                    job: job as isize,
                    active: true,
                })
            }
        }
    }
}

impl Drop for ProcessGroup {
    fn drop(&mut self) {
        if self.active {
            #[cfg(unix)]
            // The child starts a new process group. Kill descendants holding stdout as well.
            unsafe {
                libc::kill(-(self.id as i32), libc::SIGKILL);
            }
            #[cfg(windows)]
            unsafe {
                use windows_sys::Win32::System::JobObjects::TerminateJobObject;
                TerminateJobObject(self.job as *mut _, 1);
            }
        }
        #[cfg(windows)]
        unsafe {
            use windows_sys::Win32::Foundation::CloseHandle;
            CloseHandle(self.job as *mut _);
        }
    }
}

#[cfg(windows)]
fn resume_process_threads(process_id: u32) -> Result<(), ()> {
    use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Thread32First, Thread32Next, TH32CS_SNAPTHREAD, THREADENTRY32,
    };
    use windows_sys::Win32::System::Threading::{OpenThread, ResumeThread, THREAD_SUSPEND_RESUME};

    // SAFETY: snapshot and thread handles are checked and closed on every path.
    // The child was spawned with CREATE_SUSPENDED and already assigned to the Job
    // Object, so resuming its initial thread(s) starts execution inside the job.
    unsafe {
        let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
        if snapshot == INVALID_HANDLE_VALUE || snapshot.is_null() {
            return Err(());
        }
        let mut entry = THREADENTRY32 {
            dwSize: std::mem::size_of::<THREADENTRY32>() as u32,
            ..std::mem::zeroed()
        };
        let mut resumed_any = false;
        let mut ok = Thread32First(snapshot, &mut entry) != 0;
        while ok {
            if entry.th32OwnerProcessID == process_id {
                let thread = OpenThread(THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID);
                if thread.is_null() {
                    CloseHandle(snapshot);
                    return Err(());
                }
                let prev_count = ResumeThread(thread);
                CloseHandle(thread);
                if prev_count == u32::MAX {
                    CloseHandle(snapshot);
                    return Err(());
                }
                resumed_any = true;
            }
            ok = Thread32Next(snapshot, &mut entry) != 0;
        }
        CloseHandle(snapshot);
        if resumed_any {
            Ok(())
        } else {
            Err(())
        }
    }
}

async fn bounded_read(stream: impl AsyncRead + Unpin) -> Result<Vec<u8>, ()> {
    let mut bytes = Vec::new();
    stream
        .take(pc_gateway_types::CONTEXT_CHECK_BODY_LIMIT as u64 + 1)
        .read_to_end(&mut bytes)
        .await
        .map_err(|_| ())?;
    if bytes.len() > pc_gateway_types::CONTEXT_CHECK_BODY_LIMIT {
        return Err(());
    }
    Ok(bytes)
}

async fn run(
    executable: &OsString,
    arguments: &[&str],
    directory: &Path,
    input: Option<&[u8]>,
) -> Result<Value, ()> {
    let executable = resolve_executable(executable)?;
    let mut command = tokio::process::Command::new(executable);
    command
        .args(arguments)
        .current_dir(directory)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true);
    #[cfg(unix)]
    command.process_group(0);
    #[cfg(windows)]
    command.creation_flags(windows_sys::Win32::System::Threading::CREATE_SUSPENDED);
    let mut child = command.spawn().map_err(|_| ())?;
    let process_id = child.id().ok_or(())?;
    let mut group = ProcessGroup::new(process_id)?;
    #[cfg(windows)]
    resume_process_threads(process_id)?;
    let stdout = child.stdout.take().ok_or(())?;
    let mut stdin = child.stdin.take().ok_or(())?;
    let exchange = async {
        if let Some(input) = input {
            stdin.write_all(input).await.map_err(|_| ())?;
        }
        drop(stdin);
        let (output, status) = tokio::try_join!(bounded_read(stdout), async {
            child.wait().await.map_err(|_| ())
        })?;
        if !status.success() {
            return Err(());
        }
        serde_json::from_slice::<Value>(&output).map_err(|_| ())
    };
    let result = tokio::time::timeout(Duration::from_secs(180), exchange)
        .await
        .map_err(|_| ())?;
    if result.is_ok() {
        group.active = false;
    }
    result
}
