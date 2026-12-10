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

//! The verdict of the read-only run that checks somebody's review feedback.
//!
//! The run answers with a JSON object, and the object is read leniently on purpose. A model that
//! answers with an extra field, or with one finding written as an object instead of a string, has
//! still answered the question: the review is about the code, and a strict parser would throw
//! that answer away and spend the verification budget on it.

use serde::Deserialize;

/// What the verification run found.
#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct VerificationVerdict {
    /// The defects the run confirmed, one description each.
    #[serde(default, deserialize_with = "deserialize_confirmed_findings")]
    pub confirmed_findings: Vec<String>,
}

/// Read the confirmed findings, whether the model wrote them as strings or as objects.
fn deserialize_confirmed_findings<'de, D>(deserializer: D) -> Result<Vec<String>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let entries = Vec::<Entry>::deserialize(deserializer)?;
    Ok(entries.into_iter().map(finding_text).collect())
}

/// One finding, in the shapes a model writes it in.
#[derive(Deserialize)]
#[serde(untagged)]
enum Entry {
    Text(String),
    Object(serde_json::Map<String, serde_json::Value>),
}

/// The description of one finding, whichever shape the model wrote it in.
fn finding_text(entry: Entry) -> String {
    match entry {
        Entry::Text(text) => text,
        Entry::Object(object) => {
            const NAMES: [&str; 6] = [
                "finding",
                "description",
                "summary",
                "title",
                "text",
                "issue",
            ];
            for name in NAMES {
                if let Some(text) = object.get(name).and_then(serde_json::Value::as_str) {
                    return text.to_string();
                }
            }
            // An object without a field this build knows: every string it carries is still the
            // model's own account of the finding.
            object
                .values()
                .filter_map(serde_json::Value::as_str)
                .collect::<Vec<_>>()
                .join(" ")
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(text: &str) -> Vec<String> {
        serde_json::from_str::<VerificationVerdict>(text)
            .expect("the verdict parses")
            .confirmed_findings
    }

    #[test]
    fn a_list_of_strings_is_the_verdict_the_prompt_asks_for() {
        assert_eq!(
            parse(r#"{"confirmedFindings":["greet() accepts an empty name"]}"#),
            vec!["greet() accepts an empty name".to_string()]
        );
    }

    #[test]
    fn a_finding_written_as_an_object_is_still_read() {
        let findings = parse(
            r#"{"confirmedFindings":[{"finding":"greet() accepts an empty name","evidence":"greet.py:6"}]}"#,
        );
        assert_eq!(findings, vec!["greet() accepts an empty name".to_string()]);
    }

    #[test]
    fn an_object_without_a_known_field_keeps_the_text_it_carries() {
        let findings = parse(r#"{"confirmedFindings":[{"detail":"the guard is missing"}]}"#);
        assert_eq!(findings, vec!["the guard is missing".to_string()]);
    }

    #[test]
    fn an_extra_field_does_not_throw_the_answer_away() {
        let findings = parse(
            r#"{"confirmedFindings":["a defect"],"reason":"the guard is missing","head":"abc"}"#,
        );
        assert_eq!(findings, vec!["a defect".to_string()]);
    }

    #[test]
    fn a_verdict_without_findings_is_an_empty_verdict() {
        assert!(parse(r#"{}"#).is_empty());
        assert!(parse(r#"{"confirmedFindings":[]}"#).is_empty());
    }
}
