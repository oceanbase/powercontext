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

//! Who may start work, and how strong that authorization is.
//!
//! The rule is the one superagent keeps: a person on the source's list who addressed the agent
//! makes an *explicit* request, and everything else that is worth assessing is *inferred*. The
//! difference is not politeness; it is the difference between an order and a suggestion, and it
//! decides what the worker may do with the answer.

use std::time::Duration;

use crate::config::Settings;
use crate::core::model::{Addressed, AdmissionCell, MandateBasis, Strength};
use crate::core::ports::{GateResult, Policy, ScopeResult};
use crate::model::{Source, Trigger};

/// The rule a triaged request matched.
pub const TRIAGE_RULE: &str = "triage";

/// The policy of one settings file.
pub struct MandatePolicy {
    /// The people whose request may start work.
    listed: Vec<String>,
    /// Whether a person who is not on the list may still ask for read-only work.
    allow_community: bool,
    /// Whether a triaged request may be implemented rather than only answered.
    triage_auto: bool,
    /// A version that changes when the rules change.
    version: String,
}

impl MandatePolicy {
    pub fn new(settings: &Settings) -> Self {
        let mut listed: Vec<String> = settings
            .github
            .allowed
            .iter()
            .chain(settings.feishu.allowed.iter())
            .map(|actor| actor.to_lowercase())
            .collect();
        listed.sort();
        listed.dedup();
        Self {
            listed,
            allow_community: settings.triage.allow_community,
            triage_auto: settings.triage.mode == crate::model::TriageMode::Auto,
            version: format!(
                "pc-mate:{}:{}",
                settings.triage.mode.as_str(),
                settings.triage.allow_community
            ),
        }
    }

    /// Whether the actor is on the source's list.
    fn listed(&self, actor: &str) -> bool {
        self.listed
            .iter()
            .any(|listed| listed == &actor.to_lowercase())
    }
}

impl Policy for MandatePolicy {
    fn version(&self) -> String {
        self.version.clone()
    }

    fn paused(&self) -> bool {
        false
    }

    fn gate(
        &self,
        trigger: &Trigger,
        _thread: &crate::core::model::Thread,
        _tickets: &[crate::core::model::Ticket],
        _received: Option<ScopeResult>,
    ) -> GateResult {
        if !trigger.human {
            return GateResult::Refused {
                reason: "bot".to_string(),
            };
        }
        let listed = self.listed(&trigger.actor);
        match trigger.source {
            // A chat message is a request when it names the agent, and a remark when it does not.
            Source::Feishu => match trigger.addressed_kind() {
                Some(addressed) if listed => GateResult::Admissible {
                    strength: Strength::Explicit,
                    basis: MandateBasis::Addressed {
                        addressed,
                        sender: Some(trigger.actor.clone()),
                        rules: Vec::new(),
                    },
                },
                Some(addressed) if self.allow_community => GateResult::Admissible {
                    strength: Strength::Inferred,
                    basis: MandateBasis::Admission {
                        cell: AdmissionCell::UnlistedAddressed,
                        addressed: Some(addressed),
                        observation: None,
                        rules: Vec::new(),
                    },
                },
                Some(_) => GateResult::Refused {
                    reason: "not_allowed".to_string(),
                },
                None if listed => GateResult::Admissible {
                    strength: Strength::Inferred,
                    basis: MandateBasis::Admission {
                        cell: AdmissionCell::ListedUnaddressed,
                        addressed: None,
                        observation: None,
                        rules: Vec::new(),
                    },
                },
                None => GateResult::Refused {
                    reason: "not_allowed".to_string(),
                },
            },
            // An issue is a report, not an order: the triage decides what it means, and the
            // authorization it gets is inferred whatever the report says.
            Source::Github => {
                if listed {
                    GateResult::Admissible {
                        strength: Strength::Inferred,
                        basis: MandateBasis::Admission {
                            cell: AdmissionCell::ListedUnaddressed,
                            addressed: None,
                            observation: None,
                            rules: Vec::new(),
                        },
                    }
                } else if self.allow_community {
                    GateResult::Admissible {
                        strength: Strength::Inferred,
                        basis: MandateBasis::Admission {
                            cell: AdmissionCell::UnlistedUnaddressed,
                            addressed: None,
                            observation: None,
                            rules: Vec::new(),
                        },
                    }
                } else {
                    GateResult::Refused {
                        reason: "not_allowed".to_string(),
                    }
                }
            }
        }
    }

    fn revalidate(&self, _mandate: &crate::core::model::Mandate) -> bool {
        true
    }

    fn admits_inferred(&self, rules: &[String]) -> bool {
        self.triage_auto && rules.iter().any(|rule| rule == TRIAGE_RULE)
    }

    fn eval_timeout(&self) -> Duration {
        Duration::from_secs(120)
    }
}

/// The scope an inferred authorization may act under when the triage said to implement.
pub const SCOPE_IMPLEMENT: &str = crate::core::model::SCOPE_TRIAGE_IMPLEMENT;
/// The scope an authorization may only answer under.
pub const SCOPE_ANSWER: &str = crate::core::model::SCOPE_TRIAGE_ANSWER;

/// The address a person's request had, when it had one.
pub fn addressed_of(trigger: &Trigger) -> Option<Addressed> {
    trigger.addressed_kind()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::Settings;
    use chrono::Utc;

    fn settings() -> Settings {
        let mut settings = Settings::default();
        settings.feishu.allowed = vec!["yuyu".to_string()];
        settings.github.allowed = vec!["yuyu".to_string()];
        settings.triage.allow_community = true;
        settings.triage.mode = crate::model::TriageMode::Auto;
        settings
    }

    fn message(actor: &str, addressed: bool) -> Trigger {
        Trigger::feishu(
            "oc_chat",
            "om_1",
            actor,
            "please fix the crash",
            Utc::now(),
            false,
            addressed,
            None,
            None,
            None,
        )
    }

    #[test]
    fn a_listed_person_who_names_the_agent_makes_an_explicit_request() {
        let policy = MandatePolicy::new(&settings());
        let gate = policy.gate(&message("yuyu", true), &thread(), &[], None);
        assert_eq!(
            gate,
            GateResult::Admissible {
                strength: Strength::Explicit,
                basis: MandateBasis::Addressed {
                    addressed: Addressed::Mention,
                    sender: Some("yuyu".to_string()),
                    rules: Vec::new(),
                },
            }
        );
    }

    #[test]
    fn a_remark_from_a_listed_person_is_only_an_inferred_candidate() {
        let policy = MandatePolicy::new(&settings());
        let gate = policy.gate(&message("yuyu", false), &thread(), &[], None);
        assert_eq!(
            gate,
            GateResult::Admissible {
                strength: Strength::Inferred,
                basis: MandateBasis::Admission {
                    cell: AdmissionCell::ListedUnaddressed,
                    addressed: None,
                    observation: None,
                    rules: Vec::new(),
                },
            }
        );
    }

    #[test]
    fn a_person_who_is_not_on_the_list_may_only_ask_when_the_community_is_allowed() {
        let mut settings = settings();
        settings.triage.allow_community = false;
        let policy = MandatePolicy::new(&settings);
        assert_eq!(
            policy.gate(&message("stranger", true), &thread(), &[], None),
            GateResult::Refused {
                reason: "not_allowed".to_string()
            }
        );

        settings.triage.allow_community = true;
        let policy = MandatePolicy::new(&settings);
        assert_eq!(
            policy.gate(&message("stranger", true), &thread(), &[], None),
            GateResult::Admissible {
                strength: Strength::Inferred,
                basis: MandateBasis::Admission {
                    cell: AdmissionCell::UnlistedAddressed,
                    addressed: Some(Addressed::Mention),
                    observation: None,
                    rules: Vec::new(),
                },
            }
        );
    }

    #[test]
    fn a_bot_may_not_start_work() {
        let policy = MandatePolicy::new(&settings());
        let mut trigger = message("yuyu", true);
        trigger.human = false;
        assert_eq!(
            policy.gate(&trigger, &thread(), &[], None),
            GateResult::Refused {
                reason: "bot".to_string()
            }
        );
    }

    #[test]
    fn only_the_auto_mode_accepts_an_inferred_candidate() {
        let mut settings = settings();
        settings.triage.mode = crate::model::TriageMode::Reply;
        let policy = MandatePolicy::new(&settings);
        assert!(!policy.admits_inferred(&[TRIAGE_RULE.to_string()]));

        settings.triage.mode = crate::model::TriageMode::Auto;
        let policy = MandatePolicy::new(&settings);
        assert!(policy.admits_inferred(&[TRIAGE_RULE.to_string()]));
        assert!(!policy.admits_inferred(&["other".to_string()]));
    }

    fn thread() -> crate::core::model::Thread {
        crate::core::model::Thread::new(
            crate::core::model::ThreadRef::new("feishu", "oc_chat"),
            Utc::now(),
        )
    }
}
