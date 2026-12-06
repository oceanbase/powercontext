/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

use crate::{error::SafeError, ipc::authorize_window};

#[cfg(any(target_os = "macos", test))]
mod launch_agent;

#[tauri::command]
pub async fn desktop_login<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    enabled: Option<bool>,
) -> Result<bool, SafeError> {
    authorize_window(window.label())?;
    #[cfg(target_os = "macos")]
    {
        use tauri::Manager;

        tauri::async_runtime::spawn_blocking(move || {
            let home = window.path().home_dir().map_err(|_| SafeError::Storage)?;
            let executable = tauri::utils::platform::current_exe()
                .and_then(std::fs::canonicalize)
                .map_err(|_| SafeError::Storage)?;
            launch_agent::configure(&home, &executable, enabled).map_err(|error| {
                if error.kind() == std::io::ErrorKind::PermissionDenied {
                    SafeError::Forbidden
                } else {
                    SafeError::Storage
                }
            })
        })
        .await
        .map_err(|_| SafeError::ProcessFailure)?
    }
    #[cfg(target_os = "windows")]
    {
        use tauri_plugin_autostart::ManagerExt;

        tauri::async_runtime::spawn_blocking(move || {
            let login = window.autolaunch();
            let current = login.is_enabled().map_err(|_| SafeError::Storage)?;
            if let Some(enabled) = enabled.filter(|enabled| *enabled != current) {
                if enabled {
                    login.enable()
                } else {
                    login.disable()
                }
                .map_err(|_| SafeError::Storage)?;
                return login.is_enabled().map_err(|_| SafeError::Storage);
            }
            Ok(current)
        })
        .await
        .map_err(|_| SafeError::ProcessFailure)?
    }
    #[cfg(not(any(target_os = "macos", target_os = "windows")))]
    {
        let _ = enabled;
        Err(SafeError::RuntimeNotReady)
    }
}

#[tauri::command]
pub fn notify_connection_lost<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    language: String,
) -> Result<(), SafeError> {
    authorize_window(window.label())?;
    #[cfg(any(target_os = "macos", target_os = "windows"))]
    {
        use tauri_plugin_notification::NotificationExt;
        let body = match language.as_str() {
            "zh" => "当前连接的服务暂时不可达。",
            "en" => "The connected service is temporarily unreachable.",
            _ => return Err(SafeError::InvalidInput),
        };
        window
            .notification()
            .builder()
            .title("PowerContext Desktop")
            .body(body)
            .show()
            .map_err(|_| SafeError::ProcessFailure)
    }
    #[cfg(not(any(target_os = "macos", target_os = "windows")))]
    {
        let _ = language;
        Err(SafeError::RuntimeNotReady)
    }
}
