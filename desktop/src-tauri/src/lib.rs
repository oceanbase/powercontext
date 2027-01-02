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

pub mod commands;
pub mod connections;
pub mod credentials;
mod desktop_preferences;
pub mod error;
pub mod ipc;
pub mod local_models;
pub mod native_menu;
pub mod ops_bridge;
pub mod session_observations;
pub mod transport;

use tauri::Manager;

#[cfg(target_os = "macos")]
fn set_macos_display_name() {
    use objc2_foundation::{NSProcessInfo, NSString};

    let display_name = NSString::from_str("PowerContext Desktop");
    NSProcessInfo::processInfo().setProcessName(&display_name);
}

pub fn run() {
    #[cfg(target_os = "macos")]
    set_macos_display_name();

    let builder = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            // A second launch only activates the existing editor; never replaces its context.
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.show();
                let _ = window.unminimize();
                let _ = window.set_focus();
            }
        }))
        .plugin(tauri_plugin_opener::init());
    #[cfg(target_os = "windows")]
    let builder = builder.plugin(
        tauri_plugin_autostart::Builder::new()
            .app_name("PowerContext Desktop")
            .build(),
    );
    #[cfg(any(target_os = "macos", target_os = "windows"))]
    let builder = builder.plugin(tauri_plugin_notification::init());
    builder
        .invoke_handler(tauri::generate_handler![
            ipc::foundation_info,
            native_menu::set_menu_language,
            desktop_preferences::desktop_login,
            desktop_preferences::notify_connection_lost,
            commands::connect_local_server,
            commands::ops_references,
            commands::ops_inspect,
            commands::ops_agent_discover,
            commands::ops_agent_verify,
            commands::ops_cancel_agent_verify,
            commands::ops_config_validate,
            commands::ops_preflight,
            commands::ops_apply,
            commands::ops_operation_status,
            commands::ops_cancel,
            commands::ops_resume,
            commands::ops_local_model_status,
            commands::ops_check_local_model,
            commands::ops_save_local_model_config,
            commands::ops_check_agent_model_config,
            commands::remember_memory,
            commands::list_atomic_memories,
            commands::search_memory,
            commands::atomic_memory_entry,
            commands::atomic_memory_state,
            commands::replace_atomic_memory,
            commands::forget_atomic_memory,
            commands::cancel_memory_reads,
            commands::observe_runtime_liveness,
            commands::observe_runtime_capabilities,
            commands::probe_runtime_readiness,
            commands::read_server_configuration,
            commands::update_server_configuration,
            commands::cancel_runtime_reads,
            commands::get_stats,
            commands::cancel_stats_reads,
            commands::desktop_state,
            commands::save_profile,
            commands::remove_profile,
            commands::check_connection,
            commands::retry_connection,
            commands::probe_readiness,
            commands::disconnect,
            commands::invalidate_profile,
            commands::list_scopes,
            commands::create_scope,
            commands::update_scope,
            commands::cancel_scope_reads,
            commands::default_scope,
            commands::select_scope,
            commands::session_summary,
            commands::reset_session_observations,
            commands::preview_session_diagnostics
        ])
        .setup(|app| {
            let menu = native_menu::build(app.handle(), "zh")
                .map_err(|_| std::io::Error::other("failed to build the desktop menu"))?;
            app.set_menu(menu)?;
            let manager = app
                .path()
                .app_data_dir()
                .map_err(|_| error::SafeError::Storage)
                .and_then(|dir| {
                    connections::profiles::ProfileRepository::open(
                        dir.join("profiles.json"),
                        std::sync::Arc::new(credentials::NativeVault),
                    )
                })
                .map(connections::session::ConnectionManager::new);
            // Fail closed if another process owns this user's profile storage, including
            // the interval before the single-instance plugin's activation window exists.
            if matches!(&manager, Err(error::SafeError::Busy)) {
                return Err(
                    std::io::Error::other("Desktop profile storage is already in use").into(),
                );
            }
            let local_models = app
                .path()
                .app_data_dir()
                .map_err(|_| error::SafeError::Storage)
                .and_then(|dir| {
                    local_models::LocalModelStore::open(
                        dir.join("local-models.json"),
                        std::sync::Arc::new(credentials::NativeVault),
                    )
                });
            let observations = manager
                .as_ref()
                .map(|manager| manager.observations().clone())
                .unwrap_or_default();
            let home = app.path().home_dir().ok();
            let local_data = ops_bridge::resolve_local_data_dir(
                app.path().local_data_dir().ok(),
                home.as_deref(),
            );
            app.manage(observations.clone());
            app.manage(commands::HostState { manager });
            app.manage(commands::LocalModelState(local_models));
            app.manage(
                ops_bridge::OpsHost::new(app.path().resource_dir().ok(), local_data, home)
                    .with_observations(observations),
            );
            let config = &app.config().app.windows[0];
            tauri::WebviewWindowBuilder::from_config(app, config)?
                .on_navigation(ipc::allowed_navigation)
                .build()?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("desktop host failed")
        .run(|app, event| {
            if matches!(event, tauri::RunEvent::Exit)
                && let Some(host) = app.try_state::<ops_bridge::OpsHost>()
            {
                // Ops owns its durable operation journal and service locks. Closing Desktop
                // stops new IPC admission but never signals a service-manager process.
                host.shutdown();
            }
        });
}
