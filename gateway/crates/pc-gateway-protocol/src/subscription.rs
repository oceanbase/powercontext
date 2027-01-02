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

use crate::{CanonicalRequest, GatewayRenderer, RenderError, RenderedPayload, WireRenderer};
use serde_json::{json, Value};

#[derive(Clone)]
pub enum SubscriptionProtocol {
    Grok,
    Codex,
    Kimi,
    Gemini { project: String },
    Claude,
}

/// Provider adaptation occurs on every render, including prepare refresh and degraded rendering.
/// The executor therefore checks exactly the bytes that the HTTP transport sends.
pub struct SubscriptionRenderer {
    pub inner: GatewayRenderer,
    pub subscription: Option<SubscriptionProtocol>,
}

impl WireRenderer for SubscriptionRenderer {
    fn name(&self) -> &'static str {
        self.inner.name()
    }

    fn message_list_key(&self) -> &'static str {
        self.inner.message_list_key()
    }

    fn render(
        &self,
        request: &CanonicalRequest,
        plan: Option<&Value>,
    ) -> Result<RenderedPayload, RenderError> {
        let Some(ref subscription) = self.subscription else {
            return self.inner.render(request, plan);
        };
        let mut body = self.inner.render_value(request, plan)?;
        match subscription {
            SubscriptionProtocol::Codex => {
                crate::codex::adapt(&mut body, self.message_list_key())?;
            }
            SubscriptionProtocol::Grok => {
                if self.message_list_key() == "input" {
                    crate::grok::adapt(&mut body)?;
                }
            }
            SubscriptionProtocol::Kimi => {
                if self.message_list_key() == "input" {
                    body["stream"] = json!(true);
                    body["store"] = json!(false);
                }
            }
            SubscriptionProtocol::Gemini { project } => {
                if self.message_list_key() != "messages" {
                    return Err(invalid());
                }
                body = crate::gemini::codeassist_request(&body, project)?;
            }
            SubscriptionProtocol::Claude => {
                crate::claude::validate(&body, self.message_list_key())?;
            }
        }
        Ok(RenderedPayload {
            bytes: serde_json::to_vec(&body).map_err(|_| invalid())?.into(),
            content_type: "application/json",
        })
    }

    fn restore_response(
        &self,
        request: &CanonicalRequest,
        body: bytes::Bytes,
    ) -> Option<bytes::Bytes> {
        if matches!(self.subscription, Some(SubscriptionProtocol::Grok))
            && self.message_list_key() == "input"
        {
            crate::grok::restore_response(request, body)
        } else {
            Some(body)
        }
    }
}

fn invalid() -> RenderError {
    RenderError::InvalidRenderPlan {
        renderer: "subscription",
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        CanonicalMessage, OpenAiChatRenderer, OpenAiResponsesRenderer, OutputLimits, Role,
    };

    fn sample_request(stream: bool) -> CanonicalRequest {
        CanonicalRequest {
            model: "gpt-5".into(),
            messages: vec![CanonicalMessage {
                role: Role::User,
                content: vec![Value::String("hello".into())],
                content_null: false,
                tool_calls: None,
                tool_call_id: None,
                extra_fields: Default::default(),
            }],
            tools: Vec::new(),
            instructions: None,
            native_cache_fields: None,
            output_limits: OutputLimits {
                max_output_tokens: None,
            },
            stream,
            response_format: None,
            tool_choice: None,
            store: None,
            previous_response_id: None,
            passthrough_fields: None,
            token_limit_field: None,
            conversation: None,
        }
    }

    #[test]
    fn subscription_render_preserves_provider_adaptations_and_validation() {
        let req = sample_request(false);
        let codex = SubscriptionRenderer {
            inner: GatewayRenderer::Responses(OpenAiResponsesRenderer),
            subscription: Some(SubscriptionProtocol::Codex),
        };
        let rendered: Value =
            serde_json::from_slice(&codex.render(&req, None).unwrap().bytes).unwrap();
        assert_eq!(rendered["stream"], true);
        assert_eq!(rendered["store"], false);

        let kimi = SubscriptionRenderer {
            inner: GatewayRenderer::Responses(OpenAiResponsesRenderer),
            subscription: Some(SubscriptionProtocol::Kimi),
        };
        let rendered: Value =
            serde_json::from_slice(&kimi.render(&req, None).unwrap().bytes).unwrap();
        assert_eq!(rendered["stream"], true);
        assert_eq!(rendered["store"], false);

        let claude = SubscriptionRenderer {
            inner: GatewayRenderer::Chat(OpenAiChatRenderer),
            subscription: Some(SubscriptionProtocol::Claude),
        };
        let rendered: Value =
            serde_json::from_slice(&claude.render(&req, None).unwrap().bytes).unwrap();
        assert_eq!(rendered["model"], "gpt-5");
        assert!(claude.render(&sample_request(true), None).is_err());
    }
}
