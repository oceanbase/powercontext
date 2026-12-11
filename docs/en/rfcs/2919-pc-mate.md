---
title: "RFC 2919: PC-Mate community collaboration bot"
description: "An independent Rust maintainer assistant: message assessment, isolated implementation, controlled GitHub collaboration, and PowerContext lesson memory."
---

- Proposal Name: `pc-mate`
- Start Date: 2026-11-30
- RFC PR: [oceanbase/powercontext#2919](https://github.com/oceanbase/powercontext/pull/2919)

# Summary

PC-Mate, called “小派” in Chinese, is an always-on repository maintainer assistant. It receives Feishu messages and GitHub issues, answers using the repository, project documentation, and PowerContext, and implements authorized bug or feature tasks in isolated Git worktrees. Configuration controls branch pushes, PR creation, and review follow-up. Lessons from an implementation can be written to PowerContext for later tasks to retrieve.

This design follows the pc-mate implementation on `origin/master`, inspected at commit [`31eb7ea20c`](https://github.com/oceanbase/powercontext/tree/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/pc-mate). It is a proposal, not a claim of product approval, release, or completed real-platform acceptance. The [operating guide](https://github.com/oceanbase/powercontext/blob/master/pc-mate/README.md) describes deployment, and the [implementation conformance record](https://github.com/oceanbase/powercontext/blob/master/pc-mate/docs/rfc-conformance.md) tracks implementation and verification boundaries; code determines current behavior. Subsequent changes should maintain the relevant contracts in the code, operating guide, and this RFC together.

# Motivation

Community questions, code investigation, and PR review often become disconnected. Maintainers must explain existing capabilities, turn actionable problems into fixes, and bring the result back to the original conversation. PC-Mate connects those steps while separating permission to answer, permission to implement, and permission to publish, so an ordinary message does not become an unauthorized repository operation.

The minimum useful loops are “question → grounded answer” and “authorized task → isolated implementation → branch and PR → review feedback → notification in the original conversation.” Lessons in PC can help the next investigation, but an agent's lesson, its test report, and recovery in the user's environment are different kinds of evidence; none substitutes for another.

# Guide-level explanation

## From a question to code collaboration

The default `triage.mode: observe` sends no replies, starts no implementation, and applies neither resolution nor approval commands. A deployment must explicitly enable `response` or `auto` before messages enter the corresponding handling path.

| Scenario | User interaction | Current behavior |
| --- | --- | --- |
| Usage question | Mention PC-Mate in an allowed Feishu conversation | Answer read-only using the repository, docs, website cache, and PC context; empty evidence must not become invented support |
| Authorized fix | An authorized person mentions PC-Mate with a bug or feature request | The supervisor assesses and accepts work; with `operator.enabled`, implementation runs in the case's worktree |
| Missing implementation input | PC-Mate asks a question | Keep the work item and worktree; an eligible follow-up message can resume execution |
| Delivering a change | PC-Mate reports the change, verification claims, and branch or PR | The controller commits, saves the patch, and pushes and cleans up as configured; test results remain agent reports, not controller reruns |
| PR feedback | PC-Mate handles actionable findings | Implement again within round and time budgets; notify the requester on approval or another terminal condition; never merge automatically |
| Reported recovery | The user supplies the environment and result; a maintainer confirms | A maintainer resolves the case with a command carrying the case version, software version, environment, result, and evidence; ordinary prose does not close it |
| Another investigation | PC-Mate reads prior lessons | Search PC `lesson` memory; do not treat it as reviewed Experience or Skill |

For example, in `response` mode a member allowed to start work says, “@PC-Mate, fix the parser rejecting valid input.” PC-Mate investigates read-only, then implements in a dedicated worktree. If branch pushing and PR creation are enabled, the controller delivers a PR and invites reviewers. A merged PR still does not establish recovery in the original user's environment; resolving the case requires a separate maintainer confirmation.

```mermaid
flowchart LR
    message["Feishu message / GitHub issue"] --> assess["Batch assessment<br/>intent + authority"]
    assess --> answer["Read-only answer"]
    assess -->|Authorized bug / feature| work["WorkItem + case"]
    work --> read["Read-only investigation"]
    read -->|operator.enabled| implement["Implement in dedicated worktree"]
    implement --> report["Outcome report"]
    report -->|Missing input| wait["Keep worktree<br/>wait for answer"]
    wait --> implement
    report --> deliver["Commit + patch<br/>configured push and cleanup"]
    deliver -->|PR configuration authorization| pr["Open PR / invite reviewers"]
    pr --> review["Read feedback on current commit"]
    review -->|Rework within budget| implement
    review -->|Terminal condition| notify["Notify original conversation"]
    report -.->|lesson| pc["PowerContext memory"]
    pc -.-> assess
```

## Who may start which operation

Intake scope and operation authority are separate checks. Feishu `chats`, `allowed`, and `directMessages` govern basic intake; passing intake does not grant write authority. GitHub author filtering and `triage.allowCommunity` likewise do not turn an issue into an explicit implementation instruction.

| Configuration or entry point | Authority boundary |
| --- | --- |
| `triage.mode: observe` | Observe without replies, implementation, or approval/resolution command effects |
| `triage.mode: response` | Answer eligible messages; only explicitly authorized requests may enter implementation |
| `triage.mode: auto` | Inferred requests may also enter implementation after assessment, subject to source, authority, and operator settings |
| `feishu.allowed` | A listed person explicitly addressing the bot may make an explicit request; the list also participates in intake filtering |
| `feishu.allGroupMembers` | Open question answering to groups the bot has joined; only `observe` or `response` is allowed, and this setting alone grants no implementation authority |
| `feishu.taskChats` | Members of selected groups may start work when explicitly addressing the bot; this is deployment authorization separate from general group answering |
| `feishu.topicFollowups` | Participants may reply without another mention in a topic activated by a mention, requiring group-message permission; these are answer-only even in auto mode, cannot start implementation, and do not execute approval/resolution commands |
| GitHub issue / comment | Always an inferred request; in `response` mode, an allowed author does not thereby gain implementation authority |
| `triage.enabled: false` | Stop model assessment and its downstream actions; deterministic maintainer confirmations and approvals remain available outside `observe` mode |

Ordinary Feishu conversations are organized by chat and speaker; topic context is stored separately by chat and root message for participant follow-ups. Topic history has count, text-length, and retention limits; it is not a full group-history import. A new message does not automatically resume a finished WorkItem; only work still waiting for input continues the existing task. `triage.intents` defaults to `bug_report`, `feature_request`, `question`, and `other`; custom intents without handlers are ignored like `other`, so adding a name does not add a capability.

# Reference-level explanation

## Architecture and data ownership

`pc-mate/` is an independent Rust Cargo project at the repository root. It is not a Python integration, does not share the Gateway workspace, and does not access PC tables directly. `src/kernel/` expresses conversation, assessment, work-item, delegation, and response transitions; `src/supervisor/` implements authority, execution, review, storage, and mailbox contracts. The supervisor decides what to do, the agent performs assigned work, and the controller manages Git lifecycle and channel operations.

```mermaid
flowchart TB
    channels["Feishu / GitHub"] --> app["App<br/>intake, commands, delivery"]
    app --> supervisor["Supervisor + Kernel<br/>authority, assessment, work, delegation"]
    supervisor --> readonly["Read-only agent run<br/>shared checkout"]
    supervisor --> writable["Writable agent run<br/>case worktree"]
    writable --> controller["Controller<br/>commit, patch, push, PR"]
    controller --> app
    app --- sqlite[("SQLite<br/>events, cases, approvals, audit")]
    supervisor --- files[("Supervisor JSON<br/>conversations, work, delegations, mailbox")]
    app --- topics[("Topic history / worktree records")]
    supervisor --> pc["PC HTTP<br/>context, memory search, lesson writes"]
```

| State location | Authority and purpose |
| --- | --- |
| `stateDir/state.db` | SQLite event ledger, cases, confirmations, linked facts, pending actions, direct-issue reservations, and audit |
| `stateDir/supervisor/` | The supervisor's triggers, conversations, assessments, WorkItems, delegations, and responses; JSON is recovery authority, not a SQLite mirror |
| `stateDir/feishu-topics/` | Bounded topic context containing participant messages and delivered replies; not a substitute for PC long-term memory |
| `stateDir/cases/<case>/` and `stateDir/work/<case>/` | Worktree metadata, patches, and working directories preserving unfinished code and supporting later cleanup |
| PowerContext | Public evidence retrieval and pc-mate's own lesson memory |
| GitHub | Remote issue, branch, PR, and review facts |

A single process holds `stateDir/poll.lock`. Backup and recovery must cover SQLite, supervisor JSON, and related work records, not just `state.db`. SQLite transactions do not span file state and external services; this design claims neither cross-store atomic commits nor end-to-end exactly-once delivery for the whole pipeline.

## Message assessment and execution isolation

The supervisor persists incoming messages and assesses each conversation's burst after `supervisor.batchWindowSeconds` of quiet, 45 seconds by default. Assessments run in the background, bounded by `supervisor.maxConcurrentAssessments`; intake, deterministic commands, and shutdown signals need not wait for a model call. `operator.maxConcurrentRuns` limits implementation concurrency, with excess work queued.

Read-only assessment and investigation use the shared checkout. Claude has restricted read tools and disabled MCP; Codex uses a read-only sandbox and ignores user configuration. Git status is compared before and after a run, and a change fails a read-only run. OpenCode cannot remove write and shell tools for one run, so read-only runs are refused and it cannot serve the full pipeline; it is available only for manual writable runs. These controls are not complete operating-system secret isolation: files readable by the same account still need deployment protection.

Each writable task uses an isolated worktree at `stateDir/work/<case>` and a case-specific branch. `git.baseBranch` selects the local starting ref, falling back to the checkout's HEAD; naming a local branch does not fetch it automatically. Later rechecks prefer the pushed head of the same branch. Even `pc-mate run --write` does not write to the shared checkout.

The read stage returns prose. The write stage prefers `.pc-mate/outcome.json`, with `summary`, `state`, `details`, `changedFiles`, `verification`, `question`, `lesson`, and `followupAfterSeconds`. States are `ready`, `blocked`, `failed`, or `dropped`. If the file is unusable, the controller first tries structured output in the agent's final text and then falls back to prose; a missing file therefore neither guarantees that a commit is blocked nor that all fields survive. `.pc-mate/` controller files stay out of commits. `verification` is an agent claim, not evidence of tests rerun by the controller.

A question keeps the worktree. Delivery is controller-owned: commit and save the patch, then clean up in the order “save patch → push if `operator.push` → remove worktree → delete local branch.” An earlier failure preserves work for recovery. `followupAfterSeconds` may schedule a fresh delegation; this does not establish continuous tracking of arbitrary issues, linked PRs, and releases.

## GitHub writes and the review loop

Public writes have three separate entry points, not one general “automatic collaboration” switch.

| Entry point | Authorization and execution |
| --- | --- |
| Pending issue, comment, and label writes | `github.writeMode: approved`; a configured maintainer confirms a token binding the target, exact text, and case version in `feishu.approvalChat` |
| Explicit direct issue creation | `github.issueAutoCreate`, enabled GitHub and Feishu, writeMode `approved`, enabled triage outside `observe`, and a human explicitly addressing the bot with a title and body in a `feishu.taskChats` group; no per-write approval |
| PR creation and reviewer invitations | `github.pullRequest.enabled` and submitter configuration authorize a PR for the implemented, pushed branch; no pending action |

Direct issue creation publishes the requester's supplied title and body, not a model-generated or automatically redacted summary. Ordinary discussion, direct messages, unauthorized groups, and missing fields cannot trigger that path. A durable reservation based on repository, title, and body precedes delivery; repeated requests already sent or with an uncertain result are not submitted again. The switch authorizes neither unapproved comments nor labels and does not establish general content redaction.

A pending action and its case can be stored in one SQLite transaction. The sender persists `sending` before delivery, then records `sent` on success, `failed` for a definite failure, or `unknown` for uncertain results such as a timeout or 5xx. Approval retries still check the token, content, and case version; neither restart nor another approval may replay `sending`/`unknown` as unsent work. Maintainers reconcile uncertain results; there is no general automatic remote reconciliation. Approval tokens go only to the private approval chat. GitHub command acknowledgements are withheld, so not every command has a public receipt. A label sender exists, but `triage.autoLabel` and `proposal.enabled` remain configuration compatibility fields and do not drive the pipeline.

Issue, comment, and label writes use a single-repository GitHub App installation token, validating repository scope, permissions, and a lifetime of at most one hour. PRs may use the configured submitter's own token or an App token with PR write permission. Bot credentials are excluded from the agent's environment allowlist. Neither model input nor an agent report authorizes publication.

The PR loop reads reviews and unresolved discussion for the current commit. Invited-reviewer feedback may drive rework; actionable feedback from uninvited users is checked in a read-only worktree at the reviewed commit before it reaches the implementation agent, using a persisted per-PR community-verification budget. A new push requests review again instead of carrying forward approval of an old commit. Polling stops on approval, closure, merge, timeout, or another terminal condition; `maxReviewRounds` limits implementation rounds and review waiting has a 24-hour deadline. An empty invitation list still permits community review polling. PC-Mate never merges automatically or approves its own PR.

## Cases and resolution

A case and a WorkItem are different records: the case describes the problem and confirmation, while the WorkItem describes accepted work and delegations. Cases use channel problem identities: repository and issue number on GitHub, chat and thread on Feishu. The supervisor's per-person batching conversation is not the case identity.

Case states are `open → investigating → waiting_reporter → resolved`. Only configured maintainers may resolve a case with a deterministic command. A bot, an ordinary reporter saying “it works,” silence, PR approval, or merge does not replace that confirmation. Commands are read from the current message, never extracted as authority from assembled historical context.

```text
确认解决 版本=1.2.3 环境=测试环境 结果=原步骤重测通过 证据=公开验证引用 问题版本=3
确认写入 <action-id> <token>
```

Missing required fields produce a request for completion; the case version must match. The application does not automatically fill in every version and verification condition. Current code does not synchronize a Source and conclusion after resolution, nor provide the full product flows for pausing reminders, reopening, correcting knowledge, and tracking linked releases.

## PowerContext usage boundary

The application makes all PC calls over HTTP; the agent does not connect to PC MCP. Actual Scope and Principal permissions must be verified at deployment; sending `scope_id` does not prove server-side authorization enforcement.

| Purpose | Current call | Boundary |
| --- | --- | --- |
| Prepare evidence | `POST /v1/context/prepare` | Public evidence Scope; `includeDocuments` controls document content, `includeCode` controls code, and `include_reuse: false` |
| Read lessons | `POST /v1/memory/search` | `fts` search in the memory Scope for assessment, answering, and implementation |
| Save implementation lessons | `POST /v1/memory/remember` | Write `kind: lesson` from the implementation report, without waiting for user-confirmed recovery; not reviewed Experience |

`powercontext.memoryScopeId` and `memoryTokenEnv` can be configured independently, falling back to the evidence Scope and token. The write identity needs contribution permission on the memory Scope; the evidence identity should retain minimum read permissions. `doctor` checks readiness and authenticated memory search, but this does not validate every production authorization boundary.

With PC enabled, lessons do not go into a separate local knowledge store. Without PC, `keynotes.md` may provide an offline fallback; a failed call while PC is enabled does not automatically switch to local memory. A failed memory write may leave the code task complete, so completion proves neither that a lesson was saved nor that automatic synchronization retries are guaranteed.

General knowledge ingestion, group-message Source capture, per-run recall and actual citation records, evidence persistence after user confirmation, and Experience/Skill generation and review are outside the current loop. The application does not add its own vector database or knowledge-promotion service.

## Recovery and operational boundaries

At restart the supervisor rebuilds its in-memory execution queue from persisted records: running delegations are interrupted as `host_restarted` and replaced, pending delegations are requeued, and live work continues in its original worktree. Worktrees left by ended tasks use normal cleanup; manual worktrees without a WorkItem remain for the operator. This is startup recovery, not a watchdog taking over immediately after process death.

Unfinished SQLite events and public actions have separate recovery rules. Pending approval notifications may be retried; approved-but-unsent actions may be completed by confirming the same content again, while started sends require reconciliation. Startup does not automatically replay every unfinished ingress event, and an event without its original payload cannot be reconstructed. The mailbox tracks queued and delivered responses and retries failed delivery, but uncertain external outcomes do not support a claim of no duplicates under all failures.

On Unix, each agent run owns a process group, terminated on timeout or when descendants hold pipes open. Windows uses `taskkill /T` and does not provide the same descendant-process guarantee. Model output retains a bounded tail and runs have timeouts. SIGTERM and Ctrl-C enter shutdown handling. Operators inspect the service through `doctor`, `status --json`, `logs`, and `worktree list`.

## Acceptance and evidence

This RFC changes documentation and adds no runtime code, tables, migrations, interfaces, or settings. The following existing behaviors need protection; document checks for this RFC do not mean these platform acceptance scenarios were executed.

| Scenario | Acceptance requirement |
| --- | --- |
| Modes and identity | Observe has no effects; ordinary response-mode questions do not edit code; separately verify explicit tasks, taskChats, and auto authority |
| Feishu topics | Initial mention activation, participant context, rejection of unrelated topics, and no execution of unmentioned confirmation commands; verify real platform permissions separately |
| Isolated implementation | Shared checkout unchanged; distinct case worktrees and branches; reports excluded from commits; failed push preserves work |
| Restart | Recover running and queued delegations, preserve live worktrees, clean ended tasks, and never replay uncertain public writes |
| GitHub writes | Exact-content approval, stale-version rejection, direct-issue deduplication in selected groups, and no resend after uncertain results |
| PR review | Current-commit feedback, community verification, resolved discussions excluded, rereview after push, and termination on exhausted budgets or terminal states |
| Case resolution | Maintainer identity, complete verification fields, and current case version; neither merge nor model judgement resolves a case |
| PC | Real Server evidence reads, lesson writes, and later search; separately report empty evidence, credential rejection, and write failure |

Local unit, CLI, and temporary bare-remote tests establish only their corresponding local behavior. Real Feishu delivery, GitHub App permissions and public writes, model runs, authenticated remote pushes, and PC Scope enforcement each need execution evidence. Results from another host or an older commit do not validate the current deployment. Unverified items in documentation are not passes.

# Drawbacks

Maintaining both SQLite and file state makes backup, troubleshooting, and recovery more complex than a single database. Per-write approval for public comments adds maintainer work, while direct issue creation requires explicit group and public-content boundaries. Agent reports can be incomplete, and both test claims and lessons need independent judgement. Platform permissions, model budgets, and operating-system isolation affect real usability.

# Rationale and alternatives

- **Independent Rust application**: channel and repository-maintenance policy stays outside PC Core and Gateway.
- **Supervisor and agent responsibilities**: a deterministic controller owns authorization and task state; the model works within the assigned boundary.
- **One worktree per case**: concurrent work and interrupted execution do not contaminate the shared checkout or write directly to the main branch.
- **Separate authority for answers, implementation, and publication**: general group answering, selected-group tasks, direct issues, pending actions, and PR configuration each grant specific permissions.
- **Lessons in PC**: reuse the memory service; review full knowledge ingestion and Experience/Skill workflows as separate extensions, not prerequisites for current delivery.

# Prior art

- [PC-Mate operating guide](https://github.com/oceanbase/powercontext/blob/master/pc-mate/README.md)
- [PC-Mate implementation conformance](https://github.com/oceanbase/powercontext/blob/master/pc-mate/docs/rfc-conformance.md)
- [Community bot discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899)
- [PC-Mate design discussion #2922](https://github.com/oceanbase/powercontext/discussions/2922)
- [Knowledge-base plugin](../docs/workflows/knowledge-base.md)
- [RFC 0051: Experience and Skill](0051_experience_skill_artifact_families.md)

# Unresolved questions

| Deployment decision | When to decide |
| --- | --- |
| Allowed people, answering groups, task groups, topic permissions, and maintainer identities | Before enabling each channel |
| Direct issue creation, public-content rules, and private approval chat | Before enabling public writes |
| GitHub App, submitter, reviewers, branch base, and authenticated push method | Before enabling code delivery |
| PC evidence and memory Scope permissions, sources, and retention | Before enabling PC |
| State backup, model budgets, concurrency, and process restart policy | At deployment |

Real accounts, credentials, and private identifiers stay in deployment configuration, not public documentation.

# Future possibilities

Independent extensions may add linked issue/PR/release follow-up, evidence ingestion after confirmation, knowledge correction, Experience and Skill candidate review, and more channels. Each needs identity, storage, failure recovery, and real acceptance definitions; an existing PC capability does not establish pc-mate integration. Automatic merging, full group-history import, multi-tenancy, private memory shared into groups, and multi-agent orchestration are outside this design.
