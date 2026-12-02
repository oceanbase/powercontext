# PC-Mate conformance

Status of the `pc-mate` workspace against [Discussion #2922](https://github.com/oceanbase/powercontext/discussions/2922),
RFC [#2919](https://github.com/oceanbase/powercontext/pull/2919), and
[Discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899).

This file records what the code enforces today and what it does not. A row that cannot name a test
says so. Platform behavior that was not exercised is labeled unverified rather than claimed.

## Scope of this workspace

- `pc-mate/` is a repository-root Rust sub-program with its own `Cargo.toml`; it is not an
  `integrations/` entry and does not depend on the Python package.
- M1 is read-only: one public PowerContext Scope through `POST /v1/context/prepare`, GitHub issue
  reads through the public API, and no GitHub issue, comment, label or PR write.
- M2 adds GitHub writes through a per-repository GitHub App installation token, only after a
  configured maintainer approves the exact stored text at the current case version.
- PC content writes, private Memory, group-message Source capture, knowledge ingestion and
  publishing to GitHub remain out of scope.
- The implementation stage runs the agent with write access inside a per-case Git worktree
  (`stateDir/work/<case>`), never in the shared checkout. The controller commits the result on a
  local branch; pushing, opening a pull request and merging stay with a person.

## Enforced by code

| Requirement | Where it is enforced | Test |
| --- | --- | --- |
| Triage never mutates the repository | `Workflow::process` runs `AgentRun { read_only: true }`; `claude` gets only `Read,Grep,Glob`, `codex` runs under `--sandbox read-only`, and `finish_run` compares `git status --porcelain` before and after, failing the run if the checkout changed | `a_read_only_run_gets_no_write_tool_and_no_skip_permissions`, `a_read_only_run_is_confined_by_the_sandbox_flag`, `a_read_only_run_must_leave_the_checkout_unchanged` |
| The implementation agent writes only inside its own worktree | `Workflow::implement_in_worktree` creates `stateDir/work/<case>` with `git worktree add -b` and runs the agent with that directory as `cwd`; the shared checkout is never a write target | `an_accepted_task_is_implemented_inside_its_own_worktree`, `two_cases_get_distinct_worktrees_and_the_shared_checkout_stays_clean` |
| The controller, not the agent, records the change | `worktree::commit_all` stages and commits with a fixed identity, saves `stateDir/cases/<case>/worktree.patch`, and stores branch, base and head in `stateDir/cases/<case>/worktree.json` | `the_controller_commits_the_agent_work_and_saves_the_patch` |
| Two cases never share a branch | the branch name combines the configured prefix, a slug of the title and a hash of the case id, and an existing branch without a worktree record is refused | `a_branch_name_is_readable_and_case_specific`, `two_cases_get_distinct_worktrees_and_the_shared_checkout_stays_clean` |
| Cleanup cannot remove anything else | `worktree::remove` refuses a recorded path that is not under this installation's `stateDir/work`, and refuses the shared checkout; uncommitted work is saved as a patch first | `cleanup_refuses_a_recorded_path_outside_the_installation_work_directory`, `cleanup_saves_uncommitted_work_before_removing_the_worktree` |
| No agent writes the shared checkout, not even by hand | `pc-mate run --write` goes through `App::run_agent_in_worktree`; the only remaining write path in the binary is the worktree one | `an_unattended_implementation_refuses_a_runner_that_cannot_confine_its_writes`; no live CLI test |
| The pipeline stops at the proposal when the executor is off | `executor.enabled: false` skips `implement_in_worktree`, so the ticket ends in `Proposed` and no worktree exists | `a_disabled_executor_stops_after_the_read_only_proposal` |
| An implementation reply names the branch and claims no publication | `implementation_reply` prints the branch, the commit and the changed files, and states that nothing was pushed | `an_implementation_reply_names_the_branch_and_claims_no_publication` |
| A flattened group event still requires an explicit address | `parse_event` accepts a group message only when a structured mention matches the bot id/app id, or when `feishu.botName` is set and the rendered text contains `@<botName>`; an unaddressed group message is still rejected, so RFC 2919 L92 full group ingestion stays excluded | `flattened_group_event_with_display_name_only_is_accepted`, `a_group_mention_without_a_bot_identity_is_ignored` |
| A typed command is read from the message, not the assembled context | `Trigger::message` keeps the latest GitHub comment or the Feishu message; `Trigger::command_text` strips a leading bot mention; `App::handle_command` parses only that | `a_command_is_read_from_the_message_not_the_assembled_context`, `a_mention_is_stripped_before_a_strict_command_match` |
| `observe` refuses commands as well as triage | `App::handle_command` logs and returns before `confirm`/`approve`, so a resolution or an approval changes nothing | `observe_mode_declines_a_typed_approval` |
| A failed delivery is retried | `App::process_trigger_result` admits work through `Store::reserve` only; the readable mirror is written for inspection and never decides admission | `a_failed_delivery_is_retried_although_a_mirror_exists` |
| The model cannot reach MCP write tools | Claude is started with `--strict-mcp-config`, an empty MCP config, `--disallowedTools mcp__*`, and no setting sources; Codex uses `--ignore-user-config`, `--ignore-rules` and `--ephemeral` | runner unit tests |
| A read-only run cannot write through the runner | Claude gets only `Read,Grep,Glob`; Codex runs under `--sandbox read-only`; OpenCode cannot remove its own write and shell tools, so a read-only run is refused before the CLI is spawned | `a_read_only_run_gets_no_write_tool_and_no_skip_permissions`, `a_read_only_run_is_confined_by_the_sandbox_flag`, `a_read_only_run_is_refused_rather_than_assumed_safe` |
| Bot credentials do not reach the model or its shell | `AgentConfig::environment` is an allowlist that excludes `GH_TOKEN`, `GITHUB_TOKEN`, `LARK_*`, `FEISHU_*`, `GIT_ASKPASS` and SSH agent variables; only model-provider prefixes pass | `the_environment_is_an_allowlist_not_a_denylist` |
| A reply body reaches Feishu verbatim and lands in the chat timeline | `reply_body`/`chat_body` build the JSON payload and pass it on stdin to `lark-cli api POST ... --data -`, so no untrusted text becomes an argv value and no shortcut flag is relied on for stdin; `reply_in_thread` is not set, so a group reply is visible in the chat itself | `reply_payloads_are_read_from_stdin_not_argv`; no live delivery test |
| The Feishu CLI still gets its own credentials | `FeishuSource::from_settings` uses the process environment, while the agent child gets the restricted allowlist | compile-time separation; no live test |
| M1 reads PowerContext only through `POST /v1/context/prepare` | `PowerContextClient::prepare`; no MCP catalogue is registered and `include_reuse` is `false` | `the_request_asks_for_no_reuse_binding_and_carries_no_receipt` |
| An empty PowerContext result is explicit evidence absence | `Workflow::process_with_case` logs `status: empty` and tells the model not to guess | triage prompt test coverage |
| GitHub reads do not need issue write permission | With `writeMode: off`, `GithubSource` reads the public API without a token | `parses_open_issue_payload` |
| M2 writes require a per-repository GitHub App | `GithubConfig` requires `appId`, `installationId` and a private key; `validate_installation` accepts exactly one repository (fetched from `GET /installation/repositories` when the token response omits the list) and requires `issues: write` | `a_minimal_one_repository_token_is_accepted`, `extra_permissions_are_rejected`, `tokens_for_more_than_one_repository_are_rejected`, `a_token_for_another_repository_is_rejected`, `missing_issue_write_is_rejected` |
| M2 tokens are short-lived | `installation_token` requests a JWT bounded to ten minutes and rejects installation tokens that are expired or live longer than one hour | `a_long_lived_token_is_rejected` |
| An approval binds the target, text and case version | `PendingAction::token` hashes a canonical envelope of case id, case version, target and content; `approve` rejects a mismatched token or a stale case version; `ready_to_send` recomputes the envelope | `approval_is_bound_to_the_reviewed_content`, `editing_after_approval_invalidates_it`, `the_token_binds_the_target_and_case_version`, `changing_the_target_after_approval_invalidates_it`, `a_stale_case_version_cannot_be_approved` |
| A public proposal never carries an approval token | `compose_proposal_reply` contains only the public text; the exact command is sent to the approval chat | `a_public_proposal_never_carries_an_approval_token` |
| The approval request shows the exact text and a copyable command | `approval_message` prints the bounded stored content and a plain `确认写入 <id> <token>` line; the dedicated approval chat accepts the command without an `@` mention | `the_private_approval_request_contains_the_exact_command_and_full_text`, `the_approval_chat_is_accepted_without_a_mention` |
| A case confirmation names the version it saw | `parse_confirmation` requires `问题版本`/`caseVersion` and treats every alias as a field delimiter, so field order does not matter; `Case::resolve` rejects a stale version | `a_complete_confirmation_carries_every_auditable_field`, `a_case_version_field_does_not_have_to_come_first`, `a_stale_confirmation_is_rejected` |
| Only a configured maintainer may resolve or approve | `App::is_maintainer` uses the GitHub list for GitHub actors and the Feishu list for Feishu actors; both commands refuse everyone else | `only_an_actor_on_the_channels_maintainer_list_may_act` |
| A bot identity cannot resolve or approve | `App::confirm` and `App::approve` require `trigger.human` | command path; no scripted adapter harness |
| Only a confirmation resolves a problem | `Case::resolve` requires confirmer, verification, statement, evidence and current version | `happy_path_reaches_resolved_only_through_confirmation`, `a_bare_transition_cannot_resolve` |
| A resolved problem publishes nothing | `App::confirm` cancels unsent actions; `App::approve` refuses a terminal case and retires the action | `resolving_a_case_retires_its_unpublished_actions_and_keeps_what_was_sent`, `only_an_action_that_never_left_the_process_can_be_cancelled` |
| A send cannot be retried blindly | `WriteOutcome::{Sent, Failed, Unknown}`; 4xx is `Failed`, 5xx/timeouts are `Unknown`; `mark_sending` is persisted before the request, so an in-flight send cannot be re-approved; only `Sent` marks sent and `Unknown` is never re-sent | `connect_failures_are_definite_but_timeouts_are_unknown`, `an_unknown_outcome_is_not_resent`, `a_started_send_cannot_be_reapproved_into_a_second_write` |
| A failed send may be retried; an approved-but-unsent action may be finished | `PendingAction::approve` accepts `Pending`, `Failed` and `Approved`, always rechecking the token and version; `Sending` is intentionally excluded | `an_approved_action_can_be_finished_by_approving_it_again` |
| GitHub comments and labels are not posted directly by the workflow | `Workflow::reply` and `try_labels` create pending `GithubComment` / `GithubLabels` actions; `App::reply` withholds GitHub command responses | `a_public_proposal_never_carries_an_approval_token`; no live platform test |
| Every queued GitHub write asks the maintainer chat | `notify_approval` is called for comments, labels and issues; `feishu.approvalChat` is mandatory and has no public-chat fallback | `the_private_approval_request_contains_the_exact_command_and_full_text` |
| A case and its pending action commit together | `Store::commit_case_and_action` writes both in one transaction | `a_case_and_its_pending_action_are_written_together` |
| An event is recorded before its side effects and survives a restart | `Store::reserve` writes first; `complete`/`fail` follow; `MAX_ATTEMPTS = 3` | reserve/replay/attempt tests in `store.rs` |
| Every state change is auditable | `audit` rows for reservation, triage, resolution, approval, send, failure, unknown and cancellation | `audit_rows_come_back_in_the_order_they_happened` |
| A case is keyed by the thread | `case_key` uses `repository#number` on GitHub and `chat#thread` on Feishu; `Channel::thread_id` carries the root while `message_id` stays the reply's own id for delivery | `a_case_is_keyed_by_the_thread_nothing_else` |
| A baseline skip survives the next poll | `Store::skip` inserts a `skipped` row even when the event was never reserved | `a_baselined_event_is_persisted_without_a_reservation` |
| A failed reply fails the event | the answer, insufficient-evidence, draft and proposal paths persist the stage and return the send error instead of completing the event with `replied=false` | `a_failed_feishu_reply_marks_the_event_failed` |
| Scheduled maintenance never writes checkout | `App::prune_keynotes` calls `KeynotesManager::prune_scheduled`, which keeps promotion candidates in `keynotes.md`; only manual `keynotes prune` writes `promoteTo` | `a_scheduled_prune_does_not_write_repository_instructions` |
| One poller at a time | `StateStore::lock` holds `poll.lock` with `fs2` | `seen_keys_survive_reopen` |

## Deliberate choices

| Item | Discussion #2922 / RFC 2919 asks for | What this workspace does | Why |
| --- | --- | --- | --- |
| Placement | repository-root `pc-mate/` Rust sub-program, not an `integrations/` entry | exactly that: independent Cargo project, no `[[integrations]]`, no lifecycle copies | matches the updated decision |
| State | SQLite for events, approvals and audit | events, cases, confirmations, facts, audit and actions are in `state.db`; triage/ticket JSON files are a readable mirror | the mirror is inspectable; SQLite owns replay and recovery |
| PowerContext calling surface | `POST /v1/context/prepare` plus MCP `search_memory` / `get_artifact` | HTTP `prepare_context` only; no MCP client, and agent MCP is disabled | stricter than the allowlist: the bot cannot reach any MCP write tool |
| Approval channel | a human approval bound to content and version | typed `确认写入 <id> <token>` in a private Feishu chat; GitHub command responses are withheld | M2 does not post to GitHub without approval, including command acknowledgements |
| Label/channel sender | any side effect that needs approval | `GithubIssue`, `GithubComment`, `GithubLabels` use the same pending-action path; `ChannelMessage` is stored but not implemented | three GitHub senders are better than one; the unimplemented target fails explicitly |
| OpenCode runner | an advertised `agent.kind` that can run read-only | writable manual runs only; every read-only run is refused with an error that names the alternative | the CLI exposes no per-run way to remove `edit`, `write` and `bash`, and an empty config only drops user configuration, not built-in tools |
| Implementation boundary | Discussion #2922 separates triage from code execution and gives every implementation task its own Git worktree | exactly that: one worktree and branch per case under `stateDir/work`, the agent runs there with write access, the controller commits the result locally | a shared checkout cannot hold two half-finished implementations, and keeping the branch local keeps the publication decision with a person |

## Gaps

These are not implemented. None is papered over by a local substitute.

1. **GitHub issue/PR state is not refreshed.** The poll lists open issues, skips every item whose
   `pull_request` field is set, and never reads a linked PR's state. `Case::record_fact` and the
   `case_facts` table exist and are tested, but no live GitHub path calls them. M1's
   "read existing issue/PR state for follow-up" acceptance is therefore incomplete.
2. **PowerContext enforcement is a deployment precondition, not a code check.** `pc-mate` sends
   `scope_id` and a bearer token; it cannot verify that the Server runs `access_mode=enforced`,
   that the Principal has only `scope.read`, or that a private Scope would be refused. Those
   acceptance cases must be run against the real Server.
3. **M2 entry gates are not all in this PR.** The Feishu `open_id` to PC Principal mapping,
   group-message Source capture, retention/redaction rules and private-Memory boundaries are not
   implemented here. This PR implements the GitHub App and approval mechanism only.
4. **Recovered work is reported, not replayed.** Startup logs unfinished events and open actions;
   pending approval notifications are retried on startup and subsequent GitHub polls using the channel idempotency key; an approved-but-unsent action can be finished by approving the same text again, while an action
   that had already started sending remains `sending` and must be reconciled by a maintainer. A
   failed delivery is retried when the source offers the trigger again, but startup itself does not
   replay it, and an event whose trigger payload was never stored cannot be replayed at all.
5. **Usage record missing.** What retrieval recalled, what the answer cited and the evidence
   reference (RFC 2919 L233) are not stored.
6. **Real-platform acceptance missing.** No test runs against Feishu, GitHub or a real model.
   GitHub App token validation is tested against a synthetic payload; the real installation
   response shape is unverified. Local tests do not establish that GitHub grants exactly the
   permissions the validator expects. The implementation stage has not run against a real model
   either: the worktree lifecycle is covered by tests, but no real diff has been produced yet.
7. **The agent's test report is not verified.** The controller commits the worktree and saves the
   patch, but it does not re-run the tests the agent claims to have run. A reported test result is
   the agent's claim, and the reply labels it as such.
8. **GitHub command acknowledgements are not public.** On GitHub, `App::reply` withholds command
   responses instead of creating an approval for them. A maintainer who approves from GitHub sees
   the result only in the local log or in the Feishu approval chat.

## Out of scope by the discussion

Publishing to GitHub (push, pull request, merge), arbitrary shell, full group-history import,
multi-tenancy, multi-agent orchestration, PC content writes, and private Memory in group chats. The
implementation stage changes code in a local worktree only, and it publishes nothing.

## Verification

Local:

```text
cargo check --locked --manifest-path pc-mate/Cargo.toml --all-targets
cargo test  --locked --manifest-path pc-mate/Cargo.toml
cargo fmt   --manifest-path pc-mate/Cargo.toml --all --check
cargo clippy --locked --manifest-path pc-mate/Cargo.toml --all-targets -- -D warnings
```

Not verified: real GitHub App installation token, real GitHub comment/issue/label writes, real
Feishu approval delivery, real PowerContext Scope/Principal enforcement, real model runs.
