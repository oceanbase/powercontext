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

use powercontext_desktop::{
    connections::profiles::{CredentialState, ProfileInput, ProfileRepository},
    credentials::{CredentialId, Secret, Vault},
    error::SafeError,
};
use std::{
    collections::BTreeSet,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
};

#[derive(Default)]
struct TestVault {
    ids: Mutex<BTreeSet<String>>,
    unavailable: AtomicBool,
}
impl Vault for TestVault {
    fn put(&self, id: &CredentialId, _: &Secret) -> Result<(), SafeError> {
        if self.unavailable.load(Ordering::Relaxed) {
            return Err(SafeError::CredentialUnavailable);
        }
        self.ids.lock().unwrap().insert(id.as_str().into());
        Ok(())
    }
    fn read(&self, id: &CredentialId) -> Result<Secret, SafeError> {
        if self.ids.lock().unwrap().contains(id.as_str()) {
            Secret::new("synthetic-private-marker".into())
        } else {
            Err(SafeError::CredentialMissing)
        }
    }
    fn delete(&self, id: &CredentialId) -> Result<(), SafeError> {
        if self.unavailable.load(Ordering::Relaxed) {
            return Err(SafeError::CredentialUnavailable);
        }
        self.ids.lock().unwrap().remove(id.as_str());
        Ok(())
    }
}
fn input(name: &str, storage: &str) -> ProfileInput {
    serde_json::from_value(serde_json::json!({
        "id":null,"revision":null,"name":name,"endpoint":"http://localhost:8000/prefix",
        "authentication":"bearer","caPem":null,"keepCredential":false,
        "credential":{"secret":"synthetic-private-marker","storage":storage}
    }))
    .unwrap()
}
#[test]
fn persistence_restart_and_remove_never_store_or_return_secrets() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("profiles.json");
    let vault = Arc::new(TestVault::default());
    let mut repo = ProfileRepository::open(path.clone(), vault.clone()).unwrap();
    let profile = repo.save(input("中文配置", "persistent")).unwrap();
    assert!(matches!(profile.credential_state, CredentialState::Stored));
    let view = serde_json::to_string(&profile).unwrap();
    assert!(!view.contains("synthetic-private-marker"));
    assert!(!view.contains("credentialRef"));
    assert!(
        !std::fs::read_to_string(&path)
            .unwrap()
            .contains("synthetic-private-marker")
    );
    drop(repo);
    let mut repo = ProfileRepository::open(path, vault.clone()).unwrap();
    assert!(repo.api(&profile.id).is_ok());
    repo.remove(&profile.id, profile.revision).unwrap();
    assert!(repo.views().is_empty());
    assert!(vault.ids.lock().unwrap().is_empty());
}
#[test]
fn explicit_session_works_without_vault_and_expires_on_restart() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("profiles.json");
    let vault = Arc::new(TestVault::default());
    vault.unavailable.store(true, Ordering::Relaxed);
    let mut repo = ProfileRepository::open(path.clone(), vault.clone()).unwrap();
    assert!(matches!(
        repo.save(input("Persistent", "persistent")),
        Err(SafeError::CredentialUnavailable)
    ));
    assert!(repo.views().is_empty());
    let stored_after_failure = std::fs::read_to_string(&path).unwrap();
    assert!(
        !stored_after_failure.contains("synthetic-private-marker"),
        "a failed persistent write must never downgrade the secret into profiles.json"
    );
    let session = repo.save(input("Session", "session_only")).unwrap();
    assert!(matches!(
        session.credential_state,
        CredentialState::SessionOnly
    ));
    assert!(repo.api(&session.id).is_ok());
    drop(repo);
    let repo = ProfileRepository::open(path, vault).unwrap();
    assert!(matches!(
        repo.views()[0].credential_state,
        CredentialState::Missing
    ));
    assert!(matches!(
        repo.api(&session.id),
        Err(SafeError::CredentialMissing)
    ));
}
#[test]
fn retargeting_cannot_keep_a_credential_and_edits_require_current_revision() {
    let dir = tempfile::tempdir().unwrap();
    let vault = Arc::new(TestVault::default());
    let mut repo =
        ProfileRepository::open(dir.path().join("profiles.json"), vault.clone()).unwrap();
    let original = repo.save(input("One", "persistent")).unwrap();
    let mut changed = input("One", "persistent");
    changed.id = Some(original.id.clone());
    changed.revision = Some(original.revision);
    changed.endpoint = "https://another.example".into();
    changed.keep_credential = true;
    changed.credential = None;
    assert!(matches!(
        repo.save(changed),
        Err(SafeError::InvalidCredential)
    ));
    assert_eq!(repo.views()[0].endpoint, original.endpoint);
    let mut changed = input("One", "persistent");
    changed.id = Some(original.id.clone());
    changed.revision = Some(original.revision);
    changed.endpoint = "https://another.example".into();
    changed.credential = None;
    let updated = repo.save(changed).unwrap();
    assert!(matches!(updated.credential_state, CredentialState::Missing));
    assert!(vault.ids.lock().unwrap().is_empty());
    assert!(matches!(
        repo.remove(&original.id, original.revision),
        Err(SafeError::Conflict)
    ));
    assert!(matches!(
        repo.save(input("one", "session_only")),
        Err(SafeError::DuplicateName)
    ));
}
#[test]
fn failed_cleanup_is_retained_and_completed_on_reopen() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("profiles.json");
    let vault = Arc::new(TestVault::default());
    let mut repo = ProfileRepository::open(path.clone(), vault.clone()).unwrap();
    let profile = repo.save(input("One", "persistent")).unwrap();
    vault.unavailable.store(true, Ordering::Relaxed);
    repo.remove(&profile.id, profile.revision).unwrap();
    assert_eq!(repo.pending_cleanup(), 1);
    drop(repo);
    vault.unavailable.store(false, Ordering::Relaxed);
    let repo = ProfileRepository::open(path, vault.clone()).unwrap();
    assert_eq!(repo.pending_cleanup(), 0);
    assert!(vault.ids.lock().unwrap().is_empty());
}
#[test]
fn corrupt_configuration_is_reported_without_overwriting_it() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("profiles.json");
    std::fs::write(&path, "broken configuration").unwrap();
    assert!(matches!(
        ProfileRepository::open(path.clone(), Arc::new(TestVault::default())),
        Err(SafeError::ProfileCorrupt)
    ));
    assert_eq!(
        std::fs::read_to_string(path).unwrap(),
        "broken configuration"
    );
}

#[test]
fn exclusive_repository_preserves_profiles_across_owners() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("profiles.json");
    let vault = Arc::new(TestVault::default());
    let mut first = ProfileRepository::open(path.clone(), vault.clone()).unwrap();
    assert!(matches!(
        ProfileRepository::open(path.clone(), vault.clone()),
        Err(SafeError::Busy)
    ));
    first.save(input("Personal", "persistent")).unwrap();
    assert!(matches!(
        ProfileRepository::open(path.clone(), vault.clone()),
        Err(SafeError::Busy)
    ));
    drop(first);
    let mut second = ProfileRepository::open(path.clone(), vault.clone()).unwrap();
    second.save(input("Work", "persistent")).unwrap();
    drop(second);
    let reopened = ProfileRepository::open(path, vault).unwrap();
    let names: Vec<_> = reopened.views().into_iter().map(|p| p.name).collect();
    assert_eq!(names, vec!["Personal", "Work"]);
}

#[test]
fn persisted_legacy_compatibility_field_is_tolerated_without_dropping_profiles() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("profiles.json");
    let vault = Arc::new(TestVault::default());
    let first_id = format!("desktop-{}", uuid::Uuid::new_v4());
    let second_id = format!("desktop-{}", uuid::Uuid::new_v4());
    let legacy = serde_json::json!({
        "schema": 1,
        "profiles": [
            {
                "id": first_id,
                "revision": 2,
                "name": "Legacy Qualified",
                "endpoint": "http://127.0.0.1:8000/",
                "authentication": "unauthenticated_loopback",
                "caPem": null,
                "compatibility": "sqlite-identity-stats-7d89a97a-v1",
                "credentialRef": null
            },
            {
                "id": second_id,
                "revision": 1,
                "name": "Legacy Null",
                "endpoint": "https://example.invalid/",
                "authentication": "bearer",
                "caPem": null,
                "compatibility": null,
                "credentialRef": null
            }
        ],
        "pendingDeletions": []
    });
    std::fs::write(&path, serde_json::to_vec_pretty(&legacy).unwrap()).unwrap();
    let mut repo = ProfileRepository::open(path.clone(), vault.clone()).unwrap();
    let views = repo.views();
    assert_eq!(views.len(), 2);
    assert_eq!(views[0].id, first_id);
    assert_eq!(views[0].name, "Legacy Qualified");
    assert_eq!(views[1].id, second_id);
    // Saving a new profile rewrites the document cleanly without the obsolete compatibility field.
    repo.save(input("Fresh", "session_only")).unwrap();
    let stored = std::fs::read_to_string(&path).unwrap();
    assert!(!stored.contains("\"compatibility\""));
    drop(repo);
    // Unknown fields outside the legacy compatibility key are still rejected as corrupt.
    let mut corrupt = legacy;
    corrupt["profiles"][0]["unexpectedField"] = serde_json::json!("bad");
    std::fs::write(&path, serde_json::to_vec_pretty(&corrupt).unwrap()).unwrap();
    assert!(matches!(
        ProfileRepository::open(path, vault),
        Err(SafeError::ProfileCorrupt)
    ));
}
