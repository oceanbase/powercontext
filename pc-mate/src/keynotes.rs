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

use std::collections::BTreeSet;
use std::fs::OpenOptions;
use std::io::Write;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use chrono::{DateTime, Duration, Utc};
use serde::Serialize;

use crate::config::{KeynotesConfig, Settings};
use crate::runtime_state::atomic_write;

#[derive(Debug, Clone)]
pub struct LessonEntry {
    pub title: String,
    pub bullets: Vec<String>,
    pub seen: u32,
    pub last_seen: Option<String>,
    pub section: String,
}

#[derive(Debug, Clone)]
pub enum Item {
    Prose(String),
    Entry(LessonEntry),
}

#[derive(Debug, Clone)]
pub struct Section {
    pub heading: String,
    pub items: Vec<Item>,
}

#[derive(Debug, Clone)]
pub struct KeynotesDoc {
    pub reviewed_through: Option<(String, String)>,
    pub intro: String,
    pub sections: Vec<Section>,
}

#[derive(Debug, Clone, Serialize)]
pub struct KeynotesStats {
    pub exists: bool,
    pub path: String,
    pub total_lines: usize,
    pub max_lines: usize,
    pub over_budget: bool,
    pub entry_count: usize,
    pub promotion_candidates: Vec<String>,
    pub stale_candidates: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct PruneReport {
    pub before_lines: usize,
    pub after_lines: usize,
    pub merged: usize,
    pub promoted: Vec<String>,
    pub archived: Vec<String>,
    pub changed: bool,
    pub dry_run: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct RecordResult {
    pub action: String,
    pub rule: String,
    pub seen: u32,
    pub promotion_ready: bool,
}

const DEFAULT_INTRO: &str = "# Keynotes

Operational rules learned from this repository's work. Read this before changing code.

## How to use this file

- Each rule is actionable, followed by why it must hold and the concrete observation (file, log, or behavior) that produced it. A rule you cannot tie to an observation does not belong here.
- `Seen N×` counts separate tasks. Rules seen 3+ times promote to `AGENTS.md`.
- Keep this file concise and under its line budget: merge duplicates and archive stale singletons.";

pub struct KeynotesManager {
    path: PathBuf,
    promote_path: PathBuf,
    history_path: PathBuf,
    archive_path: PathBuf,
    config: KeynotesConfig,
    checkout: PathBuf,
}

impl KeynotesManager {
    pub fn from_settings(settings: &Settings) -> Self {
        Self {
            path: settings.keynotes_path(),
            promote_path: settings.promote_path(),
            history_path: settings.state_dir.join("keynotes").join("history.jsonl"),
            archive_path: settings.state_dir.join("keynotes").join("archive.md"),
            config: settings.keynotes.clone(),
            checkout: settings.checkout.clone(),
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn read(&self) -> Result<Option<String>> {
        match std::fs::read_to_string(&self.path) {
            Ok(text) => Ok(Some(text)),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(None),
            Err(error) => Err(error).with_context(|| format!("read {}", self.path.display())),
        }
    }

    pub fn stats(&self, now: DateTime<Utc>) -> Result<KeynotesStats> {
        let raw = self.read()?;
        let Some(raw) = raw else {
            return Ok(KeynotesStats {
                exists: false,
                path: self.path.display().to_string(),
                total_lines: 0,
                max_lines: self.config.max_lines,
                over_budget: false,
                entry_count: 0,
                promotion_candidates: Vec::new(),
                stale_candidates: Vec::new(),
            });
        };
        let doc = parse(&raw);
        let entries = entries(&doc);
        let total_lines = raw.lines().count();
        let cutoff = (now - Duration::days(self.config.stale_days as i64))
            .date_naive()
            .to_string();
        let mut promotion_candidates = Vec::new();
        let mut stale_candidates = Vec::new();
        for entry in &entries {
            if entry.seen >= self.config.promote_threshold as u32 {
                promotion_candidates.push(entry.title.clone());
            }
            if entry.seen == 1
                && entry
                    .last_seen
                    .as_ref()
                    .map(|value| value.as_str() < cutoff.as_str())
                    .unwrap_or(false)
            {
                stale_candidates.push(entry.title.clone());
            }
        }
        Ok(KeynotesStats {
            exists: true,
            path: self.path.display().to_string(),
            total_lines,
            max_lines: self.config.max_lines,
            over_budget: total_lines > self.config.max_lines,
            entry_count: entries.len(),
            promotion_candidates,
            stale_candidates,
        })
    }

    pub fn summary_for_prompt(&self, max_entries: usize) -> Result<Vec<String>> {
        let Some(raw) = self.read()? else {
            return Ok(Vec::new());
        };
        let doc = parse(&raw);
        let mut entries = entries(&doc);
        entries.sort_by(|a, b| {
            b.seen
                .cmp(&a.seen)
                .then_with(|| b.last_seen.cmp(&a.last_seen))
        });
        entries.truncate(max_entries);
        Ok(entries
            .into_iter()
            .map(|entry| {
                let reason = entry
                    .bullets
                    .first()
                    .map(|bullet| bullet.trim_start_matches('-').trim().replace('\n', " "))
                    .unwrap_or_default();
                if reason.is_empty() {
                    format!("- [{}×] **{}**", entry.seen, entry.title)
                } else {
                    format!(
                        "- [{}×] **{}** — {}",
                        entry.seen,
                        entry.title,
                        crate::util::truncate_chars(&reason, 140)
                    )
                }
            })
            .collect())
    }

    pub fn record(
        &self,
        rule: &str,
        why: &str,
        evidence: &str,
        section: &str,
        work_item_id: Option<&str>,
    ) -> Result<RecordResult> {
        let today = Utc::now().date_naive().to_string();
        let title = ensure_period(rule);
        if title.is_empty() {
            anyhow::bail!("keynote rule is empty");
        }
        let raw = self.read()?;
        let mut doc = parse(raw.as_deref().unwrap_or(DEFAULT_INTRO));
        let mut evidence_text = why.trim().to_string();
        if !evidence.trim().is_empty() {
            if !evidence_text.is_empty() {
                evidence_text.push(' ');
            }
            evidence_text.push_str("Evidence: ");
            evidence_text.push_str(evidence.trim());
        }
        let bullet = format_bullet(&evidence_text);

        let mut matched: Option<(String, u32)> = None;
        'outer: for section in &mut doc.sections {
            for item in &mut section.items {
                let Item::Entry(entry) = item else {
                    continue;
                };
                if !same_rule(&entry.title, &title) {
                    continue;
                }
                entry.seen += 1;
                entry.last_seen = Some(today.clone());
                if !bullet.is_empty() {
                    let normalized = normalize(&bullet);
                    let exists = entry
                        .bullets
                        .iter()
                        .any(|existing| normalize(existing) == normalized);
                    if !exists {
                        entry.bullets.push(bullet.clone());
                    }
                }
                matched = Some((entry.title.clone(), entry.seen));
                break 'outer;
            }
        }
        if let Some((rule, seen)) = matched {
            self.write_doc(&doc)?;
            self.history(&serde_json::json!({
                "at": Utc::now().to_rfc3339(),
                "action": "bumped",
                "rule": rule,
                "seen": seen,
                "workItemId": work_item_id,
            }))?;
            return Ok(RecordResult {
                action: "bumped".into(),
                rule,
                seen,
                promotion_ready: seen >= self.config.promote_threshold as u32,
            });
        }

        let section_name = if section.trim().is_empty() {
            "Implementation lessons"
        } else {
            section.trim()
        };
        let target = if let Some(existing) = doc
            .sections
            .iter_mut()
            .find(|section| section.heading.eq_ignore_ascii_case(section_name))
        {
            existing
        } else {
            let position = doc
                .sections
                .iter()
                .position(|section| {
                    section
                        .heading
                        .to_ascii_lowercase()
                        .starts_with("open work")
                })
                .unwrap_or(doc.sections.len());
            doc.sections.insert(
                position,
                Section {
                    heading: section_name.to_string(),
                    items: Vec::new(),
                },
            );
            &mut doc.sections[position]
        };
        let entry = LessonEntry {
            title: title.clone(),
            bullets: if bullet.is_empty() {
                Vec::new()
            } else {
                vec![bullet]
            },
            seen: 1,
            last_seen: Some(today),
            section: target.heading.clone(),
        };
        target.items.push(Item::Entry(entry));
        self.write_doc(&doc)?;
        self.history(&serde_json::json!({
            "at": Utc::now().to_rfc3339(),
            "action": "added",
            "rule": title,
            "seen": 1,
            "workItemId": work_item_id,
        }))?;
        Ok(RecordResult {
            action: "added".into(),
            rule: title,
            seen: 1,
            promotion_ready: 1 >= self.config.promote_threshold as u32,
        })
    }

    pub fn record_no_lesson(&self, work_item_id: &str, reason: &str) -> Result<()> {
        self.history(&serde_json::json!({
            "at": Utc::now().to_rfc3339(),
            "action": "no_lesson",
            "workItemId": work_item_id,
            "reason": reason,
        }))
    }

    pub fn due_for_prune(&self, last: Option<DateTime<Utc>>, now: DateTime<Utc>) -> Result<bool> {
        let stats = self.stats(now)?;
        if !stats.exists {
            return Ok(false);
        }
        if stats.over_budget {
            return Ok(true);
        }
        Ok(last
            .map(|value| now - value >= Duration::days(self.config.prune_interval_days as i64))
            .unwrap_or(true))
    }

    /// Prune the keynotes and promote rules into the checkout.
    ///
    /// This is the manual path (`pc-mate keynotes prune`): the operator asked for the checkout
    /// write. The scheduled path must use [`Self::prune_scheduled`].
    pub fn prune(&self, dry_run: bool, now: DateTime<Utc>) -> Result<PruneReport> {
        self.prune_with(dry_run, true, now)
    }

    /// Prune the keynotes without writing repository instructions.
    ///
    /// A scheduled run has no approval behind it, so promotion candidates stay in `keynotes.md`
    /// (already under the state directory) for a person to promote deliberately.
    pub fn prune_scheduled(&self, now: DateTime<Utc>) -> Result<PruneReport> {
        self.prune_with(false, false, now)
    }

    fn prune_with(&self, dry_run: bool, promote: bool, now: DateTime<Utc>) -> Result<PruneReport> {
        let Some(raw) = self.read()? else {
            return Ok(PruneReport {
                before_lines: 0,
                after_lines: 0,
                merged: 0,
                promoted: Vec::new(),
                archived: Vec::new(),
                changed: false,
                dry_run,
            });
        };
        let before_lines = raw.lines().count();
        let mut doc = parse(&raw);
        let mut merged = 0usize;
        let mut promoted = Vec::new();
        let mut archived = Vec::new();
        let today = now.date_naive().to_string();

        dedupe(&mut doc, &mut merged);

        let mut promoted_entries = Vec::new();
        for section in &mut doc.sections {
            let mut keep = Vec::new();
            for item in section.items.drain(..) {
                match item {
                    Item::Entry(entry)
                        if promote && entry.seen >= self.config.promote_threshold as u32 =>
                    {
                        promoted.push(entry.title.clone());
                        promoted_entries.push(entry);
                    }
                    other => keep.push(other),
                }
            }
            section.items = keep;
        }

        if !promoted_entries.is_empty() {
            if !dry_run && !self.config.promote_to.trim().is_empty() {
                self.promote_entries(&promoted_entries, &today)?;
            }
            let heading = if self.config.promote_to.trim().is_empty() {
                "Promoted rules".to_string()
            } else {
                format!("Promoted to {}", self.config.promote_to)
            };
            let target = if let Some(section) = doc
                .sections
                .iter_mut()
                .find(|section| section.heading.eq_ignore_ascii_case(&heading))
            {
                section
            } else {
                doc.sections.push(Section {
                    heading: heading.clone(),
                    items: Vec::new(),
                });
                doc.sections.last_mut().unwrap()
            };
            let pointer = promoted_entries
                .iter()
                .map(|entry| {
                    format!(
                        "- **{}** (seen {}×, promoted {today})",
                        entry.title, entry.seen
                    )
                })
                .collect::<Vec<_>>()
                .join("\n");
            target.items.push(Item::Prose(pointer));
        }

        let cutoff = (now - Duration::days(self.config.stale_days as i64))
            .date_naive()
            .to_string();
        for section in &mut doc.sections {
            let mut keep = Vec::new();
            for item in section.items.drain(..) {
                match item {
                    Item::Entry(entry)
                        if entry.seen == 1
                            && entry
                                .last_seen
                                .as_ref()
                                .map(|value| value.as_str() < cutoff.as_str())
                                .unwrap_or(false) =>
                    {
                        archived.push(entry.title.clone());
                        self.archive_entry(&entry, "stale", &today, dry_run)?;
                    }
                    other => keep.push(other),
                }
            }
            section.items = keep;
        }
        doc.sections.retain(|section| !section.items.is_empty());

        if let Some(sha) = current_head_sha(&self.checkout) {
            doc.reviewed_through = Some((sha, today.clone()));
        }

        let mut rendered = render(&doc);
        while rendered.lines().count() > self.config.max_lines {
            let trimmed = trim_oldest_bullet(&mut doc, &now);
            if !trimmed {
                if let Some(entry) = lowest_value_entry(&doc) {
                    archived.push(entry.title.clone());
                    self.archive_entry(&entry, "line budget", &today, dry_run)?;
                    remove_entry(&mut doc, &entry.title);
                    doc.sections.retain(|section| !section.items.is_empty());
                } else {
                    break;
                }
            }
            rendered = render(&doc);
        }
        let after_lines = rendered.lines().count();
        let changed = rendered != raw;

        if !dry_run {
            if changed {
                atomic_write(&self.path, rendered.as_bytes())?;
            }
            if merged > 0 || !promoted.is_empty() || !archived.is_empty() {
                self.history(&serde_json::json!({
                    "at": now.to_rfc3339(),
                    "action": "pruned",
                    "beforeLines": before_lines,
                    "afterLines": after_lines,
                    "merged": merged,
                    "promoted": promoted,
                    "archived": archived,
                }))?;
            }
        }

        Ok(PruneReport {
            before_lines,
            after_lines,
            merged,
            promoted,
            archived,
            changed,
            dry_run,
        })
    }

    fn write_doc(&self, doc: &KeynotesDoc) -> Result<()> {
        atomic_write(&self.path, render(doc).as_bytes())
    }

    fn history(&self, value: &serde_json::Value) -> Result<()> {
        if let Some(parent) = self.history_path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let mut file = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.history_path)
            .with_context(|| format!("append {}", self.history_path.display()))?;
        writeln!(file, "{}", serde_json::to_string(value)?)?;
        Ok(())
    }

    fn archive_entry(
        &self,
        entry: &LessonEntry,
        reason: &str,
        date: &str,
        dry_run: bool,
    ) -> Result<()> {
        if dry_run {
            return Ok(());
        }
        if let Some(parent) = self.archive_path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let mut file = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.archive_path)
            .with_context(|| format!("append {}", self.archive_path.display()))?;
        writeln!(file, "<!-- archived {date}: {reason} -->")?;
        writeln!(file, "**{}**", entry.title)?;
        for bullet in &entry.bullets {
            writeln!(file, "{bullet}")?;
        }
        let seen_line = match &entry.last_seen {
            Some(last) => format!("- Seen {}× ({last}).", entry.seen),
            None => format!("- Seen {}×.", entry.seen),
        };
        writeln!(file, "{seen_line}\n")?;
        Ok(())
    }

    fn promote_entries(&self, entries: &[LessonEntry], today: &str) -> Result<()> {
        let existing = match std::fs::read_to_string(&self.promote_path) {
            Ok(text) => text,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                "# Storage Rules\n".to_string()
            }
            Err(error) => {
                return Err(error).with_context(|| format!("read {}", self.promote_path.display()))
            }
        };
        let normalized_existing = normalize(&existing);
        let blocks = entries
            .iter()
            .filter(|entry| !normalized_existing.contains(&normalize(&entry.title)))
            .map(|entry| {
                let mut block = format!("**{}**\n", entry.title);
                for bullet in &entry.bullets {
                    block.push_str(bullet);
                    block.push('\n');
                }
                block.push_str(&format!(
                    "- Promoted from `{}` after {}× ({}).",
                    self.path
                        .file_name()
                        .and_then(|value| value.to_str())
                        .unwrap_or("keynotes.md"),
                    entry.seen,
                    today
                ));
                block
            })
            .collect::<Vec<_>>();
        if blocks.is_empty() {
            return Ok(());
        }
        let heading = "## Promoted keynotes";
        let mut updated = existing.trim_end().to_string();
        if !updated.contains(heading) {
            updated.push_str("\n\n");
            updated.push_str(heading);
        }
        updated.push_str("\n\n");
        updated.push_str(&blocks.join("\n\n"));
        updated.push('\n');
        atomic_write(&self.promote_path, updated.as_bytes())
    }
}

fn current_head_sha(checkout: &Path) -> Option<String> {
    let output = std::process::Command::new("git")
        .args([
            "-C",
            &checkout.to_string_lossy(),
            "rev-parse",
            "--short",
            "HEAD",
        ])
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let sha = String::from_utf8_lossy(&output.stdout).trim().to_string();
    if sha.is_empty() {
        None
    } else {
        Some(sha)
    }
}

fn parse(raw: &str) -> KeynotesDoc {
    let normalized = raw.replace("\r\n", "\n");
    let lines: Vec<&str> = normalized.split('\n').collect();
    let mut index = 0usize;
    let mut reviewed_through = None;
    if let Some(first) = lines.first() {
        if let Some(rest) = first.trim().strip_prefix("<!-- reviewed-through:") {
            let rest = rest.trim().trim_end_matches("-->").trim();
            let mut parts = rest.splitn(2, ' ');
            let sha = parts.next().unwrap_or("").to_string();
            let date = parts
                .next()
                .unwrap_or("")
                .trim()
                .trim_start_matches('(')
                .trim_end_matches(')')
                .to_string();
            if !sha.is_empty() {
                reviewed_through = Some((sha, date));
            }
            index = 1;
        }
    }
    let mut intro_lines = Vec::new();
    while index < lines.len() && !lines[index].starts_with("## ") {
        intro_lines.push(lines[index]);
        index += 1;
    }
    let intro = intro_lines.join("\n").trim().to_string();
    let mut sections = Vec::new();
    while index < lines.len() {
        let heading = lines[index].trim_start_matches("## ").trim().to_string();
        index += 1;
        let mut body = Vec::new();
        while index < lines.len() && !lines[index].starts_with("## ") {
            body.push(lines[index]);
            index += 1;
        }
        sections.push(Section {
            heading: heading.clone(),
            items: parse_items(&heading, &body),
        });
    }
    KeynotesDoc {
        reviewed_through,
        intro,
        sections,
    }
}

fn parse_items(section: &str, lines: &[&str]) -> Vec<Item> {
    let mut items = Vec::new();
    let mut prose = Vec::new();
    let mut index = 0usize;
    while index < lines.len() {
        let Some(title) = entry_title(lines[index]) else {
            prose.push(lines[index]);
            index += 1;
            continue;
        };
        if !prose.is_empty() {
            let text = prose.join("\n").trim().to_string();
            prose.clear();
            if !text.is_empty() {
                items.push(Item::Prose(text));
            }
        }
        let mut bullets = Vec::new();
        let mut seen = 1u32;
        let mut last_seen = None;
        let mut closed = false;
        index += 1;
        while index < lines.len() {
            let line = lines[index];
            if entry_title(line).is_some() {
                break;
            }
            let trimmed = line.trim();
            if trimmed.starts_with("- ") {
                if let Some((count, date)) = parse_seen(trimmed) {
                    seen = count;
                    last_seen = date;
                    closed = true;
                    index += 1;
                    continue;
                }
                if closed {
                    break;
                }
                let mut bullet = line.to_string();
                index += 1;
                while index < lines.len() {
                    let next = lines[index];
                    let next_trimmed = next.trim();
                    if next_trimmed.is_empty()
                        || next_trimmed.starts_with("- ")
                        || entry_title(next).is_some()
                    {
                        break;
                    }
                    if next.starts_with(' ') || next.starts_with('\t') {
                        bullet.push('\n');
                        bullet.push_str(next);
                        index += 1;
                    } else {
                        break;
                    }
                }
                bullets.push(bullet);
                continue;
            }
            if trimmed.is_empty() {
                let mut peek = index + 1;
                while peek < lines.len() && lines[peek].trim().is_empty() {
                    peek += 1;
                }
                if !closed && peek < lines.len() && lines[peek].trim().starts_with("- ") {
                    index = peek;
                    continue;
                }
                index += 1;
                break;
            }
            break;
        }
        items.push(Item::Entry(LessonEntry {
            title: title.to_string(),
            bullets,
            seen,
            last_seen,
            section: section.to_string(),
        }));
    }
    if !prose.is_empty() {
        let text = prose.join("\n").trim().to_string();
        if !text.is_empty() {
            items.push(Item::Prose(text));
        }
    }
    items
}

fn entry_title(line: &str) -> Option<&str> {
    let trimmed = line.trim();
    if trimmed.len() > 4 && trimmed.starts_with("**") && trimmed.ends_with("**") {
        let inner = &trimmed[2..trimmed.len() - 2];
        if !inner.contains("**") {
            return Some(inner.trim());
        }
    }
    None
}

fn parse_seen(trimmed: &str) -> Option<(u32, Option<String>)> {
    let rest = trimmed.strip_prefix("- Seen ")?;
    let rest = rest.trim();
    let number_end = rest
        .find(|ch: char| !ch.is_ascii_digit())
        .unwrap_or(rest.len());
    let count = rest[..number_end].parse::<u32>().ok()?;
    let after = rest[number_end..].trim_start();
    let mut after_chars = after.chars();
    if !matches!(after_chars.next(), Some('×' | 'x' | 'X')) {
        return None;
    }
    let after = after_chars.as_str().trim();
    let date = if after.starts_with('(') {
        after
            .trim_end_matches('.')
            .trim()
            .trim_start_matches('(')
            .trim_end_matches(')')
            .to_string()
    } else {
        String::new()
    };
    Some((count, if date.is_empty() { None } else { Some(date) }))
}

fn render(doc: &KeynotesDoc) -> String {
    let mut parts = Vec::new();
    if let Some((sha, date)) = &doc.reviewed_through {
        if date.is_empty() {
            parts.push(format!("<!-- reviewed-through: {sha} -->"));
        } else {
            parts.push(format!("<!-- reviewed-through: {sha} ({date}) -->"));
        }
    }
    if !doc.intro.is_empty() {
        parts.push(doc.intro.clone());
    }
    for section in &doc.sections {
        if section.items.is_empty() {
            continue;
        }
        parts.push(format!("## {}", section.heading));
        for item in &section.items {
            match item {
                Item::Prose(text) => parts.push(text.clone()),
                Item::Entry(entry) => {
                    let mut block = format!("**{}**", entry.title);
                    for bullet in &entry.bullets {
                        block.push('\n');
                        block.push_str(bullet);
                    }
                    block.push('\n');
                    match &entry.last_seen {
                        Some(date) => {
                            block.push_str(&format!("- Seen {}× ({}).", entry.seen, date))
                        }
                        None => block.push_str(&format!("- Seen {}×.", entry.seen)),
                    }
                    parts.push(block);
                }
            }
        }
    }
    let mut output = parts.join("\n\n");
    while output.contains("\n\n\n") {
        output = output.replace("\n\n\n", "\n\n");
    }
    output.trim_end().to_string() + "\n"
}

fn entries(doc: &KeynotesDoc) -> Vec<LessonEntry> {
    doc.sections
        .iter()
        .flat_map(|section| {
            section.items.iter().filter_map(|item| match item {
                Item::Entry(entry) => Some(entry.clone()),
                Item::Prose(_) => None,
            })
        })
        .collect()
}

fn dedupe(doc: &mut KeynotesDoc, merged: &mut usize) {
    let mut seen: Vec<LessonEntry> = Vec::new();
    for section in &mut doc.sections {
        let mut keep = Vec::new();
        for item in section.items.drain(..) {
            match item {
                Item::Prose(text) => keep.push(Item::Prose(text)),
                Item::Entry(entry) => {
                    if let Some(existing) = seen
                        .iter_mut()
                        .find(|item| same_rule(&item.title, &entry.title))
                    {
                        *merged += 1;
                        merge_entry(existing, &entry);
                    } else {
                        seen.push(entry.clone());
                        keep.push(Item::Entry(entry));
                    }
                }
            }
        }
        section.items = keep;
    }
    // The retained document entry is a different value from the `seen` clone used for matching.
    // Copy the merged count, date and bullets back or pruning drops the duplicate's evidence.
    for section in &mut doc.sections {
        for item in &mut section.items {
            if let Item::Entry(entry) = item {
                if let Some(updated) = seen
                    .iter()
                    .find(|candidate| same_rule(&candidate.title, &entry.title))
                {
                    *entry = updated.clone();
                }
            }
        }
    }
}

fn merge_entry(existing: &mut LessonEntry, incoming: &LessonEntry) {
    existing.seen += incoming.seen;
    if incoming.last_seen > existing.last_seen {
        existing.last_seen = incoming.last_seen.clone();
    }
    for bullet in &incoming.bullets {
        if !existing
            .bullets
            .iter()
            .any(|item| normalize(item) == normalize(bullet))
        {
            existing.bullets.push(bullet.clone());
        }
    }
}

fn trim_oldest_bullet(doc: &mut KeynotesDoc, now: &DateTime<Utc>) -> bool {
    let cutoff = (*now - Duration::days(30)).date_naive().to_string();
    let mut candidates = Vec::new();
    for (section_index, section) in doc.sections.iter_mut().enumerate() {
        for (item_index, item) in section.items.iter_mut().enumerate() {
            if let Item::Entry(entry) = item {
                if entry.seen == 1 && entry.bullets.len() > 1 {
                    let date = entry.last_seen.clone().unwrap_or_default();
                    if date < cutoff {
                        candidates.push((date, section_index, item_index));
                    }
                }
            }
        }
    }
    candidates.sort();
    if let Some((_, section_index, item_index)) = candidates.first() {
        if let Item::Entry(entry) = &mut doc.sections[*section_index].items[*item_index] {
            entry.bullets.pop();
            return true;
        }
    }
    false
}

fn lowest_value_entry(doc: &KeynotesDoc) -> Option<LessonEntry> {
    entries(doc).into_iter().min_by(|a, b| {
        a.seen
            .cmp(&b.seen)
            .then_with(|| a.last_seen.cmp(&b.last_seen))
    })
}

fn remove_entry(doc: &mut KeynotesDoc, title: &str) {
    for section in &mut doc.sections {
        section
            .items
            .retain(|item| !matches!(item, Item::Entry(entry) if entry.title == title));
    }
}

fn ensure_period(title: &str) -> String {
    let title = title
        .trim()
        .trim_start_matches("**")
        .trim_end_matches("**")
        .trim();
    if title.is_empty() || title.ends_with(['.', '!', '?', '。', '！', '？']) {
        title.to_string()
    } else {
        format!("{title}.")
    }
}

fn format_bullet(text: &str) -> String {
    let text = text.trim();
    if text.is_empty() {
        String::new()
    } else if text.starts_with("- ") {
        text.to_string()
    } else {
        format!("- {text}")
    }
}

fn normalize(text: &str) -> String {
    let mut output = String::new();
    let mut last_space = false;
    for ch in text.chars() {
        if ch.is_ascii_alphanumeric() || is_cjk(ch) {
            output.push(ch.to_ascii_lowercase());
            last_space = false;
        } else if !last_space {
            output.push(' ');
            last_space = true;
        }
    }
    output.trim().to_string()
}

fn is_cjk(ch: char) -> bool {
    matches!(ch, '\u{4e00}'..='\u{9fff}')
}

fn same_rule(a: &str, b: &str) -> bool {
    let a = normalize(a);
    let b = normalize(b);
    if a.is_empty() || b.is_empty() {
        return false;
    }
    if a == b {
        return true;
    }
    let left = tokens(&a);
    let right = tokens(&b);
    if left.len() < 3 || right.len() < 3 {
        return false;
    }
    let left_numbers = numbers(&left);
    let right_numbers = numbers(&right);
    if left_numbers != right_numbers {
        return false;
    }
    let intersection = left.intersection(&right).count();
    let union = left.len() + right.len() - intersection;
    union > 0 && intersection as f32 / union as f32 >= 0.8
}

fn tokens(text: &str) -> BTreeSet<String> {
    let mut output = BTreeSet::new();
    for part in text.split_whitespace() {
        let mut ascii = String::new();
        for ch in part.chars() {
            if ch.is_ascii_alphanumeric() {
                ascii.push(ch);
            } else {
                if !ascii.is_empty() {
                    output.insert(std::mem::take(&mut ascii));
                }
                if is_cjk(ch) {
                    output.insert(ch.to_string());
                }
            }
        }
        if !ascii.is_empty() {
            output.insert(ascii);
        }
    }
    output
}

fn numbers(tokens: &BTreeSet<String>) -> Vec<String> {
    let mut values = tokens
        .iter()
        .filter(|token| token.chars().all(|ch| ch.is_ascii_digit()))
        .cloned()
        .collect::<Vec<_>>();
    values.sort();
    values
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::Settings;

    fn manager(dir: &tempfile::TempDir) -> KeynotesManager {
        let settings = Settings {
            checkout: dir.path().to_path_buf(),
            state_dir: dir.path().join("state"),
            keynotes: KeynotesConfig {
                promote_threshold: 2,
                ..KeynotesConfig::default()
            },
            ..Settings::default()
        };
        std::fs::create_dir_all(&settings.state_dir).unwrap();
        KeynotesManager::from_settings(&settings)
    }

    #[test]
    fn parses_and_renders_entries() {
        let raw = "# Keynotes\n\n## Rules\n\n**Keep tests honest.**\n- Run them.\n- Seen 2× (2026-11-01).\n";
        let doc = parse(raw);
        let rendered = render(&doc);
        assert!(rendered.contains("**Keep tests honest.**"));
        assert!(rendered.contains("- Seen 2× (2026-11-01)."));
    }

    #[test]
    fn adds_and_bumps_a_rule() {
        let dir = tempfile::tempdir().unwrap();
        let manager = manager(&dir);
        let first = manager
            .record(
                "Run the focused test first.",
                "it catches regressions",
                "cargo test",
                "",
                None,
            )
            .unwrap();
        assert_eq!(first.action, "added");
        let second = manager
            .record(
                "Run the focused test first.",
                "same trap again",
                "work_item-1",
                "",
                Some("work_item-1"),
            )
            .unwrap();
        assert_eq!(second.action, "bumped");
        assert_eq!(second.seen, 2);
        let raw = manager.read().unwrap().unwrap();
        assert!(raw.contains("- Seen 2×"));
    }

    #[test]
    fn promotion_candidates_and_prune() {
        let dir = tempfile::tempdir().unwrap();
        let manager = manager(&dir);
        manager
            .record("Always run the focused test.", "trap", "test", "", None)
            .unwrap();
        manager
            .record("Always run the focused test.", "trap", "test", "", None)
            .unwrap();
        let report = manager.prune(false, Utc::now()).unwrap();
        assert!(report
            .promoted
            .iter()
            .any(|rule| rule.contains("focused test")));
        let agents = std::fs::read_to_string(dir.path().join("AGENTS.md")).unwrap();
        assert!(agents.contains("Promoted keynotes"));
    }

    #[test]
    fn a_scheduled_prune_does_not_write_repository_instructions() {
        let dir = tempfile::tempdir().unwrap();
        let manager = manager(&dir);
        manager
            .record("Always run the focused test.", "trap", "test", "", None)
            .unwrap();
        manager
            .record("Always run the focused test.", "trap", "test", "", None)
            .unwrap();

        let report = manager.prune_scheduled(Utc::now()).unwrap();

        assert!(report.promoted.is_empty());
        assert!(!dir.path().join("AGENTS.md").exists());
        let raw = manager.read().unwrap().unwrap();
        assert!(
            raw.contains("Always run the focused test."),
            "the candidate stays in keynotes.md for a person to review"
        );
    }

    #[test]
    fn dedupe_keeps_the_merged_count_and_bullets() {
        let raw = "# Keynotes\n\n## Rules\n\n**Same rule.**\n- first\n- Seen 1× (2026-01-01).\n\n## More\n\n**Same rule.**\n- second\n- Seen 2× (2026-02-01).\n";
        let mut doc = parse(raw);
        let mut merged = 0;
        dedupe(&mut doc, &mut merged);
        let rendered = render(&doc);
        assert_eq!(merged, 1);
        assert!(rendered.contains("Seen 3×"), "rendered: {rendered}");
        assert!(rendered.contains("first"));
        assert!(rendered.contains("second"));
    }

    #[test]
    fn numeric_tokens_do_not_merge() {
        assert!(!same_rule("Rule 1 applies.", "Rule 2 applies."));
        assert!(same_rule(
            "Always run the focused test.",
            "always run focused test"
        ));
    }

    #[test]
    fn line_budget_is_enforced() {
        let dir = tempfile::tempdir().unwrap();
        let settings = Settings {
            checkout: dir.path().to_path_buf(),
            state_dir: dir.path().join("state"),
            keynotes: KeynotesConfig {
                max_lines: 40,
                ..KeynotesConfig::default()
            },
            ..Settings::default()
        };
        std::fs::create_dir_all(&settings.state_dir).unwrap();
        let manager = KeynotesManager::from_settings(&settings);
        for index in 0..20 {
            manager
                .record(
                    &format!("Rule number {index} should be kept short."),
                    "why",
                    "evidence",
                    "",
                    None,
                )
                .unwrap();
        }
        let report = manager.prune(false, Utc::now()).unwrap();
        assert!(report.after_lines <= 40);
        assert!(!report.archived.is_empty());
    }
}
