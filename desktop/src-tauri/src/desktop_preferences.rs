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

#[tauri::command]
pub fn desktop_login<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    enabled: Option<bool>,
) -> Result<bool, SafeError> {
    authorize_window(window.label())?;
    #[cfg(any(target_os = "macos", target_os = "windows"))]
    {
        use tauri_plugin_autostart::ManagerExt;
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
    }
    #[cfg(not(any(target_os = "macos", target_os = "windows")))]
    {
        let _ = enabled;
        Err(SafeError::RuntimeNotReady)
    }
}
