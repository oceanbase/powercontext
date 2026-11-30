# RFC 2919 conformance

Status of the `pc-mate` workspace against [RFC #2919](https://github.com/oceanbase/powercontext/pull/2919)
and [Discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899).

Both are still open documents. This file records what the code actually enforces today, and what it
does not, so a reviewer does not have to infer either from prose.

## Enforced by code

| Requirement | Where it is enforced | Test |
| --- | --- | --- |
| Triage never mutates the repository | `Workflow::process` runs `AgentRun { read_only: true }`; `claude` gets `--tools Read,Grep,Glob`, `codex` gets `--sandbox read-only` | `a_group_message_never_reaches_a_write_path` (smoke) |
| Nothing is edited, committed, pushed or opened | The pipeline ends at `propose_implementation`; there is no worktree, commit, push or pull-request call in the crate | `a_proposal_reply_never_claims_the_code_changed` |
| An accepted item becomes a proposal, not an implementation | `propose_implementation` sets `implemented = false` and `TicketState::Proposed` | `a_proposal_reply_never_claims_the_code_changed` |
| Only a verified bot identity is ignored, so the bot does not answer itself | `FeishuSource` compares `bot_id`/`app_id` | `parse` unit tests |
| Unaddressed group chatter is not ingested by default | `observe_all_messages: false` (default) requires a mention or a direct message | `a_message_without_a_mention_is_ignored` |
| A lesson is recorded only when it is actionable | `parse_lesson` requires both `rule` and `why`; `rule: none` records nothing | `a_lesson_is_recorded_only_when_it_is_actionable` |
| Confidence decides the action (#2899) | `TriageVerdict::gate`: `< 2` answers that evidence is missing, `2..8` drafts in the thread, `≥ 8` **and** all four evidence fields may file | `the_confidence_gate_uses_the_2899_scale`, `high_confidence_without_evidence_is_a_draft_not_a_filing` |
| Group ingestion cannot be widened | `FeishuSource` accepts only a mention or a direct message; the `observe_all_messages` switch is gone | `group_message_requires_a_mention` |
| An event is recorded before its side effects, and a restart recovers from the database (L210) | `Store::reserve` writes the row first; `complete`/`fail` follow the side effects. A crash leaves a `reserved` row that becomes retryable, a `done` row is never replayed | `a_reserved_event_is_not_reserved_twice`, `a_finished_event_is_never_rerun`, `a_reservation_left_by_a_crash_becomes_retryable` |
| A failing event is not retried forever | `MAX_ATTEMPTS = 3`, then `Reserve::Exhausted` and a log line naming the event for a person | `a_failure_is_retried_until_the_attempt_budget_is_spent` |
| Every state change is auditable | `audit` table, written with `event.reserved` and `triage.completed` | `audit_rows_come_back_in_the_order_they_happened` |
| Credentials stay out of state and logs | `Settings::agent.environment()` allowlist; no secret is written by `StateStore` | `env_allowlist_excludes_unknown_variables` |
| One poller at a time | `StateStore::lock` holds `poll.lock` with `fs2` | `seen_keys_survive_reopen` |

## Deliberate deviations

| Item | RFC 2919 asks for | What this workspace does | Why |
| --- | --- | --- | --- |
| Placement | A separate `pc-mate` repository (L162) | In-tree at `pc-mate/` | So reviewers can compare it against this repository's contracts. It shares no Cargo workspace with the Gateway and adds no dependency to the Python package, so moving it later needs no code change. |
| State | SQLite as the recovery source (L162, L210) | Events and audit are in `state.db`; triage and ticket records are still JSON files kept as a readable mirror | Partly done. The file mirror is intentional — `cat` is how this service is inspected — but case and usage records still live only in files. |

## Gaps

These are not implemented. Each is a real gap, not a local substitute that looks like conformance.

1. **Recovered work is not resumed.** `Store::unfinished()` lists events a restart must not forget,
   but nothing calls it yet: the poller re-derives candidates from GitHub and Feishu, so a `reserved`
   row is retried only because the same trigger is delivered again. A startup sweep that replays
   `unfinished()` is the remaining step, and it needs the side effects to be idempotent first.
2. **Lifecycle and evidence-bound confirmation.** There is no case state machine, no confirmation
   record, and no rule that only a reporter confirmation or a maintainer's verified evidence resolves
   an issue. `TicketState` is a delivery state, not a case lifecycle.
3. **Approval and audit.** Nothing is written to any system of record other than the reply itself,
   and there is no approval step bound to the exact text a reviewer saw.
4. **Usage record.** The RFC asks for what was recalled, what the answer cited, and the evidence
   reference. None of that is stored.
5. **Knowledge-base ingestion.** The PowerContext `knowledge-base` plugin has no public contract this
   repository can verify against a running Core, so nothing is imported. A guessed endpoint plus a
   fixture test would look like conformance and prove nothing.
6. **Real-platform acceptance.** Every test runs against scripted adapters. Feishu delivery, GitHub
   replies and real model runs are unverified.

## Out of scope by the RFC

Automatic code changes, merging, arbitrary shell, full group-history import, multi-tenancy and
multi-agent orchestration (RFC L102). The first two were removed from this workspace after they were
found in the prototype; see the commit that replaced the worktree path with a proposal.
