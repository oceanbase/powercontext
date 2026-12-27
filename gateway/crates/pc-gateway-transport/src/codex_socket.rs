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

// Adapted for independent Gateway routes from experimental commit b81c01f4f.

//! Codex Responses transport. Only a completed response on this exact socket
//! can replace already-admitted history. The executor remains the retry owner.

use crate::codex_delta::{self, Previous, Shape};
use crate::response::{Budget, MemoryPool};
use crate::{SendIndeterminateReason, TransportObservation, TransportProgress};
use bytes::Bytes;
use futures_util::{stream, SinkExt, StreamExt};
use pc_gateway_types::{HttpFallback, ModelProtocol, TransportFailure, TransportStage};
use reqwest::{header, Body, Client, Request, Response};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;
use tokio::sync::oneshot;
use tokio::time::Instant;
use tokio_tungstenite::{
    tungstenite::{
        error::ProtocolError,
        handshake::{client::generate_key, derive_accept_key},
        http,
        protocol::{
            frame::{
                coding::{Data, OpCode},
                Frame,
            },
            Role, WebSocketConfig,
        },
        Error as SocketError, Message,
    },
    WebSocketStream,
};

const STATE: &str = "x-codex-turn-state";
const TASK: &str = "x-codex-turn-metadata";
const MAX_IDLE: usize = 32;
const UPGRADE_WAIT: Duration = Duration::from_secs(15);
const QUIET: Duration = Duration::from_secs(30);
const IDLE: Duration = Duration::from_secs(10 * 60);
const MAX_AGE: Duration = Duration::from_secs(55 * 60);
const ROUTE_AGE: Duration = Duration::from_secs(2 * 60 * 60);
const MAX_ROUTES: usize = 512;
const FRAGMENT: usize = 64 * 1024;
type Key = [u8; 32];
type Socket = WebSocketStream<reqwest::Upgraded>;

#[derive(Clone)]
pub(crate) struct Codex {
    enabled: bool,
    pool: Arc<Mutex<Pool>>,
}

impl std::fmt::Debug for Codex {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Codex")
            .field("enabled", &self.enabled)
            .finish_non_exhaustive()
    }
}

#[derive(Default)]
struct Pool {
    idle: HashMap<Key, Idle>,
    routes: HashMap<Key, (Instant, header::HeaderValue)>,
    // The subscription adapter has a single, pinned provider endpoint.
    refused: Option<Instant>,
}

struct Idle {
    since: Instant,
    take: oneshot::Sender<oneshot::Sender<Connection>>,
}

struct Connection {
    socket: Socket,
    socket_tag: Option<u32>,
    opened: Instant,
    previous: Option<Previous>,
    // Includes I/O buffers and the bounded entry for the preceding response.
    _retained: Budget,
}

impl Connection {
    // Send one logical message. Bound the transport's masked write buffer even
    // for a large first turn. Tungstenite keeps that buffer while it is idle.
    async fn create(&mut self, frame: String) -> Result<(), SocketError> {
        if frame.len() <= FRAGMENT {
            return self.socket.send(Message::text(frame)).await;
        }
        let mut bytes = Bytes::from(frame);
        let mut opcode = Data::Text;
        while !bytes.is_empty() {
            let part = bytes.split_to(bytes.len().min(FRAGMENT));
            let frame = Frame::message(part, OpCode::Data(opcode), bytes.is_empty());
            self.socket.feed(Message::Frame(frame)).await?;
            opcode = Data::Continue;
        }
        self.socket.flush().await
    }

    // TCP keepalives can end at a local proxy. A WebSocket ping crosses the
    // tunnel, but neither a ping nor a pong counts as a model event. The
    // caller still owns the first-event, read-idle and pool expiry deadlines.
    async fn read_frame(
        &mut self,
        active: Option<&TransportProgress>,
    ) -> Result<Message, TransportFailure> {
        loop {
            match tokio::time::timeout(QUIET, self.socket.next()).await {
                Ok(Some(Ok(frame))) => return Ok(frame),
                Ok(
                    None
                    | Some(Err(
                        SocketError::ConnectionClosed
                        | SocketError::AlreadyClosed
                        | SocketError::Protocol(ProtocolError::ResetWithoutClosingHandshake),
                    )),
                ) => return Err(TransportFailure::UnexpectedEof),
                Ok(Some(Err(SocketError::Io(_)))) => return Err(TransportFailure::ReadIo),
                Ok(Some(Err(_))) => return Err(TransportFailure::ProtocolError),
                Err(_) => {
                    self.socket
                        .send(Message::Ping(Bytes::new()))
                        .await
                        .map_err(|_| TransportFailure::PingFailed)?;
                    if let Some(progress) = active {
                        progress
                            .update(|facts| facts.pings_sent = facts.pings_sent.saturating_add(1));
                    }
                }
            }
        }
    }
}

#[derive(Clone)]
pub(crate) struct Route {
    codex: Codex,
    socket_key: Key,
    turn: Option<Key>,
}

fn header_str<'a>(req: &'a Request, key: &str) -> Option<&'a str> {
    req.headers()
        .get(key)?
        .to_str()
        .ok()
        .filter(|v| !v.is_empty())
}

fn digest(fields: &[&[u8]]) -> Key {
    let mut hash = Sha256::new();
    for field in fields {
        hash.update(field.len().to_be_bytes());
        hash.update(field);
    }
    hash.finalize().into()
}

impl Codex {
    pub(crate) fn new(enabled: bool) -> Self {
        Self {
            enabled,
            pool: Arc::default(),
        }
    }
    pub(crate) fn reset(&mut self) {
        self.pool = Arc::default();
    }

    fn lock(&self) -> MutexGuard<'_, Pool> {
        self.pool.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub(crate) fn route(&self, req: &mut Request, identity: &crate::Continuation) -> Option<Route> {
        req.headers_mut().remove(STATE);
        let session = header_str(req, "session-id").unwrap_or_default();
        let thread = header_str(req, "thread-id").unwrap_or_default();
        if session.is_empty() && thread.is_empty() {
            return None;
        }
        let conversation = digest(&[
            req.url().as_str().as_bytes(),
            identity.scope_id.as_bytes(),
            identity
                .conversation_id
                .as_deref()
                .unwrap_or_default()
                .as_bytes(),
            header_str(req, "authorization")?.as_bytes(),
            header_str(req, "chatgpt-account-id")?.as_bytes(),
            session.as_bytes(),
            thread.as_bytes(),
        ]);
        let turn = header_str(req, TASK)
            .and_then(|s| serde_json::from_str::<Value>(s).ok())
            .and_then(|v| Some(digest(&[&conversation, v["turn_id"].as_str()?.as_bytes()])));
        let route = Route {
            codex: self.clone(),
            // An upgraded connection can itself be pinned by the provider.
            // Never let an explicit task inherit another one's handshake.
            socket_key: turn.unwrap_or(conversation),
            turn,
        };
        if let Some(state) = route.state() {
            req.headers_mut().insert(STATE, state);
        }
        Some(route)
    }
}

impl Route {
    fn state(&self) -> Option<header::HeaderValue> {
        let mut pool = self.codex.lock();
        let (used, state) = pool.routes.get_mut(&self.turn?)?;
        if used.elapsed() >= ROUTE_AGE {
            return None;
        }
        *used = Instant::now();
        Some(state.clone())
    }

    pub(crate) fn remember(&self, value: Option<&header::HeaderValue>) {
        let (Some(turn), Some(value)) = (self.turn, value) else {
            return;
        };
        if value.is_empty() || value.len() > 8192 || value.to_str().is_err() {
            return;
        }
        let mut pool = self.codex.lock();
        if pool.routes.len() >= MAX_ROUTES && !pool.routes.contains_key(&turn) {
            pool.routes
                .retain(|_, (used, _)| used.elapsed() < ROUTE_AGE);
            if pool.routes.len() >= MAX_ROUTES {
                if let Some(old) = pool
                    .routes
                    .iter()
                    .min_by_key(|(_, (t, _))| *t)
                    .map(|(k, _)| *k)
                {
                    pool.routes.remove(&old);
                }
            }
        }
        // Like the native client's OnceLock, the first state for a turn wins.
        if pool
            .routes
            .get(&turn)
            .is_none_or(|(used, _)| used.elapsed() >= ROUTE_AGE)
        {
            pool.routes.insert(turn, (Instant::now(), value.clone()));
        }
    }

    // While idle, service ping/close frames and drop the socket on expiry, eviction
    // or shutdown. No model request, delivery permit, or response body is retained.
    fn park(&self, mut conn: Connection) {
        let since = Instant::now();
        let expires = (conn.opened + MAX_AGE).min(since + IDLE);
        if expires <= since {
            return;
        }
        let (take, mut requested) = oneshot::channel::<oneshot::Sender<Connection>>();
        let mut pool = self.codex.lock();
        pool.idle.retain(|_, v| !v.take.is_closed());
        pool.idle.insert(self.socket_key, Idle { since, take });
        if pool.idle.len() > MAX_IDLE {
            if let Some(oldest) = pool
                .idle
                .iter()
                .min_by_key(|(_, v)| v.since)
                .map(|(k, _)| *k)
            {
                pool.idle.remove(&oldest);
            }
        }
        drop(pool);
        tokio::spawn(async move {
            // read_frame sends a ping after QUIET. A successful write to a proxy
            // does not prove the tunnel is alive. Only inbound activity restores
            // eligibility for reuse; allow one more interval for a late reply.
            let mut last_inbound = since;
            loop {
                let stale = last_inbound + QUIET;
                tokio::select! {
                    biased;
                    _ = tokio::time::sleep_until(expires.min(stale + QUIET)) => break,
                    frame = conn.read_frame(None) => match frame {
                        Ok(Message::Ping(_) | Message::Pong(_)) => last_inbound = Instant::now(),
                        Ok(Message::Text(text)) if is_trailing_control(&text) => last_inbound = Instant::now(),
                        _ => break,
                    },
                    result = &mut requested => {
                        // Dropping the lease opens a fresh socket with full input
                        // before any model frame for this request has been sent.
                        let Ok(tx) = result else { break };
                        if Instant::now() < stale {
                            let _ = tx.send(conn);
                        }
                        break;
                    }
                }
            }
        });
    }

    async fn take(&self) -> Option<Connection> {
        let idle = self.codex.lock().idle.remove(&self.socket_key)?;
        let (tx, rx) = oneshot::channel();
        idle.take.send(tx).ok()?;
        // Peer control traffic must not indefinitely starve a pending lease.
        tokio::time::timeout(Duration::from_secs(1), rx)
            .await
            .ok()?
            .ok()
    }

    /// Reuse the real HTTP client for CONNECT, TLS, target and proxy selection.
    /// No prompt bytes accompany this GET. Only a verified 101 can carry a model frame.
    async fn probe(
        client: &Client,
        req: &Request,
        progress: &TransportProgress,
    ) -> Option<(Response, String)> {
        let key = generate_key();
        let mut upgrade = client
            .get(req.url().clone())
            .header(header::UPGRADE, "websocket")
            .header(header::CONNECTION, "Upgrade")
            .header(header::SEC_WEBSOCKET_VERSION, "13")
            .header(header::SEC_WEBSOCKET_KEY, &key)
            .header("openai-beta", "responses_websockets=2026-02-06");
        for name in [
            "authorization",
            "chatgpt-account-id",
            "session-id",
            "thread-id",
            TASK,
            STATE,
        ] {
            if let Some(value) = req.headers().get(name) {
                upgrade = upgrade.header(name, value);
            }
        }
        progress.update(|facts| facts.upgrade_attempts += 1);
        let response = tokio::time::timeout(UPGRADE_WAIT, upgrade.send())
            .await
            .ok()?
            .ok()?;
        Some((response, key))
    }

    async fn open(
        &self,
        client: &Client,
        req: &Request,
        progress: &TransportProgress,
        pool: Option<Arc<dyn MemoryPool>>,
    ) -> Result<Connection, HttpFallback> {
        // If the body-free GET never received headers, try one fresh connection
        // before falling back to a full POST. A refusal or invalid 101 is final.
        // This path cannot be entered again after writing a model frame.
        let (response, key) = match Self::probe(client, req, progress).await {
            Some(upgrade) => upgrade,
            None => Self::probe(client, req, progress)
                .await
                .ok_or(HttpFallback::UpgradeNoHeaders)?,
        };
        if response.status() != 101 {
            if matches!(
                response.status().as_u16(),
                400 | 403 | 404 | 405 | 426 | 501
            ) {
                self.codex.lock().refused = Some(Instant::now());
            }
            return Err(HttpFallback::UpgradeRefused);
        }
        let headers = response.headers();
        if !headers
            .get(header::UPGRADE)
            .ok_or(HttpFallback::InvalidUpgrade)?
            .as_bytes()
            .eq_ignore_ascii_case(b"websocket")
            || !headers
                .get(header::CONNECTION)
                .and_then(|value| value.to_str().ok())
                .ok_or(HttpFallback::InvalidUpgrade)?
                .split(',')
                .any(|v| v.trim().eq_ignore_ascii_case("upgrade"))
            || headers
                .get(header::SEC_WEBSOCKET_ACCEPT)
                .ok_or(HttpFallback::InvalidUpgrade)?
                .as_bytes()
                != derive_accept_key(key.as_bytes()).as_bytes()
            || headers.contains_key(header::SEC_WEBSOCKET_EXTENSIONS)
            || headers.contains_key(header::SEC_WEBSOCKET_PROTOCOL)
        {
            return Err(HttpFallback::InvalidUpgrade);
        }
        let state = headers
            .get(STATE)
            .filter(|v| !v.is_empty() && v.len() <= 8192)
            .cloned();
        static NEXT_SOCKET: AtomicU32 = AtomicU32::new(1);
        let socket_tag = Some(NEXT_SOCKET.fetch_add(1, Ordering::Relaxed));
        let io = response
            .upgrade()
            .await
            .map_err(|_| HttpFallback::UpgradeFailed)?;
        self.remember(state.as_ref());
        // Bound a single incoming message before accepting its declared
        // length. This is independent of the total length of a streamed turn.
        let mut retained = Budget::new(pool.clone());
        if !retained.reserve(2 * FRAGMENT + 64 * 1024) {
            return Err(HttpFallback::Capacity);
        }
        let limit = pool.as_ref().map_or(64 * 1024 * 1024, |pool| {
            pool.clone().try_reserve(0).map_or(0, |permit| {
                permit.semaphore().available_permits().saturating_mul(1024) / 8
            })
        });
        if limit < 16384 {
            return Err(HttpFallback::Capacity);
        }
        let config = WebSocketConfig::default()
            .read_buffer_size(16384)
            .write_buffer_size(0)
            .max_frame_size(Some(limit))
            .max_message_size(Some(limit));
        let socket = WebSocketStream::from_raw_socket(io, Role::Client, Some(config)).await;
        Ok(Connection {
            socket,
            socket_tag,
            opened: Instant::now(),
            previous: None,
            _retained: retained,
        })
    }

    /// None means the HTTP request can still be used. After the first write is
    /// attempted every failure is indeterminate; never replay it over HTTP.
    pub(crate) async fn start(
        &self,
        client: &Client,
        req: &Request,
        observation: &mut TransportObservation,
        progress: &TransportProgress,
        timeout: Duration,
        pool: Option<Arc<dyn MemoryPool>>,
    ) -> Result<Option<Response>, SendIndeterminateReason> {
        if !self.codex.enabled {
            return Ok(None);
        }
        let fallback = |reason| {
            progress.update(|facts| facts.fallback = Some(reason));
            Ok(None)
        };
        if self
            .codex
            .lock()
            .refused
            .is_some_and(|when| when.elapsed() < IDLE)
        {
            return fallback(HttpFallback::RecentRefusal);
        }
        let Some(fields) = req
            .body()
            .and_then(Body::as_bytes)
            .and_then(codex_delta::fields)
        else {
            return fallback(HttpFallback::NotEligible);
        };
        let (mut conn, reused) = match self.take().await {
            Some(kept) => (kept, true),
            None => match tokio::time::timeout(
                UPGRADE_WAIT * 2,
                self.open(client, req, progress, pool.clone()),
            )
            .await
            {
                Ok(Ok(conn)) => (conn, false),
                Ok(Err(reason)) => return fallback(reason),
                Err(_) => return fallback(HttpFallback::UpgradeTimeout),
            },
        };
        // The handshake itself may establish the turn state for the first create.
        // A previously issued state for this turn still takes precedence.
        let saved = self.state();
        let state = header_str(req, STATE).or_else(|| saved.as_ref()?.to_str().ok());
        let Some((frame, shape, incremental)) =
            codex_delta::prepare(fields, conn.previous.take().as_ref(), state)
        else {
            return fallback(HttpFallback::NotEligible);
        };
        observation.request_body_bytes = Some(frame.len() as u64);
        progress.update(|facts| {
            facts.stage = TransportStage::WritingRequest;
            facts.protocol = Some(ModelProtocol::Websocket);
            facts.reused = Some(reused);
            facts.incremental = Some(incremental);
            facts.socket_tag = conn.socket_tag;
        });
        match tokio::time::timeout(timeout, conn.create(frame)).await {
            Ok(Ok(())) => {}
            Ok(Err(_)) => {
                progress.fail(TransportFailure::WriteFailed);
                return Err(SendIndeterminateReason::LostAfterHandoff);
            }
            Err(_) => {
                progress.fail(TransportFailure::WriteTimeout);
                return Err(SendIndeterminateReason::TimeoutAwaitingResponse);
            }
        }
        progress.update(|facts| {
            facts.stage = TransportStage::AwaitingFirstEvent;
            facts.write_completed_ms = Some(progress.elapsed_ms());
        });
        let exchange = Exchange {
            route: self.clone(),
            conn,
            shape,
            progress: progress.clone(),
            pool,
        };
        tokio::time::timeout(timeout, exchange.response())
            .await
            .map_err(|_| {
                progress.fail(TransportFailure::FirstEventTimeout);
                SendIndeterminateReason::TimeoutAwaitingResponse
            })?
            .map(Some)
    }
}

struct Exchange {
    pool: Option<Arc<dyn MemoryPool>>,
    progress: TransportProgress,
    route: Route,
    conn: Connection,
    shape: Shape,
}

fn is_trailing_control(text: &str) -> bool {
    #[derive(serde::Deserialize)]
    struct Event<'a> {
        r#type: &'a str,
    }
    serde_json::from_str::<Event>(text).is_ok_and(|event| {
        matches!(
            event.r#type,
            "codex.rate_limits" | "responsesapi.websocket_timing"
        )
    })
}

fn event_name(kind: &str) -> bool {
    !kind.is_empty()
        && kind
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}

impl Exchange {
    fn lost(&self, failure: TransportFailure) -> SendIndeterminateReason {
        self.progress.fail(failure);
        SendIndeterminateReason::LostAfterHandoff
    }

    async fn event(&mut self) -> Result<(Value, Budget), SendIndeterminateReason> {
        loop {
            let text = match self.conn.read_frame(Some(&self.progress)).await {
                Err(reason) => return Err(self.lost(reason)),
                Ok(Message::Text(text)) => text,
                Ok(Message::Ping(_)) => continue,
                Ok(Message::Pong(_)) => {
                    self.progress.update(|facts| {
                        facts.pongs_received = facts.pongs_received.saturating_add(1)
                    });
                    continue;
                }
                Ok(Message::Close(frame)) => {
                    let code = frame
                        .map(|f| u16::from(f.code))
                        .filter(|code| (1000..=1015).contains(code));
                    self.progress.update(|facts| facts.close_code = code);
                    return Err(self.lost(TransportFailure::PeerClose));
                }
                Ok(_) => return Err(self.lost(TransportFailure::UnexpectedFrame)),
            };
            let mut budget = Budget::new(self.pool.clone());
            if !budget.reserve(text.len().saturating_mul(6)) {
                return Err(self.lost(TransportFailure::Capacity));
            }
            let mut event: Value = serde_json::from_str(&text)
                .map_err(|_| self.lost(TransportFailure::InvalidJson))?;
            match event["type"]
                .as_str()
                .ok_or_else(|| self.lost(TransportFailure::InvalidEvent))?
            {
                "response.metadata" | "codex.response.metadata" => {
                    let state = event["headers"].as_object().and_then(|headers| {
                        let (_, val) = headers
                            .iter()
                            .find(|(k, _)| k.eq_ignore_ascii_case(STATE))?;
                        val.as_str().or_else(|| val[0].as_str())?.parse().ok()
                    });
                    self.route.remember(state.as_ref());
                }
                "codex.rate_limits" | "responsesapi.websocket_timing" => {}
                "error" => {
                    // Provider error envelopes can contain private response headers at
                    // either level, including when an SSE body has already started.
                    if let Some(outer) = event.as_object_mut() {
                        outer.remove("headers");
                        if let Some(inner) = outer.get_mut("error").and_then(Value::as_object_mut) {
                            inner.remove("headers");
                        }
                    }
                    return Ok((event, budget));
                }
                _ => return Ok((event, budget)),
            }
        }
    }

    // Feed a single SSE stream through the HTTP path's assembly, capture, usage
    // and delivery logic. The terminal event ends the body, not the connection.
    async fn response(mut self) -> Result<Response, SendIndeterminateReason> {
        let (mut first, first_budget) = self.event().await?;
        // The body stream below owns rejection of malformed event names.
        // Do not mark one as model progress before that validation runs.
        if first["type"].as_str().is_some_and(event_name) {
            self.progress.update(|facts| {
                facts.first_event_ms = Some(self.progress.elapsed_ms());
                facts.stage = TransportStage::Streaming;
            });
        }
        if first["type"] == "error" {
            let status = first
                .get("status")
                .or_else(|| first.get("status_code"))
                .and_then(Value::as_u64)
                .filter(|n| (400..=599).contains(n))
                .unwrap_or(502);
            let body = serde_json::json!({"error":first["error"].take()});
            return http::Response::builder()
                .status(status as u16)
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(body.to_string()))
                .map(Into::into)
                .map_err(|_| SendIndeterminateReason::LostAfterHandoff);
        }
        let stream = stream::try_unfold(
            (Some(self), Some((first, first_budget))),
            |(exchange, first)| async move {
                let Some(mut exchange) = exchange else {
                    return Ok::<_, SendIndeterminateReason>(None);
                };
                let (event, budget) = match first {
                    Some(event) => event,
                    None => exchange.event().await?,
                };
                let kind = event["type"]
                    .as_str()
                    .ok_or_else(|| exchange.lost(TransportFailure::InvalidEvent))?;
                if !event_name(kind) {
                    return Err(exchange.lost(TransportFailure::InvalidEvent));
                }
                let chunk = budget.body(format!("event: {kind}\ndata: {event}\n\n").into_bytes());
                let next = match kind {
                    "response.completed" => {
                        exchange.conn.previous = exchange.shape.finish(&event["response"]);
                        exchange.route.park(exchange.conn);
                        None
                    }
                    "response.failed" | "response.incomplete" | "error" => None,
                    _ => {
                        if kind == "response.output_item.done" {
                            exchange.shape.observe(&event);
                        }
                        Some(exchange)
                    }
                };
                Ok(Some((chunk, (next, None))))
            },
        );
        http::Response::builder()
            .header(header::CONTENT_TYPE, "text/event-stream")
            .body(Body::wrap_stream(stream))
            .map(Into::into)
            .map_err(|_| SendIndeterminateReason::LostAfterHandoff)
    }
}
