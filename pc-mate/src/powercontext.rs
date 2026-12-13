// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! The PowerContext dependency: evidence reads and pc-mate's own memory.
//!
//! `prepare_context` is deliberately HTTP-only. The Server does not project it as an MCP tool, and
//! the bot never registers the Server's MCP catalogue. Memory is the same explicit write the
//! Server's `remember_memory` tool performs, so pc-mate keeps its lessons in PowerContext rather
//! than a file only it can read.

use std::time::Duration;

use anyhow::{bail, Context, Result};
use serde::Deserialize;

use crate::config::Settings;
use crate::util::truncate_chars;

/// The Server rejects a Memory text longer than 8192 UTF-8 bytes.
const MEMORY_TEXT_MAX_BYTES: usize = 8192;
/// The Server rejects a Memory description longer than 200 characters.
const MEMORY_DESCRIPTION_MAX_CHARS: usize = 200;

pub struct PreparedContext {
    pub status: String,
    pub content: Option<String>,
}

pub struct PowerContextClient {
    endpoint: String,
    scope_id: String,
    token: String,
    health_endpoint: String,
    remember_endpoint: String,
    memory_search_endpoint: String,
    memory_scope_id: String,
    memory_token: String,
    max_bytes: usize,
    include_code: bool,
    include_documents: bool,
    client: reqwest::Client,
}

impl PowerContextClient {
    pub fn from_settings(settings: &Settings) -> Result<Self> {
        let token = read_token(&settings.powercontext.token_env)?;
        let memory_token_env = if settings.powercontext.memory_token_env.trim().is_empty() {
            settings.powercontext.token_env.clone()
        } else {
            settings.powercontext.memory_token_env.clone()
        };
        let memory_token = if memory_token_env == settings.powercontext.token_env {
            token.clone()
        } else {
            read_token(&memory_token_env)?
        };
        let memory_scope_id = if settings.powercontext.memory_scope_id.trim().is_empty() {
            settings.powercontext.scope_id.clone()
        } else {
            settings.powercontext.memory_scope_id.clone()
        };
        let base = settings.powercontext.base_url.trim_end_matches('/');
        let endpoint = format!("{base}/v1/context/prepare");
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(
                settings.powercontext.timeout_seconds.max(5),
            ))
            .user_agent("pc-mate/0.1")
            .build()
            .context("build PowerContext HTTP client")?;
        Ok(Self {
            endpoint,
            scope_id: settings.powercontext.scope_id.clone(),
            token,
            health_endpoint: format!("{base}/health/ready"),
            remember_endpoint: format!("{base}/v1/memory/remember"),
            memory_search_endpoint: format!("{base}/v1/memory/search"),
            memory_scope_id,
            memory_token,
            max_bytes: settings.powercontext.max_bytes,
            include_code: settings.powercontext.include_code,
            include_documents: settings.powercontext.include_documents,
            client,
        })
    }

    pub async fn prepare(&self, query: &str) -> Result<PreparedContext> {
        let body = self.request_body(query);
        let response = self
            .client
            .post(&self.endpoint)
            .bearer_auth(&self.token)
            .header("Content-Type", "application/json")
            .body(serde_json::to_vec(&body).context("serialize prepare_context request")?)
            .send()
            .await
            .context("POST /v1/context/prepare")?;
        let status = response.status();
        let text = response
            .text()
            .await
            .context("read /v1/context/prepare response")?;
        if !status.is_success() {
            bail!(
                "prepare_context returned {}: {}",
                status.as_u16(),
                text.chars().take(512).collect::<String>()
            );
        }
        let parsed: PrepareResponse =
            serde_json::from_str(&text).context("parse PrepareContextResult")?;
        Ok(PreparedContext {
            status: parsed.status,
            content: parsed.content.filter(|content| !content.trim().is_empty()),
        })
    }

    /// Check that the Server is reachable and accepts this installation's credentials.
    ///
    /// `/health/ready` is public, so a successful readiness response says nothing about the
    /// credential. A one-result Memory search then performs the same authenticated Scope read the
    /// real calls need. This is a probe, not a model call: `doctor` must stay read-only and cheap.
    pub async fn probe(&self) -> Result<()> {
        let response = self
            .client
            .get(&self.health_endpoint)
            .bearer_auth(&self.token)
            .send()
            .await
            .with_context(|| format!("GET {}", self.health_endpoint))?;
        let status = response.status();
        if !status.is_success() {
            bail!(
                "PowerContext readiness returned {}; check baseUrl and Server health",
                status.as_u16()
            );
        }
        self.probe_scope(&self.token, &self.scope_id, "powercontext.tokenEnv")
            .await?;
        if self.memory_token != self.token || self.memory_scope_id != self.scope_id {
            self.probe_scope(
                &self.memory_token,
                &self.memory_scope_id,
                "powercontext.memoryTokenEnv",
            )
            .await?;
        }
        Ok(())
    }

    async fn probe_scope(&self, token: &str, scope_id: &str, setting: &str) -> Result<()> {
        let response = self
            .client
            .post(&self.memory_search_endpoint)
            .bearer_auth(token)
            .header("Content-Type", "application/json")
            .body(
                serde_json::to_vec(&serde_json::json!({
                    "scope_id": scope_id,
                    "query": "probe",
                    "limit": 1,
                    "mode": "fts",
                }))
                .context("serialize the PowerContext probe request")?,
            )
            .send()
            .await
            .with_context(|| format!("POST {}", self.memory_search_endpoint))?;
        let status = response.status();
        if status.is_success() {
            return Ok(());
        }
        if status == reqwest::StatusCode::UNAUTHORIZED || status == reqwest::StatusCode::FORBIDDEN {
            bail!(
                "PowerContext refused the credential for scope {scope_id} ({}); check {setting}",
                status.as_u16()
            );
        }
        bail!(
            "PowerContext probe for scope {scope_id} returned {}; check baseUrl, scopeId and Server health",
            status.as_u16()
        );
    }

    fn request_body(&self, query: &str) -> serde_json::Value {
        let mut body = serde_json::json!({
            "scope_id": self.scope_id,
            "query": query,
            "max_bytes": self.max_bytes,
            "include_code": self.include_code,
            // M1 never creates or persists a reuse binding.
            "include_reuse": false,
        });
        if self.include_documents {
            body["assembly"] = serde_json::json!({"sections": [
                {"family": "document", "limit": 3, "search": {"mode": "fts"}},
                {"family": "memory", "limit": 2},
                {"family": "topic-memory", "limit": 2},
                {"family": "experience", "limit": 1}
            ]});
        }
        body
    }

    /// Save one explicit Atomic Memory entry.
    ///
    /// Explicit writes do not invoke a generation model, so this is the same call the Server's
    /// `remember_memory` tool makes. `kind` is the installation's own label; pc-mate writes
    /// `lesson` entries.
    pub async fn remember(
        &self,
        kind: &str,
        text: &str,
        description: Option<&str>,
        reason: Option<&str>,
    ) -> Result<usize> {
        let body = self.remember_body(kind, text, description, reason);
        let response = self
            .client
            .post(&self.remember_endpoint)
            .bearer_auth(&self.memory_token)
            .header("Content-Type", "application/json")
            .body(serde_json::to_vec(&body).context("serialize memory request")?)
            .send()
            .await
            .context("POST /v1/memory/remember")?;
        let status = response.status();
        let text = response
            .text()
            .await
            .context("read /v1/memory/remember response")?;
        if !status.is_success() {
            bail!(
                "remember_memory returned {}: {}",
                status.as_u16(),
                text.chars().take(512).collect::<String>()
            );
        }
        let parsed: MemoryMutationResponse =
            serde_json::from_str(&text).context("parse MemoryMutationResponse")?;
        Ok(parsed.records.len())
    }

    /// Read active Atomic Memory entries for a query.
    ///
    /// These are the entries pc-mate itself wrote; they are what the prompts call operational
    /// memory. An empty result is a valid answer.
    pub async fn search_memory(&self, query: &str, limit: usize) -> Result<Vec<String>> {
        let body = self.memory_search_body(query, limit);
        let response = self
            .client
            .post(&self.memory_search_endpoint)
            .bearer_auth(&self.memory_token)
            .header("Content-Type", "application/json")
            .body(serde_json::to_vec(&body).context("serialize memory search request")?)
            .send()
            .await
            .context("POST /v1/memory/search")?;
        let status = response.status();
        let text = response
            .text()
            .await
            .context("read /v1/memory/search response")?;
        if !status.is_success() {
            bail!(
                "search_memory returned {}: {}",
                status.as_u16(),
                text.chars().take(512).collect::<String>()
            );
        }
        let parsed: MemorySearchResponse =
            serde_json::from_str(&text).context("parse SearchMemoryResponse")?;
        Ok(parsed
            .hits
            .into_iter()
            .map(|hit| {
                let text = hit
                    .memory
                    .text
                    .split_whitespace()
                    .collect::<Vec<_>>()
                    .join(" ");
                let text = truncate_chars(&text, 600);
                match hit.memory.artifact.and_then(|artifact| {
                    (!artifact.artifact_id.is_empty()).then_some(artifact.artifact_id)
                }) {
                    Some(id) => format!("[{id}] {text}"),
                    None => text,
                }
            })
            .collect())
    }

    fn remember_body(
        &self,
        kind: &str,
        text: &str,
        description: Option<&str>,
        reason: Option<&str>,
    ) -> serde_json::Value {
        let mut body = serde_json::json!({
            "scope_id": self.memory_scope_id,
            "kind": kind,
            "text": fit_bytes(text, MEMORY_TEXT_MAX_BYTES),
        });
        if let Some(description) = description
            .map(single_line)
            .filter(|description| !description.is_empty())
        {
            body["description"] = serde_json::Value::String(truncate_chars(
                &description,
                MEMORY_DESCRIPTION_MAX_CHARS,
            ));
        }
        if let Some(reason) = reason.map(single_line).filter(|reason| !reason.is_empty()) {
            body["reason"] = serde_json::Value::String(truncate_chars(&reason, 512));
        }
        body
    }

    fn memory_search_body(&self, query: &str, limit: usize) -> serde_json::Value {
        serde_json::json!({
            "scope_id": self.memory_scope_id,
            "query": fit_bytes(query, MEMORY_TEXT_MAX_BYTES),
            "limit": limit.clamp(1, 50),
            // The Server accepts `auto`, `fts`, `vector` and `hybrid`. A lesson is a short rule, so
            // lexical matching is the mode that finds it; `text` is not a mode and the request is
            // rejected with 422, which would turn every search into an empty result.
            "mode": "fts",
        })
    }
}

fn read_token(name: &str) -> Result<String> {
    let token = std::env::var(name).with_context(|| format!("read {name}"))?;
    if token.trim().is_empty() {
        bail!("{name} is empty");
    }
    Ok(token)
}

fn single_line(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn fit_bytes(text: &str, limit: usize) -> String {
    if text.len() <= limit {
        return text.to_string();
    }
    let mut end = limit;
    while end > 0 && !text.is_char_boundary(end) {
        end -= 1;
    }
    text[..end].to_string()
}

#[derive(Debug, Deserialize)]
struct PrepareResponse {
    status: String,
    #[serde(default)]
    content: Option<String>,
}

#[derive(Debug, Deserialize)]
struct MemoryMutationResponse {
    #[serde(default)]
    records: Vec<serde_json::Value>,
}

#[derive(Debug, Deserialize)]
struct MemorySearchResponse {
    #[serde(default)]
    hits: Vec<MemorySearchHit>,
}

#[derive(Debug, Deserialize)]
struct MemorySearchHit {
    memory: MemoryRecord,
}

#[derive(Debug, Deserialize)]
struct MemoryRecord {
    #[serde(default)]
    text: String,
    #[serde(default)]
    artifact: Option<MemoryArtifact>,
}

#[derive(Debug, Deserialize)]
struct MemoryArtifact {
    #[serde(default)]
    artifact_id: String,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_context_is_a_valid_result() {
        let value: PrepareResponse = serde_json::from_str(
            r#"{"schema":"powercontext.prepared-context.v1","status":"empty","content":null,"content_bytes":0}"#,
        )
        .unwrap();
        assert_eq!(value.status, "empty");
        assert!(value.content.is_none());
    }

    #[test]
    fn ready_context_is_returned_verbatim() {
        let value: PrepareResponse = serde_json::from_str(
            r#"{"schema":"powercontext.prepared-context.v1","status":"ready","content":"[C1] setup","content_bytes":10}"#,
        )
        .unwrap();
        assert_eq!(value.content.as_deref(), Some("[C1] setup"));
    }

    #[test]
    fn the_request_asks_for_no_reuse_binding_and_carries_no_receipt() {
        let dir = tempfile::tempdir().unwrap();
        std::env::set_var("PC_MATE_TEST_PREPARE_TOKEN", "test-token");
        let settings = Settings {
            checkout: dir.path().to_path_buf(),
            powercontext: crate::config::PowerContextConfig {
                enabled: true,
                base_url: "http://127.0.0.1:9".to_string(),
                scope_id: "scope-public".to_string(),
                token_env: "PC_MATE_TEST_PREPARE_TOKEN".to_string(),
                ..crate::config::PowerContextConfig::default()
            },
            ..Settings::default()
        };
        let mut client = PowerContextClient::from_settings(&settings).unwrap();
        let body = client.request_body("how do I configure it?");
        assert_eq!(body["scope_id"], "scope-public");
        assert_eq!(body["query"], "how do I configure it?");
        assert_eq!(body["include_reuse"], false);
        assert!(body.get("include_receipt").is_none());
        assert_eq!(
            body["assembly"]["sections"][0],
            serde_json::json!({"family":"document","limit":3,"search":{"mode":"fts"}})
        );
        client.include_documents = false;
        assert!(client.request_body("query").get("assembly").is_none());
        std::env::remove_var("PC_MATE_TEST_PREPARE_TOKEN");
    }

    #[test]
    fn a_missing_token_is_a_configuration_error_not_an_anonymous_read() {
        let dir = tempfile::tempdir().unwrap();
        std::env::remove_var("PC_MATE_TEST_MISSING_TOKEN");
        let settings = Settings {
            checkout: dir.path().to_path_buf(),
            powercontext: crate::config::PowerContextConfig {
                enabled: true,
                scope_id: "scope-public".to_string(),
                token_env: "PC_MATE_TEST_MISSING_TOKEN".to_string(),
                ..crate::config::PowerContextConfig::default()
            },
            ..Settings::default()
        };
        let Err(error) = PowerContextClient::from_settings(&settings) else {
            panic!("a missing token must not build a client");
        };
        assert!(format!("{error:#}").contains("PC_MATE_TEST_MISSING_TOKEN"));
    }

    fn memory_client(token_env: &str, scope: &str, memory_scope: &str) -> PowerContextClient {
        let dir = tempfile::tempdir().unwrap();
        std::env::set_var(token_env, "test-token");
        let settings = Settings {
            checkout: dir.path().to_path_buf(),
            powercontext: crate::config::PowerContextConfig {
                enabled: true,
                base_url: "http://127.0.0.1:9".to_string(),
                scope_id: scope.to_string(),
                token_env: token_env.to_string(),
                memory_scope_id: memory_scope.to_string(),
                ..crate::config::PowerContextConfig::default()
            },
            ..Settings::default()
        };
        PowerContextClient::from_settings(&settings).unwrap()
    }

    #[test]
    fn the_memory_write_names_its_scope_kind_and_single_line_description() {
        let client = memory_client("PC_MATE_TEST_MEMORY_WRITE", "scope-public", "scope-memory");
        let body = client.remember_body(
            "lesson",
            "line one\nline two",
            Some("one\nline  summary"),
            Some("work_item CASE-1"),
        );
        assert_eq!(body["scope_id"], "scope-memory");
        assert_eq!(body["kind"], "lesson");
        assert_eq!(body["text"], "line one\nline two");
        assert_eq!(body["description"], "one line summary");
        assert_eq!(body["reason"], "work_item CASE-1");
        std::env::remove_var("PC_MATE_TEST_MEMORY_WRITE");
    }

    #[test]
    fn the_memory_search_stays_in_the_memory_scope_and_bounds_the_limit() {
        let client = memory_client("PC_MATE_TEST_MEMORY_SEARCH", "scope-public", "scope-memory");
        let body = client.memory_search_body("startup flag", 200);
        assert_eq!(body["scope_id"], "scope-memory");
        assert_eq!(body["query"], "startup flag");
        assert_eq!(body["limit"], 50);
        // `text` is not a search mode the Server accepts; `fts` is the lexical one.
        assert_eq!(body["mode"], "fts");
        std::env::remove_var("PC_MATE_TEST_MEMORY_SEARCH");
    }

    #[test]
    fn memory_text_is_cut_on_a_character_boundary() {
        let client = memory_client("PC_MATE_TEST_MEMORY_BYTES", "scope-public", "");
        let long = "界".repeat(3000);
        let body = client.remember_body("lesson", &long, None, None);
        let text = body["text"].as_str().unwrap();
        assert_eq!(body["scope_id"], "scope-public");
        assert!(text.len() <= MEMORY_TEXT_MAX_BYTES);
        assert_eq!(text.chars().count(), 2730);
        std::env::remove_var("PC_MATE_TEST_MEMORY_BYTES");
    }

    fn client_at(base_url: &str, token_env: &str) -> PowerContextClient {
        let dir = tempfile::tempdir().unwrap();
        std::env::set_var(token_env, "test-token");
        let settings = Settings {
            checkout: dir.path().to_path_buf(),
            powercontext: crate::config::PowerContextConfig {
                enabled: true,
                base_url: base_url.to_string(),
                scope_id: "scope".to_string(),
                token_env: token_env.to_string(),
                ..crate::config::PowerContextConfig::default()
            },
            ..Settings::default()
        };
        PowerContextClient::from_settings(&settings).unwrap()
    }

    #[tokio::test]
    async fn a_probe_names_an_unreachable_server() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        drop(listener);
        let client = client_at(&format!("http://{address}"), "PC_MATE_TEST_PROBE_DOWN");
        let error = client.probe().await.unwrap_err().to_string();
        assert!(
            error.contains("/health/ready"),
            "the error names the probe URL: {error}"
        );
        std::env::remove_var("PC_MATE_TEST_PROBE_DOWN");
    }

    #[tokio::test]
    async fn a_probe_names_a_refused_credential() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            for (index, response) in [
                "HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                "HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            ]
            .into_iter()
            .enumerate()
            {
                let (mut socket, _) = listener.accept().await.unwrap();
                let mut request = [0u8; 2048];
                let read = socket.read(&mut request).await.unwrap();
                let request = String::from_utf8_lossy(&request[..read]);
                if index == 0 {
                    assert!(request.starts_with("GET /health/ready "), "{request}");
                } else {
                    assert!(request.starts_with("POST /v1/memory/search "), "{request}");
                }
                socket.write_all(response.as_bytes()).await.unwrap();
            }
        });
        let client = client_at(&format!("http://{address}"), "PC_MATE_TEST_PROBE_AUTH");
        let error = client.probe().await.unwrap_err().to_string();
        assert!(
            error.contains("refused the credential") && error.contains("401"),
            "the error names authentication: {error}"
        );
        server.await.unwrap();
        std::env::remove_var("PC_MATE_TEST_PROBE_AUTH");
    }
}
