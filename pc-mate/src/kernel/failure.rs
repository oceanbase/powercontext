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

//! The refusals the domain can answer with.
//!
//! Every code names a *reason a request was refused*, never a technical failure: a missing record is
//! a different answer from a request the domain does not allow, and a caller must be able to tell
//! them apart without reading the message text.

use std::fmt;

/// A request the domain refuses, or a record it cannot find.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CoreError {
    pub code: &'static str,
    pub values: Vec<(String, String)>,
}

impl CoreError {
    pub fn new(code: &'static str) -> Self {
        Self {
            code,
            values: Vec::new(),
        }
    }

    pub fn with(mut self, name: &str, value: impl Into<String>) -> Self {
        self.values.push((name.to_string(), value.into()));
        self
    }

    /// Whether the refusal is about a record that does not exist.
    ///
    /// A caller retries a missing record by creating it; it retries nothing on a refusal.
    pub fn is_missing(&self) -> bool {
        matches!(
            self.code,
            "unknown_work_item" | "unknown_trigger" | "unknown_delegation" | "unknown_decision"
        )
    }

    pub fn value(&self, name: &str) -> Option<&str> {
        self.values
            .iter()
            .find(|(key, _)| key == name)
            .map(|(_, value)| value.as_str())
    }
}

impl fmt::Display for CoreError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(formatter, "{}", self.code)?;
        for (name, value) in &self.values {
            write!(formatter, " {name}={value}")?;
        }
        Ok(())
    }
}

impl std::error::Error for CoreError {}

pub type CoreResult<T> = Result<T, CoreError>;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_missing_record_and_a_refusal_are_different_answers() {
        assert!(CoreError::new("unknown_work_item").is_missing());
        assert!(!CoreError::new("work_item_ended").is_missing());
        assert!(!CoreError::new("work_item_stopped").is_missing());
    }

    #[test]
    fn a_value_is_readable_by_name() {
        let error = CoreError::new("worker_decides").with("work_items", "T-1,T-2");
        assert_eq!(error.value("work_items"), Some("T-1,T-2"));
        assert_eq!(error.value("other"), None);
        assert!(error.to_string().contains("T-1,T-2"));
    }
}
