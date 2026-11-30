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
| Credentials stay out of state and logs | `Settings::agent.environment()` allowlist; no secret is written by `StateStore` | `env_allowlist_excludes_unknown_variables` |
| One poller at a time | `StateStore::lock` holds `poll.lock` with `fs2` | `seen_keys_survive_reopen` |

## Deliberate deviations

| Item | RFC 2919 asks for | What this workspace does | Why |
| --- | --- | --- | --- |
| Placement | A separate `pc-mate` repository (L162) | In-tree at `pc-mate/` | So reviewers can compare it against this repository's contracts. It shares no Cargo workspace with the Gateway and adds no dependency to the Python package, so moving it later needs no code change. |
| State | SQLite as the recovery source, with transactions and version checks (L162, L210) | File-backed `stateDir` with atomic renames | Not yet done; see gaps below. |

## Gaps

These are not implemented. Each is a real gap, not a local substitute that looks like conformance.

1. **SQLite recovery.** RFC L210 says memory only wakes workers and the database is the recovery
   source. Here `meta/seen.json` is the dedupe record and it is written *after* the side effect
   (reply, ticket), so a crash between the two replays the trigger. Moving the dedupe write before
   the side effect, inside a transaction, is the next change.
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
