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

//! Memory accounting for model calls. Units are KiB, shared with the prefix,
//! capture and independent response owners.

use axum::{
    body::{Body, Bytes},
    http::StatusCode,
    response::Response,
};
use bytes::BytesMut;
use http_body_util::BodyExt;
use pc_gateway_core::SharedMemoryBudget;
use pc_gateway_transport::MemoryPool;
use std::{path::Path, sync::Arc, time::Duration};
use tokio::sync::{OwnedSemaphorePermit, Semaphore};

const KIB: usize = 1024;
// The typed parser, history/steering, canonical request and wire renderer can
// simultaneously retain several copies of a string-heavy request.
const INPUT_COPIES: usize = 10;
// Managed calls can also retain the model payload, its check DTO and two
// copies of the serialized check with JSON quotes and escapes doubled.
const CHECK_COPIES: usize = 6;
const UPLOAD_IDLE: Duration = Duration::from_secs(180);

/// Best-effort delivery of the size error to a peer already writing the body.
/// Bound connection time and do not accumulate any of the rejected payload.
pub(crate) async fn drain_rejected(mut body: Body) {
    let _ = tokio::time::timeout(Duration::from_millis(500), async move {
        while let Some(Ok(_)) = body.frame().await {}
    })
    .await;
}

pub(crate) struct MemoryBudget {
    capacity: usize,
    independent: bool,
    pub(crate) shared: Arc<SharedMemoryBudget>,
}

impl MemoryBudget {
    pub(crate) fn detect(independent: bool) -> Self {
        // The kernel may expose host RAM inside a much smaller container. Also
        // walk ancestors for hosts that mount the root cgroup inside a slice.
        let host = std::fs::read_to_string("/proc/meminfo").ok().and_then(|s| {
            s.lines().find_map(|l| {
                let mut fields = l.strip_prefix("MemAvailable:")?.split_whitespace();
                fields.next()?.parse::<usize>().ok()?.checked_mul(KIB)
            })
        });
        #[cfg(target_os = "macos")]
        let host = host.or_else(|| {
            // SAFETY: sysconf reads a numeric kernel setting with no pointer arguments.
            let read = |key| usize::try_from(unsafe { libc::sysconf(key) }).ok();
            read(libc::_SC_PHYS_PAGES)?.checked_mul(read(libc::_SC_PAGESIZE)?)
        });
        // Without host data allow only one maximum-size managed input at a
        // time, leaving room in the pool for ordinary requests.
        let fallback_mib = if independent { 1024 } else { 512 };
        let host = host.unwrap_or(fallback_mib * 1024 * KIB);
        let available = cgroup_available().map_or(host, |budget| budget.min(host));
        Self::new(available, independent)
    }

    fn new(available: usize, independent: bool) -> Self {
        // Leave headroom for non-model requests, connection I/O, the allocator
        // and the rest of the deployment. No fixed minimum or exclusive loan.
        let capacity = (available / 3 / KIB)
            .min(Semaphore::MAX_PERMITS)
            .min(u32::MAX as usize);
        let permits = Arc::new(Semaphore::new(capacity));
        Self {
            capacity,
            independent,
            shared: Arc::new(SharedMemoryBudget::new(permits)),
        }
    }

    fn input_copies(&self) -> usize {
        if self.independent {
            INPUT_COPIES
        } else {
            INPUT_COPIES + CHECK_COPIES
        }
    }

    pub(crate) fn max_input_bytes(&self) -> usize {
        (self.capacity / self.input_copies()).saturating_mul(KIB)
    }

    fn reserve(
        &self,
        held: &mut Option<OwnedSemaphorePermit>,
        bytes: usize,
    ) -> Result<(), CapacityError> {
        let units = bytes.div_ceil(KIB);
        if units > self.capacity {
            return Err(CapacityError::TooLarge);
        }
        let amount =
            units.saturating_sub(held.as_ref().map_or(0, OwnedSemaphorePermit::num_permits));
        if amount != 0 {
            let extra = self
                .shared
                .clone()
                .try_reserve(amount as u32)
                .map_err(|_| CapacityError::Busy)?;
            if let Some(held) = held {
                held.merge(extra);
            } else {
                *held = Some(extra);
            }
        }
        Ok(())
    }

    pub(crate) fn reserve_prefix(
        &self,
        bytes: usize,
    ) -> Result<Option<OwnedSemaphorePermit>, CapacityError> {
        let mut held = None;
        self.reserve(&mut held, bytes.saturating_mul(self.input_copies()))?;
        Ok(held)
    }

    pub(crate) async fn read(
        &self,
        mut body: Body,
        declared: Option<usize>,
        limit: usize,
        expect_continue: bool,
    ) -> Result<(Bytes, Option<OwnedSemaphorePermit>), CapacityError> {
        let mut held = match self.reserve_prefix(declared.unwrap_or_default()) {
            Ok(held) => held,
            Err(error) => {
                if !expect_continue {
                    drain_rejected(body).await;
                }
                return Err(error);
            }
        };
        let mut bytes = BytesMut::new();
        let mut structure = Structure::default();
        loop {
            // Managed calls retain the connection owner's absolute deadline.
            let next = if self.independent {
                tokio::time::timeout(UPLOAD_IDLE, body.frame())
                    .await
                    .map_err(|_| CapacityError::Stalled)?
            } else {
                body.frame().await
            };
            let Some(frame) = next else { break };
            let Ok(data) = frame.map_err(|_| CapacityError::Body)?.into_data() else {
                continue;
            };
            let len = bytes.len().saturating_add(data.len());
            if len > limit || len > self.max_input_bytes() {
                drop(bytes);
                drop(held);
                drain_rejected(body).await;
                return Err(CapacityError::TooLarge);
            }
            structure.observe(&data);
            if let Err(error) = self.reserve(
                &mut held,
                len.max(declared.unwrap_or_default())
                    .saturating_mul(self.input_copies())
                    .saturating_add(structure.cost),
            ) {
                drop(bytes);
                drop(held);
                drain_rejected(body).await;
                return Err(error);
            }
            bytes.extend_from_slice(&data);
        }
        Ok((bytes.freeze(), held))
    }
}

// Dense JSON can expand much more than a Base64 image. Count structural
// delimiters outside strings across HTTP chunks before allocating a JSON tree.
#[derive(Default)]
struct Structure {
    in_string: bool,
    escape: bool,
    cost: usize,
}

impl Structure {
    fn observe(&mut self, data: &[u8]) {
        for byte in data {
            if self.escape {
                self.escape = false;
            } else if *byte == b'"' {
                self.in_string = !self.in_string;
            } else if self.in_string {
                self.escape = *byte == b'\\';
            } else {
                self.cost = self.cost.saturating_add(match byte {
                    b'[' | b',' => 192,
                    b'{' => 1024,
                    _ => 0,
                });
            }
        }
    }
}

#[derive(Debug)]
pub(crate) enum CapacityError {
    TooLarge,
    Busy,
    Body,
    Stalled,
}

impl CapacityError {
    pub(crate) fn response(self) -> Response {
        use crate::middleware::reject;
        match self {
            Self::TooLarge => reject(
                StatusCode::PAYLOAD_TOO_LARGE,
                "request_body_too_large",
                "Request exceeds the model input or memory limit",
            ),
            Self::Busy => reject(
                StatusCode::SERVICE_UNAVAILABLE,
                "capacity_busy",
                "Memory is in use by other requests",
            ),
            Self::Body => reject(
                StatusCode::BAD_REQUEST,
                "invalid_body",
                "Incomplete request body",
            ),
            Self::Stalled => reject(
                StatusCode::REQUEST_TIMEOUT,
                "upload_timeout",
                "Request upload stalled",
            ),
        }
    }
}

fn cgroup_available() -> Option<usize> {
    let membership = std::fs::read_to_string("/proc/self/cgroup").unwrap_or_default();
    let mut min = None;
    for (root, maximum, usage, v2) in [
        ("/sys/fs/cgroup", "memory.max", "memory.current", true),
        (
            "/sys/fs/cgroup/memory",
            "memory.limit_in_bytes",
            "memory.usage_in_bytes",
            false,
        ),
    ] {
        let root = Path::new(root);
        let group = membership
            .lines()
            .find_map(|line| {
                let mut parts = line.splitn(3, ':');
                let _ = parts.next()?;
                let controller = parts.next()?;
                let path = parts.next()?;
                let matches = if v2 {
                    controller.is_empty()
                } else {
                    controller.split(',').any(|c| c == "memory")
                };
                (matches && !path.contains("..")).then(|| path.trim_start_matches('/'))
            })
            .unwrap_or("");
        let path = root.join(group);
        for directory in path.ancestors().take_while(|p| p.starts_with(root)) {
            let read = |name| {
                std::fs::read_to_string(directory.join(name))
                    .ok()?
                    .trim()
                    .parse::<usize>()
                    .ok()
            };
            if let Some(limit) = read(maximum) {
                // The cgroup's reclaimable page cache is not private application
                // memory. In a small container it can account for most usage.
                let cache_key = if v2 {
                    "inactive_file"
                } else {
                    "total_inactive_file"
                };
                let inactive = std::fs::read_to_string(directory.join("memory.stat"))
                    .ok()
                    .and_then(|s| {
                        s.lines().find_map(|line| {
                            let (name, value) = line.split_once(' ')?;
                            if name != cache_key {
                                return None;
                            }
                            value.parse::<usize>().ok()
                        })
                    })
                    .unwrap_or_default();
                let remaining =
                    limit.saturating_sub(read(usage).unwrap_or_default().saturating_sub(inactive));
                min = Some(min.map_or(remaining, |prev: usize| prev.min(remaining)));
            }
        }
    }
    min
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn reservations_cover_declared_and_streamed_bodies_and_release_after_use() {
        let budget = MemoryBudget::new(256 * 1024 * KIB, true);
        let oversized = 300 * 1024 * KIB;
        assert!(matches!(
            budget
                .read(Body::empty(), Some(oversized), usize::MAX, false)
                .await,
            Err(CapacityError::TooLarge)
        ));
        let chunk = bytes::Bytes::from(vec![b'x'; 5 * 1024 * KIB]);
        let first = budget
            .read(Body::from(chunk.clone()), None, usize::MAX, false)
            .await
            .ok()
            .unwrap();
        assert!(matches!(
            budget
                .read(Body::from(chunk.clone()), None, usize::MAX, false)
                .await,
            Err(CapacityError::Busy)
        ));
        drop(first);
        assert!(budget
            .read(Body::from(chunk), None, usize::MAX, false)
            .await
            .is_ok());
        assert!(matches!(
            budget
                .read(Body::from(",".repeat(512 * KIB)), None, usize::MAX, false)
                .await,
            Err(CapacityError::TooLarge)
        ));
        let _all = budget
            .shared
            .clone()
            .try_reserve(budget.capacity as u32)
            .unwrap();
        assert!(budget.shared.try_reserve(1).is_err());
    }

    #[tokio::test]
    async fn managed_checks_share_capacity_across_declared_and_chunked_requests() {
        let budget = MemoryBudget::new(96 * 1024 * KIB, false);
        let chunk = Bytes::from(vec![b'x'; 1536 * KIB]);
        let first = budget
            .read(
                Body::from(chunk.clone()),
                Some(chunk.len()),
                usize::MAX,
                false,
            )
            .await
            .expect("a single request fits with its check envelope");
        assert!(matches!(
            budget
                .read(Body::from(chunk.clone()), None, usize::MAX, false)
                .await,
            Err(CapacityError::Busy)
        ));
        assert!(budget
            .read(Body::from("{}"), Some(2), usize::MAX, false)
            .await
            .is_ok());
        drop(first);
        assert!(budget
            .read(Body::from(chunk), None, usize::MAX, false)
            .await
            .is_ok());
        assert!(matches!(
            budget
                .read(Body::empty(), Some(3 * 1024 * KIB), usize::MAX, true)
                .await,
            Err(CapacityError::TooLarge)
        ));
    }

    #[test]
    fn quotes_and_escapes_can_span_chunks() {
        let mut structure = Structure::default();
        structure.observe(b"[\"a\\");
        structure.observe(b"\"b,{\",{}]");
        assert_eq!(structure.cost, 192 * 2 + 1024);
    }
}
