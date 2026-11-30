# RFC 2919 conformance

Status of the `pc-mate` workspace against [RFC #2919](https://github.com/oceanbase/powercontext/pull/2919)
and [Discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899).

Both are still open documents. This file records what the code actually enforces today, and what it
does not, so a reviewer does not have to infer either from prose. Every test named here exists; a row
that cannot name one says so.

## Enforced by code

| Requirement | Where it is enforced | Test |
| --- | --- | --- |
| Triage never mutates the repository | `Workflow::process` runs `AgentRun { read_only: true }`; `claude` is stripped of every write tool, `codex` runs under `--sandbox read-only` | `a_read_only_run_gets_no_write_tool_and_no_skip_permissions`, `a_read_only_run_is_confined_by_the_sandbox_flag` |
| Nothing is edited, committed, pushed or opened | The pipeline ends at `propose_implementation`; the crate has no worktree, commit, push or pull-request call | `a_proposal_reply_never_claims_the_code_changed` |
| An accepted item becomes a proposal, not an implementation | `propose_implementation` sets `implemented = false` and `TicketState::Proposed` | `a_proposal_reply_never_claims_the_code_changed` |
| Only a verified bot identity is ignored, so the bot does not answer itself | `FeishuSource` compares `bot_id`/`app_id` | `parse` unit tests |
| Group ingestion cannot be widened | `FeishuSource` accepts only a mention or a direct message; there is no switch to relax it (L92) | `group_message_requires_a_mention` |
| Confidence decides the action (#2899) | `TriageVerdict::gate`: `< 2` answers that evidence is missing, `2..8` drafts in the thread, `≥ 8` **and** all four evidence fields may file | `the_confidence_gate_uses_the_2899_scale`, `high_confidence_without_evidence_is_a_draft_not_a_filing` |
| A problem has a lifecycle, not just a delivery state (L214) | `Case` with `open → investigating → waiting_reporter → resolved`, `paused`, and `resolved → investigating` on a reproduction; a bare transition to `resolved` or `waiting_reporter` is refused | `happy_path_reaches_resolved_only_through_confirmation`, `a_bare_transition_cannot_resolve`, `illegal_moves_are_refused` |
| `waiting_reporter` always carries a concrete reason | `Case::wait_for_reporter` rejects an empty reason; `update_waiting_reason` replaces it without a state change | `waiting_requires_a_reason_and_pause_requires_one_too`, `a_new_reason_does_not_need_a_state_change_but_needs_to_be_concrete` |
| Only a confirmation resolves a problem (L216) | `Case::resolve` requires confirmer, verification, statement and evidence, all non-empty | `a_confirmation_without_evidence_cannot_resolve` |
| A merged pull request, a closed issue or a release is progress, never a resolution (L216) | `Case::record_fact` stores the fact and leaves `state` and `version` untouched | `merged_pull_request_never_resolves_a_case` |
| An out-of-order observation cannot roll a fact backwards | `record_fact` compares `observed_at` and returns `FactChange::IgnoredStale` | `a_late_older_observation_does_not_roll_a_fact_back` |
| A confirmation addresses a case version (L218) | `Confirmation::case_version` must equal `Case::version`, which every accepted state change bumps; a rejected confirmation is not recorded | `a_stale_confirmation_is_rejected` |
| A confirmation is typed, not inferred | `parse_confirmation` accepts only `确认解决`/`confirm-resolved` with `版本`/`环境`/`结果`/`证据` keys; wording like "已解决" is not a confirmation | `plain_resolved_wording_is_not_a_confirmation`, `a_confirmation_without_evidence_is_incomplete_not_guessed` |
| A bot cannot resolve a problem | `App::confirm` refuses a sender that is not a human identity, whatever the message says | (covered by the same command path; no scripted adapter harness yet) |
| A publication is approved before it exists (L208) | `ConfidenceGate::File` creates a `PendingAction`; the issue is filed only after `确认写入 <id> <token>` | `the_approval_line_names_the_action_and_the_digest_of_the_text_above_it` |
| The approval is bound to the text that was read | `PendingAction::approve` compares the token against `content_hash`; editing the content afterwards makes `ready_to_send` fail with `stale_approval` | `approval_is_bound_to_the_reviewed_content`, `editing_after_approval_invalidates_it` |
| An unapproved or indeterminate action is not sent | `ready_to_send` requires `Approved`; an `Unknown` outcome is refused rather than retried | `an_unapproved_action_cannot_be_sent`, `an_unknown_outcome_is_not_resent` |
| A resolved problem publishes nothing | `App::confirm` retires the case's unsent actions; `App::approve` refuses a terminal case and cancels the offer instead of filing | `resolving_a_case_retires_its_unpublished_actions_and_keeps_what_was_sent`, `only_an_action_that_never_left_the_process_can_be_cancelled` |
| A typed approval is as strict as a button (L180) | `parse_approval` requires the action id and a digest of at least 8 hex characters, and refuses a trailing word | `an_approval_without_a_token_or_with_extra_words_is_refused` |
| The case and its pending action commit together (L235) | `Store::commit_case_and_action` writes both in one transaction | `a_case_and_its_pending_action_are_written_together` |
| An event is recorded before its side effects, and a restart recovers from the database (L210) | `Store::reserve` writes the row first; `complete`/`fail` follow the side effects. A crash leaves a `reserved` row that becomes retryable, a `done` row is never replayed | `a_reserved_event_is_not_reserved_twice`, `a_finished_event_is_never_rerun`, `a_reservation_left_by_a_crash_becomes_retryable` |
| A failing event is not retried forever | `MAX_ATTEMPTS = 3`, then `Reserve::Exhausted` and a log line naming the event for a person | `a_failure_is_retried_until_the_attempt_budget_is_spent` |
| A restart names what it did not finish | `App::report_recovery` logs unfinished events and open actions at startup | `only_unfinished_actions_are_reported_after_a_restart` |
| Every state change is auditable | `audit` table, written with `event.reserved`, `triage.completed`, `case.resolved`, `action.approved`, `action.sent`, `action.failed` | `audit_rows_come_back_in_the_order_they_happened` |
| Credentials stay out of state and logs | `AgentConfig::environment` is an allowlist, so an unlisted secret is excluded by default | `the_environment_is_an_allowlist_not_a_denylist` |
| A case is keyed by the thread, so a follow-up finds it | `case_key` uses `repository#number` on GitHub and `chat#thread` on Feishu | `a_case_is_keyed_by_the_thread_nothing_else` |
| One poller at a time | `StateStore::lock` holds `poll.lock` with `fs2` | `seen_keys_survive_reopen` |

## Deliberate deviations

| Item | RFC 2919 asks for | What this workspace does | Why |
| --- | --- | --- | --- |
| Placement | A separate `pc-mate` repository (L162) | In-tree at `pc-mate/` | So reviewers can compare it against this repository's contracts. It shares no Cargo workspace with the Gateway and adds no dependency to the Python package, so moving it later needs no code change. |
| State | SQLite as the recovery source (L210) | Events, audit, cases, confirmations, facts and pending actions are in `state.db`; triage and ticket records are still JSON files kept as a readable mirror | The mirror is intentional — `cat` is how this service is inspected — but it is not the record that decides whether anything runs. |
| Approval target | Any side effect that needs approval (L208) | Only `GithubIssue` has a sender. A `ChannelMessage` or `GithubComment` action is written as a record and then marked failed instead of being sent | One sender that is bound to an approval is better than three that are not. The failure is recorded and replied, not swallowed. |

## Gaps

These are not implemented. Each is a real gap, not a local substitute that looks like conformance.

1. **A reporter and a maintainer are not distinguished.** `App::confirm` and `App::approve` check that
   the sender is a human identity, which excludes a bot but not an unrelated human. The RFC gives
   maintainers the authority to resolve and to approve a publication; without a configured allowlist
   any human in the repository has it. This is the largest remaining authorization gap.
2. **Recovered work is reported, not resumed.** `App::report_recovery` names unfinished events and
   open actions at startup, and an approved action can be finished by approving it again, but an
   event whose trigger payload was never stored cannot be replayed. Resuming it needs the payload
   persisted first.
3. **Usage record.** The RFC asks for what retrieval recalled, what the answer cited and the evidence
   reference (L233). None of it is stored, because nothing records which references the model used.
4. **Knowledge-base ingestion.** The PowerContext `knowledge-base` plugin has no public contract this
   repository can verify against a running Core, so nothing is imported. A guessed endpoint plus a
   fixture test would look like conformance and prove nothing.
5. **Real-platform acceptance.** No test runs against Feishu, GitHub or a real model. Commands are
   covered by their parsers and by domain tests, but `App::confirm` and `App::approve` have no
   scripted-adapter harness, so their wiring is reviewed rather than executed.

## Out of scope by the RFC

Automatic code changes, merging, arbitrary shell, full group-history import, multi-tenancy and
multi-agent orchestration (RFC L102). The first two were removed from this workspace after they were
found in the prototype; see the commit that replaced the worktree path with a proposal.
