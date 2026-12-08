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

use std::{
    net::SocketAddr,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::atomic::{AtomicU64, Ordering},
};

/// Files owned by one real Gateway child, independent of its TCP port.
pub struct GatewayFiles {
    directory: PathBuf,
}

impl GatewayFiles {
    pub fn new() -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        loop {
            let directory = std::env::temp_dir().join(format!(
                "pcgw-{}-{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            // Atomic creation also excludes stale directories and other test binaries.
            match std::fs::create_dir(&directory) {
                Ok(()) => return Self { directory },
                Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(error) => panic!("create Gateway fixture directory: {error}"),
            }
        }
    }

    pub fn path(&self) -> &Path {
        &self.directory
    }

    pub fn log_path(&self) -> PathBuf {
        self.directory.join("stderr.log")
    }

    pub fn configure(&self, command: &mut Command) {
        #[cfg(windows)]
        for name in [
            "SystemRoot",
            "WINDIR",
            "PATH",
            "PATHEXT",
            "ComSpec",
            "TEMP",
            "TMP",
        ] {
            if let Some(value) = std::env::var_os(name) {
                command.env(name, value);
            }
        }
        command
            .env("PC_GATEWAY_LISTEN", "127.0.0.1:0")
            .env("RUST_LOG", "info")
            .env("NO_COLOR", "1")
            .stderr(Stdio::from(std::fs::File::create(self.log_path()).unwrap()));
    }

    pub fn read_log(&self) -> String {
        let mut output = std::fs::read_to_string(self.log_path()).unwrap_or_default();
        // Match a line reader even when polling while the child is writing a record.
        output.truncate(output.rfind('\n').map_or(0, |end| end + 1));
        output
    }

    pub fn assert_running(&self, child: &mut Child) {
        if let Some(status) = child.try_wait().unwrap() {
            panic!("Gateway exited with {status}:\n{}", self.read_log());
        }
    }

    pub fn bound_address(&self, child: &mut Child) -> Option<SocketAddr> {
        self.assert_running(child);
        let output = self.read_log();
        let line = output
            .split_inclusive('\n')
            .filter(|line| line.ends_with('\n'))
            .find(|line| line.contains("pc-gateway listening (port takeover mode)"))?;
        let address: SocketAddr = line
            .split_whitespace()
            .find_map(|field| field.strip_prefix("addr="))
            .expect("Gateway listening log must include its bound address")
            .parse()
            .expect("Gateway listening address must be a socket address");
        assert_ne!(
            address.port(),
            0,
            "Gateway must report its bound port: {line}"
        );
        Some(address)
    }
}

impl Drop for GatewayFiles {
    fn drop(&mut self) {
        if std::thread::panicking() {
            eprintln!(
                "Gateway fixture retained at {}:\n{}",
                self.path().display(),
                self.read_log()
            );
        } else {
            let _ = std::fs::remove_dir_all(&self.directory);
        }
    }
}
