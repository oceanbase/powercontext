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

//! The only PowerContext dependency M1 uses: a bounded read from a public Scope.
//!
//! `prepare_context` is deliberately HTTP-only. The Server does not project it as an MCP tool, and
//! the bot never registers the write-capable tools from the Server's 63-item MCP catalogue.

use std::time::Duration;

use anyhow::{bail, Context, Result};
use serde::Deserialize;

use crate::config::Settings;

pub struct PreparedContext {
    pub status: String,
    pub content: Option<String>,
}

pub struct PowerContextClient {
    endpoint: String,
    scope_id: String,
    token: String,
    max_bytes: usize,
    include_code: bool,
    include_documents: bool,
    client: reqwest::Client,
}

impl PowerContextClient {
    pub fn from_settings(settings: &Settings) -> Result<Self> {
        let token = std::env::var(&settings.powercontext.token_env)
            .with_context(|| format!("read {}", settings.powercontext.token_env))?;
        if token.trim().is_empty() {
            bail!("{} is empty", settings.powercontext.token_env);
        }
        let endpoint = format!(
            "{}/v1/context/prepare",
            settings.powercontext.base_url.trim_end_matches('/')
        );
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
}

#[derive(Debug, Deserialize)]
struct PrepareResponse {
    status: String,
    #[serde(default)]
    content: Option<String>,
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
}
