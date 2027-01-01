# PC-Mate conformance

Status of the `pc-mate` workspace against [Discussion #2922](https://github.com/oceanbase/powercontext/discussions/2922),
RFC [#2919](https://github.com/oceanbase/powercontext/pull/2919), and
[Discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899).

This file records what the code enforces today and what it does not. A row that cannot name a test
says so. Platform behavior that was not exercised is labeled unverified rather than claimed.

## Scope of this workspace

- `pc-mate/` is a repository-root Rust sub-program with its own `Cargo.toml`; it is not an
  `integrations/` entry and does not depend on the Python package.
- Evidence comes from the public PowerContext Scope through `POST /v1/context/prepare`
  and from GitHub through the REST API.
- pc-mate's own memory lives in PowerContext, not in a local file: lessons are written with
  `POST /v1/memory/remember` (`kind: lesson`) and read back with `POST /v1/memory/search` in
  `powercontext.memoryScopeId`. The local keynotes file is only the offline fallback for an
  installation without PowerContext.
- GitHub issue and comment writes use a per-repository GitHub App installation token. By default,
  queued writes require a configured maintainer to approve the exact text at the current case
  version. The optional `github.issueAutoCreate` setting lets selected Feishu groups create issues
  without that per-write approval. `github.issueAutoTrack` extends this exception to accepted
  implementation requests in those groups; both depart from RFC 2919's issue approval rule.
  When the request identifies an existing open issue in the configured repository, the implementation
  reuses and links it instead of creating a second issue.
- PC content writes outside pc-mate's own lesson memory, private Memory, group-message Source
  capture and knowledge ingestion remain out of scope.
- The implementation stage runs the agent with write access inside a per-case Git worktree
  (`stateDir/work/<case>`), never in the shared checkout. The controller commits the result on a
  local branch and, when `operator.push` is on, pushes that branch to `git.remote` before the
  worktree is removed. `github.pullRequest.enabled` authorizes opening a pull request for
  the pushed branch and running the review loop. People control merging.
- The pipeline is a supervisor over an agent. The supervisor decides what should happen; the agent
  does it. The first step classifies the message using `triage.intents`.

## Enforced by code

| Requirement | Where it is enforced | Test |
| --- | --- | --- |
| Triage never mutates the repository | `Supervisor::triage` runs `AgentRun { read_only: true }`; `claude` gets only `Read,Grep,Glob`, `codex` runs under `--sandbox read-only`, and `finish_run` compares `git status --porcelain` before and after, failing the run if the checkout changed | `a_read_only_run_gets_no_write_tool_and_no_skip_permissions`, `a_read_only_run_is_confined_by_the_sandbox_flag`, `a_read_only_run_must_leave_the_checkout_unchanged` |
| The implementation agent writes only inside its own worktree | `Supervisor::implement_work_item` creates `stateDir/work/<case>` with `git worktree add -b` and runs the agent with that directory as `cwd`; the shared checkout is never a write target | `an_accepted_task_is_implemented_inside_its_own_worktree`, `two_cases_get_distinct_worktrees_and_the_shared_checkout_stays_clean` |
| The controller, not the agent, records the change | `worktree::commit_all` stages and commits with a fixed identity, saves `stateDir/cases/<case>/worktree.patch`, and stores branch, base and head in `stateDir/cases/<case>/worktree.json`; a run that changed nothing keeps the patch an earlier round saved | `the_controller_commits_the_agent_work_and_saves_the_patch`, `a_run_that_changes_nothing_keeps_the_patch_an_earlier_round_saved` |
| Two cases never share a branch | the branch name combines the configured prefix, a slug of the title and a hash of the case id, so it names one case alone; a branch of that name left by an earlier removal is continued, and a branch another worktree holds is refused | `a_branch_name_is_readable_and_case_specific`, `two_cases_get_distinct_worktrees_and_the_shared_checkout_stays_clean` |
| Cleanup cannot remove anything else | `worktree::cleanup` refuses a recorded path that is not under this installation's `stateDir/work`, and refuses the shared checkout; uncommitted work is saved as a patch first | `cleanup_refuses_a_recorded_path_outside_the_installation_work_directory`, `cleanup_saves_uncommitted_work_before_removing_the_worktree`, `a_missing_directory_outside_the_installation_work_directory_is_still_refused` |
| A worktree whose directory is gone can still be cleaned up | `worktree::cleanup` treats a missing directory as a stale registration: it prunes the registration, drops the record and leaves the branch, so the case can be prepared again; the path containment check still applies | `a_worktree_whose_directory_was_deleted_can_be_removed_and_prepared_again` |
| No agent writes the shared checkout, not even by hand | `pc-mate run --write` goes through `App::run_agent_in_worktree`; the only remaining write path in the binary is the worktree one | `an_unattended_implementation_refuses_a_runner_that_cannot_confine_its_writes`; no live CLI test |
| The pipeline stops after the read-only stage when the operator is off | `operator.enabled: false` makes `stage_of` return `Assess`, so the work item never enters a worktree | `a_disabled_operator_stops_after_the_read_only_stage` |
| A message is never answered twice | the ingress takes a message in once and queues it for its thread; `Supervisor::answer_in_conversation` and `Pipeline::reply` reuse the mailbox id, so a second delivery of the same message finds it already sent | `a_message_that_was_taken_in_is_not_answered_twice` |
| A first-seen issue is assessed even when its only comment is a bot's | the body trigger is emitted when the issue has no cursor and no human comment produced a trigger; a bot comment never becomes the actor | `a_new_issue_whose_only_comment_is_a_bots_is_triaged_from_its_body` |
| One unreadable issue does not stop the poll | a failed comment page keeps that issue's cursor and skips it; the other issues still emit their triggers | `one_issues_unreadable_comments_do_not_cost_the_others_their_round` |
| An unchanged issue list costs a conditional request | the list is read with `If-None-Match` and its `ETag`; a `304` returns the committed cursors without a comment read, and closed issues leave the map | `an_unchanged_issue_list_is_a_conditional_read`, `a_retry_after_window_never_shrinks_and_accepts_an_http_date` |
| Consecutive messages about one problem are assessed together | the ingress queues a message for its thread and the assessment waits `supervisor.batchWindowSeconds` of quiet before it reads the burst | `consecutive_messages_are_assessed_together` |
| An explicit request and an inferred one are not the same | `AuthorityGate::gate` marks a listed person who addressed the agent as `Explicit` and everything else as `Inferred`; `admits_inferred` accepts an inferred candidate only under `triage.mode: auto` | `a_listed_person_who_names_the_agent_makes_an_explicit_request`, `a_remark_from_a_listed_person_is_only_an_inferred_candidate`, `only_the_auto_mode_accepts_an_inferred_candidate` |
| The read stage answers in prose and the write stage answers in a file | the read-only stage takes the agent's text as the answer; the write stage reads `.pc-mate/outcome.json` and falls back to the run's own words only when the file is missing | `a_disabled_operator_stops_after_the_read_only_stage`, `an_accepted_task_is_implemented_inside_its_own_worktree` |
| Controller bookkeeping stays out of the branch | `commit_all` stages everything except `.pc-mate/`; a change to `.pc-mate/outcome.json` alone produces no commit, while the file remains available to the controller | `controller_bookkeeping_is_never_committed`, `a_writable_run_leaves_no_scratch_config_in_the_worktree` |
| The worktree ends in a fixed order | `worktree::cleanup` saves the patch, pushes the branch, removes the worktree and only then deletes the local branch; a failure earlier leaves the worktree and the branch in place | `cleanup_saves_uncommitted_work_before_removing_the_worktree`, `cleanup_refuses_a_recorded_path_outside_the_installation_work_directory` |
| A work item can ask to look at itself again | `ReviewResult::followupAfterSeconds` sets the work item's `followup_at`; when it passes, the work item is assigned again | `a_work_item_that_asks_to_look_again_is_checked_again` |
| An agent may ask a question and wait for the answer | a report with a question opens a pending question; the work item stays live until a person's answer reaches it, and the work item is assigned again | `a_question_waits_for_a_person_and_their_answer_resumes_the_work_item`, `a_follow_up_on_the_thread_reaches_the_work_item_instead_of_a_new_judgement` |
| A run that asks a question keeps its worktree | an outcome that is `blocked` ends the run before the commit, so the worktree and its branch survive until the answer arrives; the next run reuses them | `a_question_waits_for_the_answer_and_the_work_continues` |
| A re-check continues the work it pushed before | `worktree::prepare` cuts the branch from the remote head of the same branch when there is one, so the next push is a fast-forward and not a second history | `a_work_item_that_asks_to_look_again_is_checked_again` |
| A restart does not strand a running or queued work item | `Supervisor::recover_after_restart` rebuilds the in-memory operator queue once per process: a running delegation goes through the kernel's interrupted path and gets a replacement on the same worktree, and a pending delegation is queued again | `a_delegation_that_was_running_when_the_process_stopped_is_restarted` |
| A restart removes only worktrees whose work item ended | `Supervisor::recover_after_restart` runs the normal cleanup for a worktree whose work item is no longer live, keeps the worktree of a live item for its restarted delegation, and leaves a `run --write` worktree (no work item) for `pc-mate worktree remove` | `a_worktree_left_by_a_finished_work_item_is_removed_at_startup` |
| The outcome file is checked, not trusted | `run_result::read` refuses a file that is not a JSON object or does not match the schema; a run that wrote no file falls back to its own words | `an_outcome_names_what_was_done_and_how_it_was_checked`, `a_file_that_is_not_an_outcome_is_refused`, `a_run_that_wrote_nothing_falls_back_to_its_own_words` |
| An accepted request is acknowledged where it was asked | `Supervisor::outcome_of` returns the acknowledgement with the acceptance, and the pipeline addresses it to the conversation the request came from | `the_acknowledgement_of_an_accepted_request_goes_to_the_conversation_it_came_from` |
| An assessment that could not run answers nobody | a failed assessment becomes `Unavailable` and is logged; it is not turned into a reply | `a_failed_assessment_answers_nobody` |
| Unhandled intents end triage | `other` and custom intent names follow the ignore path | `a_category_outside_the_configured_set_has_no_side_effects` |
| The intent vocabulary is configuration | `triage.intents` names the categories the prompt offers, and a name this build cannot act on is answered like `other` | `an_intent_the_build_does_not_know_is_answered_like_other`, `a_configured_intent_the_build_does_not_handle_still_names_itself`, `the_prompt_offers_the_configured_intents` |
| A finished implementation opens a pull request and invites reviewers | `github.pullRequest.enabled` with a named submitter opens a pull request for the pushed branch and invites the accounts in `github.pullRequest.reviewers`. Each invitation names an account other than the submitter | `a_finished_implementation_opens_a_pull_request_and_asks_the_reviewer`, `the_pull_request_settings_have_to_name_accounts_that_can_act` |
| A review that asks for changes runs the implementation again | the findings of a `changes_requested` review go into the next implementation prompt, until the round budget is spent | `a_review_that_asks_for_changes_runs_the_implementation_again`, `the_prompt_carries_the_findings_of_the_review`, `an_approved_review_answers_the_requester` |
| Pull request polling ends on a terminal result | the supervisor polls on `github.pullRequest.reviewPollSeconds` and stops on approval, closure, merge, or the review deadline. Polling also runs with an empty invitation list | `a_pull_request_whose_review_is_read_waits_for_the_next_poll`, `terminal_pull_request_states_stop_polling_and_finish_the_work_item`, `an_empty_reviewer_list_still_polls_for_unsolicited_reviews` |
| Current reviews drive another round | pc-mate verifies feedback from uninvited reviewers in a detached read-only worktree before using it to start implementation. A successful poll clears withdrawn findings. A push after approval requests review again for the same PR | `only_verified_community_feedback_starts_an_implementation_round`, `dismissed_findings_do_not_appear_in_the_timeout_notice`, `a_push_after_approval_restarts_review_on_the_same_pull_request` |
| Verification has a per-PR budget and uses the reviewed commit | pc-mate stores up to three verification attempts alongside the PR state. It reuses verdicts for the same commit and feedback and fetches the source branch when Git lacks the reviewed commit | `community_verification_spends_a_persisted_budget_and_uses_prior_verdicts`, `review_snapshot_fetches_a_commit_present_only_on_the_remote` |
| Resolved inline discussion stays resolved | pc-mate reads GitHub review threads and excludes the comments and replies in threads marked resolved | `resolved_inline_threads_do_not_block_approval` |
| A GraphQL failure names the server's message | `resolved_review_threads` includes every `errors[].message` in its error | `graphql_errors_name_the_server_message` |
| A flattened group event still requires an explicit address | `parse_event` accepts a group message only when a structured mention matches the bot id/app id, or when the transport sent no structured mention at all, `feishu.botName` is set, and the rendered text holds an exact `@<botName>` mention; a name that continues into another word (`@ClawBotHelper`) is not a mention, and a structured mention of another user wins over the display name, so RFC 2919 L92 full group ingestion stays excluded | `flattened_group_event_with_display_name_only_is_accepted`, `a_display_name_that_continues_into_another_word_is_not_a_mention`, `a_structured_mention_of_another_user_is_not_a_mention_of_the_bot`, `a_group_mention_without_a_bot_identity_is_ignored` |
| A typed command is read from the message, not the assembled context | `InboundEvent::message` keeps the latest GitHub comment or the Feishu message; `InboundEvent::command_text` strips a leading bot mention; `App::handle_command` parses only that | `a_command_is_read_from_the_message_not_the_assembled_context`, `a_mention_is_stripped_before_a_strict_command_match` |
| `observe` refuses commands as well as triage | `App::handle_command` logs and returns before `confirm`/`approve`, so a resolution or an approval changes nothing | `observe_mode_declines_a_typed_approval` |
| A failed delivery is retried | the reply is queued in the mailbox first and marked sent only after the delivery succeeds, so a failed delivery stays queued | `a_reply_that_could_not_be_delivered_is_tried_again` |
| The model cannot reach MCP write tools | Claude is started with `--strict-mcp-config`, an empty MCP config, `--disallowedTools mcp__*`, and no setting sources; Codex uses `--ignore-user-config`, `--ignore-rules` and `--ephemeral` | runner unit tests |
| A read-only run cannot write through the runner | Claude gets only `Read,Grep,Glob`; Codex runs under `--sandbox read-only`; OpenCode cannot remove its own write and shell tools, so a read-only run is refused before the CLI is spawned | `a_read_only_run_gets_no_write_tool_and_no_skip_permissions`, `a_read_only_run_is_confined_by_the_sandbox_flag`, `a_read_only_run_is_refused_rather_than_assumed_safe` |
| Bot credentials do not reach the model or its shell | `AgentConfig::environment` is an allowlist that excludes `GH_TOKEN`, `GITHUB_TOKEN`, `LARK_*`, `FEISHU_*`, `GIT_ASKPASS` and SSH agent variables; only model-provider prefixes pass | `the_environment_is_an_allowlist_not_a_denylist` |
| A worktree cannot choose a program for controller git | `worktree::verify_worktree` requires the `.git` file to resolve to this checkout's `worktrees` directory and to point back at itself; every call disables fsmonitor, hooks, external diff and signing and runs with a minimal environment. Only push and fetch add the agent's allowlisted credentials | `a_redirected_gitfile_is_refused_before_commit`, `repository_config_cannot_start_a_program_during_commit`, `git_environment_keeps_controller_secrets_out` |
| Agent-written text stays quoted when it is fed back | memory entries, the derived title, the analysis and an open question are rendered through `quote_untrusted` before they enter the assessment or implementation prompt | `memory_and_derived_fields_reach_the_prompt_quoted` |
| The Codex report file cannot be pre-created | the runner creates a fresh private file with `create_new` and never reuses an existing path or follows a symlink | `the_last_message_file_cannot_be_pre_created` |
| A reply body reaches Feishu verbatim and lands in the chat timeline | `reply_body`/`chat_body` build the JSON payload and pass it on stdin to `lark-cli api POST ... --data -`, so no untrusted text becomes an argv value and no shortcut flag is relied on for stdin; `reply_in_thread` is not set, so a group reply is visible in the chat itself | `reply_payloads_are_read_from_stdin_not_argv`; no live delivery test |
| The Feishu CLI still gets its own credentials | `FeishuSource::from_settings` uses the process environment, while the agent child gets the restricted allowlist | compile-time separation; no live test |
| Evidence is read through `POST /v1/context/prepare` | `PowerContextClient::prepare`; no MCP catalogue is registered and `include_reuse` is `false` | `the_request_asks_for_no_reuse_binding_and_carries_no_receipt` |
| An implementation lesson is remembered in PowerContext | `Supervisor::record_lesson` writes `kind: lesson` through `PowerContextClient::remember` in the memory Scope, with the rule as the single-line description and the work item id as the reason; it does not touch `keynotes.md` when PowerContext is on | `the_memory_write_names_its_scope_kind_and_single_line_description`, `memory_text_is_cut_on_a_character_boundary` |
| Prompts read operational memory from PowerContext | `Supervisor::memory_summary` searches the memory Scope through `PowerContextClient::search_memory` with the `fts` mode the Server accepts; the triage, answer and implementation prompts render the entries | `the_memory_search_stays_in_the_memory_scope_and_bounds_the_limit` |
| An empty PowerContext result is explicit evidence absence | the triage prompt tells the model that an empty context is insufficient evidence and that it must not guess | `prepared_evidence_reaches_the_prompt_verbatim`, `an_empty_prepared_context_is_declared_insufficient` |
| Public GitHub reads do not need issue write permission | With `writeMode: off`, issue polling uses the public API and PR polling uses the configured submitter token | `parses_open_issue_payload`, `public_pr_polling_uses_the_submitter_token_with_issue_writes_off` |
| M2 writes require a per-repository GitHub App | `GithubConfig` requires `appId`, `installationId` and a private key; `validate_installation` accepts exactly one repository (fetched from `GET /installation/repositories` when the token response omits the list) and requires `issues: write` | `a_minimal_one_repository_token_is_accepted`, `extra_permissions_are_rejected`, `tokens_for_more_than_one_repository_are_rejected`, `a_token_for_another_repository_is_rejected`, `missing_issue_write_is_rejected` |
| M2 tokens are short-lived | `installation_token` requests a JWT bounded to ten minutes and rejects installation tokens that are expired or live longer than one hour | `a_long_lived_token_is_rejected` |
| An approval binds the target, text and case version | `PendingAction::token` hashes a canonical envelope of case id, case version, target and content; `approve` rejects a mismatched token or a stale case version; `ready_to_send` recomputes the envelope | `approval_is_bound_to_the_reviewed_content`, `editing_after_approval_invalidates_it`, `the_token_binds_the_target_and_case_version`, `changing_the_target_after_approval_invalidates_it`, `a_stale_case_version_cannot_be_approved` |
| A public reply never carries an approval token | the token is part of `casework::approval_message`, which goes to `feishu.approvalChat`; the queued action carries only the public text | `a_typed_approval_names_the_action_and_the_text_that_was_read` |
| The approval request shows the exact text and a copyable command | `approval_message` prints the bounded stored content and a plain `确认写入 <id> <token>` line; the dedicated approval chat accepts the command without an `@` mention | `a_typed_approval_names_the_action_and_the_text_that_was_read`, `the_approval_chat_is_accepted_without_a_mention` |
| A case confirmation names the version it saw | `parse_confirmation` requires `问题版本`/`caseVersion` and treats every alias as a field delimiter, so field order does not matter; `Case::resolve` rejects a stale version | `a_complete_confirmation_carries_every_auditable_field`, `a_case_version_field_does_not_have_to_come_first`, `a_stale_confirmation_is_rejected` |
| Only a configured maintainer may resolve or approve | `App::is_maintainer` uses the GitHub list for GitHub actors and the Feishu list for Feishu actors; both commands refuse everyone else | `only_an_actor_on_the_channels_maintainer_list_may_act` |
| A bot identity cannot resolve or approve | `App::confirm` and `App::approve` require `trigger.human` | command path; no scripted adapter harness |
| Only a confirmation resolves a problem | `Case::resolve` requires confirmer, verification, statement, evidence and current version | `happy_path_reaches_resolved_only_through_confirmation`, `a_bare_transition_cannot_resolve` |
| A resolved problem publishes nothing | `App::confirm` cancels unsent actions; `App::approve` refuses a terminal case and retires the action | `resolving_a_case_retires_its_unpublished_actions_and_keeps_what_was_sent`, `only_an_action_that_never_left_the_process_can_be_cancelled` |
| A send cannot be retried blindly | `WriteOutcome::{Sent, Failed, Unknown}`; 4xx is `Failed`, 5xx/timeouts are `Unknown`; `mark_sending` is persisted before the request, so an in-flight send cannot be re-approved; only `Sent` marks sent and `Unknown` is never re-sent | `an_unknown_outcome_is_not_resent`, `a_started_send_cannot_be_reapproved_into_a_second_write` |
| A failed send may be retried; an approved-but-unsent action may be finished | `PendingAction::approve` accepts `Pending`, `Failed` and `Approved`, always rechecking the token and version; `Sending` is intentionally excluded | `an_approved_action_can_be_finished_by_approving_it_again` |
| GitHub comments are not posted directly by the supervisor | `App::queue_github_comment` creates a pending `GithubComment` action instead of writing, and `App::reply` withholds GitHub command responses | `a_typed_approval_names_the_action_and_the_text_that_was_read`; no live platform test |
| Every queued GitHub write asks the maintainer chat | `notify_approval` is called for comments, labels and issues; `feishu.approvalChat` is mandatory and has no public-chat fallback | `a_typed_approval_names_the_action_and_the_text_that_was_read` |
| Opt-in direct issue requests are group-scoped and durable | A human must explicitly address the bot in a `feishu.taskChats` group and supply the title and body; a durable content reservation precedes GitHub delivery. This is an operator-selected exception to the RFC's issue approval rule | `direct_issue_requests_are_scoped_and_duplicate_messages_reuse_the_result`, `direct_issue_reservations_do_not_repeat_a_sent_or_uncertain_write` |
| A case and its pending action commit together | `Store::commit_case_and_action` writes both in one transaction | `a_case_and_its_pending_action_are_written_together` |
| An event is recorded before its side effects and survives a restart | `Store::reserve` writes first; `complete`/`fail` follow; `MAX_ATTEMPTS = 3` | reserve/replay/attempt tests in `store.rs` |
| Every state change is auditable | `audit` rows for reservation, triage, resolution, approval, send, failure, unknown and cancellation | `audit_rows_come_back_in_the_order_they_happened` |
| A case is keyed by the thread | `case_key` uses `repository#number` on GitHub and `chat#thread` on Feishu; `Channel::thread_id` carries the root while `message_id` stays the reply's own id for delivery | `a_case_is_keyed_by_the_thread_nothing_else` |
| A baseline skip survives the next poll | `Store::skip` inserts a `skipped` row even when the event was never reserved | `a_baselined_event_is_persisted_without_a_reservation` |
| Offline fallback: scheduled maintenance never writes checkout | `App::prune_keynotes` calls `KeynotesManager::prune_scheduled`, which keeps promotion candidates in `keynotes.md`; only manual `keynotes prune` writes `promoteTo`. This path is not used while PowerContext is enabled. | `a_scheduled_prune_does_not_write_repository_instructions` |
| One poller at a time | `StateStore::lock` holds `poll.lock` with `fs2` | `seen_keys_survive_reopen` |
| A slow assessment does not block intake or shutdown | `App::run_forever` starts one round with `Supervisor::start_round` and never awaits it; `receive`, typed commands and the signal select stay on the loop. Kernel writes are serialized by the supervisor's mutation guard | `Supervisor::start_round`; assessment concurrency is bounded by `supervisor.maxConcurrentAssessments` |
| Agent runs are bounded | `operator.maxConcurrentRuns` is enforced with a Tokio semaphore; work that finds no slot goes back to the front of the operator queue in FIFO order | `Supervisor::run`; `Settings::validate` rejects `0` |
| A failed site refresh backs off | `SiteCache` remembers the failure time per URL and uses cached text for five minutes before trying again | `a_site_that_failed_is_not_fetched_again_during_the_backoff` |
| A timed-out run owns its process group | every run is spawned as its own process group on Unix; a timeout and a descendant that keeps the pipes open both terminate the group; stdout and stderr keep their last 8 MiB | `a_timed_out_leased_run_kills_its_process_group`, `a_child_that_leaves_a_grandchild_holding_the_pipe_returns_quickly`, `a_run_that_floods_stdout_keeps_its_tail` |
| SIGTERM is an orderly stop | `App::run_forever` waits on SIGTERM as well as Ctrl-C, closes the Feishu stream and writes a `stopped:` line | `shutdown_requested`; manual `pc-mate poll` on Linux: SIGTERM exits 0 and writes `stopped: shutdown signal received` |
| Operator-facing state matches the code | `status` derives `triaged`/`proposed`/`implemented`/`failed`/`ended`; `doctor` treats an empty `websiteUrls` as disabled and probes PowerContext `/health/ready`; `lark-cli` stderr is visible with `RUST_LOG=pc_mate::feishu=debug`; the audit event is `supervisor.ingress` | `WorkItem::lifecycle_state`; `PowerContextClient::probe`; manual `doctor` run |

## Deliberate choices

| Item | Discussion #2922 / RFC 2919 asks for | What this workspace does | Why |
| --- | --- | --- | --- |
| Placement | repository-root `pc-mate/` Rust sub-program, not an `integrations/` entry | exactly that: independent Cargo project, no `[[integrations]]`, no lifecycle copies | matches the updated decision |
| State | SQLite for events, approvals and audit | events, cases, confirmations, facts, audit and actions are in `state.db`; the supervisor's work item, delegation and judgement JSON files are its own authority | SQLite owns the event ledger and recovery; the readable records are what the supervisor reads back |
| PowerContext calling surface | `POST /v1/context/prepare` plus MCP `search_memory` / `get_artifact` | HTTP `POST /v1/context/prepare`, `POST /v1/memory/search` and `POST /v1/memory/remember` only; no MCP client, and agent MCP is disabled | stricter than the allowlist: the bot cannot reach any MCP write tool |
| Approval channel | a human approval bound to content and version | typed `确认写入 <id> <token>` in a private Feishu chat; GitHub command responses are withheld | M2 does not post to GitHub without approval, including command acknowledgements |
| Label/channel sender | any side effect that needs approval | `GithubIssue`, `GithubComment`, `GithubLabels` use the same pending-action path; `ChannelMessage` is stored but not implemented | three GitHub senders are better than one; the unimplemented target fails explicitly |
| OpenCode runner | an advertised `agent.kind` that can run read-only | writable manual runs only; every read-only run is refused with an error that names the alternative | the CLI exposes no per-run way to remove `edit`, `write` and `bash`, and an empty config only drops user configuration, not built-in tools |
| Implementation boundary | Discussion #2922 separates triage from code execution and gives every implementation task its own Git worktree | exactly that: one worktree and branch per case under `stateDir/work`, the agent runs there with write access, the controller commits the result and pushes the branch before the worktree goes away | a shared checkout cannot hold two half-finished implementations, and the push happens before the removal so the work is on the remote before the only copy goes |
| Who decides what happens | Discussion #2922 has the bot triage and then act | a supervisor decides and an agent acts: the assessment produces an authority, the authority decides what the worker may do, and the worker never decides its own task | the separation is what keeps a permissive model from turning a remark into a change to the repository |
| The first step of the assessment | Discussion #2922 defines four default intents | `triage.intents` defaults to `bug_report`, `feature_request`, `question` and `other` | configured intents without a handler follow the `other` path |
| The report protocol | Discussion #2922 asks for a plan and a report | the read stage answers in prose; the write stage reports in `.pc-mate/outcome.json` | prose is what a person reads; a file is what a controller can check, and the read stage has no file to write |
| Publishing | Discussion #2922 defines branch publishing and the optional PR review loop | pc-mate pushes when `operator.push` is on and opens a PR when `github.pullRequest` authorizes it. People control merging | the branch reaches the remote before the worktree is removed |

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
5. **Usage record missing.** What triage recalled, what the answer cited and the evidence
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
9. **Two switches no longer have an effect.** `proposal.enabled` and `triage.autoLabel` belonged to
   the pipeline the supervisor replaced. Both are kept so an existing settings file still loads,
   and both are documented as doing nothing. `triage.autoLabel` in particular no longer queues a
   label action; the label sender itself is still reachable through the approval path.
10. **The push is not exercised against a real remote.** `worktree::push_branch` skips a branch
    whose commits are already on a remote and refuses nothing else, but no test pushes to a
    remote that needs credentials, and no real push has been made.

## Out of scope by the discussion

Automatic merging, arbitrary shell, full group-history import, multi-tenancy,
multi-agent orchestration, PC content writes beyond pc-mate's own lesson memory, and private
Memory in group chats.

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
