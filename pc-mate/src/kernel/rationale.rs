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

//! Why a decision was recorded.
//!
//! A reason is a code plus optional values, never a paragraph. The prose a person reads is
//! rendered from the code, so the same refusal reads the same way wherever it is shown, and a
//! model can be given the code without being handed the audit trail.

use serde::{Deserialize, Serialize};

/// A structured reason.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Rationale {
    pub code: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub values: Vec<(String, String)>,
    /// The trigger in a batch this reason concerns.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trigger_id: Option<String>,
}

impl Rationale {
    pub fn new(code: impl Into<String>) -> Self {
        Self {
            code: code.into(),
            values: Vec::new(),
            trigger_id: None,
        }
    }

    pub fn with(mut self, name: &str, value: impl Into<String>) -> Self {
        self.values.push((name.to_string(), value.into()));
        self
    }

    pub fn for_trigger(mut self, trigger_id: impl Into<String>) -> Self {
        self.trigger_id = Some(trigger_id.into());
        self
    }

    pub fn value(&self, name: &str) -> Option<&str> {
        self.values
            .iter()
            .find(|(key, _)| key == name)
            .map(|(_, value)| value.as_str())
    }

    /// The reason rendered for a model or a log line.
    pub fn text(&self) -> String {
        let template = template_for(&self.code);
        let mut text = template.to_string();
        for (name, value) in &self.values {
            text = text.replace(&format!("{{{name}}}"), value);
        }
        match &self.trigger_id {
            Some(trigger) => format!("{trigger}: {text}"),
            None => text,
        }
    }
}

/// A reason that quotes what somebody said.
pub fn said(text: impl Into<String>) -> Rationale {
    Rationale::new("said").with("text", text)
}

/// The rationale the domain itself produces.
pub fn template_for(code: &str) -> &str {
    match code {
        "said" => "{text}",
        "timeout" => "Assessment timed out",
        "policy_changed" => "Gatekeeper changed during assessment",
        "no_admissible" => "No admissible trigger",
        "started_work_item" => "Already started work_item {work_item}",
        "accepted_before" => "InboundEvent {trigger} was accepted before",
        "routed" => "Routed to work_item {work_item}",
        "explicit_routed" => "Explicit request from an allowed sender routed by the orchestrator",
        "human_stop" => "Human asked to stop",
        "legacy_import" => "Imported from the pre-domain-model task record",
        "forwarded" => "Forwarded to the worker of the work_item already on this thread",
        "sender_not_member" => "The sender is not on the source's list",
        "retried" => "Retried by a person",
        "host_restarted" => "pc-mate restarted",
        "stop_unknown" => "Stop target is unknown or already ended",
        "stop_not_explicit" => "A stop needs an explicit request from a sender on the list",
        "direction_unsettled" => "Implementation intent or target direction is not established",
        "no_rule_matched" => "No enabled authority rule matched",
        "ignored_from_card" => "Ignored without a rule assessment",
        "observed" => "Observe mode: would accept ({text})",
        "not_addressed" => "The message does not address the agent",
        "not_allowed" => "The sender is not on the source's list",
        "bot" => "The message came from a bot",
        "source_off" => "The source is switched off",
        "unsupported" => "The source is not supported",
        "other_repository" => "The message belongs to another repository",
        "duplicate" => "The message was already received",
        "source_scope" => "The message is outside the source's scope",
        "requires_write_authority" => "The work_item's authority does not allow writing",
        "work_item_ended" => "The work_item has ended",
        _ => code,
    }
}

/// A list of rationale rendered as one line.
pub fn reason_text(rationale: &[Rationale]) -> String {
    rationale
        .iter()
        .map(Rationale::text)
        .collect::<Vec<_>>()
        .join("; ")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_reason_renders_its_values() {
        let reason = Rationale::new("started_work_item").with("work_item", "T-1");
        assert_eq!(reason.text(), "Already started work_item T-1");
    }

    #[test]
    fn a_reason_names_the_trigger_it_concerns() {
        let reason = Rationale::new("routed")
            .with("work_item", "T-2")
            .for_trigger("feishu:om_9");
        assert_eq!(reason.text(), "feishu:om_9: Routed to work_item T-2");
    }

    #[test]
    fn an_unknown_code_is_rendered_as_itself() {
        assert_eq!(Rationale::new("custom_code").text(), "custom_code");
    }

    #[test]
    fn several_reasons_read_as_one_line() {
        let rationale = vec![Rationale::new("timeout"), Rationale::new("bot")];
        assert_eq!(
            reason_text(&rationale),
            "Assessment timed out; The message came from a bot"
        );
    }
}
