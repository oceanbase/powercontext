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

//! Atomic Desktop secure storage for local Server model API credentials.
//!
//! Only opaque Vault references (`local-model-<uuid>`) and normalized endpoints are saved on disk.
//! Secret values live only in OS secure storage (`Vault`) or in zeroized session-only memory.

use crate::{
    credentials::{CredentialId, Secret, StorageChoice, Vault},
    error::SafeError,
};
use serde::{Deserialize, Serialize};
use std::{
    collections::HashSet,
    io::Write,
    path::PathBuf,
    sync::{Arc, Mutex},
};
use ts_rs::TS;
use url::Url;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize, TS)]
#[serde(rename_all = "snake_case")]
pub enum LocalModelCapability {
    Generation,
    Embedding,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize, TS)]
#[serde(rename_all = "snake_case")]
pub enum ModelProtocol {
    OpenaiChat,
    OpenaiResponses,
    Anthropic,
}

impl ModelProtocol {
    pub fn wire_name(self) -> &'static str {
        match self {
            Self::OpenaiChat => "openai_chat",
            Self::OpenaiResponses => "openai_responses",
            Self::Anthropic => "anthropic",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize, TS)]
#[serde(rename_all = "snake_case")]
pub enum LocalModelCredentialState {
    VaultStored,
    SessionOnly,
    EnvStored,
    Missing,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct StoredCapabilityCredential {
    endpoint: String,
    credential_ref: String,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Document {
    schema: u32,
    generation: Option<StoredCapabilityCredential>,
    embedding: Option<StoredCapabilityCredential>,
    pending_deletions: Vec<String>,
}

impl Default for Document {
    fn default() -> Self {
        Self {
            schema: 1,
            generation: None,
            embedding: None,
            pending_deletions: vec![],
        }
    }
}

struct SessionCredential {
    endpoint: String,
    secret: Secret,
}

#[derive(Default)]
struct SessionCredentials {
    generation: Option<SessionCredential>,
    embedding: Option<SessionCredential>,
}

pub enum PreparedModelCredential {
    Secret(Secret),
    UseOpsEnv,
}

pub enum StagedVaultEntry {
    Persistent {
        capability: LocalModelCapability,
        endpoint: String,
        credential_ref: String,
    },
    SessionOnly {
        capability: LocalModelCapability,
        endpoint: String,
        secret: Secret,
    },
}

struct StoreInner {
    path: Option<PathBuf>,
    document: Document,
    session: SessionCredentials,
    in_flight_staged: HashSet<String>,
    vault: Arc<dyn Vault>,
}

struct LocalModelStoreState {
    op_lock: Mutex<()>,
    inner: Mutex<StoreInner>,
}

#[derive(Clone)]
pub struct LocalModelStore(Arc<LocalModelStoreState>);

impl LocalModelStore {
    pub fn open(path: PathBuf, vault: Arc<dyn Vault>) -> Result<Self, SafeError> {
        let document = if path.exists() {
            let meta = std::fs::symlink_metadata(&path).map_err(|_| SafeError::Storage)?;
            if meta.file_type().is_symlink() || meta.len() > 1024 * 1024 {
                return Err(SafeError::ProfileCorrupt);
            }
            let bytes = std::fs::read(&path).map_err(|_| SafeError::Storage)?;
            let doc: Document =
                serde_json::from_slice(&bytes).map_err(|_| SafeError::ProfileCorrupt)?;
            if doc.schema != 1
                || [&doc.generation, &doc.embedding]
                    .into_iter()
                    .flatten()
                    .any(|entry| {
                        !valid_id(&entry.credential_ref)
                            || normalize_model_endpoint(&entry.endpoint).is_err()
                    })
                || doc.pending_deletions.len() > 100
                || doc.pending_deletions.iter().any(|id| !valid_id(id))
            {
                return Err(SafeError::ProfileCorrupt);
            }
            doc
        } else {
            Document::default()
        };
        let store = Self(Arc::new(LocalModelStoreState {
            op_lock: Mutex::new(()),
            inner: Mutex::new(StoreInner {
                path: Some(path),
                document,
                session: SessionCredentials::default(),
                in_flight_staged: HashSet::new(),
                vault,
            }),
        }));
        let _ = store.cleanup();
        Ok(store)
    }

    pub fn ephemeral(vault: Arc<dyn Vault>) -> Self {
        Self(Arc::new(LocalModelStoreState {
            op_lock: Mutex::new(()),
            inner: Mutex::new(StoreInner {
                path: None,
                document: Document::default(),
                session: SessionCredentials::default(),
                in_flight_staged: HashSet::new(),
                vault,
            }),
        }))
    }

    pub fn credential_state(
        &self,
        capability: LocalModelCapability,
        configured_endpoint: Option<&str>,
        env_has_credential: bool,
    ) -> Result<LocalModelCredentialState, SafeError> {
        let normalized = configured_endpoint
            .map(normalize_model_endpoint)
            .transpose()?;
        let inner = self.0.inner.lock().map_err(|_| SafeError::Storage)?;
        let session = match capability {
            LocalModelCapability::Generation => &inner.session.generation,
            LocalModelCapability::Embedding => &inner.session.embedding,
        };
        if let Some(entry) = session
            && normalized.as_deref() == Some(entry.endpoint.as_str())
        {
            return Ok(LocalModelCredentialState::SessionOnly);
        }
        let stored = match capability {
            LocalModelCapability::Generation => &inner.document.generation,
            LocalModelCapability::Embedding => &inner.document.embedding,
        };
        if let Some(entry) = stored
            && normalized.as_deref() == Some(entry.endpoint.as_str())
        {
            return Ok(LocalModelCredentialState::VaultStored);
        }
        if env_has_credential {
            return Ok(LocalModelCredentialState::EnvStored);
        }
        Ok(LocalModelCredentialState::Missing)
    }

    pub fn has_vault_or_session_credential(
        &self,
        capability: LocalModelCapability,
        endpoint: &str,
    ) -> Result<bool, SafeError> {
        let normalized = normalize_model_endpoint(endpoint)?;
        let (credential_ref, vault) = {
            let inner = self.0.inner.lock().map_err(|_| SafeError::Storage)?;
            let session = match capability {
                LocalModelCapability::Generation => &inner.session.generation,
                LocalModelCapability::Embedding => &inner.session.embedding,
            };
            if session
                .as_ref()
                .is_some_and(|entry| entry.endpoint == normalized)
            {
                return Ok(true);
            }
            let stored = match capability {
                LocalModelCapability::Generation => &inner.document.generation,
                LocalModelCapability::Embedding => &inner.document.embedding,
            };
            let Some(entry) = stored.as_ref().filter(|entry| entry.endpoint == normalized) else {
                return Ok(false);
            };
            (entry.credential_ref.clone(), inner.vault.clone())
        };
        let id = CredentialId::new(credential_ref)?;
        match vault.read(&id) {
            Ok(_) => Ok(true),
            Err(SafeError::CredentialMissing) => Ok(false),
            Err(err) => Err(err),
        }
    }

    /// Resolve a credential for validation/probing without modifying saved storage.
    pub fn resolve_for_check(
        &self,
        capability: LocalModelCapability,
        endpoint: &str,
        provided_api_key: Option<Secret>,
        use_stored_credential: bool,
    ) -> Result<PreparedModelCredential, SafeError> {
        let normalized = normalize_model_endpoint(endpoint)?;
        if let Some(secret) = provided_api_key {
            return Ok(PreparedModelCredential::Secret(secret));
        }
        if !use_stored_credential {
            return Err(SafeError::CredentialMissing);
        }
        Ok(match self.load_matching(&normalized, capability)? {
            Some((secret, _)) => PreparedModelCredential::Secret(secret),
            None => PreparedModelCredential::UseOpsEnv,
        })
    }

    /// Stage a credential for atomic save. Persistent Vault writes happen now so unavailable OS
    /// storage fails closed before any Server configuration mutation, while preserving the old entry
    /// until `commit`.
    pub fn prepare_write(
        &self,
        capability: LocalModelCapability,
        endpoint: &str,
        provided_api_key: Option<Secret>,
        use_stored_credential: bool,
        storage: StorageChoice,
    ) -> Result<(PreparedModelCredential, Option<StagedVaultEntry>), SafeError> {
        let normalized = normalize_model_endpoint(endpoint)?;
        let secret = match provided_api_key {
            Some(secret) => secret,
            None if !use_stored_credential => return Err(SafeError::CredentialMissing),
            None => match self.load_matching(&normalized, capability)? {
                Some((secret, current)) if storage == current => {
                    return Ok((PreparedModelCredential::Secret(secret), None));
                }
                Some((secret, _)) => secret,
                None => return Ok((PreparedModelCredential::UseOpsEnv, None)),
            },
        };
        let staged = match storage {
            StorageChoice::Persistent => {
                let id_str = new_id();
                let cred_id = CredentialId::new(id_str.clone())?;
                let _op = self.0.op_lock.lock().map_err(|_| SafeError::Storage)?;
                let (path, vault, mut next, in_flight) = {
                    let inner = self.0.inner.lock().map_err(|_| SafeError::Storage)?;
                    (
                        inner.path.clone(),
                        inner.vault.clone(),
                        inner.document.clone(),
                        inner.in_flight_staged.clone(),
                    )
                };
                if next.pending_deletions.len() >= 100 {
                    next.pending_deletions =
                        Self::retain_failed_deletes(&vault, &next.pending_deletions, &in_flight);
                    Self::persist(&path, &next)?;
                    let mut inner = self.0.inner.lock().map_err(|_| SafeError::Storage)?;
                    inner.document = next.clone();
                }
                if next.pending_deletions.len() >= 100 {
                    return Err(SafeError::CredentialUnavailable);
                }
                // Pre-register the staged ID on disk before writing to OS Vault so a crash
                // between `vault.put` and `commit`/`rollback` cannot orphan the secret, while
                // tracking `in_flight_staged` in memory so concurrent commits do not delete it.
                next.pending_deletions.push(id_str.clone());
                Self::persist(&path, &next)?;
                {
                    let mut inner = self.0.inner.lock().map_err(|_| SafeError::Storage)?;
                    inner.document = next.clone();
                    inner.in_flight_staged.insert(id_str.clone());
                }
                if let Err(err) = vault.put(&cred_id, &secret) {
                    next.pending_deletions.retain(|id| id != &id_str);
                    let persist_ok = Self::persist(&path, &next).is_ok();
                    if let Ok(mut inner) = self.0.inner.lock() {
                        inner.in_flight_staged.remove(&id_str);
                        if persist_ok {
                            inner.document = next;
                        }
                    }
                    return Err(err);
                }
                StagedVaultEntry::Persistent {
                    capability,
                    endpoint: normalized,
                    credential_ref: id_str,
                }
            }
            StorageChoice::SessionOnly => {
                let copy = Secret::new(secret.expose().to_owned())?;
                StagedVaultEntry::SessionOnly {
                    capability,
                    endpoint: normalized,
                    secret: copy,
                }
            }
        };
        Ok((PreparedModelCredential::Secret(secret), Some(staged)))
    }

    pub fn commit(&self, staged: Option<StagedVaultEntry>) -> Result<(), SafeError> {
        let Some(entry) = staged else {
            return Ok(());
        };
        let _op = self.0.op_lock.lock().map_err(|_| SafeError::Storage)?;
        let (path, vault, mut next) = {
            let inner = self.0.inner.lock().map_err(|_| SafeError::Storage)?;
            (
                inner.path.clone(),
                inner.vault.clone(),
                inner.document.clone(),
            )
        };
        match entry {
            StagedVaultEntry::Persistent {
                capability,
                endpoint,
                credential_ref,
            } => {
                let slot = match capability {
                    LocalModelCapability::Generation => &mut next.generation,
                    LocalModelCapability::Embedding => &mut next.embedding,
                };
                if let Some(old) = slot.take()
                    && old.credential_ref != credential_ref
                    && !next.pending_deletions.contains(&old.credential_ref)
                {
                    next.pending_deletions.push(old.credential_ref);
                }
                next.pending_deletions.retain(|id| id != &credential_ref);
                *slot = Some(StoredCapabilityCredential {
                    endpoint,
                    credential_ref: credential_ref.clone(),
                });
                if let Err(err) = Self::persist(&path, &next) {
                    // Clean up the newly staged credential rather than leaving it orphaned in Vault.
                    let deleted = CredentialId::new(credential_ref.clone())
                        .is_ok_and(|cred_id| vault.delete(&cred_id).is_ok());
                    let mut cleaned = self.0.inner.lock().map(|inner| inner.document.clone()).ok();
                    if deleted && let Some(ref mut doc) = cleaned {
                        doc.pending_deletions.retain(|id| id != &credential_ref);
                    }
                    let persist_ok = cleaned
                        .as_ref()
                        .is_some_and(|doc| Self::persist(&path, doc).is_ok());
                    if let Ok(mut inner) = self.0.inner.lock() {
                        inner.in_flight_staged.remove(&credential_ref);
                        if persist_ok && let Some(doc) = cleaned {
                            inner.document = doc;
                        }
                    }
                    return Err(err);
                }
                {
                    let mut inner = self.0.inner.lock().map_err(|_| SafeError::Storage)?;
                    inner.in_flight_staged.remove(&credential_ref);
                    inner.document = next;
                    match capability {
                        LocalModelCapability::Generation => inner.session.generation = None,
                        LocalModelCapability::Embedding => inner.session.embedding = None,
                    }
                }
                Self::cleanup_under_op_lock(&self.0, &vault);
            }
            StagedVaultEntry::SessionOnly {
                capability,
                endpoint,
                secret,
            } => {
                let slot = match capability {
                    LocalModelCapability::Generation => &mut next.generation,
                    LocalModelCapability::Embedding => &mut next.embedding,
                };
                if let Some(old) = slot.take()
                    && !next.pending_deletions.contains(&old.credential_ref)
                {
                    next.pending_deletions.push(old.credential_ref);
                }
                Self::persist(&path, &next)?;
                {
                    let mut inner = self.0.inner.lock().map_err(|_| SafeError::Storage)?;
                    inner.document = next;
                    let session_slot = match capability {
                        LocalModelCapability::Generation => &mut inner.session.generation,
                        LocalModelCapability::Embedding => &mut inner.session.embedding,
                    };
                    *session_slot = Some(SessionCredential { endpoint, secret });
                }
                Self::cleanup_under_op_lock(&self.0, &vault);
            }
        }
        Ok(())
    }

    pub fn rollback(&self, staged: Option<StagedVaultEntry>) {
        let Some(StagedVaultEntry::Persistent { credential_ref, .. }) = staged else {
            return;
        };
        let Ok(_op) = self.0.op_lock.lock() else {
            return;
        };
        let (path, vault, mut next) = {
            let Ok(inner) = self.0.inner.lock() else {
                return;
            };
            (
                inner.path.clone(),
                inner.vault.clone(),
                inner.document.clone(),
            )
        };
        if let Ok(cred_id) = CredentialId::new(credential_ref.clone())
            && vault.delete(&cred_id).is_ok()
        {
            next.pending_deletions.retain(|id| id != &credential_ref);
            let persist_ok = Self::persist(&path, &next).is_ok();
            if let Ok(mut inner) = self.0.inner.lock() {
                inner.in_flight_staged.remove(&credential_ref);
                if persist_ok {
                    inner.document = next;
                }
            }
            return;
        }
        if next.pending_deletions.len() < 100 && !next.pending_deletions.contains(&credential_ref) {
            next.pending_deletions.push(credential_ref.clone());
        }
        let persist_ok = Self::persist(&path, &next).is_ok();
        if let Ok(mut inner) = self.0.inner.lock() {
            inner.in_flight_staged.remove(&credential_ref);
            if persist_ok {
                inner.document = next;
            }
        }
    }

    fn load_matching(
        &self,
        normalized_endpoint: &str,
        capability: LocalModelCapability,
    ) -> Result<Option<(Secret, StorageChoice)>, SafeError> {
        let inner = self.0.inner.lock().map_err(|_| SafeError::Storage)?;
        let session = match capability {
            LocalModelCapability::Generation => &inner.session.generation,
            LocalModelCapability::Embedding => &inner.session.embedding,
        };
        if let Some(entry) = session
            && entry.endpoint == normalized_endpoint
        {
            return Ok(Some((
                Secret::new(entry.secret.expose().to_owned())?,
                StorageChoice::SessionOnly,
            )));
        }
        let stored = match capability {
            LocalModelCapability::Generation => &inner.document.generation,
            LocalModelCapability::Embedding => &inner.document.embedding,
        };
        if let Some(entry) = stored
            && entry.endpoint == normalized_endpoint
        {
            let id = CredentialId::new(entry.credential_ref.clone())?;
            let vault = inner.vault.clone();
            drop(inner);
            return Ok(Some((vault.read(&id)?, StorageChoice::Persistent)));
        }
        Ok(None)
    }

    fn cleanup(&self) -> Result<(), SafeError> {
        let _op = self.0.op_lock.lock().map_err(|_| SafeError::Storage)?;
        let vault = self
            .0
            .inner
            .lock()
            .map_err(|_| SafeError::Storage)?
            .vault
            .clone();
        Self::cleanup_under_op_lock(&self.0, &vault);
        Ok(())
    }

    fn retain_failed_deletes(
        vault: &Arc<dyn Vault>,
        pending: &[String],
        in_flight: &HashSet<String>,
    ) -> Vec<String> {
        pending
            .iter()
            .filter(|id| {
                in_flight.contains(*id)
                    || CredentialId::new((*id).clone())
                        .and_then(|cred_id| vault.delete(&cred_id))
                        .is_err()
            })
            .cloned()
            .collect()
    }

    fn cleanup_under_op_lock(state: &LocalModelStoreState, vault: &Arc<dyn Vault>) {
        let (path, mut next, in_flight) = {
            let Ok(inner) = state.inner.lock() else {
                return;
            };
            if inner.document.pending_deletions.is_empty() {
                return;
            }
            (
                inner.path.clone(),
                inner.document.clone(),
                inner.in_flight_staged.clone(),
            )
        };
        let retained = Self::retain_failed_deletes(vault, &next.pending_deletions, &in_flight);
        if retained == next.pending_deletions {
            return;
        }
        next.pending_deletions = retained;
        if Self::persist(&path, &next).is_ok()
            && let Ok(mut inner) = state.inner.lock()
        {
            inner.document.pending_deletions = next.pending_deletions;
        }
    }

    fn persist(path: &Option<PathBuf>, document: &Document) -> Result<(), SafeError> {
        let Some(path) = path else {
            return Ok(());
        };
        if document.pending_deletions.len() > 100 {
            return Err(SafeError::CredentialUnavailable);
        }
        let parent = path.parent().ok_or(SafeError::Storage)?;
        std::fs::create_dir_all(parent).map_err(|_| SafeError::Storage)?;
        let mut file = tempfile::NamedTempFile::new_in(parent).map_err(|_| SafeError::Storage)?;
        let bytes = serde_json::to_vec_pretty(document).map_err(|_| SafeError::Storage)?;
        if bytes.len() > 1024 * 1024 {
            return Err(SafeError::InvalidInput);
        }
        file.write_all(&bytes)
            .and_then(|_| file.as_file().sync_all())
            .map_err(|_| SafeError::Storage)?;
        file.persist(path).map_err(|_| SafeError::Storage)?;
        Ok(())
    }
}

pub fn normalize_model_endpoint(value: &str) -> Result<String, SafeError> {
    let trimmed = value.trim();
    if trimmed.is_empty()
        || trimmed.len() > 2048
        || trimmed.contains('?')
        || trimmed.contains('#')
        || trimmed.chars().any(|c| c.is_whitespace() || c.is_control())
    {
        return Err(SafeError::InvalidEndpoint);
    }
    let parsed = Url::parse(trimmed).map_err(|_| SafeError::InvalidEndpoint)?;
    if !matches!(parsed.scheme(), "http" | "https")
        || parsed.host_str().is_none()
        || !parsed.username().is_empty()
        || parsed.password().is_some()
        || parsed.query().is_some()
        || parsed.fragment().is_some()
        || parsed.port() == Some(0)
    {
        return Err(SafeError::InvalidEndpoint);
    }
    Ok(trimmed.trim_end_matches('/').to_owned())
}

fn new_id() -> String {
    format!("local-model-{}", uuid::Uuid::new_v4())
}

fn valid_id(id: &str) -> bool {
    id.strip_prefix("local-model-")
        .is_some_and(|rest| uuid::Uuid::parse_str(rest).is_ok())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    #[derive(Default)]
    struct MemoryVault {
        available: bool,
        entries: Mutex<HashMap<String, String>>,
    }

    impl MemoryVault {
        fn available() -> Arc<Self> {
            Arc::new(Self {
                available: true,
                entries: Mutex::new(HashMap::new()),
            })
        }

        fn unavailable() -> Arc<Self> {
            Arc::new(Self {
                available: false,
                entries: Mutex::new(HashMap::new()),
            })
        }

        fn entry_count(&self) -> usize {
            self.entries.lock().unwrap().len()
        }
    }

    impl Vault for MemoryVault {
        fn put(&self, id: &CredentialId, secret: &Secret) -> Result<(), SafeError> {
            if !self.available {
                return Err(SafeError::CredentialUnavailable);
            }
            self.entries
                .lock()
                .unwrap()
                .insert(id.as_str().to_owned(), secret.expose().to_owned());
            Ok(())
        }

        fn read(&self, id: &CredentialId) -> Result<Secret, SafeError> {
            if !self.available {
                return Err(SafeError::CredentialUnavailable);
            }
            let val = self
                .entries
                .lock()
                .unwrap()
                .get(id.as_str())
                .cloned()
                .ok_or(SafeError::CredentialMissing)?;
            Secret::new(val)
        }

        fn delete(&self, id: &CredentialId) -> Result<(), SafeError> {
            if !self.available {
                return Err(SafeError::CredentialUnavailable);
            }
            self.entries.lock().unwrap().remove(id.as_str());
            Ok(())
        }
    }

    #[test]
    fn reused_key_moves_between_vault_and_session_without_reentry() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("local-models.json");
        let vault = MemoryVault::available();
        let store = LocalModelStore::open(path.clone(), vault.clone()).unwrap();
        let cap = LocalModelCapability::Generation;
        let url = "https://api.example.com/v1";
        let (_, staged) = store
            .prepare_write(
                cap,
                url,
                Some(Secret::new("fixture".into()).unwrap()),
                false,
                StorageChoice::Persistent,
            )
            .unwrap();
        store.commit(staged).unwrap();
        for (storage, expected_count) in [
            (StorageChoice::SessionOnly, 0),
            (StorageChoice::Persistent, 1),
        ] {
            let (prepared, staged) = store.prepare_write(cap, url, None, true, storage).unwrap();
            assert!(
                matches!(prepared, PreparedModelCredential::Secret(key) if key.expose() == "fixture")
            );
            store.commit(staged).unwrap();
            assert_eq!(vault.entry_count(), expected_count);
            let reopened = LocalModelStore::open(path.clone(), vault.clone()).unwrap();
            assert_eq!(
                matches!(
                    reopened.resolve_for_check(cap, url, None, true).unwrap(),
                    PreparedModelCredential::Secret(_)
                ),
                storage == StorageChoice::Persistent
            );
        }
    }

    #[test]
    fn persistent_write_preserves_old_credential_until_commit_and_cleans_up_on_rollback() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("local-models.json");
        let vault = MemoryVault::available();
        let store = LocalModelStore::open(path.clone(), vault.clone()).unwrap();

        let (prepared, staged) = store
            .prepare_write(
                LocalModelCapability::Generation,
                "https://api.example.com/v1/",
                Some(Secret::new("first-secret".into()).unwrap()),
                false,
                StorageChoice::Persistent,
            )
            .unwrap();
        assert!(matches!(prepared, PreparedModelCredential::Secret(_)));
        store.commit(staged).unwrap();
        assert_eq!(
            store
                .credential_state(
                    LocalModelCapability::Generation,
                    Some("https://api.example.com/v1"),
                    false
                )
                .unwrap(),
            LocalModelCredentialState::VaultStored
        );
        let stored_text = std::fs::read_to_string(&path).unwrap();
        assert!(!stored_text.contains("first-secret"));

        // Stage a replacement key, then roll back after simulated Ops failure.
        let (_, failed_staged) = store
            .prepare_write(
                LocalModelCapability::Generation,
                "https://api.example.com/v1",
                Some(Secret::new("second-secret".into()).unwrap()),
                false,
                StorageChoice::Persistent,
            )
            .unwrap();
        store.rollback(failed_staged);

        // Old credential must remain intact and bound to its original endpoint.
        let reloaded = LocalModelStore::open(path, vault.clone()).unwrap();
        let loaded = reloaded
            .resolve_for_check(
                LocalModelCapability::Generation,
                "https://api.example.com/v1",
                None,
                true,
            )
            .unwrap();
        match loaded {
            PreparedModelCredential::Secret(s) => assert_eq!(s.expose(), "first-secret"),
            PreparedModelCredential::UseOpsEnv => panic!("expected vault credential"),
        }
        // Changing the endpoint refuses silently reusing the credential bound to another URL.
        let different = reloaded
            .resolve_for_check(
                LocalModelCapability::Generation,
                "https://other.example.com/v1",
                None,
                true,
            )
            .unwrap();
        assert!(matches!(different, PreparedModelCredential::UseOpsEnv));
        assert_eq!(vault.entry_count(), 1);
    }

    #[test]
    fn failed_commit_persist_rolls_back_staged_credential() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("local-models.json");
        let vault = MemoryVault::available();
        let store = LocalModelStore::open(path.clone(), vault.clone()).unwrap();

        let (_, staged) = store
            .prepare_write(
                LocalModelCapability::Generation,
                "https://api.example.com/v1",
                Some(Secret::new("staged-secret".into()).unwrap()),
                false,
                StorageChoice::Persistent,
            )
            .unwrap();
        assert_eq!(vault.entry_count(), 1);

        // Make `path` a directory so persisting the document inside `commit` fails.
        std::fs::remove_file(&path).unwrap();
        std::fs::create_dir(&path).unwrap();

        let err = store.commit(staged).err().unwrap();
        assert_eq!(err, SafeError::Storage);
        assert_eq!(vault.entry_count(), 0);
    }

    #[test]
    fn unavailable_vault_fails_closed_for_persistent_writes() {
        let store = LocalModelStore::ephemeral(MemoryVault::unavailable());
        let err = store
            .prepare_write(
                LocalModelCapability::Embedding,
                "https://api.example.com/v1",
                Some(Secret::new("secret".into()).unwrap()),
                false,
                StorageChoice::Persistent,
            )
            .err()
            .unwrap();
        assert_eq!(err, SafeError::CredentialUnavailable);
    }

    #[test]
    fn concurrent_prepare_write_does_not_delete_other_in_flight_secret() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("local-models.json");
        let vault = MemoryVault::available();
        let store = LocalModelStore::open(path, vault.clone()).unwrap();

        let (_, staged_a) = store
            .prepare_write(
                LocalModelCapability::Generation,
                "https://gen.example.com/v1",
                Some(Secret::new("gen-secret".into()).unwrap()),
                false,
                StorageChoice::Persistent,
            )
            .unwrap();
        let (_, staged_b) = store
            .prepare_write(
                LocalModelCapability::Embedding,
                "https://emb.example.com/v1",
                Some(Secret::new("emb-secret".into()).unwrap()),
                false,
                StorageChoice::Persistent,
            )
            .unwrap();
        assert_eq!(vault.entry_count(), 2);

        // Committing A triggers cleanup, which must not delete B's still-in-flight secret.
        store.commit(staged_a).unwrap();
        assert_eq!(vault.entry_count(), 2);

        store.commit(staged_b).unwrap();
        assert_eq!(vault.entry_count(), 2);
        match store
            .resolve_for_check(
                LocalModelCapability::Embedding,
                "https://emb.example.com/v1",
                None,
                true,
            )
            .unwrap()
        {
            PreparedModelCredential::Secret(s) => assert_eq!(s.expose(), "emb-secret"),
            PreparedModelCredential::UseOpsEnv => panic!("expected committed vault credential"),
        }
    }

    #[test]
    fn has_vault_or_session_credential_returns_false_when_vault_secret_missing() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("local-models.json");
        let vault = MemoryVault::available();
        let store = LocalModelStore::open(path, vault.clone()).unwrap();

        let (_, staged) = store
            .prepare_write(
                LocalModelCapability::Generation,
                "https://gen.example.com/v1",
                Some(Secret::new("ephemeral-vault-entry".into()).unwrap()),
                false,
                StorageChoice::Persistent,
            )
            .unwrap();
        store.commit(staged).unwrap();
        assert!(
            store
                .has_vault_or_session_credential(
                    LocalModelCapability::Generation,
                    "https://gen.example.com/v1"
                )
                .unwrap()
        );

        // Simulate external OS keychain removal while local-models.json still retains the ref.
        vault.entries.lock().unwrap().clear();
        assert!(
            !store
                .has_vault_or_session_credential(
                    LocalModelCapability::Generation,
                    "https://gen.example.com/v1"
                )
                .unwrap()
        );
    }
}
