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

//! OpenAI-compatible model discovery.
//!
//! When a compatible upstream is explicitly configured, its `/models` reply is
//! proxied with the same provider credential used for model traffic. Subscription
//! discovery uses only configured routes and never opens a credential file.

use crate::ingress::unauthorized;
use crate::proxy::SharedProxy;
use axum::body::Body;
use axum::extract::State;
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::json;

pub(crate) struct ModelsUpstream {
    url: String,
    api_key: String,
    client: reqwest::Client,
}

impl ModelsUpstream {
    pub(crate) fn new(
        chat_url: Option<&str>,
        responses_url: Option<&str>,
        chat_api_key: &str,
        responses_api_key: &str,
        client: reqwest::Client,
    ) -> Option<Self> {
        let (url, api_key) = chat_url
            .filter(|url| !url.is_empty())
            .map(|url| (url, chat_api_key))
            .or_else(|| {
                responses_url
                    .filter(|url| !url.is_empty())
                    .map(|url| (url, responses_api_key))
            })?;
        Some(Self {
            url: models_url(url)?,
            api_key: api_key.to_owned(),
            client,
        })
    }
}

/// Replace the model endpoint suffix with `/models`, keeping the provider's
/// base path so the list matches the endpoints the Gateway forwards to.
fn models_url(endpoint: &str) -> Option<String> {
    let mut url = reqwest::Url::parse(endpoint).ok()?;
    let path = url.path().trim_end_matches('/');
    let base = path
        .strip_suffix("/chat/completions")
        .or_else(|| path.strip_suffix("/responses"))
        .or_else(|| path.strip_suffix("/completions"))
        .or_else(|| path.strip_suffix("/models"))
        .unwrap_or(path);
    url.set_path(&format!("{base}/models"));
    Some(url.to_string())
}

pub async fn list(State((state, _)): State<SharedProxy>, headers: HeaderMap) -> Response {
    if let Some(rejected) = unauthorized(&state, &headers) {
        return rejected;
    }
    let Some(upstream) = state.models_upstream.as_ref() else {
        let data: Vec<_> = state
            .models
            .get()
            .filter(|routes| routes.max_body_bytes != 0)
            .into_iter()
            .flat_map(|routes| routes.channels.subscription_model_ids(&headers))
            .map(
                |id| json!({"id": id, "object": "model", "created": 0, "owned_by": "powercontext"}),
            )
            .collect();
        return Json(json!({ "object": "list", "data": data })).into_response();
    };
    let mut request = upstream.client.get(&upstream.url);
    if !upstream.api_key.is_empty() {
        request = request.bearer_auth(&upstream.api_key);
    }
    let response = match request.send().await {
        Ok(response) => response,
        Err(_) => return upstream_unavailable(),
    };
    let status = StatusCode::from_u16(response.status().as_u16())
        .unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
    let content_type = response.headers().get(header::CONTENT_TYPE).cloned();
    let body = match response.bytes().await {
        Ok(body) => body,
        Err(_) => return upstream_unavailable(),
    };
    let mut response = Response::builder().status(status);
    if let Some(content_type) = content_type {
        response = response.header(header::CONTENT_TYPE, content_type);
    }
    response
        .body(Body::from(body))
        .unwrap_or_else(|_| upstream_unavailable())
}

fn upstream_unavailable() -> Response {
    (
        StatusCode::BAD_GATEWAY,
        Json(json!({ "error": "upstream_unavailable" })),
    )
        .into_response()
}

#[cfg(test)]
mod tests {
    use super::models_url;

    #[test]
    fn models_url_replaces_the_model_endpoint_and_keeps_the_base_path() {
        assert_eq!(
            models_url("https://provider.example/v1/chat/completions").as_deref(),
            Some("https://provider.example/v1/models")
        );
        assert_eq!(
            models_url("https://provider.example/openai/v1/responses").as_deref(),
            Some("https://provider.example/openai/v1/models")
        );
        assert_eq!(
            models_url("https://provider.example/v1/models").as_deref(),
            Some("https://provider.example/v1/models")
        );
        assert_eq!(models_url("not a url"), None);
    }
}
