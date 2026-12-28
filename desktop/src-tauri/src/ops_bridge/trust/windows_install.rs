/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     https://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

use super::{
    Error, MAX_BUNDLE_BYTES, MAX_FILES, MAX_MANIFEST, Provision, deploy_bundle, no_links, relative,
};
use flate2::read::GzDecoder;
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::{self, BufReader, Seek},
    os::windows::fs::OpenOptionsExt,
    path::Path,
};

/// Deploy the product's independent helper before the installer completes.
pub fn install_windows_ops() -> Result<(), Error> {
    let executable = std::env::current_exe().map_err(|_| Error::Unavailable)?;
    let resource = executable.parent().ok_or(Error::Unavailable)?;
    let provision = Provision::read(resource)?;
    let archive_digest = provision
        .bundle_archive_sha256
        .ok_or(Error::IntegrityFailure)?;
    let support = dirs::data_local_dir()
        .ok_or(Error::Unavailable)?
        .join("PowerContext/Ops");
    deploy_bundle(&support, &provision.bundle_manifest_sha256, |staging| {
        unpack_bundle(&resource.join("ops.tar.gz"), &archive_digest, staging)
    })?;
    Ok(())
}

fn unpack_bundle(path: &Path, digest: &str, destination: &Path) -> Result<(), Error> {
    const FILE_SHARE_READ: u32 = 1;

    no_links(path)?;
    // Use the same handle for verification and extraction, denying writes and deletion.
    let mut file = fs::OpenOptions::new()
        .read(true)
        .share_mode(FILE_SHARE_READ)
        .open(path)
        .map_err(|_| Error::Unavailable)?;
    let metadata = file.metadata().map_err(|_| Error::Unavailable)?;
    if !metadata.is_file() || metadata.len() > MAX_BUNDLE_BYTES {
        return Err(Error::IntegrityFailure);
    }
    let mut hasher = Sha256::new();
    io::copy(&mut file, &mut hasher).map_err(|_| Error::IntegrityFailure)?;
    if format!("{:x}", hasher.finalize()) != digest {
        return Err(Error::IntegrityFailure);
    }
    file.rewind().map_err(|_| Error::Storage)?;

    let mut archive = tar::Archive::new(GzDecoder::new(BufReader::new(file)));
    let mut remaining = MAX_BUNDLE_BYTES + MAX_MANIFEST as u64;
    for (index, entry) in archive
        .entries()
        .map_err(|_| Error::IntegrityFailure)?
        .enumerate()
    {
        let mut entry = entry.map_err(|_| Error::IntegrityFailure)?;
        if index > MAX_FILES || !entry.header().entry_type().is_file() || entry.size() > remaining {
            return Err(Error::IntegrityFailure);
        }
        remaining -= entry.size();
        let path = entry.path_bytes();
        let name = std::str::from_utf8(&path).map_err(|_| Error::IntegrityFailure)?;
        let target = destination.join(relative(name)?);
        fs::create_dir_all(target.parent().ok_or(Error::IntegrityFailure)?)
            .map_err(|_| Error::Storage)?;
        let mut output = fs::File::create_new(target).map_err(|_| Error::Storage)?;
        if io::copy(&mut entry, &mut output).map_err(|_| Error::Storage)? != entry.size() {
            return Err(Error::IntegrityFailure);
        }
    }
    Ok(())
}
