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

use crate::error::SafeError;
use serde::{Deserialize, Serialize};
use std::{
    fs,
    io::{self, ErrorKind, Write},
    path::Path,
    time::Duration,
};

const LABEL: &str = "PowerContext Desktop";
const BTM_POLL_ATTEMPTS: usize = 40;
const BTM_POLL_INTERVAL: Duration = Duration::from_millis(50);

#[cfg(target_os = "macos")]
#[link(name = "ServiceManagement", kind = "framework")]
unsafe extern "C" {}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum BtmStatus {
    NotRegistered,
    Enabled,
    RequiresApproval,
    NotFound,
}

#[derive(Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "PascalCase")]
struct LaunchAgent {
    label: String,
    program_arguments: [String; 1],
    run_at_load: bool,
}

#[cfg(target_os = "macos")]
pub(super) fn configure(
    home: &Path,
    executable: &Path,
    enabled: Option<bool>,
) -> Result<bool, SafeError> {
    configure_with(
        home,
        executable,
        enabled,
        legacy_btm_status,
        std::thread::sleep,
    )
}

#[cfg(target_os = "macos")]
fn legacy_btm_status(path: &Path) -> BtmStatus {
    use objc2::{msg_send, runtime::AnyClass};
    use objc2_foundation::{NSString, NSURL};

    let Some(path) = path.to_str() else {
        return BtmStatus::NotFound;
    };
    let Some(service_class) = AnyClass::get(c"SMAppService") else {
        // Pre-macOS 13 has no Background Task Management approval gate.
        return BtmStatus::Enabled;
    };
    let url = NSURL::fileURLWithPath(&NSString::from_str(path));
    // SAFETY: `SMAppService +statusForLegacyURL:` takes a non-null `NSURL *` and returns `NSInteger`.
    let status: isize = unsafe { msg_send![service_class, statusForLegacyURL: &*url] };
    match status {
        0 => BtmStatus::NotRegistered,
        1 => BtmStatus::Enabled,
        2 => BtmStatus::RequiresApproval,
        _ => BtmStatus::NotFound,
    }
}

fn configure_with<F, S>(
    home: &Path,
    executable: &Path,
    enabled: Option<bool>,
    mut btm_status: F,
    mut sleep: S,
) -> Result<bool, SafeError>
where
    F: FnMut(&Path) -> BtmStatus,
    S: FnMut(Duration),
{
    let executable = executable.to_str().ok_or(SafeError::Storage)?;
    let agent = LaunchAgent {
        label: LABEL.into(),
        program_arguments: [executable.into()],
        run_at_load: true,
    };
    // Keep the registration used by builds that wrote the plist through the autostart plugin.
    let directory = home.join("Library/LaunchAgents");
    let path = directory.join(format!("{LABEL}.plist"));
    let mut wrote_plist = false;
    match enabled {
        Some(true) if !plist_matches(&path, &agent).map_err(|_| SafeError::Storage)? => {
            write_plist(&directory, &path, &agent).map_err(|_| SafeError::Storage)?;
            wrote_plist = true;
        }
        Some(false) => match fs::remove_file(&path) {
            Ok(()) => {}
            Err(error) if error.kind() == ErrorKind::NotFound => {}
            Err(_) => return Err(SafeError::Storage),
        },
        _ => {}
    }

    if !plist_matches(&path, &agent).map_err(|_| SafeError::Storage)? {
        return Ok(false);
    }

    let mut status = btm_status(&path);
    if wrote_plist {
        for _ in 0..BTM_POLL_ATTEMPTS {
            if !matches!(status, BtmStatus::NotRegistered | BtmStatus::NotFound) {
                break;
            }
            sleep(BTM_POLL_INTERVAL);
            status = btm_status(&path);
        }
    }
    if enabled == Some(true) && status == BtmStatus::RequiresApproval {
        return Err(SafeError::Forbidden);
    }
    Ok(status == BtmStatus::Enabled)
}

fn write_plist(directory: &Path, path: &Path, agent: &LaunchAgent) -> io::Result<()> {
    let mut contents = Vec::new();
    plist::to_writer_xml(&mut contents, agent).map_err(io::Error::other)?;
    if !plist::from_bytes::<LaunchAgent>(&contents).is_ok_and(|saved| &saved == agent) {
        return Err(io::Error::new(
            ErrorKind::InvalidData,
            "invalid LaunchAgent",
        ));
    }
    fs::create_dir_all(directory)?;
    let mut file = tempfile::NamedTempFile::new_in(directory)?;
    file.write_all(&contents)?;
    file.persist(path)?;
    Ok(())
}

fn plist_matches(path: &Path, expected: &LaunchAgent) -> io::Result<bool> {
    match fs::read(path) {
        Ok(contents) => {
            Ok(plist::from_bytes::<LaunchAgent>(&contents).is_ok_and(|agent| &agent == expected))
        }
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use plist::Value;
    use std::cell::Cell;

    fn always_enabled(_: &Path) -> BtmStatus {
        BtmStatus::Enabled
    }

    fn no_sleep(_: Duration) {}

    #[test]
    fn registers_and_removes_an_executable_with_xml_characters() {
        let home = tempfile::tempdir().unwrap();
        let path = home
            .path()
            .join("Library/LaunchAgents/PowerContext Desktop.plist");
        let executable = Path::new(
            "/Applications/Apps & Tools <Test>/PowerContext Desktop.app/Contents/MacOS/powercontext-desktop",
        );

        assert!(!configure_with(home.path(), executable, None, always_enabled, no_sleep).unwrap());
        assert!(
            configure_with(
                home.path(),
                executable,
                Some(true),
                always_enabled,
                no_sleep
            )
            .unwrap()
        );

        let registration = Value::from_file(&path).unwrap();
        let registration = registration.as_dictionary().unwrap();
        assert_eq!(
            registration["ProgramArguments"].as_array().unwrap(),
            &[Value::String(executable.to_str().unwrap().into())]
        );
        assert_eq!(
            registration["Label"].as_string(),
            Some("PowerContext Desktop")
        );
        assert_eq!(registration["RunAtLoad"].as_boolean(), Some(true));
        assert!(configure_with(home.path(), executable, None, always_enabled, no_sleep).unwrap());

        assert!(
            !configure_with(
                home.path(),
                executable,
                Some(false),
                always_enabled,
                no_sleep
            )
            .unwrap()
        );
        assert!(!path.exists());
    }

    #[test]
    fn replaces_the_previous_malformed_registration_when_enabled_again() {
        let home = tempfile::tempdir().unwrap();
        let path = home
            .path()
            .join("Library/LaunchAgents/PowerContext Desktop.plist");
        let executable = Path::new("/Applications/Apps & Tools/PowerContext Desktop");
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(
            &path,
            r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>Label</key><string>PowerContext Desktop</string>
<key>ProgramArguments</key><array><string>/Applications/Apps & Tools/PowerContext Desktop</string></array>
<key>RunAtLoad</key><true/>
</dict></plist>"#,
        )
        .unwrap();

        assert!(!configure_with(home.path(), executable, None, always_enabled, no_sleep).unwrap());
        assert!(
            configure_with(
                home.path(),
                executable,
                Some(true),
                always_enabled,
                no_sleep
            )
            .unwrap()
        );
        assert!(configure_with(home.path(), executable, None, always_enabled, no_sleep).unwrap());
    }

    #[test]
    fn reflects_btm_disabled_state_even_when_plist_exists() {
        let home = tempfile::tempdir().unwrap();
        let path = home
            .path()
            .join("Library/LaunchAgents/PowerContext Desktop.plist");
        let executable = Path::new("/Applications/PowerContext Desktop.app/Contents/MacOS/app");

        assert!(
            configure_with(
                home.path(),
                executable,
                Some(true),
                always_enabled,
                no_sleep
            )
            .unwrap()
        );
        assert!(path.exists());

        // When System Settings disables the LaunchAgent, the plist remains on disk
        // while BTM reports RequiresApproval.
        let disabled_in_btm = |_: &Path| BtmStatus::RequiresApproval;
        assert!(!configure_with(home.path(), executable, None, disabled_in_btm, no_sleep).unwrap());

        let mtime_before = fs::metadata(&path).unwrap().modified().unwrap();
        let error = configure_with(
            home.path(),
            executable,
            Some(true),
            disabled_in_btm,
            no_sleep,
        )
        .unwrap_err();
        assert_eq!(error, SafeError::Forbidden);
        assert_eq!(
            fs::metadata(&path).unwrap().modified().unwrap(),
            mtime_before
        );

        assert!(
            !configure_with(
                home.path(),
                executable,
                Some(false),
                disabled_in_btm,
                no_sleep
            )
            .unwrap()
        );
        assert!(!path.exists());
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn unreadable_plist_can_be_retried_after_permissions_are_restored() {
        use std::os::unix::fs::PermissionsExt;

        let home = tempfile::tempdir().unwrap();
        let executable = Path::new("/Applications/PowerContext Desktop");
        let configure =
            |enabled| configure_with(home.path(), executable, enabled, always_enabled, no_sleep);
        assert_eq!(configure(Some(true)), Ok(true));
        let path = home
            .path()
            .join("Library/LaunchAgents/PowerContext Desktop.plist");
        let original = fs::metadata(&path).unwrap().permissions();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o000)).unwrap();
        // A privileged test process may bypass Unix mode bits.
        if fs::read(&path).is_err_and(|e| e.kind() == ErrorKind::PermissionDenied) {
            assert_eq!(configure(None), Err(SafeError::Storage));
        }
        fs::set_permissions(&path, original).unwrap();
        assert_eq!(configure(None), Ok(true));
    }

    #[test]
    fn waits_briefly_for_btm_indexing_after_writing_plist() {
        let home = tempfile::tempdir().unwrap();
        let executable = Path::new("/Applications/PowerContext Desktop.app/Contents/MacOS/app");
        let polls = Cell::new(0);
        let delayed_enabled = |_: &Path| {
            let count = polls.get();
            polls.set(count + 1);
            match count {
                0 => BtmStatus::NotRegistered,
                1 => BtmStatus::NotFound,
                _ => BtmStatus::Enabled,
            }
        };

        assert!(
            configure_with(
                home.path(),
                executable,
                Some(true),
                delayed_enabled,
                no_sleep
            )
            .unwrap()
        );
        assert_eq!(polls.get(), 3);
    }

    #[test]
    fn returns_false_when_btm_never_confirms_registration() {
        let home = tempfile::tempdir().unwrap();
        let executable = Path::new("/Applications/PowerContext Desktop.app/Contents/MacOS/app");
        let polls = Cell::new(0);
        let sleeps = Cell::new(0);
        let never_indexed = |_: &Path| {
            polls.set(polls.get() + 1);
            BtmStatus::NotFound
        };
        let count_sleep = |_: Duration| {
            sleeps.set(sleeps.get() + 1);
        };

        assert!(
            !configure_with(
                home.path(),
                executable,
                Some(true),
                never_indexed,
                count_sleep
            )
            .unwrap()
        );
        assert_eq!(sleeps.get(), BTM_POLL_ATTEMPTS);
        assert_eq!(polls.get(), BTM_POLL_ATTEMPTS + 1);
    }

    #[test]
    fn skips_rewriting_or_polling_when_matching_plist_is_already_on_disk() {
        let home = tempfile::tempdir().unwrap();
        let path = home
            .path()
            .join("Library/LaunchAgents/PowerContext Desktop.plist");
        let executable = Path::new("/Applications/PowerContext Desktop.app/Contents/MacOS/app");
        assert!(
            configure_with(
                home.path(),
                executable,
                Some(true),
                always_enabled,
                no_sleep
            )
            .unwrap()
        );
        let mtime_before = fs::metadata(&path).unwrap().modified().unwrap();
        let sleeps = Cell::new(0);
        let count_sleep = |_: Duration| sleeps.set(sleeps.get() + 1);

        assert!(
            !configure_with(
                home.path(),
                executable,
                Some(true),
                |_| BtmStatus::NotFound,
                count_sleep
            )
            .unwrap()
        );
        assert_eq!(sleeps.get(), 0);
        assert_eq!(
            fs::metadata(&path).unwrap().modified().unwrap(),
            mtime_before
        );
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn queries_legacy_btm_status_for_absent_launch_agent() {
        let missing =
            Path::new("/Users/nonexistent/Library/LaunchAgents/PowerContext Desktop Missing.plist");
        assert_eq!(legacy_btm_status(missing), BtmStatus::NotRegistered);
    }
}
