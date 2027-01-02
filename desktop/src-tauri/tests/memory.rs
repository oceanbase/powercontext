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
    connections::{
        profiles::ProfileRepository,
        session::{ConnectionManager, WriteStatus},
    },
    credentials::NativeVault,
    error::SafeError,
    session_observations::{
        ObservationOutcome, ObservationUnit, ObservedOperation, SessionObservation, SessionSummary,
    },
};
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicU16, AtomicUsize, Ordering},
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    sync::Notify,
};
struct Fixture {
    manager: Arc<ConnectionManager>,
    a: String,
    b: String,
    started: Arc<Notify>,
    release: Arc<Notify>,
    requests: Arc<Mutex<Vec<serde_json::Value>>>,
    fail: Arc<AtomicU16>,
    http_requests: Arc<AtomicUsize>,
    task: tokio::task::JoinHandle<()>,
    _dir: tempfile::TempDir,
}
impl Drop for Fixture {
    fn drop(&mut self) {
        self.task.abort();
        self.release.notify_waiters();
    }
}
async fn setup() -> Fixture {
    setup_response(serde_json::json!({"changed":false,"records":[]})).await
}
async fn setup_response(response: serde_json::Value) -> Fixture {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let started = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    let fail = Arc::new(AtomicU16::new(200));
    let requests = Arc::new(Mutex::new(vec![]));
    let http_requests = Arc::new(AtomicUsize::new(0));
    let received = http_requests.clone();
    let (start, finish, bodies, failure) = (
        started.clone(),
        release.clone(),
        requests.clone(),
        fail.clone(),
    );
    let task = tokio::spawn(async move {
        loop {
            let (mut socket, _) = listener.accept().await.unwrap();
            let received = received.clone();
            let (start, finish, bodies, failure) = (
                start.clone(),
                finish.clone(),
                bodies.clone(),
                failure.clone(),
            );
            let response = response.clone();
            tokio::spawn(async move {
                let mut bytes = vec![];
                let end = loop {
                    let mut chunk = [0; 4096];
                    let n = socket.read(&mut chunk).await.unwrap();
                    if n == 0 {
                        return;
                    }
                    bytes.extend_from_slice(&chunk[..n]);
                    if let Some(end) = bytes.windows(4).position(|p| p == b"\r\n\r\n") {
                        let headers = String::from_utf8_lossy(&bytes[..end]);
                        let length: usize = headers
                            .lines()
                            .find_map(|l| {
                                l.to_lowercase()
                                    .strip_prefix("content-length: ")
                                    .map(str::to_owned)
                            })
                            .map(|v| v.parse().unwrap())
                            .unwrap_or(0);
                        if bytes.len() >= end + 4 + length {
                            break end;
                        }
                    }
                };
                let path = String::from_utf8_lossy(&bytes[..end])
                    .split_whitespace()
                    .nth(1)
                    .unwrap()
                    .to_owned();
                received.fetch_add(1, Ordering::Relaxed);
                let (status, value) = match path.as_str() {
                    "/v1/server-info" => (200, common::discovery_document("fixture")),
                    "/v1/connection/identity" => (
                        200,
                        serde_json::json!({"server_id":"fixture", "authentication":"disabled", "access_mode":"disabled", "principal":null}),
                    ),
                    "/v1/access/me" => (
                        503,
                        serde_json::json!({"error":{"code":"runtime_not_ready"}}),
                    ),
                    "/health/ready" => (
                        200,
                        serde_json::json!({"status":"ready","checks":{"access_mode":"disabled"}}),
                    ),
                    "/v1/capabilities" => (403, serde_json::json!({})),
                    "/v1/memory/remember" => {
                        bodies
                            .lock()
                            .unwrap()
                            .push(serde_json::from_slice(&bytes[end + 4..]).unwrap());
                        start.notify_one();
                        finish.notified().await;
                        let status = failure.load(Ordering::Relaxed);
                        if status == 0 {
                            // The fixture accepted the write but the response connection is lost.
                            return;
                        }
                        if status != 200 {
                            (status, serde_json::json!({"detail":"must not leak"}))
                        } else {
                            (200, response)
                        }
                    }
                    path if path.starts_with("/v1/scopes/") => (
                        200,
                        serde_json::json!({"scope_id":path.rsplit('/').next().unwrap(),"title":"Synthetic scope","summary":"","context_references":[],"external_references":[],"version":1}),
                    ),
                    _ => (200, serde_json::json!({"status":"ok"})),
                };
                let body = value.to_string();
                let response = format!(
                    "HTTP/1.1 {status} Result\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = socket.write_all(response.as_bytes()).await;
            });
        }
    });
    let dir = tempfile::tempdir().unwrap();
    let manager = Arc::new(common::connection_manager(
        ProfileRepository::open(dir.path().join("profiles.json"), Arc::new(NativeVault)).unwrap(),
    ));
    let mut ids = vec![];
    for name in ["A", "B"] {
        let state = manager.save_profile(serde_json::from_value(serde_json::json!({"id":null,"revision":null,"name":name,"endpoint":endpoint,"authentication":"unauthenticated_loopback","caPem":null,"keepCredential":false,"credential":null})).unwrap()).unwrap();
        ids.push(
            state
                .profiles
                .iter()
                .find(|p| p.name == name)
                .unwrap()
                .id
                .clone(),
        );
    }
    let generation = manager.check(&ids[0], true).await.unwrap().generation;
    manager.select_scope(generation, "scope-a").await.unwrap();
    Fixture {
        manager,
        a: ids[0].clone(),
        b: ids[1].clone(),
        started,
        release,
        requests,
        fail,
        http_requests,
        task,
        _dir: dir,
    }
}
#[tokio::test]
async fn dispatched_write_keeps_its_original_target_and_rejects_duplicate_clicks() {
    let fixture = setup().await;
    let generation = fixture.manager.state().unwrap().generation;
    let manager = fixture.manager.clone();
    let write =
        tokio::spawn(async move { manager.remember(generation, "中文 synthetic note").await });
    tokio::time::timeout(
        std::time::Duration::from_secs(3),
        fixture.started.notified(),
    )
    .await
    .unwrap();
    assert_eq!(
        fixture
            .manager
            .remember(generation, "duplicate")
            .await
            .err()
            .unwrap()
            .code,
        SafeError::Busy
    );
    fixture.manager.check(&fixture.b, true).await.unwrap();
    fixture.release.notify_one();
    let outcome = write.await.unwrap().unwrap();
    assert_eq!(outcome.record.status, WriteStatus::Succeeded);
    assert_eq!(outcome.record.context.connection_id, fixture.a);
    assert_eq!(outcome.record.context.scope_id, "scope-a");
    assert!(outcome.result.is_none());
    assert!(outcome.record.references.is_empty());
    let requests = fixture.requests.lock().unwrap();
    assert_eq!(
        requests.as_slice(),
        &[serde_json::json!({"scope_id":"scope-a","kind":"note","text":"中文 synthetic note"})]
    );
}
#[tokio::test]
async fn dispatched_server_failure_is_unknown_and_is_never_replayed() {
    let fixture = setup().await;
    fixture.manager.observations().reset().unwrap();
    fixture.fail.store(500, Ordering::Relaxed);
    fixture.release.notify_one();
    let outcome = fixture
        .manager
        .remember(fixture.manager.state().unwrap().generation, "test note")
        .await
        .unwrap();
    assert_eq!(outcome.record.status, WriteStatus::Unknown);
    assert!(outcome.result.is_none());
    assert_eq!(fixture.requests.lock().unwrap().len(), 1);
    let stored = fixture.manager.state().unwrap().last_write.unwrap();
    assert_eq!(stored.status, WriteStatus::Unknown);
    let summary = fixture.manager.observations().summary().unwrap();
    assert_eq!(
        memory_observation(&summary, ObservationUnit::HttpRequest).outcome,
        ObservationOutcome::Failure
    );
    assert_eq!(
        memory_observation(&summary, ObservationUnit::UserOperation).outcome,
        ObservationOutcome::Unknown
    );
    assert_eq!(
        summary
            .recent
            .iter()
            .filter(|r| r.unit == ObservationUnit::UserOperation)
            .count(),
        1
    );
    assert!(
        summary
            .recent
            .iter()
            .any(|r| r.operation == ObservedOperation::GetConnectionIdentity
                && r.unit == ObservationUnit::HttpRequest)
    );
    let text = fixture.manager.observations().diagnostic_text().unwrap();
    for private in [
        "test note",
        "scope-a",
        &fixture.a,
        "127.0.0.1",
        "must not leak",
    ] {
        assert!(!text.contains(private), "{private}");
    }
    assert!(
        !serde_json::to_string(&stored)
            .unwrap()
            .contains("test note")
    );
}
#[tokio::test]
async fn success_without_records_does_not_invent_a_reference() {
    let fixture = setup().await;
    fixture.manager.observations().reset().unwrap();
    fixture.release.notify_one();
    let result = fixture
        .manager
        .remember(fixture.manager.state().unwrap().generation, "test note")
        .await
        .unwrap();
    assert_eq!(result.record.status, WriteStatus::Succeeded);
    assert!(result.record.references.is_empty());
    assert!(result.result.unwrap().records.is_empty());
}

#[tokio::test]
async fn atomic_write_retains_every_exact_reference_after_context_changes() {
    let response = serde_json::json!({"changed":true,"records":[
        {"artifact":{"family":"atomic-memory","artifact_id":"atomic-a","revision":3},"kind":"note","text":"first","state":"active","state_version":1,"merged_into_id":null},
        {"artifact":{"family":"atomic-memory","artifact_id":"atomic-b","revision":5},"kind":"note","text":"second","state":"forgotten","state_version":2,"merged_into_id":null}
    ]});
    for change_context in [false, true] {
        let fixture = setup_response(response.clone()).await;
        let generation = fixture.manager.state().unwrap().generation;
        let manager = fixture.manager.clone();
        let write =
            tokio::spawn(async move { manager.remember(generation, "synthetic note").await });
        tokio::time::timeout(
            std::time::Duration::from_secs(3),
            fixture.started.notified(),
        )
        .await
        .unwrap();
        if change_context {
            fixture.manager.check(&fixture.b, true).await.unwrap();
        }
        fixture.release.notify_one();
        let outcome = write.await.unwrap().unwrap();
        assert_eq!(outcome.record.status, WriteStatus::Succeeded);
        let summary = fixture.manager.observations().summary().unwrap();
        assert_eq!(
            memory_observation(&summary, ObservationUnit::UserOperation).outcome,
            ObservationOutcome::Success
        );
        assert_eq!(outcome.record.context.connection_id, fixture.a);
        if change_context {
            assert!(outcome.result.is_none());
        } else {
            assert_eq!(
                serde_json::to_value(outcome.result.unwrap()).unwrap(),
                response
            );
        }
        assert_eq!(outcome.record.references.len(), 2);
        for (reference, expected) in outcome
            .record
            .references
            .iter()
            .zip([("atomic-a", 3), ("atomic-b", 5)])
        {
            assert_eq!(reference.family, "atomic-memory");
            assert_eq!(reference.artifact_id, expected.0);
            assert_eq!(reference.revision, expected.1);
        }
        assert_eq!(
            fixture
                .manager
                .state()
                .unwrap()
                .last_write
                .unwrap()
                .references,
            outcome.record.references
        );
    }
}

#[tokio::test]
async fn dropping_a_dispatched_write_preserves_unknown_metadata_without_body() {
    let fixture = setup().await;
    fixture.manager.observations().reset().unwrap();
    let generation = fixture.manager.state().unwrap().generation;
    let manager = fixture.manager.clone();
    let write =
        tokio::spawn(async move { manager.remember(generation, "private synthetic body").await });
    tokio::time::timeout(
        std::time::Duration::from_secs(3),
        fixture.started.notified(),
    )
    .await
    .unwrap();
    write.abort();
    assert!(write.await.err().unwrap().is_cancelled());
    let record = fixture.manager.state().unwrap().last_write.unwrap();
    assert_eq!(record.status, WriteStatus::Unknown);
    let summary = fixture.manager.observations().summary().unwrap();
    assert_eq!(
        memory_observation(&summary, ObservationUnit::HttpRequest).outcome,
        ObservationOutcome::Cancelled
    );
    assert_eq!(
        memory_observation(&summary, ObservationUnit::UserOperation).outcome,
        ObservationOutcome::Unknown
    );
    assert!(
        !serde_json::to_string(&record)
            .unwrap()
            .contains("private synthetic body")
    );
    fixture.release.notify_one();
}
#[tokio::test]
async fn absent_scope_never_uses_the_server_default_for_writing() {
    let fixture = setup().await;
    let generation = fixture
        .manager
        .check(&fixture.a, true)
        .await
        .unwrap()
        .generation;
    assert_eq!(
        fixture
            .manager
            .remember(generation, "no scope")
            .await
            .err()
            .unwrap()
            .code,
        SafeError::ScopeRequired
    );
    assert!(fixture.requests.lock().unwrap().is_empty());
}

#[tokio::test]
async fn explicit_write_rejections_are_failures_without_replay() {
    for (status, code) in [(409, SafeError::Conflict), (422, SafeError::InvalidInput)] {
        let fixture = setup().await;
        fixture.manager.observations().reset().unwrap();
        fixture.fail.store(status, Ordering::Relaxed);
        fixture.release.notify_one();
        let result = fixture
            .manager
            .remember(
                fixture.manager.state().unwrap().generation,
                "synthetic rejected",
            )
            .await
            .unwrap();
        assert_eq!(result.record.status, WriteStatus::Failed);
        let summary = fixture.manager.observations().summary().unwrap();
        assert_eq!(
            memory_observation(&summary, ObservationUnit::UserOperation).outcome,
            ObservationOutcome::Failure
        );
        assert_eq!(result.record.error.unwrap().code, code);
        assert!(result.result.is_none());
        assert_eq!(fixture.requests.lock().unwrap().len(), 1);
    }
}

#[tokio::test]
async fn accepted_write_with_lost_response_remains_unknown_without_replay() {
    let fixture = setup().await;
    fixture.fail.store(0, Ordering::Relaxed);
    fixture.release.notify_one();
    let result = fixture
        .manager
        .remember(
            fixture.manager.state().unwrap().generation,
            "synthetic accepted",
        )
        .await
        .unwrap();
    assert_eq!(result.record.status, WriteStatus::Unknown);
    assert!(result.result.is_none());
    let accepted = fixture.requests.lock().unwrap();
    assert_eq!(accepted.len(), 1);
    assert_eq!(accepted[0]["text"], "synthetic accepted");
}

fn memory_observation(summary: &SessionSummary, unit: ObservationUnit) -> &SessionObservation {
    let mut records = summary.recent.iter().filter(|record| {
        record.unit == unit && record.operation == ObservedOperation::RememberMemory
    });
    let record = records.next().expect("observed memory operation");
    assert!(records.next().is_none());
    record
}

#[tokio::test]
async fn reset_excludes_in_flight_observations_without_cancelling_the_write() {
    let fixture = setup().await;
    let generation = fixture.manager.state().unwrap().generation;
    let manager = fixture.manager.clone();
    let write =
        tokio::spawn(async move { manager.remember(generation, "private in-flight note").await });
    tokio::time::timeout(
        std::time::Duration::from_secs(3),
        fixture.started.notified(),
    )
    .await
    .unwrap();
    let before_reset_requests = fixture.http_requests.load(Ordering::Relaxed);
    fixture.manager.observations().reset().unwrap();
    fixture.release.notify_one();
    let outcome = write.await.unwrap().unwrap();
    assert_eq!(outcome.record.status, WriteStatus::Succeeded);
    let summary = fixture.manager.observations().summary().unwrap();
    // New post-write identity requests belong to the new window; the dispatched
    // write and its original user operation must not repopulate it.
    assert!(
        summary
            .recent
            .iter()
            .all(|record| record.operation != ObservedOperation::RememberMemory)
    );
    assert!(
        summary
            .operations
            .iter()
            .all(|record| record.operation != ObservedOperation::RememberMemory)
    );
    assert_eq!(
        summary
            .recent
            .iter()
            .filter(|record| record.unit == ObservationUnit::HttpRequest)
            .count(),
        fixture.http_requests.load(Ordering::Relaxed) - before_reset_requests
    );
    assert_eq!(summary.evicted, 0);
    // Both the HTTP request and its user operation completed outside their reset window.
    assert_eq!(summary.dropped_since_start, 2);
    let preview: serde_json::Value =
        serde_json::from_str(&fixture.manager.observations().diagnostic_text().unwrap()).unwrap();
    assert_eq!(preview["droppedSinceStart"], 2);
    fixture.manager.observations().reset().unwrap();
    assert_eq!(
        fixture
            .manager
            .observations()
            .summary()
            .unwrap()
            .dropped_since_start,
        2
    );
    assert_eq!(fixture.requests.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn successful_http_with_an_invalid_write_receipt_keeps_the_user_outcome_unknown() {
    let fixture = setup_response(serde_json::json!({"changed":true,"records":[{
        "artifact":{"family":"atomic-memory","artifact_id":"private-artifact","revision":0},
        "kind":"note","text":"private returned text","state":"active","state_version":0,"merged_into_id":null
    }]})).await;
    fixture.manager.observations().reset().unwrap();
    fixture.release.notify_one();
    let outcome = fixture
        .manager
        .remember(fixture.manager.state().unwrap().generation, "private input")
        .await
        .unwrap();
    assert_eq!(outcome.record.status, WriteStatus::Unknown);
    let summary = fixture.manager.observations().summary().unwrap();
    assert_eq!(
        memory_observation(&summary, ObservationUnit::HttpRequest).outcome,
        ObservationOutcome::Success
    );
    assert_eq!(
        memory_observation(&summary, ObservationUnit::UserOperation).outcome,
        ObservationOutcome::Unknown
    );
    assert!(
        !fixture
            .manager
            .observations()
            .diagnostic_text()
            .unwrap()
            .contains("private")
    );
}

#[tokio::test]
async fn request_and_action_latency_use_milliseconds_with_distinct_sample_counts() {
    let fixture = setup().await;
    fixture.manager.observations().reset().unwrap();
    let before_requests = fixture.http_requests.load(Ordering::Relaxed);
    let generation = fixture.manager.state().unwrap().generation;
    let manager = fixture.manager.clone();
    let started = std::time::Instant::now();
    let write =
        tokio::spawn(async move { manager.remember(generation, "synthetic timing note").await });
    tokio::time::timeout(
        std::time::Duration::from_secs(3),
        fixture.started.notified(),
    )
    .await
    .unwrap();
    tokio::time::sleep(std::time::Duration::from_millis(25)).await;
    fixture.release.notify_one();
    assert_eq!(
        write.await.unwrap().unwrap().record.status,
        WriteStatus::Succeeded
    );
    let elapsed_ms = started.elapsed().as_secs_f64() * 1000.0;
    let summary = fixture.manager.observations().summary().unwrap();
    let request = memory_observation(&summary, ObservationUnit::HttpRequest);
    let action = memory_observation(&summary, ObservationUnit::UserOperation);
    assert!(request.duration_ms >= 20.0);
    assert!(action.duration_ms >= request.duration_ms);
    assert!(action.duration_ms <= elapsed_ms);
    assert_eq!(
        summary
            .recent
            .iter()
            .filter(|r| r.unit == ObservationUnit::UserOperation)
            .count(),
        1
    );
    assert_eq!(
        summary
            .recent
            .iter()
            .filter(|r| r.unit == ObservationUnit::HttpRequest)
            .count(),
        fixture.http_requests.load(Ordering::Relaxed) - before_requests
    );
}

type ReplaceRequestLog = Arc<Mutex<Vec<(Option<String>, serde_json::Value)>>>;

struct AtomicMutationFixture {
    manager: Arc<ConnectionManager>,
    a: String,
    b: String,
    started: Arc<Notify>,
    release: Arc<Notify>,
    hold_mutations: Arc<std::sync::atomic::AtomicBool>,
    replace_status: Arc<AtomicU16>,
    forget_status: Arc<AtomicU16>,
    state_status: Arc<AtomicU16>,
    replace_requests: ReplaceRequestLog,
    forget_requests: Arc<Mutex<Vec<serde_json::Value>>>,
    task: tokio::task::JoinHandle<()>,
    _dir: tempfile::TempDir,
}
impl Drop for AtomicMutationFixture {
    fn drop(&mut self) {
        self.task.abort();
        self.release.notify_waiters();
    }
}

async fn setup_atomic_mutation() -> AtomicMutationFixture {
    use std::sync::atomic::AtomicBool;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let started = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    let hold_mutations = Arc::new(AtomicBool::new(false));
    let replace_status = Arc::new(AtomicU16::new(200));
    let forget_status = Arc::new(AtomicU16::new(200));
    let state_status = Arc::new(AtomicU16::new(200));
    let replace_requests = Arc::new(Mutex::new(vec![]));
    let forget_requests = Arc::new(Mutex::new(vec![]));
    let (start, finish, hold, rep_status, fgt_status, st_status, rep_reqs, fgt_reqs) = (
        started.clone(),
        release.clone(),
        hold_mutations.clone(),
        replace_status.clone(),
        forget_status.clone(),
        state_status.clone(),
        replace_requests.clone(),
        forget_requests.clone(),
    );
    let task = tokio::spawn(async move {
        loop {
            let (mut socket, _) = listener.accept().await.unwrap();
            let (start, finish, hold, rep_status, fgt_status, st_status, rep_reqs, fgt_reqs) = (
                start.clone(),
                finish.clone(),
                hold.clone(),
                rep_status.clone(),
                fgt_status.clone(),
                st_status.clone(),
                rep_reqs.clone(),
                fgt_reqs.clone(),
            );
            tokio::spawn(async move {
                let mut bytes = vec![];
                let end = loop {
                    let mut chunk = [0; 4096];
                    let n = socket.read(&mut chunk).await.unwrap();
                    if n == 0 {
                        return;
                    }
                    bytes.extend_from_slice(&chunk[..n]);
                    if let Some(end) = bytes.windows(4).position(|p| p == b"\r\n\r\n") {
                        let headers = String::from_utf8_lossy(&bytes[..end]);
                        let length: usize = headers
                            .lines()
                            .find_map(|l| {
                                l.to_lowercase()
                                    .strip_prefix("content-length: ")
                                    .map(str::to_owned)
                            })
                            .map(|v| v.parse().unwrap())
                            .unwrap_or(0);
                        if bytes.len() >= end + 4 + length {
                            break end;
                        }
                    }
                };
                let head = String::from_utf8_lossy(&bytes[..end]).into_owned();
                let mut parts = head.split_whitespace();
                let method = parts.next().unwrap_or("");
                let path = parts.next().unwrap_or("");
                let if_match = head.lines().find_map(|line| {
                    let (name, value) = line.split_once(':')?;
                    name.eq_ignore_ascii_case("if-match")
                        .then(|| value.trim().to_owned())
                });
                let (status, value) = match (method, path) {
                    ("GET", "/v1/server-info") => (200, common::discovery_document("fixture")),
                    ("GET", "/v1/connection/identity") => (
                        200,
                        serde_json::json!({"server_id":"fixture","authentication":"disabled","access_mode":"disabled","principal":null}),
                    ),
                    ("GET", "/v1/access/me") => (
                        503,
                        serde_json::json!({"error":{"code":"runtime_not_ready"}}),
                    ),
                    ("GET", "/v1/capabilities") => (403, serde_json::json!({})),
                    ("GET", "/v1/scopes/scope-a/artifacts/atomic-memory/mem-1/state") => {
                        let code = st_status.load(Ordering::Relaxed);
                        if code != 200 {
                            (code, serde_json::json!({"detail":"private"}))
                        } else {
                            (
                                200,
                                serde_json::json!({
                                    "artifact": {"family":"atomic-memory","artifact_id":"mem-1","revision":2},
                                    "state": "active",
                                    "state_version": 3,
                                    "merged_into_id": null
                                }),
                            )
                        }
                    }
                    ("PUT", "/v1/scopes/scope-a/artifacts/atomic-memory/mem-1") => {
                        let payload: serde_json::Value =
                            serde_json::from_slice(&bytes[end + 4..]).unwrap();
                        let next_text = payload["content"]["text"]
                            .as_str()
                            .unwrap_or("updated")
                            .to_owned();
                        rep_reqs.lock().unwrap().push((if_match, payload));
                        if hold.load(Ordering::Relaxed) {
                            start.notify_one();
                            finish.notified().await;
                        }
                        let code = rep_status.load(Ordering::Relaxed);
                        if code == 0 {
                            return;
                        }
                        if code != 200 {
                            (code, serde_json::json!({"detail":"private"}))
                        } else {
                            (
                                200,
                                serde_json::json!({
                                    "scope_id": "scope-a",
                                    "family": "atomic-memory",
                                    "artifact_id": "mem-1",
                                    "revision": 3,
                                    "content": {
                                        "schema": "powercontext.atomic-memory.v1",
                                        "kind": "note",
                                        "text": next_text
                                    },
                                    "sources": [],
                                    "artifacts": [],
                                    "content_digest": format!("sha256:{}", "b".repeat(64))
                                }),
                            )
                        }
                    }
                    ("POST", "/v1/atomic-memory/lifecycle") => {
                        let payload: serde_json::Value =
                            serde_json::from_slice(&bytes[end + 4..]).unwrap();
                        fgt_reqs.lock().unwrap().push(payload);
                        if hold.load(Ordering::Relaxed) {
                            start.notify_one();
                            finish.notified().await;
                        }
                        let code = fgt_status.load(Ordering::Relaxed);
                        if code == 0 {
                            return;
                        }
                        if code != 200 {
                            (code, serde_json::json!({"detail":"private"}))
                        } else {
                            (
                                200,
                                serde_json::json!({
                                    "changed": true,
                                    "records": [{
                                        "artifact": {"family":"atomic-memory","artifact_id":"mem-1","revision":2},
                                        "kind": "note",
                                        "text": "original",
                                        "state": "forgotten",
                                        "state_version": 4,
                                        "merged_into_id": null
                                    }]
                                }),
                            )
                        }
                    }
                    ("GET", path) if path.starts_with("/v1/scopes/") => (
                        200,
                        serde_json::json!({"scope_id":path.rsplit('/').next().unwrap(),"title":"Synthetic scope","summary":"","context_references":[],"external_references":[],"version":1}),
                    ),
                    _ => (200, serde_json::json!({"status":"ok"})),
                };
                let body = value.to_string();
                let response = format!(
                    "HTTP/1.1 {status} Result\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = socket.write_all(response.as_bytes()).await;
            });
        }
    });
    let dir = tempfile::tempdir().unwrap();
    let manager = Arc::new(common::connection_manager(
        ProfileRepository::open(dir.path().join("profiles.json"), Arc::new(NativeVault)).unwrap(),
    ));
    let mut ids = vec![];
    for name in ["A", "B"] {
        let state = manager
            .save_profile(
                serde_json::from_value(serde_json::json!({
                    "id": null,
                    "revision": null,
                    "name": name,
                    "endpoint": endpoint,
                    "authentication": "unauthenticated_loopback",
                    "caPem": null,
                    "keepCredential": false,
                    "credential": null
                }))
                .unwrap(),
            )
            .unwrap();
        ids.push(
            state
                .profiles
                .iter()
                .find(|p| p.name == name)
                .unwrap()
                .id
                .clone(),
        );
    }
    let generation = manager.check(&ids[0], true).await.unwrap().generation;
    manager.select_scope(generation, "scope-a").await.unwrap();
    AtomicMutationFixture {
        manager,
        a: ids[0].clone(),
        b: ids[1].clone(),
        started,
        release,
        hold_mutations,
        replace_status,
        forget_status,
        state_status,
        replace_requests,
        forget_requests,
        task,
        _dir: dir,
    }
}

#[tokio::test]
async fn replace_atomic_memory_enforces_if_match_conflict_permission_unknown_and_stale_generation()
{
    use powercontext_desktop::transport::wire::ArtifactReference;
    let fixture = setup_atomic_mutation().await;
    let generation = fixture.manager.state().unwrap().generation;
    let artifact = ArtifactReference {
        family: "atomic-memory".into(),
        artifact_id: "mem-1".into(),
        revision: 2,
    };

    // Stale generation is rejected before any HTTP request is dispatched.
    assert_eq!(
        fixture
            .manager
            .replace_atomic_memory(generation - 1, &artifact, "note", "updated body", None)
            .await
            .err()
            .unwrap()
            .code,
        SafeError::StaleContext
    );
    assert!(fixture.replace_requests.lock().unwrap().is_empty());

    // 412 and 409 conflict rejections are deterministic failures with SafeError::Conflict.
    for (status, expected) in [
        (412, SafeError::Conflict),
        (409, SafeError::Conflict),
        (403, SafeError::Forbidden),
    ] {
        fixture.replace_status.store(status, Ordering::Relaxed);
        let outcome = fixture
            .manager
            .replace_atomic_memory(generation, &artifact, "note", "updated body", None)
            .await
            .unwrap();
        assert_eq!(outcome.record.status, WriteStatus::Failed);
        assert_eq!(outcome.record.error.unwrap().code, expected);
        assert!(outcome.result.is_none());
    }

    // 500 after dispatch is unknown and never replayed.
    fixture.replace_status.store(500, Ordering::Relaxed);
    let before = fixture.replace_requests.lock().unwrap().len();
    let unknown = fixture
        .manager
        .replace_atomic_memory(generation, &artifact, "note", "private updated body", None)
        .await
        .unwrap();
    assert_eq!(unknown.record.status, WriteStatus::Unknown);
    assert!(unknown.result.is_none());
    assert_eq!(fixture.replace_requests.lock().unwrap().len(), before + 1);
    assert!(
        !serde_json::to_string(&unknown.record)
            .unwrap()
            .contains("private updated body")
    );

    // Success sends If-Match "revision:2" and returns revision 3.
    fixture.replace_status.store(200, Ordering::Relaxed);
    fixture.manager.observations().reset().unwrap();
    let succeeded = fixture
        .manager
        .replace_atomic_memory(generation, &artifact, "note", "clean revision 3", None)
        .await
        .unwrap();
    assert_eq!(succeeded.record.status, WriteStatus::Succeeded);
    assert_eq!(succeeded.record.references.len(), 1);
    assert_eq!(succeeded.record.references[0].revision, 3);
    let detail = succeeded.result.unwrap();
    assert_eq!(detail.artifact.revision, 3);
    assert_eq!(detail.text, "clean revision 3");
    let (if_match, body) = fixture
        .replace_requests
        .lock()
        .unwrap()
        .last()
        .unwrap()
        .clone();
    assert_eq!(if_match.as_deref(), Some("\"revision:2\""));
    assert_eq!(body["content"]["text"], "clean revision 3");
    let summary = fixture.manager.observations().summary().unwrap();
    assert!(summary.recent.iter().any(|record| {
        record.unit == ObservationUnit::UserOperation
            && record.operation == ObservedOperation::ReplaceArtifact
            && record.outcome == ObservationOutcome::Success
    }));

    // Switching connections while a replace is in flight preserves target metadata but scrubs body.
    fixture.hold_mutations.store(true, Ordering::Relaxed);
    let manager = fixture.manager.clone();
    let artifact_clone = artifact.clone();
    let in_flight = tokio::spawn(async move {
        manager
            .replace_atomic_memory(
                generation,
                &artifact_clone,
                "note",
                "late private body",
                None,
            )
            .await
    });
    tokio::time::timeout(
        std::time::Duration::from_secs(3),
        fixture.started.notified(),
    )
    .await
    .unwrap();
    fixture.manager.check(&fixture.b, true).await.unwrap();
    fixture.release.notify_one();
    let late = in_flight.await.unwrap().unwrap();
    assert_eq!(late.record.status, WriteStatus::Succeeded);
    assert_eq!(late.record.context.connection_id, fixture.a);
    assert!(late.result.is_none());
}

#[tokio::test]
async fn atomic_memory_state_and_forget_enforce_state_version_conflict_permission_and_stale_generation()
 {
    use powercontext_desktop::transport::wire::{ArtifactReference, AtomicMemoryState};
    let fixture = setup_atomic_mutation().await;
    let generation = fixture.manager.state().unwrap().generation;

    // Stale generation is rejected on state read and forget before dispatch.
    assert_eq!(
        fixture
            .manager
            .atomic_memory_state(generation - 1, "mem-1")
            .await
            .err()
            .unwrap()
            .code,
        SafeError::StaleContext
    );
    let state = fixture
        .manager
        .atomic_memory_state(generation, "mem-1")
        .await
        .unwrap();
    assert_eq!(state.state, AtomicMemoryState::Active);
    assert_eq!(state.state_version, 3);
    assert_eq!(state.artifact.revision, 2);

    assert_eq!(
        fixture
            .manager
            .forget_atomic_memory(generation - 1, &state.artifact, state.state_version)
            .await
            .err()
            .unwrap()
            .code,
        SafeError::StaleContext
    );
    assert!(fixture.forget_requests.lock().unwrap().is_empty());

    // 409 conflict and 403 forbidden produce deterministic Failed outcomes.
    for (status, expected) in [(409, SafeError::Conflict), (403, SafeError::Forbidden)] {
        fixture.forget_status.store(status, Ordering::Relaxed);
        let outcome = fixture
            .manager
            .forget_atomic_memory(generation, &state.artifact, state.state_version)
            .await
            .unwrap();
        assert_eq!(outcome.record.status, WriteStatus::Failed);
        assert_eq!(outcome.record.error.unwrap().code, expected);
        assert!(outcome.result.is_none());
    }

    // State read 403 propagates Forbidden.
    fixture.state_status.store(403, Ordering::Relaxed);
    assert_eq!(
        fixture
            .manager
            .atomic_memory_state(generation, "mem-1")
            .await
            .err()
            .unwrap()
            .code,
        SafeError::Forbidden
    );

    // 500 after dispatch leaves outcome Unknown without replay.
    fixture.forget_status.store(500, Ordering::Relaxed);
    let before = fixture.forget_requests.lock().unwrap().len();
    let unknown = fixture
        .manager
        .forget_atomic_memory(generation, &state.artifact, state.state_version)
        .await
        .unwrap();
    assert_eq!(unknown.record.status, WriteStatus::Unknown);
    assert!(unknown.result.is_none());
    assert_eq!(fixture.forget_requests.lock().unwrap().len(), before + 1);

    // Successful forget sends exact revision + state_version and records observation.
    fixture.forget_status.store(200, Ordering::Relaxed);
    fixture.manager.observations().reset().unwrap();
    let artifact = ArtifactReference {
        family: "atomic-memory".into(),
        artifact_id: "mem-1".into(),
        revision: 2,
    };
    let succeeded = fixture
        .manager
        .forget_atomic_memory(generation, &artifact, 3)
        .await
        .unwrap();
    assert_eq!(succeeded.record.status, WriteStatus::Succeeded);
    assert_eq!(
        succeeded.result.unwrap().records[0].state,
        AtomicMemoryState::Forgotten
    );
    let last_body = fixture
        .forget_requests
        .lock()
        .unwrap()
        .last()
        .unwrap()
        .clone();
    assert_eq!(
        last_body,
        serde_json::json!({
            "scope_id": "scope-a",
            "target": {
                "artifact": {"family":"atomic-memory","artifact_id":"mem-1","revision":2},
                "state_version": 3
            },
            "state": "forgotten"
        })
    );
    let summary = fixture.manager.observations().summary().unwrap();
    assert!(summary.recent.iter().any(|record| {
        record.unit == ObservationUnit::UserOperation
            && record.operation == ObservedOperation::ChangeAtomicMemoryLifecycle
            && record.outcome == ObservationOutcome::Success
    }));
}

#[tokio::test]
async fn search_and_exact_revision_detail_retry_preserve_exact_revision_and_propagate_not_found() {
    use powercontext_desktop::transport::wire::ArtifactReference;

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let search_status = Arc::new(AtomicU16::new(503));
    let rev3_status = Arc::new(AtomicU16::new(503));
    let rev3_override_revision = Arc::new(std::sync::atomic::AtomicI64::new(3));
    let requested_paths = Arc::new(Mutex::new(Vec::<String>::new()));

    let (s_status, r_status, r_rev, paths) = (
        search_status.clone(),
        rev3_status.clone(),
        rev3_override_revision.clone(),
        requested_paths.clone(),
    );
    let task = tokio::spawn(async move {
        loop {
            let (mut socket, _) = listener.accept().await.unwrap();
            let (s_status, r_status, r_rev, paths) = (
                s_status.clone(),
                r_status.clone(),
                r_rev.clone(),
                paths.clone(),
            );
            tokio::spawn(async move {
                let mut bytes = vec![];
                let end = loop {
                    let mut chunk = [0; 4096];
                    let n = socket.read(&mut chunk).await.unwrap();
                    if n == 0 {
                        return;
                    }
                    bytes.extend_from_slice(&chunk[..n]);
                    if let Some(end) = bytes.windows(4).position(|p| p == b"\r\n\r\n") {
                        let headers = String::from_utf8_lossy(&bytes[..end]);
                        let length: usize = headers
                            .lines()
                            .find_map(|l| {
                                l.to_lowercase()
                                    .strip_prefix("content-length: ")
                                    .map(str::to_owned)
                            })
                            .map(|v| v.parse().unwrap())
                            .unwrap_or(0);
                        if bytes.len() >= end + 4 + length {
                            break end;
                        }
                    }
                };
                let head = String::from_utf8_lossy(&bytes[..end]).into_owned();
                let mut parts = head.split_whitespace();
                let method = parts.next().unwrap_or("");
                let path = parts.next().unwrap_or("").to_owned();
                paths.lock().unwrap().push(format!("{method} {path}"));
                let (status, value) = match (method, path.as_str()) {
                    ("GET", "/v1/server-info") => (200, common::discovery_document("fixture")),
                    ("GET", "/v1/connection/identity") => (
                        200,
                        serde_json::json!({"server_id":"fixture","authentication":"disabled","access_mode":"disabled","principal":null}),
                    ),
                    ("GET", "/v1/access/me") => (
                        503,
                        serde_json::json!({"error":{"code":"runtime_not_ready"}}),
                    ),
                    ("GET", "/v1/capabilities") => (403, serde_json::json!({})),
                    ("POST", "/v1/memory/search") => {
                        let code = s_status.load(Ordering::Relaxed);
                        if code != 200 {
                            (code, serde_json::json!({"error":{"code":"server"}}))
                        } else {
                            (
                                200,
                                serde_json::json!({
                                    "mode": "text",
                                    "hits": [{
                                        "memory": {
                                            "artifact": {"family":"atomic-memory","artifact_id":"mem-1","revision":3},
                                            "text": "Revision 3 hit",
                                            "kind": "note",
                                            "state": "active",
                                            "state_version": 1,
                                            "merged_into_id": null
                                        },
                                        "score": 1.0,
                                        "matched_by": ["text"]
                                    }]
                                }),
                            )
                        }
                    }
                    ("GET", "/v1/scopes/scope-a/artifacts/atomic-memory/mem-1/revisions/3") => {
                        let code = r_status.load(Ordering::Relaxed);
                        if code != 200 {
                            (code, serde_json::json!({"detail":"unavailable"}))
                        } else {
                            let returned_rev = r_rev.load(Ordering::Relaxed);
                            (
                                200,
                                serde_json::json!({
                                    "scope_id": "scope-a",
                                    "family": "atomic-memory",
                                    "artifact_id": "mem-1",
                                    "revision": returned_rev,
                                    "content": {
                                        "schema": "powercontext.atomic-memory.v1",
                                        "kind": "note",
                                        "text": format!("Exact body for revision {returned_rev}")
                                    },
                                    "sources": [],
                                    "artifacts": [],
                                    "content_digest": format!("sha256:{}", "a".repeat(64))
                                }),
                            )
                        }
                    }
                    ("GET", "/v1/scopes/scope-a/artifacts/atomic-memory/mem-1/revisions/4") => (
                        200,
                        serde_json::json!({
                            "scope_id": "scope-a",
                            "family": "atomic-memory",
                            "artifact_id": "mem-1",
                            "revision": 4,
                            "content": {
                                "schema": "powercontext.atomic-memory.v1",
                                "kind": "note",
                                "text": "Newer revision 4 body"
                            },
                            "sources": [],
                            "artifacts": [],
                            "content_digest": format!("sha256:{}", "c".repeat(64))
                        }),
                    ),
                    ("GET", p) if p.starts_with("/v1/scopes/") => (
                        200,
                        serde_json::json!({"scope_id":"scope-a","title":"Synthetic scope","summary":"","context_references":[],"external_references":[],"version":1}),
                    ),
                    _ => (404, serde_json::json!({"detail":"not found"})),
                };
                let body = value.to_string();
                let response = format!(
                    "HTTP/1.1 {status} Result\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = socket.write_all(response.as_bytes()).await;
            });
        }
    });

    let dir = tempfile::tempdir().unwrap();
    let manager = Arc::new(common::connection_manager(
        ProfileRepository::open(dir.path().join("profiles.json"), Arc::new(NativeVault)).unwrap(),
    ));
    let saved = manager
        .save_profile(
            serde_json::from_value(serde_json::json!({
                "id": null,
                "revision": null,
                "name": "Local",
                "endpoint": endpoint,
                "authentication": "unauthenticated_loopback",
                "caPem": null,
                "keepCredential": false,
                "credential": null
            }))
            .unwrap(),
        )
        .unwrap();
    let id = saved.profiles[0].id.clone();
    let generation = manager.check(&id, true).await.unwrap().generation;
    let generation = manager
        .select_scope(generation, "scope-a")
        .await
        .unwrap()
        .generation;

    // Transient search error -> retry succeeds.
    assert_eq!(
        manager
            .search_memory(generation, "policy")
            .await
            .err()
            .unwrap()
            .code,
        SafeError::Server
    );
    search_status.store(200, Ordering::Relaxed);
    let search_ok = manager.search_memory(generation, "policy").await.unwrap();
    assert_eq!(search_ok.hits.len(), 1);
    assert_eq!(search_ok.hits[0].artifact.revision, 3);

    // Transient exact-revision read failure -> retry reads exact revision 3 even while revision 4 exists.
    let rev3 = ArtifactReference {
        family: "atomic-memory".into(),
        artifact_id: "mem-1".into(),
        revision: 3,
    };
    assert_eq!(
        manager
            .atomic_memory_entry(generation, &rev3)
            .await
            .err()
            .unwrap()
            .code,
        SafeError::Server
    );
    rev3_status.store(200, Ordering::Relaxed);
    let detail = manager
        .atomic_memory_entry(generation, &rev3)
        .await
        .unwrap();
    assert_eq!(detail.artifact.revision, 3);
    assert_eq!(detail.text, "Exact body for revision 3");

    // Server returning revision 4 for a revision 3 request is rejected, never substituted.
    rev3_override_revision.store(4, Ordering::Relaxed);
    assert_eq!(
        manager
            .atomic_memory_entry(generation, &rev3)
            .await
            .err()
            .unwrap()
            .code,
        SafeError::InvalidResponse
    );
    rev3_override_revision.store(3, Ordering::Relaxed);

    // Gone exact revision (404) propagates SafeError::NotFound without querying revision 4.
    rev3_status.store(404, Ordering::Relaxed);
    assert_eq!(
        manager
            .atomic_memory_entry(generation, &rev3)
            .await
            .err()
            .unwrap()
            .code,
        SafeError::NotFound
    );

    // Access revocation (401/403) propagates Unauthorized/Forbidden cleanly.
    rev3_status.store(403, Ordering::Relaxed);
    assert_eq!(
        manager
            .atomic_memory_entry(generation, &rev3)
            .await
            .err()
            .unwrap()
            .code,
        SafeError::Forbidden
    );
    search_status.store(401, Ordering::Relaxed);
    assert_eq!(
        manager
            .search_memory(generation, "policy")
            .await
            .err()
            .unwrap()
            .code,
        SafeError::Unauthorized
    );

    let paths = requested_paths.lock().unwrap();
    assert!(
        paths.iter().all(|p| !p.contains("/revisions/4")),
        "exact revision retry must never request revision 4: {paths:?}"
    );
    task.abort();
}
