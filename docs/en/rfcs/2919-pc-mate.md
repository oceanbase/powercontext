---
title: "RFC 2919: PC-Mate community collaboration bot"
description: "A Rust community bot built on PowerContext: sourced answers, sustained problem follow-up, automated collaboration, and verified knowledge reuse."
---

- Proposal Name: `pc-mate`
- Start Date: 2026-11-30
- RFC PR: [oceanbase/powercontext#2919](https://github.com/oceanbase/powercontext/pull/2919)

# Summary

PC-Mate, with the Chinese name “小派” (Xiaopai), is a community collaboration bot built on PowerContext. It answers from community knowledge, connects conversations with GitHub, follows problems to explicit outcomes, and accumulates verified conclusions as reusable memory, experience, and Skills.

PC-Mate runs as an independent Rust application under the repository-root `pc-mate/` directory. At runtime, a supervisor owns intake, intent assessment, problem state, scheduling, and action records; an isolated agent process performs repository work only inside a per-case Git worktree. Feishu is the first interaction channel and GitHub the first code collaboration platform; common interfaces allow additional channels. PowerContext owns knowledge bases, retrieval, evidence, memory, experience, and Skills. This RFC defines the product-level design and its implementation boundary. [Discussion #2922](https://github.com/oceanbase/powercontext/discussions/2922) v3.1 and `pc-mate/README.md` on `master` track the current implementation baseline; the documents must not silently drift.

# Motivation

Community problems span conversations, issues, PRs, and releases: someone reports symptoms, someone suggests a solution, and the fix lands without necessarily reaching the original reporter. Maintainers must search and explain again when a similar problem occurs.

PC-Mate connects this workflow so users receive grounded answers, unresolved problems have an owner and next action, and verified conclusions help later users. Sustained PowerContext use should also reveal practical problems in ingestion, retrieval, memory updates, experience applicability, and Skill execution, with reproducible evidence for improvements.

Measure effective response time, resolution time, maintainer interventions, missed follow-ups, and incorrect reuse rather than message or memory counts.

# Guide-level explanation

## From questions to knowledge reuse

Users ask directly, and PC-Mate retrieves and answers without requiring a ticket or form. When continued handling is needed, “Track this problem” creates a problem ID with known facts, an owner, and the next action. Ownership comes from deployment configuration or an explicit claim, never a model invention.

For code collaboration, PC-Mate searches existing issues. It links a clear match, asks the user to choose between ambiguous candidates, or prepares a redacted issue summary when no match exists. Creating an issue, commenting, and updating labels are pending actions: a configured maintainer approves the exact target, text, and case version in the private approval chat before publication. Maintainers handle content that cannot safely be published, ambiguous destinations, or actions outside the authorized scope.

PC-Mate reads issue, PR, and release progress and reports changes in the original conversation. A merged PR does not establish resolution. Only reporter-confirmed recovery or explicit maintainer verification resolves the problem, stops old reminders, and automatically saves evidence and the conclusion to PC. The user does not approve the same conclusion again for memory capture.

Later questions recall historical conclusions through PC and check their applicability. Maintainers can derive Experience from evidence-backed cases or turn repeatedly effective procedures into Skills; candidates require review before approved reuse.

```mermaid
flowchart TB
    subgraph interaction["01 · Answer and track"]
        direction LR
        question["User question"] --> retrieve["PC retrieval<br/>Documents and prior knowledge"]
        retrieve --> answer["Answer with sources<br/>Clarify missing information"]
        answer --> need{"Follow-up needed?"}
        need -->|Yes| case["Track a problem<br/>Owner and next action"]
        need -->|No| done["Question answered"]
    end
    subgraph collaboration["02 · Collaborate and verify"]
        direction LR
        work["Investigate and collaborate<br/>Link or create an issue"]
        work --> progress["Report progress<br/>Fix and release"]
        progress --> verified{"Reporter confirms recovery<br/>or maintainer verifies?"}
        verified -->|Unresolved| work
        verified -->|Verified| resolved["Resolve problem<br/>Stop old reminders"]
    end
    subgraph learning["03 · Learn and reuse"]
        direction LR
        capture["Save to PC automatically<br/>Evidence and conclusion"]
        capture --> memory["Retrievable memory"]
        capture --> candidate["Generate candidates<br/>Experience · Skill"]
        candidate --> review["Maintainer review"]
        review --> reusable["Approved reuse"]
        memory --> next["Later questions<br/>Recall through PC"]
        reusable --> next
    end
    interaction --> collaboration
    collaboration --> learning
    classDef user fill:#eef2ff,stroke:#6366f1,color:#26316b,stroke-width:1.5px
    classDef pc fill:#e8f6f2,stroke:#168576,color:#164c40,stroke-width:1.5px
    classDef action fill:#edf4fc,stroke:#4d7ba8,color:#203f60,stroke-width:1.5px
    classDef decision fill:#fff5df,stroke:#bd8b2c,color:#67470f,stroke-width:1.5px
    class question,done user
    class retrieve,capture,memory,reusable,next pc
    class answer,case,work,progress,resolved,candidate action
    class need,verified,review decision
    style interaction fill:#fafbff,stroke:#cbd5e1
    style collaboration fill:#f8fbfe,stroke:#cbd5e1
    style learning fill:#f6fbf9,stroke:#bdd9cf
```

The three areas represent business responsibilities, not release stages. Pausing retains the problem; silence never resolves it. If knowledge capture fails, the problem can remain resolved while synchronization awaits retry.

## Example: startup failure after an upgrade

This illustrative scenario does not describe a real defect.

| Situation | User-visible interaction | System behavior |
| --- | --- | --- |
| Question | “Startup fails after upgrading.” PC-Mate asks about the environment and error summary and cites troubleshooting documentation | Retrieve through PC and retain sources and actually used references; do not guess when information is missing |
| Unsuccessful attempt | “I checked the documentation, but it still fails. Please track it.” | Create CASE-001, save attempted steps, and assign the default owner |
| Code collaboration | “No matching issue was found; PC-Mate prepared a summary for approval.” | After a maintainer approves the exact text, publish a redacted summary in the configured repository and link the conversation; mark missing details for follow-up |
| Fix progress | “The fix is merged but not released yet; follow-up continues.” | Record merge and release facts separately without resolving the problem early |
| Verified recovery | “Retested after updating in the same environment; it works now.” | Fill verification conditions from the conversation, asking only for missing details; resolve and automatically capture the conclusion |
| Later reuse | Another user reports similar symptoms; PC-Mate cites CASE-001 and checks the environment | Read relevant PC memory without automatically merging problems or applying the old solution unconditionally |

If issue creation loses its response, PC-Mate reports “Publication outcome awaiting reconciliation” instead of resending. If PC capture fails, it reports “Problem resolved; knowledge synchronization awaiting retry.” External actions, problem outcomes, and knowledge accumulation are recorded separately.

## Everyday interaction

| User intent | PC-Mate behavior |
| --- | --- |
| Ask a question | Retrieve and answer with sources, or explain insufficient evidence |
| Track this problem | Return a problem ID, owner, and next action |
| Show progress | Summarize problem state, linked progress, and pending work |
| Resolved / Still unresolved | Record confirmation evidence and resolve or continue investigating |
| Pause / Resume follow-up | Adjust reminders without deleting history |
| This answer is wrong | Preserve correction evidence, correct the answer, and review affected PC knowledge |
| Extract experience / Use a Skill | Generate a candidate for review or read approved steps and record actual results |

By default, handle direct mentions, conversations already involving the Bot, and messages within the configured intake scope, without importing full group history. Reminders cover important developments and agreed check times; combine notifications about the same development and pause at the reminder limit with an owner handoff. Natural language and buttons invoke the same business operations. Users need not enter internal state versions or action digests.

# Reference-level explanation

## System architecture

```mermaid
flowchart TB
    subgraph channels["Channels and collaboration platforms"]
        direction LR
        feishu["Feishu<br/>Messages · Actions · Notifications"]
        github["GitHub<br/>Issues · PRs · Releases"]
        other["Other channels<br/>Additional adapters"]
        feishu ~~~ github ~~~ other
    end
    subgraph application["PC-Mate · Independent Rust application"]
        entry["Unified entry<br/>Durable intake · Conversation routing"]
        subgraph domain["Business processing"]
            direction LR
            supervisor["Supervisor<br/>Assessment · Case state · Delegation"]
            cases["CaseService<br/>State · Ownership · Confirmation"]
        end
        subgraph execution["Reliable execution"]
            direction LR
            worktree["Per-case Git worktree<br/>Agent write boundary"]
            agent["Agent execution<br/>Bounded assignment"]
            scheduler["Follow-up scheduler<br/>Due events · Combined reminders"]
            actions["Action execution<br/>Redaction · Delivery · Reconciliation"]
            client["PC Client<br/>Retrieval · Capture · Reuse"]
        end
        store[("Application store<br/>Problems · Executions · Usage")]
        entry --> supervisor
        supervisor --> cases
        supervisor -->|Delegation| worktree
        worktree --> agent
        agent -->|Outcome| cases
        domain --> execution
        scheduler ~~~ actions ~~~ client
        execution --> store
    end
    subgraph pc["PowerContext · Knowledge and evidence service"]
        direction LR
        kb["Knowledge bases<br/>Documents · Indexing · Retrieval"]
        memories["Evidence and memory<br/>Sources · Outcomes · Exact references"]
        skills["Experience and Skills<br/>Candidates · Review · Reuse"]
        kb ~~~ memories ~~~ skills
    end
    channels <-->|Events · Replies · Progress| application
    application -->|Public APIs · Retrieval and writes| pc
    classDef channel fill:#eef2ff,stroke:#6366f1,color:#26316b,stroke-width:1.5px
    classDef core fill:#edf4fc,stroke:#4d7ba8,color:#203f60,stroke-width:1.5px
    classDef durable fill:#fff5df,stroke:#bd8b2c,color:#67470f,stroke-width:1.5px
    classDef knowledge fill:#e8f6f2,stroke:#168576,color:#164c40,stroke-width:1.5px
    class feishu,github,other channel
    class entry,supervisor,agent,cases,client core
    class worktree,scheduler,actions,store durable
    class kb,memories,skills knowledge
    style channels fill:#fafbff,stroke:#cbd5e1
    style application fill:#f8fbfe,stroke:#9db5ca
    style domain fill:#ffffff,stroke:#d7e2ec
    style execution fill:#ffffff,stroke:#d7e2ec
    style pc fill:#f6fbf9,stroke:#bdd9cf
```

The application store owns problem and execution records; PC stores reusable knowledge and evidence; GitHub is authoritative for issue, PR, and release state. Diagram components are responsibilities within the application, not a requirement for separate services.

`pc-mate/` builds and deploys as an independent Cargo project, without depending on the PC Python package or sharing the Gateway workspace. It accesses PC only through public interfaces. CI separately runs formatting, static checks, and tests for this directory.

### Execution isolation

The supervisor decides what should happen; the agent does the work it is given. The supervisor owns intake, debounce, intent and authority assessment, case state, work-item lifecycle, scheduling, and external-action records. It never edits repository files. The agent cannot choose its own target, widen its write scope, or decide that a problem is resolved.

Every writable implementation runs in a Git worktree created for that case under the configured state directory, on a branch derived from the configured base branch. The shared checkout is read-only at all times. The agent may edit only inside its worktree. After the run, the controller validates the structured outcome, commits the intended change, saves a patch, pushes the branch when enabled, removes the worktree, and deletes the local branch. Failure preserves the worktree and branch. A question from the agent keeps the worktree and waits for the answer before the next run.

```mermaid
flowchart LR
    supervisor["Supervisor<br/>Decides and records"]
    worktree["Per-case worktree<br/>Only writable location"]
    agent["Agent<br/>One bounded assignment"]
    controller["Controller<br/>Validate · Commit · Patch · Push"]
    pullRequest["Pull request<br/>Optional"]
    reviews["Review feedback<br/>Verify · Another round"]
    supervisor -->|Delegate| worktree --> agent -->|Structured outcome| controller
    controller -->|Push branch| pullRequest --> reviews -->|Verified findings| supervisor
    controller -->|Clean up| worktree
```

### Implementation baseline and scope

This RFC is the product contract: user-visible behavior, boundaries, and acceptance. It is not a module-by-module implementation plan. The current implementation baseline is [Discussion #2922](https://github.com/oceanbase/powercontext/discussions/2922) v3.1 and `pc-mate/README.md` on `master`; `pc-mate/docs/rfc-conformance.md` on `master` records where the code enforces, does not yet meet, or deliberately narrows one of those documents. When the baseline changes a guarantee stated here, this RFC must be revised in the same change rather than left contradictory.

An earlier draft placed PC-Mate under `integrations/pc-mate/` as a Python integration. Discussion #2922 replaced that placement with the repository-root Rust application described here. PC-Mate is not an `integrations/` entry, does not use the Python lifecycle helpers, and owns its own Cargo project. The earlier placement is not retained as a compatibility layer because this design has not shipped.

The implementation boundary already settles the following decisions; the conformance document records which are enforced today and which remain gaps:

| Capability | Current design contract |
| --- | --- |
| Decision and execution split | The supervisor owns intake, batching, intent and authority assessment, case state, scheduling, and action records. The agent receives one bounded assignment and cannot choose work. |
| Isolated implementation | Each writable run uses a per-case Git worktree and branch. The shared checkout stays read-only. The controller commits, saves a patch, pushes when enabled, removes the worktree, and deletes the local branch. |
| Triage vocabulary | `triage.intents` is deployment configuration. Defaults are `bug_report`, `feature_request`, `question`, and `other`. A custom intent without a dedicated workflow uses the `other` path. |
| Pull-request loop | With `github.pullRequest` enabled and a submitter configured, the controller opens a pull request, invites configured reviewers, polls review feedback, and may start another implementation round. It never merges or approves its own pull request. |
| Report protocol | A read-only run answers in natural language. A writable implementation reports in `.pc-mate/outcome.json`; the controller validates the file and removes it before committing. |
| Memory ownership | Retrieval, evidence, and lessons use PowerContext; the full RFC loop also uses PC for Experience and Skills. PC-Mate does not keep a separate lesson store, vector store, or local promotion system. |

The code currently enforces the supervisor/agent pipeline, per-case worktree isolation, configurable intents, structured outcomes, PowerContext lesson memory, approval-bound GitHub writes, and the pull-request review loop. It does not yet implement every capability in the broader knowledge loop, such as general PC content ingestion, evidence capture after confirmation, or Experience and Skill generation. Those remain product requirements in this RFC, not claims about the current code; `pc-mate/docs/rfc-conformance.md` on `master` is the authoritative gap list.

Discussion #2922 remains the decision log for deployment choices, and `pc-mate/README.md` remains the operator guide. Neither replaces revising this RFC when a product guarantee changes.

## Extensible integrations and unified execution

Channel adapters receive events, translate actor and conversation identities, render messages, and deliver them. Collaboration adapters read issue/PR state and execute authorized operations. Adapters declare threaded replies, buttons, and message-update capabilities; text interactions replace unavailable buttons without platform-name branches in business logic.

Messages, user actions, and due tasks enter one dispatcher that persists recoverable events before loading conversation, problem, and execution context. CaseService applies deterministic rules; AgentRunner handles questions and investigations requiring model interpretation. Status reads, reminder pauses, and explicit confirmations need no model call. The application executes model-proposed actions; the model cannot directly change problem state or bypass action records.

Execution has time, tool-call, and context budgets. Interruptions preserve completed results and remaining work. Recovery continues from confirmed steps instead of replaying external writes from the beginning.

Triage first classifies the inbound message into the configured intent vocabulary, then decides authority. The defaults remain `bug_report`, `feature_request`, `question`, and `other`. Adding an intent to configuration changes the vocabulary without requiring a code change; until a dedicated workflow exists, the new intent follows the `other` path and cannot gain write authority merely by being named.

## Conversations, problems, and outcome confirmation

`ConversationKey` includes platform, connection instance, conversation, and thread. Problems have independent CaseIds linked to conversations and GitHub items. Explicit continuations in one thread reuse the existing problem; multiple candidates require user selection. Similar text or the most recently active conversation cannot alone associate problems. Replies use the execution record's destination; cross-channel follow-up uses registered problem notification targets.

Problem states are `open → investigating → waiting_reporter → resolved`, with pause and reopening supported. Record ownership, known facts, attempted steps, next action, linked items, and next follow-up time. GitHub closure, PR merge, and release are linked facts, not resolution transitions.

Resolution requires explicit reporter confirmation or maintainer verification. Record the actor, time, environment, applicable software version, outcome statement, and evidence references. The application binds the current problem version and rejects stale actions. Ask for missing verification information rather than requiring users to enter internal version numbers. Silence, reactions, model assessments, and delivered notifications are not resolution evidence. Corrections and reopenings retain history.

## PowerContext knowledge loop

Community maintainers identify sources and maintenance responsibility for public documentation, FAQs, and case material. PC-Mate handles collection, redaction, synchronization triggers, and sync status; PC knowledge bases own storage, parsing, chunking, indexing, and retrieval. Updates preserve stable source identities and handle conflicts between source changes and manual edits. Acceptance, processing completion, and retrievability are verified separately.

| Timing | PC operation | Completion evidence |
| --- | --- | --- |
| Material arrives or changes | Public knowledge-base import and update interfaces | Processing completes and the corresponding content and sources are retrievable |
| Before answering or investigating | HTTP `POST /v1/context/prepare`, with exact Artifact reads as needed | Context contains references to documents, memory, or experience actually used |
| Handling completes or is interrupted | `capture_content_source` for authorized task evidence | Returned exact Source reference can be read |
| Reporter confirms recovery | `remember_memory` for the conclusion and applicability | Memory is readable and recalled in a later problem |
| Extract experience | `generate_experience` and candidate review | Reviewed experience can be used in subsequent problems |
| Codify and use procedures | `generate_skill`, review, and exact revision reads | Record actual Skill steps, outcomes, and verification evidence |

The application prepares context before invoking the model. Document questions explicitly select knowledge-base `document` content; a memory-only result does not establish document retrieval. Ordinary questions do not request a reuse binding. Authorization audit or recall statistics produced by reads do not constitute saved business evidence.

Automatic memory capture relies on confirmed outcomes. Save evidence first, then use returned references in the conclusion. Experience and Skill generation, review, and use are separate records; a model suggestion does not become verified experience automatically. The application explicitly selects and reads Skills, uses only existing authorized tools, and does not execute arbitrary package scripts.

PC-Mate does not build its own vector store, retrieval ranking, or local lesson-promotion system. Tightened access, withdrawn sources, or conflicting new evidence stop reuse of affected content and trigger PC updates or retirement. Corrections preserve old evidence; historical usage retains its original references. Incomplete synchronization remains pending rather than being reported as completed forgetting or updating.

## Automated collaboration and reliable delivery

Deployment configures authorized repositories, community knowledge scopes, and operation types. GitHub uses repository-installed Apps and short-lived installation tokens. PC uses a service identity with the required community-scope read/write permissions; personal private knowledge is excluded from shared chats. Scope parameters do not replace actual PC authorization.

Redact GitHub summaries and save the actual outgoing content in action records. A GitHub issue, comment, or label write is stored as a pending action; the controller sends its exact bounded text and version-bound approval token to `feishu.approvalChat`, and a configured maintainer must approve the target, text, and case version. Post-confirmation memory synchronization runs without another approval. Redaction failures, ambiguous associations, and out-of-scope destinations require human handling. Incomplete evidence can still support tracking and an investigation summary that identifies missing details. Model confidence or a four-field completeness rule must not block collaboration.

Pull-request creation and review invitations have a separate configured authorization: `github.pullRequest` and the submitter account. A pull request is not a pending action. The controller polls review state and inline comments, verifies actionable findings in a read-only worktree, and may hand verified findings to another implementation round. Configured reviewers receive invitations; feedback from other users who can comment on the pull request is evaluated rather than ignored. Approval ends the review loop, but PC-Mate never merges and never approves its own pull request.

An implementation outcome may request a later self-check, for example after CI or a release. The follow-up starts a new delegation from the branch that was pushed, rather than rewriting history already published.

Commit state changes and pending actions in one transaction, then mark `sending` before delivery. Record `sent` when success and the remote outcome are confirmed. Retry only failures known not to have produced a side effect. Post-send timeouts and other indeterminate outcomes become `unknown`: reconcile remotely first and involve a maintainer if the outcome cannot be established. A restart must not treat `sending` as unsent work and retry directly.

Pausing or resolving a problem invalidates old reminders and cancels unnecessary unsent public actions. Sent and indeterminate actions retain their states. Knowledge synchronization is separate from reminders: resolving a problem does not cancel capture of its conclusion.

## Persistence and recovery

The current implementation uses SQLite under `stateDir` as the recovery source for events, cases, approvals, actions, and audit. It does not access PC tables. The application runs as a single process; deduplication and recovery rely on durable SQLite records and transactions rather than in-memory queues. Readable JSON and Markdown files are inspection mirrors, never recovery authority. The storage boundary stays behind an adapter so a later deployment can replace it without changing domain rules, but no other backend is claimed by the current baseline.

| Record | Purpose |
| --- | --- |
| Received events and executions | Stable event identity, necessary payload, conversation target, execution progress, and retry information |
| Conversations and problems | History, associations, state versions, ownership, next actions, and reminder plans |
| Facts and confirmations | GitHub state, user feedback, verification conditions, and evidence references |
| Pending actions | Destination, final content, delivery state, remote identity, and reconciliation outcome |
| Knowledge usage | Queries, recalled references, actually used revisions, outcome feedback, and synchronization state |

Where acknowledgment is controllable, persist the event before acknowledging intake. Duplicate events must not create duplicate problems or side effects; out-of-order updates trigger remote refresh where needed. Restart recovery resumes unfinished executions, checks due follow-ups, and combines overdue reminders. Exceeding a retry budget hands work to the owner while preserving recoverable records. JSON and Markdown may serve as readable mirrors, never recovery authority.

If PC is unavailable, report retrieval or capture failures and continue local follow-up. If the model is unavailable, status reads and manual updates remain usable. Report component outcomes separately rather than treating a delivered answer as completion of the whole workflow.

## Evaluation and acceptance

Acceptance follows real business workflows. A module's existence or passing simulated tests does not establish completion.

| Scenario | Observable result |
| --- | --- |
| Questions with and without evidence | Real Feishu receives correctly sourced answers; uncovered topics get an explicit evidence-gap response |
| Problem follow-up | Real GitHub issue, linked PR, and release updates reach the original conversation; the problem stays unresolved until recovery is confirmed |
| Automated public collaboration | Redacted issue, comment, and label text is prepared automatically and published after a configured maintainer approves the exact target, text, and case version; exceptional content goes to maintainers |
| Outcome capture and reuse | Confirmation saves evidence and memory to real PC; another conversation recalls them and checks applicability |
| Experience and Skills | Subsequent problems use reviewed candidates with exact references, actual outcomes, and failure feedback |
| Interruptions and retries | Redelivery, reordering, restart, and unknown sends do not silently lose follow-up or duplicate public writes |
| Pause, resolution, and correction | Old reminders expire, corrections are traceable, and outdated conclusions stop being definitive advice |
| Storage consistency | SQLite passes deduplication, transaction, version-conflict, and recovery checks; readable mirrors never decide admission or recovery |

Use at least 10 real problems, including at least 3 involving historical knowledge reuse. Record effective response time, resolution time, human interventions, missed follow-ups, incorrect reuse, and call costs, including unresolved samples. Compare redacted cases with and without PC historical knowledge under the same model, tool budget, and current documents. Small samples identify problems rather than establish statistically significant gains.

PC improvement reports retain queries, exact references, expected behavior, and actual outcomes. Distinguish missing ingestion, failed recall, stale recall, incorrect evidence use, and inapplicable experience or Skills. Replay the same case after a fix to verify improvement.

# Drawbacks

PC-Mate requires ongoing channel maintenance, reliable scheduling, and knowledge synchronization. Public write quality depends on redaction and summary quality, and maintainers still approve every GitHub issue, comment, and label write. Historical knowledge expires, and durable state, action records, and audit increase operational cost. Model and human capabilities affect outcomes, so neither all benefits nor all failures should be attributed to PC.

# Rationale and alternatives

- **Independent Rust application**: build and run separately in this repository without moving channel business logic into PC Core.
- **Separate application state and PC knowledge**: problems and delivery require transactions and recovery; knowledge requires retrieval, evidence, and reuse governance. Each belongs to its owning service.
- **Approval-bound public collaboration**: prepare redacted issue, comment, and label changes automatically, then require a configured maintainer to approve the exact target, text, and case version before publication. Pull-request creation and reviewer invitations use a separate configuration authorization. Humans handle ambiguity and exceptions within an explicit operation scope.
- **Answer first and track when needed**: ordinary questions need no ticket; sustained handling creates a problem without turning every message into a task.
- **Reuse PC capabilities**: one service supplies knowledge bases, memory, Experience, and Skills, so real business feedback directly informs PC improvements.

# Prior art

- [Knowledge-base plugin](../docs/workflows/knowledge-base.md)
- [Create and review Experience](../docs/workflows/create-and-review-experience.md)
- [Create and export Skills](../docs/workflows/create-and-export-skill.md)
- [RFC 0051: Experience and Skill](0051_experience_skill_artifact_families.md)
- [RFC 1351: Standard Skill package lifecycle](1351_standard_skill_package_lifecycle.md)
- [Community Bot discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899)
- [PC-Mate design discussion #2922](https://github.com/oceanbase/powercontext/discussions/2922)
- [Role-aware conversation Source #2869](https://github.com/oceanbase/powercontext/issues/2869)
- [Knowledge-base lifecycle and acceptance #2856](https://github.com/oceanbase/powercontext/issues/2856)

# Unresolved questions

| Deployment decision | Owner | Decision time |
| --- | --- | --- |
| Connected groups, repositories, default owners, and notification scope | Community maintainer | Before connecting real platforms |
| Public knowledge sources, maintainers, and update frequency | Knowledge maintainer | Before first real questions |
| Redaction rules, evidence retention, and withdrawal handling | Community maintainer | Before material synchronization and public actions |
| SQLite state location, backup and retention, model budgets, reminder intervals, and limits | Application deployment owner | At deployment |
| Pull-request submitter and reviewers, review polling, and rework limits | Community maintainer | Before enabling pull-request automation |

These are deployment parameters, not changes to the complete business design. Actual accounts, credentials, and private identifiers belong in deployment configuration.

# Future possibilities

Extend the complete workflow to more channels, multiple repositories, proactive duplicate discovery, and periodic knowledge maintenance. Personal knowledge requires separate request-identity and audience handling. Automatic code changes and pull-request creation are part of the current implementation baseline described above; arbitrary scripts, automatic merging, and cross-organization sharing remain outside this design.
