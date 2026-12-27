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

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use anyhow::{Context, Result};
use chrono::{DateTime, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};

use crate::config::Settings;
use crate::domain::short_hash;
use crate::runtime_state::{atomic_write, read_json};
use crate::util::truncate_chars;

#[derive(Debug, Clone, Serialize, Deserialize)]
struct CachedPage {
    url: String,
    fetched_at: DateTime<Utc>,
    text: String,
}

#[derive(Debug, Clone, Default)]
pub struct SiteContext {
    pub text: String,
    pub stale: bool,
    pub warnings: Vec<String>,
}

#[derive(Clone)]
pub struct SiteCache {
    dir: PathBuf,
    urls: Vec<String>,
    refresh_after: Duration,
    max_chars: usize,
    /// URLs whose last refresh failed, and the moment they may be tried again. A dead site must
    /// not cost every assessment its full fetch timeout.
    retry_after: Arc<Mutex<BTreeMap<String, DateTime<Utc>>>>,
}

/// How long a failed site refresh is left alone. The cached text, if any, is used meanwhile.
const FAILURE_BACKOFF_SECONDS: i64 = 300;

impl SiteCache {
    pub fn from_settings(settings: &Settings) -> Self {
        Self {
            dir: settings.website_cache_dir(),
            urls: settings.triage.website_urls.clone(),
            refresh_after: Duration::from_secs(settings.triage.website_refresh_hours.max(1) * 3600),
            max_chars: settings.triage.website_max_chars,
            retry_after: Arc::new(Mutex::new(BTreeMap::new())),
        }
    }

    pub fn new(dir: PathBuf, urls: Vec<String>, refresh_after: Duration, max_chars: usize) -> Self {
        Self {
            dir,
            urls,
            refresh_after,
            max_chars,
            retry_after: Arc::new(Mutex::new(BTreeMap::new())),
        }
    }

    pub async fn context(&self, force_refresh: bool) -> SiteContext {
        let mut context = SiteContext::default();
        if self.urls.is_empty() {
            return context;
        }
        let mut blocks = Vec::new();
        for url in &self.urls {
            let cached = self.read_cached(url).ok().flatten();
            let stale = cached
                .as_ref()
                .map(|page| age(page.fetched_at) > self.refresh_after)
                .unwrap_or(true);
            let backing_off = !force_refresh
                && self
                    .retry_after
                    .lock()
                    .ok()
                    .and_then(|retry| retry.get(url).copied())
                    .is_some_and(|until| until > Utc::now());
            let page = if backing_off {
                if cached.is_some() {
                    context.stale = true;
                }
                context.warnings.push(format!(
                    "official site refresh for {url} is backing off after a failure; using cached text if present"
                ));
                cached
            } else if force_refresh || stale {
                match fetch_page(url).await {
                    Ok(text) => {
                        if let Ok(mut retry) = self.retry_after.lock() {
                            retry.remove(url);
                        }
                        let page = CachedPage {
                            url: url.clone(),
                            fetched_at: Utc::now(),
                            text,
                        };
                        if let Err(error) = self.write_cached(&page) {
                            context
                                .warnings
                                .push(format!("site cache write failed for {url}: {error:#}"));
                        }
                        Some(page)
                    }
                    Err(error) => {
                        if let Ok(mut retry) = self.retry_after.lock() {
                            retry.insert(
                                url.clone(),
                                Utc::now() + chrono::Duration::seconds(FAILURE_BACKOFF_SECONDS),
                            );
                        }
                        if let Some(page) = cached {
                            context.stale = true;
                            context.warnings.push(format!(
                                "official site refresh failed for {url}; using cached text: {error:#}"
                            ));
                            Some(page)
                        } else {
                            context
                                .warnings
                                .push(format!("official site unavailable for {url}: {error:#}"));
                            None
                        }
                    }
                }
            } else {
                cached
            };
            if let Some(page) = page {
                blocks.push(format!(
                    "### {}\n\nFetched: {}\n\n{}",
                    page.url, page.fetched_at, page.text
                ));
            }
        }
        if !blocks.is_empty() {
            context.text = truncate_chars(&blocks.join("\n\n"), self.max_chars);
        }
        context
    }

    fn read_cached(&self, url: &str) -> Result<Option<CachedPage>> {
        let path = self.cache_path(url);
        if !path.is_file() {
            return Ok(None);
        }
        Ok(Some(read_json(&path)?))
    }

    fn write_cached(&self, page: &CachedPage) -> Result<()> {
        let path = self.cache_path(&page.url);
        let bytes = serde_json::to_vec_pretty(page)?;
        atomic_write(&path, &bytes)
    }

    fn cache_path(&self, url: &str) -> PathBuf {
        self.dir.join(format!("{}.json", short_hash(url)))
    }
}

async fn fetch_page(url: &str) -> Result<String> {
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(20))
        .user_agent("pc-mate/0.1")
        .build()
        .context("build HTTP client")?;
    let response = client
        .get(url)
        .send()
        .await
        .with_context(|| format!("GET {url}"))?;
    let status = response.status();
    if !status.is_success() {
        anyhow::bail!("GET {url} returned {status}");
    }
    let html = response
        .text()
        .await
        .with_context(|| format!("read response body from {url}"))?;
    Ok(strip_html(&html))
}

fn age(fetched_at: DateTime<Utc>) -> Duration {
    let seconds = (Utc::now() - fetched_at).num_seconds().max(0) as u64;
    Duration::from_secs(seconds)
}

pub fn strip_html(html: &str) -> String {
    static SCRIPT: OnceLock<Regex> = OnceLock::new();
    static TAGS: OnceLock<Regex> = OnceLock::new();
    static BLOCK: OnceLock<Regex> = OnceLock::new();
    let script = SCRIPT.get_or_init(|| {
        Regex::new(r"(?is)<(script|style|noscript)[^>]*>.*?</(script|style|noscript)>").unwrap()
    });
    let tags = TAGS.get_or_init(|| Regex::new(r"(?is)<[^>]+>").unwrap());
    let block = BLOCK.get_or_init(|| {
        Regex::new(r"(?is)</?(p|div|section|article|li|br|tr|h[1-6]|pre|code|table|ul|ol)[^>]*>")
            .unwrap()
    });

    let without_scripts = script.replace_all(html, " ");
    let with_breaks = block.replace_all(&without_scripts, "\n");
    let without_tags = tags.replace_all(&with_breaks, " ");
    let decoded = decode_entities(&without_tags);
    let mut lines = Vec::new();
    let mut blank = false;
    for raw in decoded.lines() {
        let line = raw.split_whitespace().collect::<Vec<_>>().join(" ");
        if line.is_empty() {
            if !blank && !lines.is_empty() {
                lines.push(String::new());
            }
            blank = true;
        } else {
            lines.push(line);
            blank = false;
        }
    }
    while lines.last().map(|line| line.is_empty()).unwrap_or(false) {
        lines.pop();
    }
    lines.join("\n")
}

fn decode_entities(text: &str) -> String {
    let mut output = String::with_capacity(text.len());
    let mut chars = text.char_indices().peekable();
    while let Some((index, ch)) = chars.next() {
        if ch != '&' {
            output.push(ch);
            continue;
        }
        let start = index + 1;
        let mut end = None;
        for (offset, next) in chars.clone() {
            if next == ';' {
                end = Some(offset);
                break;
            }
            if offset - start > 12 {
                break;
            }
        }
        let Some(end) = end else {
            output.push(ch);
            continue;
        };
        let entity = &text[start..end];
        let decoded = match entity {
            "amp" => Some('&'),
            "lt" => Some('<'),
            "gt" => Some('>'),
            "quot" => Some('"'),
            "apos" | "#39" => Some('\''),
            "nbsp" => Some(' '),
            _ if entity.starts_with("#x") || entity.starts_with("#X") => {
                u32::from_str_radix(&entity[2..], 16)
                    .ok()
                    .and_then(char::from_u32)
            }
            _ if entity.starts_with('#') => {
                entity[1..].parse::<u32>().ok().and_then(char::from_u32)
            }
            _ => None,
        };
        if let Some(decoded) = decoded {
            output.push(decoded);
            while let Some((offset, _)) = chars.peek() {
                if *offset <= end {
                    chars.next();
                } else {
                    break;
                }
            }
        } else {
            output.push(ch);
        }
    }
    output
}

pub fn cache_file_for(dir: &Path, url: &str) -> PathBuf {
    dir.join(format!("{}.json", short_hash(url)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strips_html_and_decodes_entities() {
        let html = "<html><head><style>bad{}</style></head><body><h1>Hello &amp; world</h1><p>A&nbsp;B</p><script>ignored</script></body></html>";
        let text = strip_html(html);
        assert!(text.contains("Hello & world"));
        assert!(text.contains("A B"));
        assert!(!text.contains("ignored"));
        assert!(!text.contains('<'));
    }

    #[test]
    fn cache_path_is_stable() {
        let dir = Path::new("/tmp");
        let first = cache_file_for(dir, "https://example.com");
        let second = cache_file_for(dir, "https://example.com");
        assert_eq!(first, second);
    }

    #[tokio::test]
    async fn a_site_that_failed_is_not_fetched_again_during_the_backoff() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let attempts = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&attempts);
        let server = tokio::spawn(async move {
            loop {
                let Ok((socket, _)) = listener.accept().await else {
                    break;
                };
                counter.fetch_add(1, Ordering::SeqCst);
                // Closing without a response makes the request fail without a long timeout.
                drop(socket);
            }
        });

        let temp = tempfile::tempdir().unwrap();
        let site = SiteCache::new(
            temp.path().to_path_buf(),
            vec![format!("http://{address}/")],
            Duration::from_secs(1),
            10_000,
        );
        let first = site.context(false).await;
        assert!(!first.warnings.is_empty(), "the first fetch failed");
        let second = site.context(false).await;
        assert!(
            second
                .warnings
                .iter()
                .any(|warning| warning.contains("backing off")),
            "the second call must report the backoff: {:?}",
            second.warnings
        );
        assert_eq!(
            attempts.load(Ordering::SeqCst),
            1,
            "the failed URL must not be fetched again inside the backoff window"
        );
        server.abort();
    }
}
