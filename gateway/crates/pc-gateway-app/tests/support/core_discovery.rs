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

use axum::{extract::Request, middleware::Next, response::Response, routing::get, Json, Router};
use serde_json::json;

pub fn discovery<S: Clone + Send + Sync + 'static>(app: Router<S>) -> Router<S> {
    app.route(
        "/v1/connection/identity",
        get(|| async {
            Json(json!({
                "server_id": "scripted-core", "authentication": "authenticated",
                "access_mode": "enforced", "principal": {"type": "service", "id": "scripted-service"}
            }))
        }),
    )
    .route(
        "/v1/server-info",
        get(|| async {
            Json(json!({
                "server_id": "scripted-core",
                "feature_contracts": {"gateway.bound-execution": {
                    "version": {"major": 1, "minor": 0},
                    "operations": ["prepare_context", "check_context", "capture_content_sources"]
                }}
            }))
        }),
    )
}

pub async fn acknowledge(request: Request, next: Next) -> Response {
    let expects_identity = request
        .headers()
        .contains_key("x-powercontext-expected-gateway-identity");
    let mut response = next.run(request).await;
    if expects_identity {
        response.headers_mut().insert(
            "x-powercontext-gateway-identity-bound",
            axum::http::HeaderValue::from_static("true"),
        );
    }
    response
}
