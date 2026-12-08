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
use pc_gateway_transport::{
    AdmittedSend, GatewayTransport, ReqwestTransport, SendOutcome, Transport,
};
use serde_json::{json, Value};
#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

#[cfg(unix)]
fn quote(path: &Path) -> String {
    format!("'{}'", path.to_str().unwrap().replace('\'', "'\\''"))
}

#[cfg(unix)]
fn script(directory: &Path, body: &str) -> std::path::PathBuf {
    let path = directory.join("claude-test");
    std::fs::write(&path,format!("#!/bin/sh\nif [ \"$1\" = auth ]; then printf '%s' '{{\"authMethod\":\"claude.ai\"}}'; exit 0; fi\n{body}\n")).unwrap();
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o700)).unwrap();
    path
}

#[cfg(windows)]
fn script(directory: &Path, _body: &str) -> std::path::PathBuf {
    let path = directory.join("claude-test.cmd");
    let powershell = r#"
$ErrorActionPreference = 'Stop'
if ($args[0] -eq 'auth') {
    [Console]::Out.Write('{"authMethod":"claude.ai"}')
    exit 0
}
$utf8 = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'arguments'), ($args -join "`n"), $utf8)
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'prompt'), [Console]::In.ReadToEnd(), $utf8)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::Out.Write([IO.File]::ReadAllText((Join-Path $PSScriptRoot 'result.json')))
"#;
    std::fs::write(directory.join("claude-fixture.ps1"), powershell).unwrap();
    std::fs::write(
        &path,
        "@echo off\r\npowershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File \"%~dp0claude-fixture.ps1\" %*\r\nexit /b %ERRORLEVEL%\r\n",
    )
    .unwrap();
    path
}

fn admitted() -> AdmittedSend {
    AdmittedSend {binding:"approved-prompt".into(),payload:serde_json::to_vec(&json!({
        "model":"sonnet","messages":[{"role":"user","content":"ordinary request"}],"stream":false
    })).unwrap().into(),target_url:"claude-cli://execute".into(),headers:vec![],stream:false}
}

#[tokio::test]
async fn goose_original_usage_and_errors_with_print_mode_adapter() {
    // Only usage and errors are upstream literals. The print result wrapper is
    // explicitly synthetic, and exercises the real subprocess path.
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../tests/fixtures/oauth/upstream/provider-vectors.json");
    let vectors: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    let vector = &vectors["claude"];
    let mut result = vector["adapter_wrapper"].clone();
    result["usage"] = vector["usage_input"].clone();
    let mut outputs = vec![(
        result.clone(),
        Some((
            vector["expected"]["input_tokens"].clone(),
            vector["expected"]["output_tokens"].clone(),
            "stop",
        )),
    )];
    // Anthropic cache read/write counts are separate from uncached input.
    let mut cached = result.clone();
    cached["usage"] = json!({"input_tokens":10,"cache_read_input_tokens":100,"cache_creation_input_tokens":20,"output_tokens":3});
    outputs.push((cached, Some((json!(130), json!(3), "stop"))));
    for stop_reason in ["max_tokens", "model_context_window_exceeded"] {
        let mut truncated = result.clone();
        truncated["stop_reason"] = json!(stop_reason);
        outputs.push((
            truncated,
            Some((
                vector["expected"]["input_tokens"].clone(),
                vector["expected"]["output_tokens"].clone(),
                "length",
            )),
        ));
    }
    outputs.extend(
        vector["errors"]
            .as_array()
            .unwrap()
            .iter()
            .cloned()
            .map(|v| (v, None)),
    );
    outputs.push((
        json!({"type":"result","subtype":"error_max_turns","result":"partial"}),
        None,
    ));
    outputs.push((json!({"type":"error"}), None));
    for (value, expected_usage) in outputs {
        let output = serde_json::to_string(&value).unwrap();
        let directory = tempfile::tempdir().unwrap();
        let prompt = directory.path().join("prompt");
        let arguments = directory.path().join("arguments");
        let fixture = directory.path().join("result.json");
        std::fs::write(&fixture, output).unwrap();
        #[cfg(unix)]
        let body = format!(
            "printf '%s\\n' \"$@\" > {}\ncat > {}\ncat {}",
            quote(&arguments),
            quote(&prompt),
            quote(&fixture)
        );
        #[cfg(not(unix))]
        let body = String::new();
        let path = script(directory.path(), &body);
        let transport = GatewayTransport::new(ReqwestTransport::default())
            .with_claude(Some(path.into_os_string()));
        let send = admitted();
        let expected = send.payload.clone();
        let result = transport.send(send).await;
        assert_eq!(std::fs::read(prompt).unwrap(), expected.as_ref());
        let arguments = std::fs::read_to_string(arguments).unwrap();
        assert!(arguments.contains("--tools\n\n"));
        assert!(arguments.contains("--max-turns\n1"));
        assert!(arguments.contains("--no-session-persistence"));
        assert!(arguments.contains("--strict-mcp-config"));
        if let Some((input, output, finish_reason)) = expected_usage {
            let SendOutcome::Delivered(raw) = result else {
                panic!("original result lost");
            };
            let body: Value = serde_json::from_slice(&raw.body).unwrap();
            assert_eq!(
                body["choices"][0]["message"]["content"],
                vector["adapter_wrapper"]["result"]
            );
            assert_eq!(body["usage"]["prompt_tokens"], input);
            assert_eq!(body["usage"]["completion_tokens"], output);
            assert_eq!(
                body["usage"]["total_tokens"],
                input.as_u64().unwrap() + output.as_u64().unwrap()
            );
            assert_eq!(body["choices"][0]["finish_reason"], finish_reason);
        } else {
            assert!(matches!(result, SendOutcome::Indeterminate(_)));
        }
    }
}

#[cfg(windows)]
fn process_active(pid: u32) -> bool {
    use windows_sys::Win32::Foundation::{CloseHandle, STILL_ACTIVE};
    use windows_sys::Win32::System::Threading::{
        GetExitCodeProcess, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
    };
    unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle.is_null() {
            return false;
        }
        let mut exit_code = 0;
        let read = GetExitCodeProcess(handle, &mut exit_code);
        CloseHandle(handle);
        read != 0 && exit_code == STILL_ACTIVE as u32
    }
}

#[cfg(windows)]
#[tokio::test]
async fn cancellation_terminates_the_real_cli_process_tree() {
    use std::time::Duration;

    let directory = tempfile::tempdir().unwrap();
    let powershell = r#"
$ErrorActionPreference = 'Stop'
if ($args[0] -eq 'auth') {
    [Console]::Out.Write('{"authMethod":"claude.ai"}')
    exit 0
}
$utf8 = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'parent'), [string]$PID, $utf8)
$start = New-Object System.Diagnostics.ProcessStartInfo
$start.FileName = 'ping.exe'
$start.Arguments = '-n 120 127.0.0.1'
$start.UseShellExecute = $false
$start.CreateNoWindow = $true
$child = [Diagnostics.Process]::Start($start)
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'descendant'), [string]$child.Id, $utf8)
[Console]::In.ReadToEnd() | Out-Null
$child.WaitForExit()
"#;
    std::fs::write(directory.path().join("claude-tree.ps1"), powershell).unwrap();
    let path = directory.path().join("claude-test.cmd");
    std::fs::write(
        &path,
        "@echo off\r\npowershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File \"%~dp0claude-tree.ps1\" %*\r\nexit /b %ERRORLEVEL%\r\n",
    )
    .unwrap();
    let transport =
        GatewayTransport::new(ReqwestTransport::default()).with_claude(Some(path.into_os_string()));
    let task = tokio::spawn(async move { transport.send(admitted()).await });
    tokio::time::timeout(Duration::from_secs(10), async {
        while std::fs::read_to_string(directory.path().join("descendant"))
            .unwrap_or_default()
            .is_empty()
        {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    let ids: Vec<u32> = ["parent", "descendant"]
        .iter()
        .map(|name| {
            std::fs::read_to_string(directory.path().join(name))
                .unwrap()
                .parse()
                .unwrap()
        })
        .collect();

    task.abort();
    assert!(task.await.unwrap_err().is_cancelled());
    tokio::time::timeout(Duration::from_secs(10), async {
        while ids.iter().any(|pid| process_active(*pid)) {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .unwrap();
}

#[cfg(target_os = "linux")]
#[tokio::test]
async fn cancellation_terminates_the_real_cli_process_group() {
    use std::time::Duration;

    let directory = tempfile::tempdir().unwrap();
    let parent = directory.path().join("parent");
    let descendant = directory.path().join("descendant");
    let path = script(
        directory.path(),
        &format!(
            "cat > /dev/null\nprintf '%s' \"$$\" > {}\nsleep 120 &\nprintf '%s' \"$!\" > {}\nwait",
            quote(&parent),
            quote(&descendant)
        ),
    );
    let transport =
        GatewayTransport::new(ReqwestTransport::default()).with_claude(Some(path.into_os_string()));
    let task = tokio::spawn(async move { transport.send(admitted()).await });
    tokio::time::timeout(Duration::from_secs(5), async {
        while std::fs::read_to_string(&descendant)
            .unwrap_or_default()
            .is_empty()
        {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .unwrap();
    let ids: Vec<u32> = [parent, descendant]
        .iter()
        .map(|path| std::fs::read_to_string(path).unwrap().parse().unwrap())
        .collect();
    task.abort();
    assert!(task.await.unwrap_err().is_cancelled());
    tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            let active = ids.iter().any(|id| {
                std::fs::read_to_string(format!("/proc/{id}/stat")).is_ok_and(|stat| {
                    stat.rsplit_once(')')
                        .is_some_and(|(_, rest)| !rest.trim_start().starts_with('Z'))
                })
            });
            if !active {
                break;
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .unwrap();
}
