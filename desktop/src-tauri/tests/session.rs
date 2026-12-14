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

mod common;

use powercontext_desktop::{
    connections::{profiles::ProfileRepository, session::ConnectionManager},
    credentials::NativeVault,
    error::SafeError,
};
use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    sync::Notify,
};
struct Fixture {
    endpoint: String,
    scope_started: Arc<Notify>,
    release: Arc<Notify>,
    changed_identity: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<()>,
}
impl Drop for Fixture {
    fn drop(&mut self) {
        self.task.abort();
        self.release.notify_waiters();
    }
}
async fn fixture() -> Fixture {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let scope_started = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    let changed_identity = Arc::new(AtomicBool::new(false));
    let (started, ready, changed) = (
        scope_started.clone(),
        release.clone(),
        changed_identity.clone(),
    );
    let task = tokio::spawn(async move {
        loop {
            let (mut socket, _) = listener.accept().await.unwrap();
            let (started, ready, changed) = (started.clone(), ready.clone(), changed.clone());
            tokio::spawn(async move {
                let mut request = vec![];
                loop {
                    let mut buf = [0; 1024];
                    let n = socket.read(&mut buf).await.unwrap();
                    if n == 0 {
                        return;
                    }
                    request.extend_from_slice(&buf[..n]);
                    if request.windows(4).any(|v| v == b"\r\n\r\n") {
                        break;
                    }
                }
                let text = String::from_utf8(request).unwrap();
                let path = text.split_whitespace().nth(1).unwrap();
                let discovery = common::discovery_document("fixture").to_string();
                let (status, body) = if path.contains("/server-info") {
                    (200, discovery.as_str())
                } else if path.contains("/connection/identity") {
                    if changed.load(Ordering::Relaxed) {
                        (401, r#"{}"#)
                    } else {
                        (
                            200,
                            r#"{"server_id":"fixture","authentication":"disabled","access_mode":"disabled","principal":null}"#,
                        )
                    }
                } else if path.contains("/access/me") {
                    if changed.load(Ordering::Relaxed) {
                        (401, r#"{}"#)
                    } else {
                        (503, r#"{"error":{"code":"runtime_not_ready"}}"#)
                    }
                } else if path.contains("/ready") {
                    (
                        200,
                        r#"{"status":"ready","checks":{"access_mode":"disabled"}}"#,
                    )
                } else if path.contains("/capabilities") {
                    (403, r#"{}"#)
                } else if path.contains("/scopes?") {
                    started.notify_one();
                    ready.notified().await;
                    (200, r#"{"items":[],"next_cursor":null}"#)
                } else {
                    (200, r#"{"status":"ok"}"#)
                };
                let response = format!(
                    "HTTP/1.1 {status} Result\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = socket.write_all(response.as_bytes()).await;
            });
        }
    });
    Fixture {
        endpoint,
        scope_started,
        release,
        changed_identity,
        task,
    }
}
fn add(manager: &ConnectionManager, name: &str, endpoint: &str) -> String {
    let compatibility = common::PROFILE_ID;
    let state = manager.save_profile(serde_json::from_value(serde_json::json!({
        "id":null,"revision":null,"name":name,"endpoint":endpoint,
        "authentication":"unauthenticated_loopback","caPem":null,"compatibility":compatibility,
        "keepCredential":false,"credential":null
    })).unwrap()).unwrap();
    state
        .profiles
        .iter()
        .find(|p| p.name == name)
        .unwrap()
        .id
        .clone()
}
fn manager(dir: &tempfile::TempDir) -> Arc<ConnectionManager> {
    Arc::new(common::connection_manager(
        ProfileRepository::open(dir.path().join("profiles.json"), Arc::new(NativeVault)).unwrap(),
    ))
}
#[tokio::test]
async fn successful_probes_do_not_qualify_a_synthetic_profile_in_the_product_manager() {
    let server = fixture().await;
    let dir = tempfile::tempdir().unwrap();
    let manager = ConnectionManager::new(
        ProfileRepository::open(dir.path().join("profiles.json"), Arc::new(NativeVault)).unwrap(),
    );
    let id = add(&manager, "Unqualified", &server.endpoint);
    let state = manager.check(&id, true).await.unwrap();
    let active = state.active.unwrap();
    assert!(!active.report.compatibility_verified);
    assert!(active.report.supported_operations.is_empty());
    assert_eq!(
        manager
            .scopes(active.generation, "", None)
            .await
            .err()
            .unwrap()
            .code,
        SafeError::CompatibilityUnverified
    );
}

#[tokio::test]
async fn explicit_fixture_evidence_with_a_different_contract_remains_unverified() {
    let server = fixture().await;
    let dir = tempfile::tempdir().unwrap();
    let qualified = common::connection_manager(
        ProfileRepository::open(dir.path().join("qualified.json"), Arc::new(NativeVault)).unwrap(),
    );
    let mut evidence = qualified.state().unwrap().compatibility_profiles[0].clone();
    evidence.contract_sha256 = "0".repeat(64);
    let manager = ConnectionManager::with_compatibility(
        ProfileRepository::open(dir.path().join("profiles.json"), Arc::new(NativeVault)).unwrap(),
        vec![evidence],
    );
    let id = add(&manager, "Mismatched", &server.endpoint);
    let state = manager.check(&id, true).await.unwrap();
    let active = state.active.unwrap();
    assert!(!active.report.compatibility_verified);
    assert_eq!(
        manager
            .scopes(active.generation, "", None)
            .await
            .err()
            .unwrap()
            .code,
        SafeError::CompatibilityUnverified
    );
}

#[tokio::test]
async fn checking_another_profile_does_not_activate_it_and_capability_denial_is_independent() {
    let server = fixture().await;
    let dir = tempfile::tempdir().unwrap();
    let manager = manager(&dir);
    let a = add(&manager, "A", &server.endpoint);
    let b = add(&manager, "B", &server.endpoint);
    manager.check(&a, true).await.unwrap();
    let state = manager.check(&b, false).await.unwrap();
    let active = state.active.unwrap();
    assert_eq!(active.connection_id, a);
    assert!(active.report.anonymous_access);
    assert!(active.report.compatibility_verified);
    assert_eq!(
        active.report.capabilities.error.unwrap().code,
        SafeError::Forbidden
    );
    server.release.notify_one();
    assert!(manager.scopes(active.generation, "", None).await.is_ok());
}
#[tokio::test]
async fn switching_connection_cancels_a_slow_scope_read_before_it_can_return_old_data() {
    let server = fixture().await;
    let dir = tempfile::tempdir().unwrap();
    let manager = manager(&dir);
    let a = add(&manager, "A", &server.endpoint);
    let b = add(&manager, "B", &server.endpoint);
    let generation = manager.check(&a, true).await.unwrap().generation;
    let reader = manager.clone();
    let read = tokio::spawn(async move { reader.scopes(generation, "", None).await });
    tokio::time::timeout(
        std::time::Duration::from_secs(3),
        server.scope_started.notified(),
    )
    .await
    .unwrap();
    manager.check(&b, true).await.unwrap();
    let result = tokio::time::timeout(std::time::Duration::from_secs(1), read)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(result.err().unwrap().code, SafeError::StaleContext);
    assert_eq!(manager.state().unwrap().active.unwrap().connection_id, b);
    let summary = manager.observations().summary().unwrap();
    for unit in [
        powercontext_desktop::session_observations::ObservationUnit::HttpRequest,
        powercontext_desktop::session_observations::ObservationUnit::UserOperation,
    ] {
        assert!(summary.recent.iter().any(|record| record.unit == unit
            && record.operation
                == powercontext_desktop::session_observations::ObservedOperation::ListScopes
            && record.outcome
                == powercontext_desktop::session_observations::ObservationOutcome::Cancelled));
    }
    let text = manager.observations().diagnostic_text().unwrap();
    assert!(!text.contains(&a));
    assert!(!text.contains(&b));
    assert!(!text.contains(&server.endpoint));

    server.release.notify_one();
}
#[tokio::test]
async fn changed_authentication_drops_the_active_context_before_scope_access() {
    let server = fixture().await;
    let dir = tempfile::tempdir().unwrap();
    let manager = manager(&dir);
    let id = add(&manager, "A", &server.endpoint);
    let generation = manager.check(&id, true).await.unwrap().generation;
    server.changed_identity.store(true, Ordering::Relaxed);
    assert_eq!(
        manager
            .scopes(generation, "", None)
            .await
            .err()
            .unwrap()
            .code,
        SafeError::Unauthorized
    );
    assert!(manager.state().unwrap().active.is_none());
}

#[tokio::test]
async fn editing_a_scope_query_cancels_its_read_without_disconnecting() {
    let server = fixture().await;
    let dir = tempfile::tempdir().unwrap();
    let manager = manager(&dir);
    let id = add(&manager, "A", &server.endpoint);
    let generation = manager.check(&id, true).await.unwrap().generation;
    let reader = manager.clone();
    let read = tokio::spawn(async move { reader.scopes(generation, "old", None).await });
    tokio::time::timeout(
        std::time::Duration::from_secs(3),
        server.scope_started.notified(),
    )
    .await
    .unwrap();
    manager.cancel_scope_reads(generation).unwrap();
    let result = tokio::time::timeout(std::time::Duration::from_secs(1), read)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(result.err().unwrap().code, SafeError::StaleContext);
    assert_eq!(manager.state().unwrap().active.unwrap().connection_id, id);
    server.release.notify_one();
}

#[tokio::test]
async fn historical_qualification_cannot_authorize_the_current_contract() {
    let server = fixture().await;
    let dir = tempfile::tempdir().unwrap();
    let manager = ConnectionManager::new(
        ProfileRepository::open(dir.path().join("profiles.json"), Arc::new(NativeVault)).unwrap(),
    );
    let contract: serde_json::Value =
        serde_json::from_str(include_str!("../src/transport/operations.json")).unwrap();
    let current_contract = contract["contractSha256"]
        .as_str()
        .expect("the bundled contract needs a SHA-256 digest");
    let state = manager.state().unwrap();
    let historical = state
        .compatibility_profiles
        .iter()
        .find(|profile| profile.contract_sha256 != current_contract)
        .expect("the compatibility catalog needs a historical contract for this test");
    assert_ne!(
        Some(historical.contract_sha256.as_str()),
        Some(current_contract)
    );
    let state = manager
        .save_profile(
            serde_json::from_value(serde_json::json!({
                "id":null,"revision":null,"name":"Historical Server","endpoint":server.endpoint,
                "authentication":"unauthenticated_loopback","caPem":null,
                "compatibility":historical.id,"keepCredential":false,"credential":null
            }))
            .unwrap(),
        )
        .unwrap();
    let state = manager.check(&state.profiles[0].id, true).await.unwrap();
    let active = state.active.unwrap();
    assert!(!active.report.compatibility_verified);
    assert!(active.report.supported_operations.is_empty());
    assert_eq!(
        manager
            .scopes(active.generation, "", None)
            .await
            .err()
            .unwrap()
            .code,
        SafeError::CompatibilityUnverified
    );
}

#[tokio::test]
async fn bundled_qualification_allows_explicit_scope_browsing() {
    let server = fixture().await;
    let dir = tempfile::tempdir().unwrap();
    let manager = ConnectionManager::new(
        ProfileRepository::open(dir.path().join("profiles.json"), Arc::new(NativeVault)).unwrap(),
    );
    let contract: serde_json::Value =
        serde_json::from_str(include_str!("../src/transport/operations.json")).unwrap();
    let state = manager.state().unwrap();
    let qualification = state
        .compatibility_profiles
        .iter()
        .find(|profile| {
            Some(profile.contract_sha256.as_str()) == contract["contractSha256"].as_str()
        })
        .expect("the bundled contract has a qualified Server record");
    let state = manager
        .save_profile(
            serde_json::from_value(serde_json::json!({
                "id":null,"revision":null,"name":"Explicit qualified Server","endpoint":server.endpoint,
                "authentication":"unauthenticated_loopback","caPem":null,
                "compatibility":qualification.id,"keepCredential":false,"credential":null
            }))
            .unwrap(),
        )
        .unwrap();
    assert!(
        state.active.is_none(),
        "saving a profile must not activate it"
    );
    let state = manager.check(&state.profiles[0].id, true).await.unwrap();
    let active = state.active.unwrap();
    assert!(active.report.compatibility_verified);
    server.release.notify_one();
    assert!(manager.scopes(active.generation, "", None).await.is_ok());
}

#[test]
fn bundled_product_qualification_covers_every_desktop_operation() {
    // Read only checked-in product records: CI fixture injection must not satisfy this gate.
    let profiles: Vec<powercontext_desktop::connections::session::CompatibilityProfile> =
        serde_json::from_str(include_str!("../src/connections/compatibility.json")).unwrap();
    let contract: serde_json::Value =
        serde_json::from_str(include_str!("../src/transport/operations.json")).unwrap();
    let required = contract["operations"].as_object().unwrap();
    assert!(
        profiles.iter().any(|profile| {
            Some(profile.contract_sha256.as_str()) == contract["contractSha256"].as_str()
                && required
                    .keys()
                    .all(|operation| profile.operations.contains(operation))
        }),
        "the bundled contract needs a product qualification covering all Desktop operations, including statistics"
    );
}

struct MutationFixture {
    deny_after_write: Arc<AtomicBool>,
    endpoint: String,
    mutation_status: Arc<std::sync::atomic::AtomicU16>,
    hold_mutation: Arc<AtomicBool>,
    mutation_started: Arc<Notify>,
    mutation_release: Arc<Notify>,
    captured_bodies: Arc<std::sync::Mutex<Vec<serde_json::Value>>>,
    task: tokio::task::JoinHandle<()>,
}
impl Drop for MutationFixture {
    fn drop(&mut self) {
        self.task.abort();
        self.mutation_release.notify_waiters();
    }
}
async fn mutation_fixture() -> MutationFixture {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let deny_after_write = Arc::new(AtomicBool::new(false));
    let deny = deny_after_write.clone();
    let mutation_status = Arc::new(std::sync::atomic::AtomicU16::new(201));
    let hold_mutation = Arc::new(AtomicBool::new(false));
    let mutation_started = Arc::new(Notify::new());
    let mutation_release = Arc::new(Notify::new());
    let captured_bodies = Arc::new(std::sync::Mutex::new(Vec::new()));
    let (status_ref, hold_ref, started_ref, release_ref, bodies_ref) = (
        mutation_status.clone(),
        hold_mutation.clone(),
        mutation_started.clone(),
        mutation_release.clone(),
        captured_bodies.clone(),
    );
    let task = tokio::spawn(async move {
        loop {
            let (mut socket, _) = listener.accept().await.unwrap();
            let deny = deny.clone();
            let (status_ref, hold_ref, started_ref, release_ref, bodies_ref) = (
                status_ref.clone(),
                hold_ref.clone(),
                started_ref.clone(),
                release_ref.clone(),
                bodies_ref.clone(),
            );
            tokio::spawn(async move {
                let mut bytes = Vec::new();
                loop {
                    let mut buf = [0; 2048];
                    let n = socket.read(&mut buf).await.unwrap();
                    if n == 0 {
                        return;
                    }
                    bytes.extend_from_slice(&buf[..n]);
                    if let Some(end) = bytes.windows(4).position(|v| v == b"\r\n\r\n") {
                        let headers = String::from_utf8_lossy(&bytes[..end]);
                        let content_length: usize = headers
                            .lines()
                            .find_map(|line| {
                                line.to_lowercase()
                                    .strip_prefix("content-length: ")
                                    .and_then(|v| v.trim().parse().ok())
                            })
                            .unwrap_or(0);
                        if bytes.len() >= end + 4 + content_length {
                            break;
                        }
                    }
                }
                let text = String::from_utf8(bytes).unwrap();
                let mut parts = text.split_whitespace();
                let method = parts.next().unwrap();
                let path = parts.next().unwrap();
                let raw_body = text.split("\r\n\r\n").nth(1).unwrap_or("");
                let discovery = common::discovery_document("mutation-fixture").to_string();
                let (status, body) = if path == "/v1/server-info" {
                    (200, discovery)
                } else if path == "/v1/connection/identity"
                    && deny.load(Ordering::Relaxed)
                    && !bodies_ref.lock().unwrap().is_empty()
                {
                    (401, r#"{"error":{"code":"unauthorized"}}"#.to_owned())
                } else if path == "/v1/connection/identity" {
                    (
                        200,
                        r#"{"server_id":"mutation-fixture","authentication":"disabled","access_mode":"disabled","principal":null}"#
                            .to_owned(),
                    )
                } else if path == "/v1/access/me" {
                    (503, r#"{"error":{"code":"runtime_not_ready"}}"#.to_owned())
                } else if path == "/v1/capabilities" {
                    (403, r#"{}"#.to_owned())
                } else if path == "/health/live" {
                    (200, r#"{"status":"ok"}"#.to_owned())
                } else if method == "GET" && path == "/v1/scopes/scope-existing" {
                    (
                        200,
                        r#"{"scope_id":"scope-existing","title":"Existing","summary":"Initial summary","parent_scope_id":"scope-parent","context_references":["ctx-keep"],"external_references":[{"kind":"repo","value":"oceanbase/powercontext"}],"version":1}"#
                            .to_owned(),
                    )
                } else if method == "POST" && path == "/v1/scopes" {
                    let parsed: serde_json::Value = serde_json::from_str(raw_body).unwrap();
                    bodies_ref.lock().unwrap().push(parsed.clone());
                    if hold_ref.load(Ordering::Relaxed) {
                        started_ref.notify_one();
                        release_ref.notified().await;
                    }
                    let code = status_ref.load(Ordering::Relaxed);
                    if code == 201 {
                        (
                            201,
                            serde_json::json!({
                                "scope_id": "scope-created-1",
                                "title": parsed["title"],
                                "summary": parsed["summary"],
                                "parent_scope_id": parsed.get("parent_scope_id").cloned().unwrap_or(serde_json::Value::Null),
                                "context_references": parsed.get("context_references").cloned().unwrap_or_else(|| serde_json::json!([])),
                                "external_references": [],
                                "version": 1
                            })
                            .to_string(),
                        )
                    } else {
                        (code, r#"{"error":{"code":"denied"}}"#.to_owned())
                    }
                } else if method == "PUT" && path == "/v1/scopes/scope-existing" {
                    let parsed: serde_json::Value = serde_json::from_str(raw_body).unwrap();
                    bodies_ref.lock().unwrap().push(parsed.clone());
                    if hold_ref.load(Ordering::Relaxed) {
                        started_ref.notify_one();
                        release_ref.notified().await;
                    }
                    let code = status_ref.load(Ordering::Relaxed);
                    if code == 200 {
                        (
                            200,
                            serde_json::json!({
                                "scope_id": "scope-existing",
                                "title": parsed["title"],
                                "summary": parsed["summary"],
                                "parent_scope_id": parsed.get("parent_scope_id").cloned().unwrap_or(serde_json::Value::Null),
                                "context_references": parsed.get("context_references").cloned().unwrap_or_else(|| serde_json::json!([])),
                                "external_references": parsed.get("external_references").cloned().unwrap_or_else(|| serde_json::json!([])),
                                "version": 2
                            })
                            .to_string(),
                        )
                    } else {
                        (code, r#"{"error":{"code":"conflict"}}"#.to_owned())
                    }
                } else {
                    (404, r#"{"error":{"code":"not_found"}}"#.to_owned())
                };
                let response = format!(
                    "HTTP/1.1 {status} Result\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = socket.write_all(response.as_bytes()).await;
            });
        }
    });
    MutationFixture {
        deny_after_write,
        endpoint,
        mutation_status,
        hold_mutation,
        mutation_started,
        mutation_release,
        captured_bodies,
        task,
    }
}

#[tokio::test]
async fn failed_identity_read_does_not_report_a_dispatched_scope_write() {
    for create in [true, false] {
        let server = mutation_fixture().await;
        let dir = tempfile::tempdir().unwrap();
        let manager = manager(&dir);
        let id = add(&manager, "A", &server.endpoint);
        let generation = manager.check(&id, true).await.unwrap().generation;
        // Stop the fixture after activation; only the identity GET can reach the transport.
        server.task.abort();
        while !server.task.is_finished() {
            tokio::task::yield_now().await;
        }
        let result = if create {
            manager
                .create_scope(generation, "New", "Summary", "idem", None, None)
                .await
        } else {
            manager
                .update_scope(
                    generation,
                    "scope-existing",
                    1,
                    "New",
                    "Summary",
                    None,
                    None,
                    None,
                )
                .await
        };
        let error = result.err().unwrap();
        assert_eq!(error.code, SafeError::Network);
        assert!(!error.dispatched);
        assert!(server.captured_bodies.lock().unwrap().is_empty());
    }
}

#[tokio::test]
async fn create_scope_updates_active_state_enforces_403_and_isolates_stale_generations() {
    let server = mutation_fixture().await;
    let dir = tempfile::tempdir().unwrap();
    let manager = manager(&dir);
    let a = add(&manager, "A", &server.endpoint);
    let b = add(&manager, "B", &server.endpoint);

    let generation = manager.check(&a, true).await.unwrap().generation;

    // 403 does not mutate active scope.
    server.mutation_status.store(403, Ordering::Relaxed);
    let denied = manager
        .create_scope(
            generation,
            "Team Space",
            "Team notes",
            "idem-403",
            None,
            None,
        )
        .await
        .err()
        .unwrap();
    assert_eq!(denied.code, SafeError::Forbidden);
    assert!(manager.state().unwrap().active.unwrap().scope.is_none());

    // 201 creates and selects the new scope and advances generation.
    server.mutation_status.store(201, Ordering::Relaxed);
    let outcome = manager
        .create_scope(
            generation,
            "Team Space",
            "Team notes",
            "idem-ok-1",
            Some("scope-parent"),
            None,
        )
        .await
        .unwrap();
    assert_eq!(outcome.scope.scope_id, "scope-created-1");
    assert_eq!(outcome.scope.title, "Team Space");
    assert_eq!(
        outcome
            .state
            .active
            .as_ref()
            .unwrap()
            .scope
            .as_ref()
            .unwrap()
            .scope_id,
        "scope-created-1"
    );
    assert!(outcome.state.generation > generation);

    // Stale generation is rejected before dispatch.
    let stale = manager
        .create_scope(generation, "Stale", "Stale notes", "idem-stale", None, None)
        .await
        .err()
        .unwrap();
    assert_eq!(stale.code, SafeError::StaleContext);
    assert!(!stale.dispatched);

    // Switching connections while create_scope is in flight discards the late 201 response.
    let current_gen = outcome.state.generation;
    server.hold_mutation.store(true, Ordering::Relaxed);
    let writer = manager.clone();
    let in_flight = tokio::spawn(async move {
        writer
            .create_scope(
                current_gen,
                "Late Space",
                "Should not leak",
                "idem-late",
                None,
                None,
            )
            .await
    });
    tokio::time::timeout(
        std::time::Duration::from_secs(3),
        server.mutation_started.notified(),
    )
    .await
    .unwrap();
    manager.check(&b, true).await.unwrap();
    server.mutation_release.notify_one();
    let late_error = tokio::time::timeout(std::time::Duration::from_secs(2), in_flight)
        .await
        .unwrap()
        .unwrap()
        .err()
        .unwrap();
    assert_eq!(late_error.code, SafeError::StaleContext);
    assert!(late_error.dispatched);
    let after = manager.state().unwrap().active.unwrap();
    assert_eq!(after.connection_id, b);
    assert!(after.scope.is_none());
}

#[tokio::test]
async fn update_scope_preserves_references_handles_409_and_403_and_isolates_stale_context() {
    let server = mutation_fixture().await;
    let dir = tempfile::tempdir().unwrap();
    let manager = manager(&dir);
    let a = add(&manager, "A", &server.endpoint);
    let b = add(&manager, "B", &server.endpoint);

    let generation = manager.check(&a, true).await.unwrap().generation;
    let selected = manager
        .select_scope(generation, "scope-existing")
        .await
        .unwrap();
    let active_gen = selected.generation;

    // 409 conflict leaves active scope untouched.
    server.mutation_status.store(409, Ordering::Relaxed);
    let conflict = manager
        .update_scope(
            active_gen,
            "scope-existing",
            1,
            "New Title",
            "New Summary",
            Some("scope-parent"),
            None,
            None,
        )
        .await
        .err()
        .unwrap();
    assert_eq!(conflict.code, SafeError::Conflict);
    assert_eq!(
        manager
            .state()
            .unwrap()
            .active
            .unwrap()
            .scope
            .unwrap()
            .title,
        "Existing"
    );

    // 403 forbidden leaves active scope untouched.
    server.mutation_status.store(403, Ordering::Relaxed);
    let denied = manager
        .update_scope(
            active_gen,
            "scope-existing",
            1,
            "New Title",
            "New Summary",
            Some("scope-parent"),
            None,
            None,
        )
        .await
        .err()
        .unwrap();
    assert_eq!(denied.code, SafeError::Forbidden);

    // 200 updates active scope and preserves context_references & external_references when omitted.
    server.mutation_status.store(200, Ordering::Relaxed);
    let outcome = manager
        .update_scope(
            active_gen,
            "scope-existing",
            1,
            "Renamed Space",
            "Updated summary",
            Some("scope-parent"),
            None,
            None,
        )
        .await
        .unwrap();
    assert_eq!(outcome.scope.title, "Renamed Space");
    assert_eq!(outcome.scope.version, 2);
    assert_eq!(outcome.scope.context_references, vec!["ctx-keep"]);
    assert_eq!(outcome.scope.external_references.len(), 1);
    assert_eq!(
        outcome
            .state
            .active
            .as_ref()
            .unwrap()
            .scope
            .as_ref()
            .unwrap()
            .title,
        "Renamed Space"
    );
    assert!(outcome.state.generation > active_gen);

    // Verify captured body included preserved references and expected_version.
    let last_body = server
        .captured_bodies
        .lock()
        .unwrap()
        .last()
        .unwrap()
        .clone();
    assert_eq!(last_body["expected_version"], 1);
    assert_eq!(
        last_body["context_references"],
        serde_json::json!(["ctx-keep"])
    );
    assert_eq!(
        last_body["external_references"],
        serde_json::json!([{"kind": "repo", "value": "oceanbase/powercontext"}])
    );

    // Stale generation is rejected before dispatch.
    let stale = manager
        .update_scope(
            active_gen,
            "scope-existing",
            2,
            "Stale",
            "Stale",
            None,
            None,
            None,
        )
        .await
        .err()
        .unwrap();
    assert_eq!(stale.code, SafeError::StaleContext);
    assert!(!stale.dispatched);

    // Connection switch while update_scope is in flight discards late response.
    let next_gen = outcome.state.generation;
    server.hold_mutation.store(true, Ordering::Relaxed);
    let writer = manager.clone();
    let in_flight = tokio::spawn(async move {
        writer
            .update_scope(
                next_gen,
                "scope-existing",
                2,
                "Late Rename",
                "Late summary",
                None,
                None,
                None,
            )
            .await
    });
    tokio::time::timeout(
        std::time::Duration::from_secs(3),
        server.mutation_started.notified(),
    )
    .await
    .unwrap();
    manager.check(&b, true).await.unwrap();
    server.mutation_release.notify_one();
    let late_error = tokio::time::timeout(std::time::Duration::from_secs(2), in_flight)
        .await
        .unwrap()
        .unwrap()
        .err()
        .unwrap();
    assert_eq!(late_error.code, SafeError::StaleContext);
    assert!(late_error.dispatched);
    assert_eq!(manager.state().unwrap().active.unwrap().connection_id, b);
}

#[tokio::test]
async fn scope_mutations_reject_connections_without_qualified_operations() {
    let server = mutation_fixture().await;
    let dir = tempfile::tempdir().unwrap();
    let mut profile = common::compatibility_profile();
    profile
        .operations
        .retain(|op| op != "create_scope" && op != "update_scope");
    let manager = ConnectionManager::with_compatibility(
        ProfileRepository::open(dir.path().join("profiles.json"), Arc::new(NativeVault)).unwrap(),
        vec![profile],
    );
    let id = add(&manager, "Legacy", &server.endpoint);
    let generation = manager.check(&id, true).await.unwrap().generation;

    let create_err = manager
        .create_scope(generation, "Blocked", "Summary", "idem-1", None, None)
        .await
        .err()
        .unwrap();
    assert_eq!(create_err.code, SafeError::CompatibilityUnverified);
    assert!(!create_err.dispatched);

    let update_err = manager
        .update_scope(
            generation,
            "scope-existing",
            1,
            "Blocked",
            "Summary",
            None,
            None,
            None,
        )
        .await
        .err()
        .unwrap();
    assert_eq!(update_err.code, SafeError::CompatibilityUnverified);
    assert!(!update_err.dispatched);
}

#[tokio::test]
async fn identity_denial_after_success_is_not_a_rejected_scope_write() {
    for create in [true, false] {
        let server = mutation_fixture().await;
        let dir = tempfile::tempdir().unwrap();
        let manager = manager(&dir);
        let id = add(&manager, "A", &server.endpoint);
        let generation = manager.check(&id, true).await.unwrap().generation;
        server.deny_after_write.store(true, Ordering::Relaxed);
        let result = if create {
            manager
                .create_scope(generation, "New", "Summary", "idem", None, None)
                .await
        } else {
            server.mutation_status.store(200, Ordering::Relaxed);
            manager
                .update_scope(
                    generation,
                    "scope-existing",
                    1,
                    "New",
                    "Summary",
                    None,
                    None,
                    None,
                )
                .await
        };
        let error = result.err().unwrap();
        assert!(error.dispatched);
        assert_eq!(error.code, SafeError::StaleContext);
        assert_eq!(server.captured_bodies.lock().unwrap().len(), 1);
        let state = manager.state().unwrap();
        assert!(state.active.is_none());
        assert!(state.generation > generation);
    }
}
