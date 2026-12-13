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
//! A person on the source's list, or a member of a selected Feishu group, makes an *explicit*
//! request when addressing the agent. Everything else worth assessing is *inferred*. The
//! difference is not politeness; it is the difference between an order and a suggestion, and it
//! decides what the worker may do with the answer.

use std::time::Duration;

use crate::config::Settings;
use crate::domain::{InboundEvent, Source};
use crate::kernel::contracts::{GateDecision, Gatekeeper, ScopeReading};
use crate::kernel::entities::{Addressed, AuthorityBasis, AuthorityLevel, ContactSlot};

/// The rule a triaged request matched.
pub const TRIAGE_RULE: &str = "triage";

/// The policy of one settings file.
pub struct AuthorityGate {
    /// The people whose request may start work.
    listed: Vec<String>,
    /// Whether a person who is not on the list may still ask for read-only work.
    allow_community: bool,
    /// Whether unlisted people may ask from groups the Feishu bot has joined.
    all_feishu_group_members: bool,
    /// Groups whose members may start work when they explicitly address the bot.
    feishu_task_chats: Vec<String>,
    /// Whether a triaged request may be implemented rather than only answered.
    triage_auto: bool,
    /// How long a judgement may take. It must cover the slowest triage the agent timeout allows.
    judgement_timeout: Duration,
    /// A version that changes when the rules change.
    version: String,
}

impl AuthorityGate {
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
        let mut task_chats: Vec<String> = settings
            .feishu
            .task_chats
            .iter()
            .map(|chat| chat.to_lowercase())
            .collect();
        task_chats.sort();
        task_chats.dedup();
        let task_chat_version = if task_chats.is_empty() {
            String::new()
        } else {
            format!(
                ":task-chats-{}",
                crate::domain::short_hash(&task_chats.join("\n"))
            )
        };
        Self {
            listed,
            allow_community: settings.triage.allow_community,
            all_feishu_group_members: settings.feishu.all_group_members,
            feishu_task_chats: task_chats,
            triage_auto: settings.triage.mode == crate::domain::IntentMode::Auto,
            judgement_timeout: settings.agent_timeout_read_only() + Duration::from_secs(300),
            version: format!(
                "pc-mate:{}:{}{}{}",
                settings.triage.mode.as_str(),
                settings.triage.allow_community,
                if settings.feishu.all_group_members {
                    ":all-feishu-groups"
                } else {
                    ""
                },
                task_chat_version
            ),
        }
    }

    /// Whether the actor is on the source's list.
    fn listed(&self, actor: &str) -> bool {
        self.listed
            .iter()
            .any(|listed| listed == &actor.to_lowercase())
    }

    fn in_task_chat(&self, trigger: &InboundEvent) -> bool {
        !trigger.channel.direct
            && trigger
                .meta
                .get("feishu_group")
                .and_then(serde_json::Value::as_bool)
                == Some(true)
            && trigger.channel.chat_id.as_ref().is_some_and(|chat_id| {
                self.feishu_task_chats
                    .iter()
                    .any(|task_chat| task_chat.eq_ignore_ascii_case(chat_id))
            })
    }

    /// An explicitly addressed Feishu request that may start a task.
    pub fn allows_feishu_request(&self, trigger: &InboundEvent) -> bool {
        trigger.source == Source::Feishu
            && trigger.human
            && trigger.addressed_kind().is_some()
            && (self.listed(&trigger.actor) || self.in_task_chat(trigger))
    }
}

impl Gatekeeper for AuthorityGate {
    fn version(&self) -> String {
        self.version.clone()
    }

    fn paused(&self) -> bool {
        false
    }

    fn gate(
        &self,
        trigger: &InboundEvent,
        _thread: &crate::kernel::entities::Conversation,
        _work_items: &[crate::kernel::entities::WorkItem],
        _received: Option<ScopeReading>,
    ) -> GateDecision {
        if !trigger.human {
            return GateDecision::Refused {
                reason: "bot".to_string(),
            };
        }
        let listed = self.listed(&trigger.actor);
        match trigger.source {
            // A chat message is a request when it names the agent, and a remark when it does not.
            Source::Feishu => match trigger.addressed_kind() {
                Some(addressed) if self.allows_feishu_request(trigger) => {
                    GateDecision::Admissible {
                        strength: AuthorityLevel::Explicit,
                        basis: AuthorityBasis::Addressed {
                            addressed,
                            sender: Some(trigger.actor.clone()),
                            rules: Vec::new(),
                        },
                    }
                }
                Some(addressed)
                    if self.allow_community
                        || (self.all_feishu_group_members && !trigger.channel.direct) =>
                {
                    GateDecision::Admissible {
                        strength: AuthorityLevel::Inferred,
                        basis: AuthorityBasis::Contact {
                            slot: ContactSlot::UnlistedDirect,
                            addressed: Some(addressed),
                            observation: None,
                            rules: Vec::new(),
                        },
                    }
                }
                Some(_) => GateDecision::Refused {
                    reason: "not_allowed".to_string(),
                },
                None if listed => GateDecision::Admissible {
                    strength: AuthorityLevel::Inferred,
                    basis: AuthorityBasis::Contact {
                        slot: ContactSlot::ListedQuiet,
                        addressed: None,
                        observation: None,
                        rules: Vec::new(),
                    },
                },
                None if ((self.all_feishu_group_members && !trigger.channel.direct)
                    || self.in_task_chat(trigger))
                    && trigger
                        .meta
                        .get("topic_followup")
                        .and_then(serde_json::Value::as_bool)
                        == Some(true) =>
                {
                    GateDecision::Admissible {
                        strength: AuthorityLevel::Inferred,
                        basis: AuthorityBasis::Contact {
                            slot: ContactSlot::UnlistedQuiet,
                            addressed: None,
                            observation: None,
                            rules: Vec::new(),
                        },
                    }
                }
                None => GateDecision::Refused {
                    reason: "not_allowed".to_string(),
                },
            },
            // An issue is a report, not an order: the triage decides what it means, and the
            // authorization it gets is inferred whatever the report says.
            Source::Github => {
                if listed {
                    GateDecision::Admissible {
                        strength: AuthorityLevel::Inferred,
                        basis: AuthorityBasis::Contact {
                            slot: ContactSlot::ListedQuiet,
                            addressed: None,
                            observation: None,
                            rules: Vec::new(),
                        },
                    }
                } else if self.allow_community {
                    GateDecision::Admissible {
                        strength: AuthorityLevel::Inferred,
                        basis: AuthorityBasis::Contact {
                            slot: ContactSlot::UnlistedQuiet,
                            addressed: None,
                            observation: None,
                            rules: Vec::new(),
                        },
                    }
                } else {
                    GateDecision::Refused {
                        reason: "not_allowed".to_string(),
                    }
                }
            }
        }
    }

    fn revalidate(&self, _authority: &crate::kernel::entities::Authority) -> bool {
        true
    }

    fn admits_inferred(&self, rules: &[String], scope: &str) -> bool {
        // An inferred question is answered by a read-only run in both response and auto mode.
        // Only auto mode may reach the write scope.
        rules.iter().any(|rule| rule == TRIAGE_RULE) && (self.triage_auto || scope == SCOPE_ANSWER)
    }

    fn judgement_timeout(&self) -> Duration {
        self.judgement_timeout
    }
}

/// The scope an inferred authorization may act under when the triage said to implement.
pub const SCOPE_IMPLEMENT: &str = crate::kernel::entities::SCOPE_TRIAGE_IMPLEMENT;
/// The scope an authorization may only answer under.
pub const SCOPE_ANSWER: &str = crate::kernel::entities::SCOPE_TRIAGE_ANSWER;

/// The address a person's request had, when it had one.
pub fn addressed_of(trigger: &InboundEvent) -> Option<Addressed> {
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
        settings.triage.mode = crate::domain::IntentMode::Auto;
        settings
    }

    fn message(actor: &str, addressed: bool) -> InboundEvent {
        InboundEvent::feishu(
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
        let policy = AuthorityGate::new(&settings());
        let gate = policy.gate(&message("yuyu", true), &thread(), &[], None);
        assert_eq!(
            gate,
            GateDecision::Admissible {
                strength: AuthorityLevel::Explicit,
                basis: AuthorityBasis::Addressed {
                    addressed: Addressed::Mention,
                    sender: Some("yuyu".to_string()),
                    rules: Vec::new(),
                },
            }
        );
    }

    #[test]
    fn a_remark_from_a_listed_person_is_only_an_inferred_candidate() {
        let policy = AuthorityGate::new(&settings());
        let gate = policy.gate(&message("yuyu", false), &thread(), &[], None);
        assert_eq!(
            gate,
            GateDecision::Admissible {
                strength: AuthorityLevel::Inferred,
                basis: AuthorityBasis::Contact {
                    slot: ContactSlot::ListedQuiet,
                    addressed: None,
                    observation: None,
                    rules: Vec::new(),
                },
            }
        );
    }

    #[test]
    fn a_community_topic_followup_has_only_inferred_authority() {
        let mut settings = settings();
        settings.triage.allow_community = false;
        settings.feishu.all_group_members = true;
        let policy = AuthorityGate::new(&settings);
        let mut followup = message("stranger", false);
        followup.meta["topic_followup"] = serde_json::json!(true);
        assert!(matches!(
            policy.gate(&followup, &thread(), &[], None),
            GateDecision::Admissible {
                strength: AuthorityLevel::Inferred,
                ..
            }
        ));
        followup.meta["topic_followup"] = serde_json::json!(false);
        assert!(matches!(
            policy.gate(&followup, &thread(), &[], None),
            GateDecision::Refused { .. }
        ));
    }

    #[test]
    fn a_person_who_is_not_on_the_list_may_only_ask_when_the_community_is_allowed() {
        let mut settings = settings();
        settings.triage.allow_community = false;
        let policy = AuthorityGate::new(&settings);
        assert_eq!(
            policy.gate(&message("stranger", true), &thread(), &[], None),
            GateDecision::Refused {
                reason: "not_allowed".to_string()
            }
        );

        settings.triage.allow_community = true;
        let policy = AuthorityGate::new(&settings);
        assert_eq!(
            policy.gate(&message("stranger", true), &thread(), &[], None),
            GateDecision::Admissible {
                strength: AuthorityLevel::Inferred,
                basis: AuthorityBasis::Contact {
                    slot: ContactSlot::UnlistedDirect,
                    addressed: Some(Addressed::Mention),
                    observation: None,
                    rules: Vec::new(),
                },
            }
        );
    }

    #[test]
    fn all_feishu_groups_admits_unlisted_questions_without_opening_github_or_writes() {
        let mut settings = settings();
        settings.triage.allow_community = false;
        settings.triage.mode = crate::domain::IntentMode::Response;
        settings.feishu.all_group_members = true;
        let policy = AuthorityGate::new(&settings);

        assert!(matches!(
            policy.gate(&message("stranger", true), &thread(), &[], None),
            GateDecision::Admissible {
                strength: AuthorityLevel::Inferred,
                ..
            }
        ));
        assert!(policy.admits_inferred(&[TRIAGE_RULE.to_string()], SCOPE_ANSWER));
        assert!(!policy.admits_inferred(&[TRIAGE_RULE.to_string()], SCOPE_IMPLEMENT));
        assert!(matches!(
            policy.gate(&message("yuyu", true), &thread(), &[], None),
            GateDecision::Admissible {
                strength: AuthorityLevel::Explicit,
                ..
            }
        ));

        let mut direct = message("stranger", true);
        direct.channel.direct = true;
        assert!(matches!(
            policy.gate(&direct, &thread(), &[], None),
            GateDecision::Refused { .. }
        ));
        let github = InboundEvent::github(
            "oceanbase/powercontext",
            42,
            "Question",
            "body",
            "stranger",
            Utc::now(),
            None,
            "2026-11-30T00:00:00Z",
            None,
            None,
        );
        assert!(matches!(
            policy.gate(&github, &thread(), &[], None),
            GateDecision::Refused { .. }
        ));
    }

    #[test]
    fn a_selected_group_members_mention_can_start_work_only_in_that_group() {
        let mut settings = settings();
        settings.triage.allow_community = false;
        settings.triage.mode = crate::domain::IntentMode::Response;
        settings.feishu.all_group_members = true;
        settings.feishu.task_chats = vec!["oc_selected".into()];
        let policy = AuthorityGate::new(&settings);

        let mut trigger = message("ou_member", true);
        trigger.channel.chat_id = Some("oc_selected".into());
        trigger.meta["feishu_group"] = serde_json::json!(true);
        assert!(matches!(
            policy.gate(&trigger, &thread(), &[], None),
            GateDecision::Admissible {
                strength: AuthorityLevel::Explicit,
                ..
            }
        ));

        trigger.channel.chat_id = Some("oc_other".into());
        assert!(matches!(
            policy.gate(&trigger, &thread(), &[], None),
            GateDecision::Admissible {
                strength: AuthorityLevel::Inferred,
                ..
            }
        ));

        trigger.channel.chat_id = Some("oc_selected".into());
        trigger.addressed = false;
        trigger.meta["topic_followup"] = serde_json::json!(true);
        assert!(matches!(
            policy.gate(&trigger, &thread(), &[], None),
            GateDecision::Admissible {
                strength: AuthorityLevel::Inferred,
                ..
            }
        ));

        trigger.addressed = true;
        trigger.channel.direct = true;
        assert!(matches!(
            policy.gate(&trigger, &thread(), &[], None),
            GateDecision::Refused { .. }
        ));
        trigger.channel.direct = false;
        trigger.meta["feishu_group"] = serde_json::json!(false);
        assert!(matches!(
            policy.gate(&trigger, &thread(), &[], None),
            GateDecision::Admissible {
                strength: AuthorityLevel::Inferred,
                ..
            }
        ));
        trigger.meta["feishu_group"] = serde_json::json!(true);
        let mut selected_only = settings.clone();
        selected_only.feishu.all_group_members = false;
        let selected_policy = AuthorityGate::new(&selected_only);
        trigger.addressed = false;
        assert!(matches!(
            selected_policy.gate(&trigger, &thread(), &[], None),
            GateDecision::Admissible {
                strength: AuthorityLevel::Inferred,
                ..
            }
        ));
        trigger.addressed = true;
        trigger.human = false;
        assert!(matches!(
            policy.gate(&trigger, &thread(), &[], None),
            GateDecision::Refused { .. }
        ));
    }

    #[test]
    fn changing_task_chats_changes_the_policy_version() {
        let mut settings = settings();
        let original = AuthorityGate::new(&settings).version();
        settings.feishu.task_chats = vec!["oc_selected".into()];
        let selected = AuthorityGate::new(&settings).version();
        assert_ne!(original, selected);
        settings.feishu.task_chats = vec!["oc_other".into()];
        assert_ne!(selected, AuthorityGate::new(&settings).version());
    }

    #[test]
    fn a_bot_may_not_start_work() {
        let policy = AuthorityGate::new(&settings());
        let mut trigger = message("yuyu", true);
        trigger.human = false;
        assert_eq!(
            policy.gate(&trigger, &thread(), &[], None),
            GateDecision::Refused {
                reason: "bot".to_string()
            }
        );
    }

    #[test]
    fn response_mode_accepts_an_inferred_answer_but_not_an_implementation() {
        let mut settings = settings();
        settings.triage.mode = crate::domain::IntentMode::Response;
        let policy = AuthorityGate::new(&settings);
        assert!(!policy.admits_inferred(&[TRIAGE_RULE.to_string()], SCOPE_IMPLEMENT));
        assert!(policy.admits_inferred(&[TRIAGE_RULE.to_string()], SCOPE_ANSWER));

        settings.triage.mode = crate::domain::IntentMode::Auto;
        let policy = AuthorityGate::new(&settings);
        assert!(policy.admits_inferred(&[TRIAGE_RULE.to_string()], SCOPE_IMPLEMENT));
        assert!(policy.admits_inferred(&[TRIAGE_RULE.to_string()], SCOPE_ANSWER));
        assert!(!policy.admits_inferred(&["other".to_string()], SCOPE_ANSWER));
    }

    fn thread() -> crate::kernel::entities::Conversation {
        crate::kernel::entities::Conversation::new(
            crate::kernel::entities::ConversationRef::new("feishu", "oc_chat"),
            Utc::now(),
        )
    }
}
