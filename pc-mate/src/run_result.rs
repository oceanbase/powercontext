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

//! What an implementation run leaves behind.
//!
//! The two stages report differently. The stage that only reads the code answers in prose: it has
//! nothing to structure and a person reads it as an answer. The stage that may write produces a
//! file the controller can read without guessing what the model meant, so the run's result, the
//! files it touched, how it verified the change and the question it still has are all one record.
//!
//! The file is `outcome.json` rather than `report.json`: the read stage's answer is the report, and
//! naming the other file after it would make the two look interchangeable when they are not.

use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::kernel::entities::RunState;

/// The file an implementation run writes, relative to the root of its worktree.
pub const OUTCOME_FILE: &str = ".pc-mate/outcome.json";

/// How an implementation run ended.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CompletionState {
    /// The work is done.
    #[default]
    Ready,
    /// The work cannot go on until a person answers.
    Blocked,
    /// The run failed.
    Failed,
    /// There was nothing to do.
    Dropped,
}

impl CompletionState {
    /// The state the kernel records a report under.
    pub fn report_state(self) -> RunState {
        match self {
            Self::Ready => RunState::Ready,
            Self::Blocked => RunState::Blocked,
            Self::Failed => RunState::Failed,
            Self::Dropped => RunState::Dropped,
        }
    }
}

/// What an implementation run produced.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct ReviewResult {
    /// One paragraph that says what was done.
    pub summary: String,
    /// How the run ended.
    pub state: CompletionState,
    /// The detail a person reads, in Markdown.
    pub details: String,
    /// The files the run changed.
    pub changed_files: Vec<String>,
    /// The commands that were run and what they said.
    pub verification: String,
    /// The question the run needs a person to answer.
    pub question: Option<String>,
    /// The lesson this run produced, for the installation's memory.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lesson: Option<crate::domain::Lesson>,
    /// How long until the run should look at itself again, in seconds.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub followup_after_seconds: Option<u64>,
}

impl ReviewResult {
    /// Whether the run says anything at all.
    pub fn is_empty(&self) -> bool {
        self.summary.trim().is_empty()
            && self.details.trim().is_empty()
            && self.verification.trim().is_empty()
            && self.question.is_none()
    }

    /// The outcome a run that produced no file falls back to: its own last words.
    ///
    /// A run that wrote nothing still said something, and a person is better served by that than by
    /// an empty report.
    pub fn from_text(text: &str, ok: bool) -> ReviewResult {
        let summary = crate::util::first_prose_paragraph(text).unwrap_or_else(|| {
            if ok {
                "The implementation stage finished without a usable summary.".to_string()
            } else {
                "The implementation stage failed before it could report.".to_string()
            }
        });
        ReviewResult {
            summary,
            state: if ok {
                CompletionState::Ready
            } else {
                CompletionState::Failed
            },
            details: text.trim().to_string(),
            ..ReviewResult::default()
        }
    }
}

/// The outcome a run left behind when it wrote no file.
///
/// The agent is asked to report in `.pc-mate/outcome.json`. A run that said the report in its
/// last words instead still carries the structured fields - a follow-up, a question - and they
/// are read from there before they are given up. The second value says whether that happened,
/// so the caller can say so in the log.
pub fn from_text_when_spoken(text: &str, ok: bool) -> (ReviewResult, bool) {
    match parse(text) {
        Ok(outcome) if !outcome.is_empty() || outcome.followup_after_seconds.is_some() => {
            (outcome, true)
        }
        _ => (ReviewResult::from_text(text, ok), false),
    }
}

/// Read the outcome a run wrote in its worktree.
///
/// A worktree without the file has no outcome; the caller decides what that means.
pub fn read(root: &Path) -> Option<ReviewResult> {
    let text = std::fs::read_to_string(path_of(root)).ok()?;
    parse(&text).ok()
}

/// The path of the outcome file under a worktree.
pub fn path_of(root: &Path) -> PathBuf {
    root.join(OUTCOME_FILE)
}

/// Parse the text of an outcome file.
pub fn parse(text: &str) -> anyhow::Result<ReviewResult> {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        anyhow::bail!("the outcome file is empty");
    }
    // A run that answered inside a fenced block still wrote its outcome; the block is read the
    // same way the triage reads a fenced verdict.
    let value = crate::intent::extract_json_value(trimmed)
        .map_err(|error| anyhow::anyhow!("the outcome file is not a JSON object: {error}"))?;
    let outcome: ReviewResult = serde_json::from_value(value)
        .map_err(|error| anyhow::anyhow!("the outcome file does not match the schema: {error}"))?;
    Ok(outcome)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_outcome_names_what_was_done_and_how_it_was_checked() {
        let outcome = parse(
            r#"{
                "summary": "Guarded the nil config.",
                "state": "ready",
                "changedFiles": ["src/config.rs"],
                "verification": "cargo test: 12 passed",
                "followupAfterSeconds": 1200
            }"#,
        )
        .unwrap();
        assert_eq!(outcome.state, CompletionState::Ready);
        assert_eq!(outcome.state.report_state(), RunState::Ready);
        assert_eq!(outcome.changed_files, vec!["src/config.rs".to_string()]);
        assert_eq!(outcome.followup_after_seconds, Some(1200));
    }

    #[test]
    fn a_run_that_wrote_nothing_falls_back_to_its_own_words() {
        let outcome = ReviewResult::from_text("I looked at the parser.\n\nIt looks fine.", true);
        assert_eq!(outcome.summary, "I looked at the parser.");
        assert_eq!(outcome.state, CompletionState::Ready);

        let failed = ReviewResult::from_text("", false);
        assert_eq!(failed.state, CompletionState::Failed);
        assert!(!failed.summary.is_empty());
    }

    #[test]
    fn an_outcome_written_inside_a_json_block_is_still_read() {
        let outcome = parse("Here is the result:\n```json\n{\"summary\":\"Done.\"}\n```").unwrap();
        assert_eq!(outcome.summary, "Done.");
    }

    #[test]
    fn a_report_spoken_in_the_last_words_keeps_its_follow_up() {
        let (outcome, spoken) = from_text_when_spoken(
            "Here is the result:\n```json\n{\"summary\":\"Done.\",\"followupAfterSeconds\":60}\n```",
            true,
        );
        assert!(spoken, "the report was in the last words");
        assert_eq!(outcome.followup_after_seconds, Some(60));
        assert_eq!(outcome.summary, "Done.");
    }

    #[test]
    fn prose_without_a_report_is_the_report() {
        let (outcome, spoken) =
            from_text_when_spoken("I fixed the parser.\n\nThe tests pass.", true);
        assert!(!spoken, "there was no report to read");
        assert_eq!(outcome.summary, "I fixed the parser.");
        assert_eq!(outcome.followup_after_seconds, None);
    }

    #[test]
    fn an_unrelated_json_object_in_the_last_words_is_not_a_report() {
        let (outcome, spoken) =
            from_text_when_spoken("I changed one file.\n\n{\"file\":\"src/lib.rs\"}", true);
        assert!(!spoken, "an object that is not a report is not read as one");
        assert_eq!(outcome.summary, "I changed one file.");
    }

    #[test]
    fn an_outcome_that_quotes_a_word_inside_its_text_is_still_read() {
        let outcome =
            parse(r#"{"summary":"Fixed the "quoted" check.","state":"ready","changedFiles":[]}"#)
                .unwrap();
        assert_eq!(outcome.summary, "Fixed the \"quoted\" check.");
    }

    #[test]
    fn a_file_that_is_not_an_outcome_is_refused() {
        assert!(parse("not json at all").is_err());
    }
}
