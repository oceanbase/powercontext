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

//! Read the running Gateway's process counters without loading any credentials.

use serde::Serialize;
use std::collections::HashMap;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};
use std::time::Duration;

const INVALID: &str = "Missing or invalid Gateway cache counters. Check PC_GATEWAY_LISTEN and the running Gateway version.";

pub(crate) async fn show(json: bool) -> Result<(), &'static str> {
    let mut addr = crate::authentication::listener()?;
    if addr.ip().is_unspecified() {
        addr.set_ip(if addr.is_ipv4() {
            IpAddr::V4(Ipv4Addr::LOCALHOST)
        } else {
            IpAddr::V6(Ipv6Addr::LOCALHOST)
        });
    }
    let mut response = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(5))
        .build()
        .map_err(|_| "Could not initialize the metrics client.")?
        .get(format!("http://{addr}/gateway/metrics"))
        .send()
        .await
        .map_err(|_| "Cannot reach the Gateway. Check that it is running and set PC_GATEWAY_LISTEN to its address.")?;
    if response.status() != reqwest::StatusCode::OK {
        return Err(
            "Gateway metrics request failed. Check PC_GATEWAY_LISTEN and /gateway/metrics.",
        );
    }
    let mut body = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(|_| INVALID)? {
        if body.len() + chunk.len() > 2 * 1024 * 1024 {
            return Err("Gateway metrics response exceeds 2 MiB.");
        }
        body.extend_from_slice(&chunk);
    }
    let report = parse(std::str::from_utf8(&body).map_err(|_| INVALID)?)?;
    if json {
        println!("{}", serde_json::json!(report));
    } else {
        report.print();
    }
    Ok(())
}

#[derive(Serialize)]
struct Report {
    local: Local,
    provider: Provider,
}

#[derive(Serialize)]
struct Local {
    hit_replay: u64,
    prepared: u64,
    empty: u64,
    failed: u64,
    skipped: u64,
}

#[derive(Serialize)]
struct Provider {
    complete: u64,
    read_known: u64,
    hit: u64,
    paired: u64,
    input_tokens: Option<u64>,
    cached_tokens: Option<u64>,
    hit_rate: Option<f64>,
    token_share: Option<f64>,
    usage_coverage: Option<f64>,
}

fn ratio(value: u64, total: u64) -> Option<f64> {
    (total > 0 && value <= total).then(|| value as f64 / total as f64)
}

// Match the Gateway's own OpenMetrics labels. Preparation series are seeded
// at startup. Provider series appear lazily, separately for each purpose.
fn parse(text: &str) -> Result<Report, &'static str> {
    if !text.trim_end().ends_with("# EOF") {
        return Err(INVALID);
    }
    let mut samples = HashMap::new();
    for line in text
        .lines()
        .filter_map(|l| l.strip_prefix("powercontext_gateway_"))
    {
        let Some((key, count)) = line.split_once(' ') else {
            continue;
        };
        let Some(label) = key
            .strip_prefix("prepare_total{result=\"")
            .or_else(|| {
                key.strip_prefix("provider_cache_responses_total{purpose=\"main\",population=\"")
            })
            .or_else(|| {
                key.strip_prefix("provider_cache_tokens_total{purpose=\"main\",direction=\"")
            })
            .and_then(|v| v.strip_suffix("\"}"))
        else {
            continue;
        };
        let value: u64 = count.parse().map_err(|_| INVALID)?;
        if samples.insert(label, value).is_some() {
            return Err(INVALID);
        }
    }
    let required = |name: &str| samples.get(name).copied().ok_or(INVALID);
    let provider = |name: &str| samples.get(name).copied().unwrap_or_default();
    let (complete, read_known, hit, paired) = (
        provider("complete"),
        provider("read_known"),
        provider("hit"),
        provider("paired"),
    );
    let input_tokens = (paired > 0).then(|| required("input")).transpose()?;
    let cached_tokens = (paired > 0).then(|| required("cache_read")).transpose()?;
    Ok(Report {
        local: Local {
            hit_replay: required("hit_replay")?,
            prepared: required("prepared")?,
            empty: required("empty")?,
            failed: required("failed")?,
            skipped: required("skipped")?,
        },
        provider: Provider {
            complete,
            read_known,
            hit,
            paired,
            input_tokens,
            cached_tokens,
            hit_rate: ratio(hit, read_known),
            token_share: cached_tokens
                .zip(input_tokens)
                .and_then(|(n, d)| ratio(n, d)),
            usage_coverage: ratio(paired, complete),
        },
    })
}

impl Report {
    fn print(&self) {
        let l = &self.local;
        let p = &self.provider;
        let percent =
            |v: Option<f64>| v.map_or_else(|| "unknown".into(), |x| format!("{:.1}%", x * 100.0));
        println!("Gateway cache since startup");
        println!(
            "Local replays       {} (includes cached empty results)",
            l.hit_replay
        );
        println!(
            "Preparation         {} prepared, {} empty, {} failed, {} skipped",
            l.prepared, l.empty, l.failed, l.skipped
        );
        println!(
            "Provider hits       {} ({} of {} main responses with known cache reads)",
            percent(p.hit_rate),
            p.hit,
            p.read_known
        );
        match (p.cached_tokens, p.input_tokens) {
            (Some(n), Some(d)) => println!(
                "Cached input        {} ({n} of {d} tokens)",
                percent(p.token_share)
            ),
            _ => println!("Cached input        unknown"),
        }
        println!(
            "Usage coverage      {} ({} of {} complete main responses report paired usage)",
            percent(p.usage_coverage),
            p.paired,
            p.complete
        );
        if p.complete == 0 {
            println!("Send a model request through this Gateway and check again.");
        } else {
            if p.paired == 0 {
                println!("Check whether the provider returns input and cached token counts.");
            }
            if l.hit_replay == 0 {
                println!("Use a stable X-PowerContext-Conversation-ID and full history across tool calls. Check PC_GATEWAY_INJECTION.");
            }
        }
    }
}
