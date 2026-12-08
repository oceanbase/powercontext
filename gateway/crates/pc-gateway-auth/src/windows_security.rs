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

use std::{ffi::c_void, fs::File, os::windows::ffi::OsStrExt, path::Path};
#[cfg(test)]
use windows_sys::Win32::{
    Foundation::LocalFree,
    Security::Authorization::GetNamedSecurityInfoW,
    Security::{EqualSid, GetAce, GetSecurityDescriptorDacl},
};
use windows_sys::Win32::{
    Foundation::{CloseHandle, GENERIC_ALL},
    Security::Authorization::{SetNamedSecurityInfoW, SE_FILE_OBJECT},
    Security::{
        AddAccessAllowedAce, GetLengthSid, GetTokenInformation, InitializeAcl, TokenUser,
        ACL_REVISION, DACL_SECURITY_INFORMATION, PROTECTED_DACL_SECURITY_INFORMATION, TOKEN_QUERY,
        TOKEN_USER,
    },
    System::Threading::{GetCurrentProcess, OpenProcessToken},
};

fn current_user_sid() -> Result<Vec<u64>, ()> {
    unsafe {
        let mut token = std::ptr::null_mut();
        if OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) == 0 {
            return Err(());
        }
        let result = (|| {
            let mut length = 0;
            GetTokenInformation(token, TokenUser, std::ptr::null_mut(), 0, &mut length);
            if length == 0 {
                return Err(());
            }
            let mut buffer = vec![0u64; (length as usize).div_ceil(size_of::<u64>())];
            if GetTokenInformation(
                token,
                TokenUser,
                buffer.as_mut_ptr().cast::<c_void>(),
                length,
                &mut length,
            ) == 0
            {
                return Err(());
            }
            let user = &*buffer.as_ptr().cast::<TOKEN_USER>();
            let sid = user.User.Sid;
            let sid_length = GetLengthSid(sid) as usize;
            if sid_length == 0 {
                return Err(());
            }
            let mut owned = vec![0u64; sid_length.div_ceil(size_of::<u64>())];
            std::ptr::copy_nonoverlapping(
                sid.cast::<u8>(),
                owned.as_mut_ptr().cast::<u8>(),
                sid_length,
            );
            Ok(owned)
        })();
        CloseHandle(token);
        result
    }
}

/// Replace the file's inherited DACL with one full-control ACE for its owner.
/// Callers invoke this before writing credential content.
pub(super) fn restrict_file(path: &Path, _file: &File) -> Result<(), ()> {
    let sid = current_user_sid()?;
    let wide: Vec<u16> = path
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    unsafe {
        let sid_length = GetLengthSid(sid.as_ptr().cast_mut().cast());
        let acl_length = size_of::<windows_sys::Win32::Security::ACL>() as u32
            + size_of::<windows_sys::Win32::Security::ACCESS_ALLOWED_ACE>() as u32
            - size_of::<u32>() as u32
            + sid_length;
        let mut acl = vec![0u64; (acl_length as usize).div_ceil(size_of::<u64>())];
        let acl = acl.as_mut_ptr().cast();
        if InitializeAcl(acl, acl_length, ACL_REVISION) == 0
            || AddAccessAllowedAce(
                acl,
                ACL_REVISION,
                GENERIC_ALL,
                sid.as_ptr().cast_mut().cast(),
            ) == 0
        {
            return Err(());
        }
        let status = SetNamedSecurityInfoW(
            wide.as_ptr(),
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            acl,
            std::ptr::null(),
        );
        if status != 0 {
            Err(())
        } else {
            Ok(())
        }
    }
}

#[cfg(test)]
pub(super) fn private_to_current_user(path: &Path) -> bool {
    let Ok(sid) = current_user_sid() else {
        return false;
    };
    let wide: Vec<u16> = path
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    unsafe {
        let mut descriptor = std::ptr::null_mut();
        let mut dacl = std::ptr::null_mut();
        let status = GetNamedSecurityInfoW(
            wide.as_ptr(),
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            &mut dacl,
            std::ptr::null_mut(),
            &mut descriptor,
        );
        if status != 0 {
            return false;
        }
        let mut present = 0;
        let mut defaulted = 0;
        let mut actual_dacl = std::ptr::null_mut();
        let read =
            GetSecurityDescriptorDacl(descriptor, &mut present, &mut actual_dacl, &mut defaulted);
        let mut private =
            read != 0 && present != 0 && !actual_dacl.is_null() && (*actual_dacl).AceCount == 1;
        if private {
            let mut ace = std::ptr::null_mut();
            private = GetAce(actual_dacl, 0, &mut ace) != 0 && !ace.is_null();
            if private {
                let allowed = &*ace.cast::<windows_sys::Win32::Security::ACCESS_ALLOWED_ACE>();
                let ace_sid = std::ptr::addr_of!(allowed.SidStart).cast_mut().cast();
                private = allowed.Header.AceType == 0
                    && allowed.Header.AceFlags & windows_sys::Win32::Security::INHERITED_ACE as u8
                        == 0
                    && EqualSid(ace_sid, sid.as_ptr().cast_mut().cast()) != 0;
            }
        }
        LocalFree(descriptor);
        private
    }
}
