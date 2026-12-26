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

use super::{EpochClient, EpochError, EpochGuard};
use crate::executor::now_ms;
use crate::turn_message::last_user_index;
use base64::{engine::general_purpose::STANDARD, Engine};
use pc_gateway_protocol::{CanonicalRequest, Role};
use ring::hmac;
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use serde_json::json;

// Core v1 accepts at most 16 prepared-context locations. Count empty
// snapshots too, so even an all-empty history has bounded read amplification.
const MAX_BLOCKS: usize = 16;
const MAX_BYTES: usize = 1024 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Page {
    version: u8,
    snapshot_revision: usize,
    blocks: Vec<PendingBlock>,
    next_after: Option<[usize; 3]>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PendingBlock {
    format_version: u8,
    message_anchor: String,
    ordinal: usize,
    message_position: usize,
    insertion_position: usize,
    content: String,
    core_binding: String,
    metadata: String,
}

impl PendingBlock {
    // A committed empty result must replay as empty even when capacity grows.
    pub fn omit_new_recall(&mut self) -> Option<usize> {
        if self.content.is_empty() {
            return None;
        }
        self.content.clear();
        self.core_binding.clear();
        Some(self.message_position)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Receipt {
    version: u8,
    created: bool,
}

pub(crate) struct Anchor {
    position: usize,
    insertion: usize,
    digest: String,
}

pub(crate) struct Replay {
    pub history: Vec<(usize, String, String)>,
    pub pending: Option<Anchor>,
    remaining: usize,
}

impl Replay {
    pub fn append(
        &mut self,
        anchor: Anchor,
        content: String,
        binding: String,
        expires: u64,
    ) -> Result<PendingBlock, EpochError> {
        if content.len() + binding.len() > self.remaining
            || expires <= now_ms()
            || content.is_empty() != binding.is_empty()
        {
            return Err(EpochError::Conflict);
        }
        let block = PendingBlock {
            format_version: 1,
            message_anchor: anchor.digest,
            ordinal: self.history.len(),
            message_position: anchor.position,
            insertion_position: anchor.insertion,
            content: STANDARD.encode(&content),
            core_binding: STANDARD.encode(&binding),
            metadata: STANDARD.encode(expires.to_string()),
        };
        self.history.push((anchor.position, content, binding));
        Ok(block)
    }
}

impl EpochClient {
    pub fn with_dev_replay(mut self, key: &[u8]) -> Self {
        self.replay_key = Some(hmac::Key::new(hmac::HMAC_SHA256, key));
        self
    }
}

fn decode(value: &str) -> Result<String, EpochError> {
    let bytes = STANDARD.decode(value).map_err(|_| EpochError::Malformed)?;
    String::from_utf8(bytes).map_err(|_| EpochError::Malformed)
}

impl EpochGuard {
    pub(crate) fn durable(&self) -> bool {
        self.replay_key.is_some()
    }

    async fn session_rpc<T: DeserializeOwned>(
        &self,
        path: &str,
        body: impl Serialize,
    ) -> Result<T, EpochError> {
        let bytes = serde_json::to_vec(&body).map_err(|_| EpochError::Malformed)?;
        let (status, response) = self
            .transport
            .uds
            .private_request(
                "POST",
                &format!("/private/gateway-sessions/v1/blocks/{path}"),
                Some(&bytes),
                &self.transport.token,
            )
            .await
            .map_err(|_| EpochError::Unavailable)?;
        if status != 200 {
            return Err(EpochError::from_status(status));
        }
        serde_json::from_slice(&response).map_err(|_| EpochError::Malformed)
    }

    pub(crate) async fn restore(
        &self,
        request: &CanonicalRequest,
        list_key: &str,
    ) -> Result<Replay, EpochError> {
        let key = self.replay_key.as_ref().ok_or(EpochError::Malformed)?;
        let last = last_user_index(request).ok_or(EpochError::Conflict)?;
        let mut history = Vec::new();
        let mut after = None;
        let mut revision = None;
        let mut remaining = MAX_BYTES;
        // Hash each pristine message once. Never feed injected bytes into the next anchor.
        let mut messages = request.messages.iter().enumerate();
        let mut chain = hmac::Context::with_key(key);
        let responses = list_key == "input";
        if responses {
            chain.update(b"pc-gateway-responses-v1\0");
            let context = serde_json::to_vec(&(&request.instructions, &request.tools))
                .map_err(|_| EpochError::Malformed)?;
            chain.update(&context);
        } else {
            chain.update(b"pc-gateway-chat-v1\0");
        }
        let insertion = |index: usize| {
            if responses {
                request.messages[index].content.len()
            } else {
                0
            }
        };
        chain.update(self.handle().as_bytes());
        chain.update(&[0]);
        let mut anchor_at = |position: usize| {
            for (index, message) in messages.by_ref() {
                let encoded = serde_json::to_vec(message).map_err(|_| EpochError::Malformed)?;
                chain.update(&(encoded.len() as u64).to_be_bytes());
                chain.update(&encoded);
                if index == position {
                    return Ok(STANDARD.encode(chain.clone().sign()));
                }
            }
            Err(EpochError::Conflict)
        };
        loop {
            let page: Page = self.session_rpc("read", json!({
                "scope_id": self.session.scope_id, "conversation_id": self.session.conversation_id,
                "generation": self.session.generation, "handle": self.handle(),
                "after": after, "include_revision": true,
            })).await?;
            if page.version != 1
                || page.snapshot_revision > MAX_BLOCKS
                || *revision.get_or_insert(page.snapshot_revision) != page.snapshot_revision
            {
                return Err(EpochError::Conflict);
            }
            if page.blocks.is_empty() {
                if page.next_after.is_some() || history.len() != page.snapshot_revision {
                    return Err(EpochError::Conflict);
                }
                break;
            }
            let [block] = page.blocks.as_slice() else {
                return Err(EpochError::Malformed);
            };
            let pos = block.message_position;
            if block.format_version != 1
                || block.ordinal != history.len()
                || block.ordinal >= page.snapshot_revision
                || pos > last
                || block.insertion_position != insertion(pos)
                || page.next_after != Some([pos, block.insertion_position, block.ordinal])
                || request.messages[pos].role != Role::User
                || anchor_at(pos)? != block.message_anchor
            {
                return Err(EpochError::Conflict);
            }
            let content = decode(&block.content)?;
            let binding = decode(&block.core_binding)?;
            let expires = decode(&block.metadata)?
                .parse::<u64>()
                .map_err(|_| EpochError::Malformed)?;
            if expires <= now_ms() || content.is_empty() != binding.is_empty() {
                return Err(EpochError::Conflict);
            }
            remaining = remaining
                .checked_sub(content.len() + binding.len())
                .ok_or(EpochError::Conflict)?;
            history.push((pos, content, binding));
            after = page.next_after;
        }
        let pending = if history.last().is_some_and(|(pos, _, _)| *pos == last) {
            None
        } else {
            if history.len() >= MAX_BLOCKS {
                return Err(EpochError::Conflict);
            }
            Some(Anchor {
                position: last,
                insertion: insertion(last),
                digest: anchor_at(last)?,
            })
        };
        Ok(Replay {
            history,
            pending,
            remaining,
        })
    }

    pub(crate) async fn persist(&self, block: PendingBlock) -> Result<(), EpochError> {
        #[derive(Serialize)]
        struct Put<'a> {
            #[serde(flatten)]
            session: &'a super::EpochSession,
            execution: &'a super::EpochExecution,
            #[serde(flatten)]
            block: PendingBlock,
        }
        let request = Put {
            session: &self.session,
            execution: &self.execution,
            block,
        };
        let receipt: Receipt = self.session_rpc("put", request).await?;
        if receipt.version != 1 || !receipt.created {
            return Err(EpochError::Conflict);
        }
        Ok(())
    }
}
