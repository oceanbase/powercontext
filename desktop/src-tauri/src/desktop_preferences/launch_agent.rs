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

use serde::{Deserialize, Serialize};
use std::{
    fs,
    io::{self, ErrorKind, Write},
    path::Path,
};

const LABEL: &str = "PowerContext Desktop";

#[derive(Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "PascalCase")]
struct LaunchAgent {
    label: String,
    program_arguments: [String; 1],
    run_at_load: bool,
}

pub(super) fn configure(home: &Path, executable: &Path, enabled: Option<bool>) -> io::Result<bool> {
    let executable = executable
        .to_str()
        .ok_or_else(|| io::Error::new(ErrorKind::InvalidInput, "invalid executable path"))?;
    let agent = LaunchAgent {
        label: LABEL.into(),
        program_arguments: [executable.into()],
        run_at_load: true,
    };
    // Keep the registration used by builds that wrote the plist through the autostart plugin.
    let directory = home.join("Library/LaunchAgents");
    let path = directory.join(format!("{LABEL}.plist"));
    match enabled {
        Some(true) if !is_enabled(&path, &agent)? => {
            let mut contents = Vec::new();
            plist::to_writer_xml(&mut contents, &agent).map_err(io::Error::other)?;
            if !plist::from_bytes::<LaunchAgent>(&contents).is_ok_and(|saved| saved == agent) {
                return Err(io::Error::new(
                    ErrorKind::InvalidData,
                    "invalid LaunchAgent",
                ));
            }
            fs::create_dir_all(&directory)?;
            let mut file = tempfile::NamedTempFile::new_in(&directory)?;
            file.write_all(&contents)?;
            file.persist(&path)?;
        }
        Some(false) => match fs::remove_file(&path) {
            Ok(()) => {}
            Err(error) if error.kind() == ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        },
        _ => {}
    }
    is_enabled(&path, &agent)
}

fn is_enabled(path: &Path, expected: &LaunchAgent) -> io::Result<bool> {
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

    #[test]
    fn registers_and_removes_an_executable_with_xml_characters() {
        let home = tempfile::tempdir().unwrap();
        let path = home
            .path()
            .join("Library/LaunchAgents/PowerContext Desktop.plist");
        let executable = Path::new(
            "/Applications/Apps & Tools <Test>/PowerContext Desktop.app/Contents/MacOS/powercontext-desktop",
        );

        assert!(!configure(home.path(), executable, None).unwrap());
        assert!(configure(home.path(), executable, Some(true)).unwrap());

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
        assert!(configure(home.path(), executable, None).unwrap());

        assert!(!configure(home.path(), executable, Some(false)).unwrap());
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

        assert!(!configure(home.path(), executable, None).unwrap());
        assert!(configure(home.path(), executable, Some(true)).unwrap());
        assert!(configure(home.path(), executable, None).unwrap());
    }
}
