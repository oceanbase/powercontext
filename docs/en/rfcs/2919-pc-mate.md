---
title: "RFC 2919: PC-Mate community collaboration bot"
description: "Validate PowerContext memory, retrieval, experience, and Skill reuse through Feishu and GitHub issue follow-up."
---

- Proposal Name: `pc_mate`
- Start Date: 2026-11-30
- RFC PR: [oceanbase/powercontext#2919](https://github.com/oceanbase/powercontext/pull/2919)

# Summary

PC-Mate, with the Chinese name “小派” (Xiaopai), is a community collaboration bot built on the PowerContext service. It answers questions through extensible channels, links issues on code collaboration platforms, follows outcomes, and accumulates confirmed conclusions as reusable memory and experience. Repeatedly validated procedures can become Skills. Its goals are sustained community follow-up and discovering PC capability gaps through real use. Feishu and GitHub are the initial adapters. This RFC proposes an independently deployed Rust Bot application; the workflows below are intended behavior, not claims of implementation.

# Motivation

Community problems often span days, group conversations, and GitHub: someone reports symptoms, someone offers a workaround, and a fix eventually lands in a PR without reaching the original reporter. Maintainers must search and explain again when similar problems recur.

PC-Mate addresses two needs:

- **Community collaboration**: preserve context, ownership, and next steps, and follow problems to an explicit outcome.
- **PC dogfooding**: verify whether historical information can be saved, found, updated, and reused correctly, and whether experience and Skills improve outcomes.

Success is measured by repeat-problem handling time, maintainer interventions, missed follow-ups, and incorrect reuse, rather than message or memory counts.

# Guide-level explanation

## Following one problem to completion

The following is an illustrative scenario, not a description of a defect in an actual release.

1. A user asks in Feishu: “@小派, the service fails to start after an upgrade.”
2. PC-Mate checks current documentation and accessible historical cases, asks for missing version and error information, and attaches sources and applicability conditions to its answer.
3. The user says “Track this problem.” PC-Mate assigns a problem ID and saves known facts, attempted steps, and the next action. A maintainer claims ownership.
4. If a code fix is needed, PC-Mate first checks existing issues. Without a clear match, it previews a public summary and creates an issue only after maintainer confirmation, linking it to the original conversation.
5. When the linked PR merges, PC-Mate reports “Fix merged, awaiting release.” Only explicit release evidence permits reporting a fix version and asking the user to verify.
6. Once the user confirms recovery, PC-Mate marks the problem resolved and saves verification conditions and evidence. No reply leaves it awaiting verification, not successful.
7. A maintainer selects “Remember conclusion,” reviews applicable versions, steps, and evidence, and confirms the write to PC. On a later similar problem, PC-Mate recalls the conclusion through PC, checks its conditions, and cites its sources.

If resolution is blocked, record the reason and next check time. Users can pause follow-up, and recurring problems can reopen. One GitHub issue may link to several community problems, each with independent resolution confirmation.

```mermaid
flowchart TD
    ask["Question · clarify environment and symptoms"] --> recall["PC retrieval · check scope, revision, and applicability"]
    recall --> track["Explicit tracking · Case, owner, next action"]
    track --> publish{"Need a public issue and approval obtained?"}
    publish -->|Yes| issue["Find or create issue · link evidence"]
    publish -->|No| follow["Durable follow-up · distinguish merge and release"]
    issue --> follow
    follow --> verify{"Reporter confirmation or maintainer verification evidence?"}
    verify -->|No · wait, pause, or investigate| follow
    verify -->|Yes| resolved["Resolve Case · invalidate old reminders"]
    resolved --> approve{"Reusable conclusion approved?"}
    approve -->|Yes| save["PC capture · track save and indexing separately"]
    approve -->|No| endcase["Keep outcome evidence only"]
    save --> reuse["Later recall · recheck conditions; review Experience / Skill"]
    classDef pc fill:#e6f5f2,stroke:#168576,color:#163d37
    classDef gate fill:#fff3d6,stroke:#bc8318,color:#5a410e
    classDef app fill:#edf3fc,stroke:#587ab0,color:#203652
    class recall,save,reuse pc
    class publish,verify,approve gate
    class ask,track,issue,follow,resolved,endcase app
```

Teal indicates PC knowledge capabilities; amber indicates steps requiring explicit confirmation. A merged PR still needs verification, and confirming resolution is separate from approving experience.

## Worked example: startup failure after an upgrade

The problem ID and versions below are illustrative, not real defects. The user has agreed to tracking and the destination group has enabled the Bot. Public publishing and knowledge writes still require separate confirmation.

| Situation | User-visible interaction | PC-Mate and PC behavior |
| --- | --- | --- |
| Initial question | User: “Startup fails after upgrading to example version X.” PC-Mate asks for the prior version, environment, and a redacted error summary | Retain the original conversation; retrieve current documentation and historical cases from PC without guessing when evidence is insufficient |
| Evidence collection | PC-Mate cites document revision D3 and asks the user to check configuration compatibility. The user provides reproduction steps and reports that the check did not resolve the failure | Save the actual attempt and outcome; do not record the recommendation as a verified solution |
| Start follow-up | PC-Mate: “Tracking CASE-001. A maintainer has claimed it; reproduction is next. Publish this issue summary?” | Record ownership only after an explicit claim; verify the repository and search existing issues. Create a public issue only after a maintainer confirms its destination and body |
| Fix progress | PC-Mate: “The linked PR is merged, but release evidence is not yet available. Follow-up remains active.” | Read current GitHub state and retain the fact; update progress without resolving the Case |
| Verification and learning | User: “Retested successfully on example version Y in the same environment.” PC-Mate previews the outcome record and reusable conclusion for maintainer confirmation | Save the confirming actor, conditions, and evidence; resolve the Case and invalidate old reminders. Approved actions write memory or generate a pending Experience Candidate |
| Similar problem in another conversation | PC-Mate: “Historical CASE-001 has similar symptoms; first we need to compare your version and error.” | Use a new ConversationKey and authorized exact knowledge revisions from PC. Do not automatically merge Cases or apply the old solution unconditionally |

If issue creation times out, PC-Mate reports “Outcome pending confirmation” and checks whether the remote issue exists. If PC capture fails, it reports “Problem resolved; knowledge save awaiting retry.” Business outcomes, external actions, and knowledge accumulation are recorded separately; success in one does not imply completion of all three.

## Interaction and proactive follow-up

Keep the default interaction short: retrieve and answer questions directly, maintain state and agreed reminders after the user requests tracking, and synchronize authorized material and evidence in the background. Confirmation appears only where a person must decide, such as public publication, remembering a conclusion, or approving experience. Do not repeat confirmation for the same destination and content. Configuration and permission checks belong at deployment or execution boundaries, without user-facing stage sign-offs.

| Interaction | PC-Mate behavior |
| --- | --- |
| @小派 + question | Answer or ask for information; state uncertainty when evidence is insufficient |
| Track this problem | Create a tracking record and return its ID; prefer an existing record for the same conversation |
| Show progress | Return status, owner, blockers, next steps, and relevant links |
| Resolved / Still unresolved | Record feedback, verification environment, and evidence; update status |
| Remember conclusion | Preview the conclusion and applicability conditions for an authorized maintainer to confirm |
| Extract experience | Generate an Experience Candidate from exact evidence and enter PC review |

Initially, process only @Bot mentions and explicit actions in the designated group, plus events related to tracked problems in the designated repository. Do not learn from all group conversations. Proactive messages cover important state changes and agreed follow-up times; combine notifications about the same development. Configure reminder intervals and a maximum count at deployment. At the limit, pause automatic reminders, retain the problem, and hand it to maintainers.

GitHub initially supports issue/PR status intake, explicit issue creation, and authorized comments, without automatically answering every issue. Natural-language requests and buttons invoke the same business actions.

Suspected-defect drafts collect version and environment, reproduction steps, expected and actual behavior, and redacted error evidence where available. Mark missing information for follow-up without blocking tracking or claiming a confirmed defect. A maintainer may approve an incomplete issue for collaborative investigation. Feature requests record the use case and expected outcome. Search existing issues before publication; similarity suggests a link, which the maintainer can accept within the same publication confirmation.

## Initial scope and subsequent validation

**Stage A: daily usability.** One Feishu group, one GitHub repository, and a maintainer group, covering selected document and FAQ intake into PC knowledge bases, answers, problem linking, follow-up, outcome confirmation, evidence capture, and explicit memory reuse.

**Stage B: experience and Skill validation.** Generate Experience Candidates from real completed problems and test reuse after maintainer approval. Generate a Skill from a repeatedly effective diagnostic procedure; after review, PC-Mate explicitly reads and uses a fixed revision. At least one Experience reuse and one recorded Skill usage outcome are required to cover this RFC's complete goal.

Automatic code changes, PR merges, arbitrary shell execution, full historical chat imports, multi-tenant administration, and multi-agent orchestration are excluded. Stage A does not depend on them.

# Reference-level explanation

## Application boundaries

```mermaid
flowchart TB
    subgraph adapters["Adapters · protocol and presentation"]
      feishu["Feishu · messages and actions"]
      github["GitHub · issue / PR events and actions"]
      future["Additional channels · capability declarations"]
    end
    subgraph app["PC-Mate · Rust application"]
      intake["Unified entry · durable intake and deduplication"]
      route["Routing · ConversationKey / CaseId / authorization"]
      cases["CaseService<br/>Deterministic state and verification"]
      agent["AgentRunner<br/>Context, model, and authorized tools"]
      store[("SQLite · events, conversations, Cases, actions")]
      scheduler["Recoverable follow-up scheduler"]
      outbox["Outbox · approvals, delivery, reconciliation"]
      client["PC HTTP Client<br/>Authorized Scopes and exact evidence references"]
      intake --> route
      route --> cases
      route --> agent
      agent -->|Propose authorized actions| cases
      cases <--> store
      route --> store
      store --> scheduler --> intake
      cases --> outbox
      agent --> outbox
      outbox <--> store
      agent --> client
      cases -->|Approved knowledge writes| client
    end
    subgraph pc["PowerContext · knowledge authority"]
      knowledge["Knowledge bases · import, retrieval, lifecycle"]
      memory["Memory and Sources · evidence and revisions"]
      experience["Experience / Skill · review and reuse"]
    end
    feishu --> intake
    github --> intake
    future -.-> intake
    outbox -->|Route by connection and destination| adapters
    client --> knowledge
    client --> memory
    client --> experience
    classDef service fill:#edf3fc,stroke:#587ab0,color:#203652
    classDef durable fill:#fff3d6,stroke:#bc8318,color:#5a410e
    classDef knowledge fill:#e6f5f2,stroke:#168576,color:#163d37
    class intake,route,cases,agent,client service
    class store,scheduler,outbox durable
    class knowledge,memory,experience knowledge
```

The three areas represent integrations, the PC-Mate application, and PC services. The unified entry handles events, CaseService owns deterministic business state, and AgentRunner invokes a model when needed. External side effects execute through recoverable action records.

PC-Mate is an ordinary PC client using public HTTP APIs, without reading Core databases or internal modules. The application owns model calls, tool authorization, scheduling, and platform identity. PC owns knowledge and evidence storage, retrieval, and reuse governance.

Place the code in an independent `pc-mate` repository and implement it in Rust, initially as a single-crate, single-process service with durable background tasks and SQLite. Keep intake, task execution, and delivery logically separate without introducing independent message middleware. The PC HTTP client covers only interfaces required by actual workflows, without depending on the Python SDK or sharing a Cargo workspace with PC Gateway.

## Extensible integrations

Feishu is the first interaction channel, not part of the problem model. Channel and code collaboration integrations have distinct responsibilities; a platform may implement either or both:

| Boundary | Responsibilities | Initial implementation |
| --- | --- | --- |
| Channel adapter | Message and user-action intake, identity mapping, reply destinations, rendering, and delivery | Feishu |
| Collaboration adapter | Issue/PR event translation, state reads, authorized issue creation and comments | GitHub |
| Application service | Problem state, links, authorization decisions, follow-up, model and PC calls | Platform-independent |

Channel adapters expose start, stop, event input, and message delivery boundaries. A connection manager registers configured instances and owns lifecycle and outbound routing. Intake may use a persistent connection, webhook, or local invocation; transport does not enter the business model. When the application controls acknowledgment, persist the event before acknowledging it. Integrations with early SDK acknowledgment or no guaranteed redelivery must declare recovery limits and reconcile through cursor-based catch-up where supported, without claiming lossless intake.

Adapters translate platform inputs into typed application events such as message received, user action, or linked-item state changed. Common events carry platform and installation/tenant namespaces, stable event IDs, actor references, conversation/thread references, occurrence time, and evidence references. Platform user and message IDs are not globally unique across platforms. Account linking requires explicit confirmation rather than matching display names.

Problem records hold generic source references and reply destinations, without requiring Feishu `chat_id`, card structures, or GitHub webhook payloads. Platform-specific fields remain in typed metadata owned by adapters. Adapters own signature validation, event acknowledgment, platform rate limits, and protocol error translation; the application owns business state transitions and authorization decisions. After processing, the application emits reply or tool-action intents for the corresponding adapter to render and execute.

Adapters explicitly declare capabilities such as threaded replies, interactive buttons, and message updates. Without buttons, text actions may provide the same identity checks, content-version checks, and authorization flow. If confirmation cannot be expressed safely, report unsupported behavior instead of approving automatically. Without threads or editing, send a new message with the problem ID. Platform-specific functionality is exposed as optional capabilities rather than requiring every platform to emulate the same interface.

Initially use compile-time Rust traits and explicitly registered implementations. Extract only boundaries required for event input, message output, and collaboration operations, without building a dynamic plugin system. Organize code around `adapters/feishu`, `adapters/github`, `cases`, `assistant`, `powercontext`, and `storage`. Adding a channel should primarily add its adapter, configuration, and contract tests while reusing problem state and PC workflows. New business semantics require an explicit application contract extension.

Initial real-platform acceptance covers only Feishu and GitHub. A minimal test adapter additionally verifies generic text events, reply routing, and interactions without buttons to demonstrate that business logic is not bound to Feishu. This does not establish support for another real platform. Other chat platforms, Web, or CLI integrations can follow without changing problem identity or historical knowledge organization. Moving content across channels still requires an independent destination-audience authorization check.

## Conversation and problem routing

Model conversations, problems, and knowledge access separately:

| Identity | Purpose |
| --- | --- |
| `ConversationKey` | Structured platform, connection instance, conversation ID, and optional thread ID for history loading and reply routing |
| `CaseId` | Independent problem identity that can link multiple conversations and issues/PRs |
| Authorized knowledge scope | Accessible PC Scopes determined by caller, destination audience, and configuration; conversation IDs do not establish authorization |

A connection instance binds a platform installation/tenant. Restarts preserve its identity; switching installations creates a new identity. Threads in one group may retain separate histories. A conversation can discuss several problems, and a problem can span channels. When an event lacks an explicit problem ID and has multiple candidates, ask the user to select rather than automatically associating it with the most recent discussion.

Each execution record retains its source event, conversation reference, optional problem ID, and explicit reply destination. Scheduled tasks use confirmed notification destinations on the problem and recheck connection state and audience permissions before delivery, without defaulting to the most recently active conversation. The Bot store retains history and necessary summaries. Summaries compress context but do not replace problem facts or confirmation records, and are not verified memory.

## Unified execution entry

All adapter inputs, explicit user actions, and due follow-up events enter the same application dispatcher. It validates event identity, loads the conversation and problem, determines permissions and execution budgets, and creates a recoverable execution record. A unified entry does not require a model call for every event or globally serialized execution.

- **CaseService** performs deterministic state transitions, ownership, linking, and follow-up rules. Status reads, outcome confirmations, and known platform state updates can complete directly.
- **AgentRunner** handles interpretation, questions, and diagnosis: build context, call the model, validate tool arguments and permissions, execute permitted tools, and return results to the model until a reply, confirmation wait, failure, or budget limit.
- **Delivery** accepts typed reply or action intents and selects an adapter by connection instance. Execution status, tool progress, and final answers are distinct. Adapters supply formatting and presentation constraints rather than platform-name branches in the core flow.

The model may propose state changes and tool actions, but they take effect only through CaseService and authorized tool boundaries. Side effects requiring approval are saved as pending actions with approval bound to destination, content, and version. AgentRunner does not bypass the outbox to publish. Timeouts or interruption retain completed tool results; recovery reconciles side-effect state instead of replaying writes from the beginning.

Context updates remain ordered per conversation, and problem state changes use transactions and version checks. Different conversations can proceed independently within resource budgets. In-memory queues only wake workers; SQLite events and execution records are the recovery authority.

## Problem state and sources of authority

Problem states are `open → investigating → waiting_reporter → resolved`, with transitions to `paused` and reopening from awaiting verification or resolved to investigation. `waiting_reporter` covers both missing information and verification, with an explicit reason. Unclaimed work displays an unassigned owner; the model cannot invent one.

GitHub issue closure, PR merge, and release are separate linked facts and never directly set a community problem to `resolved`. Resolution requires reporter confirmation or an explicit maintainer action with verification evidence. “Cannot reproduce” retains the conditions limiting that conclusion.

Each outcome confirmation records the actor, time, verified version/environment, outcome statement, source message or check evidence, and the problem version it addresses. Missing information requires clarification while remaining awaiting verification. Silence, reactions, model self-assessment, tool success, and successful notification delivery cannot independently establish resolution. Negative feedback or recurrence can reopen investigation. Corrections create new records instead of rewriting historical evidence.

GitHub is authoritative for issue/PR state; the Bot store is authoritative for community problems, links, and reminders; PC is authoritative for saved knowledge and revisions. Linking a new problem to an old one requires an explicit reference or human confirmation. Semantic similarity only suggests a link.

## Minimal persistence and recovery

The Bot store retains at least the following logical records; implementation determines physical tables:

| Record | Required contents |
| --- | --- |
| Received event | Platform, installation/tenant identity, event ID, processing state, retry information |
| Conversation and execution | Structured conversation key, history, reply destination, source event, execution state, and tool-result references |
| Tracked problem | Problem ID, linked conversations, state and version, owner, next action, reminder time |
| Links and evidence | Issue/PR identities, message references, exact PC Source / Artifact references |
| Outgoing action | Action ID, destination, authorized content, delivery state, remote result identity |
| Usage outcome | Query, knowledge revisions actually used, outcome, and evidence references |

For application-controlled acknowledgments, persist events before acknowledging receipt. Duplicate events must not duplicate problems or side effects. Commit state updates and outgoing actions in one local transaction. Resume unfinished work after restart; serialize work per problem or reject stale updates through version checks. Out-of-order webhooks must not regress state; reread GitHub state when necessary.

The scheduler produces events from persisted follow-up times, deduplicated by problem ID, follow-up version, and scheduled time. Pausing, resolving, or rescheduling invalidates older tasks; workers recheck current state both before creating actions and before delivery. After restart, scan due tasks and consolidate overdue reminders instead of sending every historical notification. Failed tasks retain their next attempt time and retry limit; exhausted attempts go to maintainers. Reminder counts and delivery states remain separate, and failed delivery does not count as notification.

Do not claim exactly-once cross-platform delivery. If a request was handed off but its response was lost, mark the result unknown and reconcile through remote identities or action markers. If reconciliation is unavailable, hand it to a maintainer instead of blindly recreating issues or comments. PC writes likewise use supported public idempotency mechanisms or stable-reference reconciliation; do not assume every API accepts an idempotency key.

When PC is unavailable, continue intake and tracking, explicitly report unavailable historical retrieval, and queue evidence writes without claiming successful memory capture or review. When the model is unavailable, status reads and manual updates remain possible. Tasks, retrieval output, context, and reminders have configurable budgets; retain pending work and explain budget exhaustion.

## Reusing PC knowledge-base capabilities

PowerContext owns the knowledge base, initially through its `knowledge-base` plugin and public interfaces. Project documentation, FAQs, troubleshooting guides, and issue/PR material authorized for publication or limited sharing enter PC knowledge bases. Outcome evidence, memory, Experience, and Skills produced during handling continue to use their respective PC contracts. Importing material neither verifies its conclusions nor automatically creates approved experience.

| Responsibility | Owner |
| --- | --- |
| Document storage, parsing, chunking, versions, indexing, and retrieval | PC knowledge-base plugin |
| Context preparation, source references, memory and experience reuse | PC public capabilities |
| Collection, redaction, access-scope confirmation, and synchronization triggers | PC-Mate adapters and application service |
| Source identities, synchronization cursors, content versions/digests, PC references, and failed work | Bot state store |

PC-Mate does not build a separate vector store, document index, retrieval ranking system, or experience store. Start with maintainer-selected Markdown documents and FAQs. Other material uses formats supported by the deployed version, without promising direct import of arbitrary links, PDFs, or Office files. Check plugin availability and required capabilities at deployment. Disabled capabilities or processing failures explicitly appear as an unavailable knowledge base or pending material; local retrieval must not substitute for PC while being reported as successful PC acceptance.

Synchronization associates stable source identities with PC documents and retains source versions or content digests and returned exact references. Changed content uses public version preconditions for updates, preserving conflict handling for human edits. An acceptance receipt still requires confirmation of parsing and indexing completion, followed by retrieval verification. Citations retain document revision, hit location, and original source. Answers check applicable versions rather than returning unattributed summaries.

When a source is withdrawn or access narrows, immediately prevent PC-Mate from using affected content in answers, then reconcile through supported PC authorization or lifecycle interfaces and review derived memory and experience. Current knowledge-base forgetting removes a document from ordinary retrieval while retaining original Sources, snapshots, and authorized historical revision reads. It is not permanent deletion or cascading cleanup. If required handling cannot complete, retain a blocked state and record the PC capability gap.

Knowledge bases retain material and historical evidence. Live state such as whether a PR is currently merged or CI is currently passing is read through the collaboration adapter. Failed reads leave the state unconfirmed rather than treating a historical snapshot as current. Retrieval is limited to knowledge accessible to both the caller and answer audience; inaccessible knowledge bases are not fallback retrieval sources.

Before initial use, the community maintainer selects and maintains the initial public documents and FAQ, identifying their sources and applicable versions, with retrieval provided by PC. If knowledge is not ready, PC-Mate states that evidence is insufficient and continues clarification and follow-up; local lesson files do not substitute for PC knowledge. Users can directly report “This answer is wrong.” PC-Mate retains the original answer and correction evidence and corrects the current problem. Corrections involving saved knowledge use PC update or retirement capabilities; one feedback message does not automatically overwrite historical knowledge.

## Memory and experience integration timing

PC integration belongs to the unified execution flow, with the same rules for every channel:

| Timing | Action and completion evidence |
| --- | --- |
| Before a task requiring knowledge | Request `PreparedContext` from the current problem and known environment; record retrieval scope, returned references, and actual use. Pure status queries need no retrieval |
| After selecting a Skill or adding key facts | Read the exact approved Skill revision. Material changes to version, symptoms, or next action may trigger additional experience retrieval within the attempt budget, deduplicated by exact references |
| Before a side-effecting operation | Recheck applicability and necessary experience. Retrieved material provides evidence but does not replace identity checks or approval |
| After completion or interruption of an attempt | Save local outcomes, tool facts, and knowledge references; enqueue new evidence permitted by authorization and retention policy for PC writes |
| After an explicit remember request or outcome confirmation | Preview a conclusion for maintainer-confirmed memory capture. Experience generation cites already saved exact evidence and requires review before approved reuse |
| After Skill use | Record the actual revision, execution outcome, and verification evidence, including failure or unknown outcomes. Subsequent revisions require review |

Evidence jobs separately record pending synchronization, PC acceptance, and write failure, retaining returned exact references. If indexing or generation is asynchronous, verify processing completion and retrievability separately. Upload does not establish memory formation, and memory formation does not establish recall. Memory or Candidate operations depending on evidence wait for successful evidence writes; failures retain pending work without invented references.

Synchronize only authorized task fragments and outcomes rather than entire group histories by default. Automatic evidence capture does not approve experience or Skills, and conversation compaction does not promote knowledge. Every subsequent reuse still checks permissions, current applicability, and valid revisions.

The application prepares `PreparedContext` through HTTP `POST /v1/context/prepare` before model invocation; it is not a freely callable MCP tool for the model. Ordinary questions do not enable `include_reuse` or require a reuse binding. Distinguish knowledge reads from knowledge writes by business operation: reads may produce PC authorization audit and recall statistics. Those records do not establish captured problem evidence or formed memory, and the application does not promise zero database writes. Interface support and behavior depend on the deployed version, not historical MCP tool counts or source line numbers.

## PC capability mapping

| Business action | PC integration | Constraint |
| --- | --- | --- |
| Import and update knowledge material | PC `knowledge-base` plugin public interfaces | Check permissions, formats, version preconditions, and processing state; retain exact document references |
| Save problem and outcome evidence | `capture_content_source`, retaining exact Source references | Redact and authorize data; new evidence does not overwrite historical judgments |
| Retrieve before answering | `prepare_context` | Use authorized Scopes and budgets; record returned and actually used references |
| Remember a conclusion | `remember_memory` | Human confirmation with applicability and evidence; Bot answers are not verification facts |
| Extract experience | `generate_experience` and Candidate review | Pending candidates do not participate in approved experience reuse; no generation result is not accumulation |
| Codify a procedure | `generate_skill`, review, exact revision read | Approval does not authorize execution; usage refers to an exact Revision |

These capabilities have entry points in the current Client or workflow documentation, but implementation must check actual capabilities in the deployed version. Record missing interfaces or behavior as separate PC improvements instead of duplicating a memory or experience engine inside the Bot.

PC-Mate explicitly selects, reads, and adds a Skill to its execution context; it does not assume automatic inclusion in `PreparedContext`. Initially, Skills organize questions, read-only checks, and existing authorized tools, without running packaged scripts. Revision selection, execution permission, and outcome verification are separate steps.

Reusable conclusions include symptoms, applicable versions/environments, actions, outcomes, evidence, and invalidation conditions. Conflicting evidence suspends definitive recommendations from the conclusion until maintainers update or retire it. Historical usage retains the original revision. Distinguish Bot claims, maintainer judgments, and verified results.

## Authorization, publication boundaries, and data lifecycle

Initially use a PC service identity granted access only to selected community knowledge scopes, with every answer recipient authorized for the content. Personal private Scopes are excluded from shared group conversations. PC-Mate checks platform identity and action permissions in the application without impersonating separate PC users through one shared credential or using an administrator credential for group retrieval. Future personal-knowledge integration requires a PC-verified identity bound per request and renewed audience authorization checks.

PC authentication and authorization enforce the service identity's permissions; Scope parameters supplied by the Bot cannot restrict a shared administrator credential. Configure community knowledge access and required read/write permissions at deployment. Personal identity mapping is introduced only for personal knowledge and does not block community document import, evidence capture, or memory reuse. If a PC operation is unauthorized or unavailable, report it and retain that pending item; answers and problem tracking continue with available capabilities.

GitHub uses a GitHub App installed on the target repositories and short-lived installation tokens, requesting only permissions required for state reads, issues, and comments. Adapters handle credential renewal and retain pending work on failure. Reconcile unknown public-action outcomes against remote state to avoid duplicate publication.

Map platform accounts to explicit reporter or maintainer roles. Recheck identity and permission for GitHub writes, memory confirmation, and Candidate approval. Approval binds content and version; changed content requires new approval. By default, automatic replies and progress updates are limited to the original authorized conversation. Issue creation, public comments, and cross-channel disclosures require explicit authorization.

Separate public repository knowledge from private group discussion by access boundaries. Scope organizes data and does not replace access control. The application verifies that both the caller and answer recipients may access retrieved material; private results cannot flow directly into public responses. Preview a redacted summary for maintainer confirmation before publication, and ingest only approved public content into public knowledge.

Group messages, issue text, and Skill content cannot change tool permissions or request credentials. Credentials stay in server configuration. Redact sensitive error information before storage. Queries and answers are protected business evidence, not ordinary log fields or metric labels.

Define raw-evidence retention and deletion procedures before deployment. Message withdrawal or access changes stop subsequent citation and trigger review of derived memory, experience, and Skills; removing a message link alone must not leave private conclusions reusable. Delete data or invalidate derived content through public interfaces supported by the deployed version. If capabilities are insufficient, suspend affected reuse and record the gap.

## Real validation and the PC improvement loop

Associate each attempt with a problem ID, authorization scope, query, retrieved references, actually used revisions, answer sources, and final feedback. Business evidence is access-controlled; operational logs contain only permitted identities, durations, outcomes, and error categories. Initially, use query results and human review for reporting without adding PC telemetry interfaces.

| Failure | Investigation direction |
| --- | --- |
| Existing case not recalled | Successful intake, indexing, query, and ranking |
| Obsolete conclusion recalled | Applicability, updates, and retirement |
| Correct retrieval but wrong answer | Actual context use, reasoning, and citations |
| Experience recommendation ineffective | Evidence quality, applicability, and verification |
| Skill completed without solving the problem | Preconditions, steps, stopping conditions, and checks |
| Repeated questions or missed follow-up | Linking, state persistence, and scheduling; do not automatically blame PC |

Maintainers turn confirmed PC defects into redacted reproducible cases with expected and actual behavior, service version, exact references, and impact. Submit improvement issues after confirmation. Replay the same case after fixes and observe new business outcomes. Sensitive reproductions must not publish raw evidence.

Acceptance covers:

- Real Feishu message receipt and replies, real GitHub issue creation and updates, and real PC writes and cross-session recall, completing the loop with reporter-confirmed resolution.
- Duplicate delivery, reordering, unknown delivery results, restarts, and PC outages do not lose tracking, silently duplicate public actions, or report false success.
- Routing works across multiple connections on one platform, threads in one group, one problem spanning channels, and multiple problems in one conversation; ambiguous associations do not mix context.
- Concurrent follow-up and resolution/pause, rescheduling, and restart catch-up invalidate old reminders; interrupted model execution does not duplicate completed side effects on recovery.
- No follow-up reply, positive reactions, PR merges, and tool success do not automatically resolve problems; explicit confirmation includes traceable verification conditions.
- PC evidence writes recover after failure and returned references can be read. Asynchronous processing and actual recall are verified separately, and repeated retrieval does not repeatedly inject identical experience.
- Use a real PC knowledge base to verify import, processing completion, sourced retrieval, updates, and exclusion from ordinary retrieval after forgetting. Narrowed access stops reuse of old content; historical reads and permanent deletion remain distinct.
- Private material does not enter public answers; unauthorized actions, modified approval content, and privilege escalation instructions in messages are rejected.
- Verify Experience recall eligibility before and after approval; record usage after explicitly reading a fixed Skill revision; conflicting old conclusions stop being definitive advice.
- At least 10 real problems initially, including at least 3 involving historical case reuse. Separately compare redacted cases offline with the same model, tool budget, and current documentation, varying only use of PC historical context.

Report time to first useful response, resolution time, maintainer interventions, missed follow-ups, incorrect reuse, and call costs, retaining unresolved samples. Small samples discover problems rather than establish statistically significant gains. Simulated events validate local logic and do not substitute for real platform and PC service acceptance.

## Interface, storage, and compatibility impact

This RFC adds no PC public APIs, Core tables, or migrations. Implementation introduces Bot event endpoints, interaction actions, deployment configuration, and application state storage: these are new application interfaces and must be listed in implementation PRs. The application store manages its own versions without entering PC's migration chain. Any PC contract extensions needed by real use require separate changes following PC API generation and migration rules.

# Drawbacks

PC-Mate needs state management, authorization, and reliable delivery beyond a model prompt. Human review adds initial work, and historical conclusions become obsolete. Limited samples can confuse model capability or maintainer familiarity with PC benefits, requiring comparison runs and failure records.

# Rationale and alternatives

- **Documentation answers only**: easier to launch but cannot validate outcome accumulation, multi-day follow-up, and experience reuse.
- **All state in PC memory**: removes one store but cannot reliably express delivery state, uniqueness, and transactions; use a small application store.
- **Automatically learn all messages and publish experience**: more intake, but greater noise and self-reinforcing errors; start with explicit capture and reviewed experience.
- **Build a general Agent platform first**: expands scope and delays feedback; choose a complete loop in one group and repository.

# Prior art

This design reuses PC workflows rather than requiring another knowledge system:

- [Knowledge-base plugin](../docs/workflows/knowledge-base.md)
- [Create and review Experience](../docs/workflows/create-and-review-experience.md)
- [Create and export Skill](../docs/workflows/create-and-export-skill.md)
- [RFC 0051: Experience and Skill](0051_experience_skill_artifact_families.md)
- [RFC 1351: Standard Skill package lifecycle](1351_standard_skill_package_lifecycle.md)

RFCs describe intent; deployed availability follows public interfaces and actual capability checks.

## Related discussion, issues, and delivery boundaries

This design relates to [Discussion #2899: Independent community Bot boundaries and evidence requirements](https://github.com/oceanbase/powercontext/discussions/2899). PC-Mate is an independent Rust application using PC public interfaces, owning channels, conversations, tool execution, and business state. PC continues to own knowledge, context, and evidence. Initial scope covers problem follow-up and knowledge reuse, excluding automated code changes and PR creation.

[Discussion #2922: PC-Mate design boundaries and interface semantics](https://github.com/oceanbase/powercontext/discussions/2922) provides discussion context for public knowledge supply, read-path auditing, and deployed-version checks. This RFC defines a Rust application and a complete Stage A workflow, including authorized GitHub actions and PC knowledge accumulation, without a mandatory global read-only stage. Normal workflows handle failures per operation and retain pending work without additional stage sign-offs blocking use.

- [#2869: Role-aware conversation Sources](https://github.com/oceanbase/powercontext/issues/2869): PC-Mate distinguishes user statements, Bot suggestions, and verified outcomes. Structured conversation intake is used only when the deployed version supports its contract. Initial delivery can capture task evidence with explicit attribution and confirmation state without depending on an unimplemented conversation format.
- [#2856: Knowledge-base multi-format lifecycle and acceptance](https://github.com/oceanbase/powercontext/issues/2856): PC-Mate consumes existing PC knowledge-base import, versioning, processing-state, and retrieval capabilities and provides real-use feedback. Initial selected Markdown and FAQs do not take ownership of that issue's format implementation or three-backend acceptance.

These issues cover related PC capabilities rather than tracking PC-Mate implementation. This RFC defines application design and acceptance goals; merging the design does not complete either issue.

# Unresolved questions

Assign role owners and decision deadlines below before implementation reaches the affected capability. Actual people, group and repository identifiers, and credentials belong only in deployment configuration. Stage A validates daily workflows; Stage B validates experience and Skills.

| Unresolved item | Responsible role | Decision deadline | Consequence if undecided |
| --- | --- | --- | --- |
| Authorization management for initial groups, repositories, and approvers | Community maintainer | Before Stage A real-platform connection | Initial connection targets and approvers cannot be determined |
| Deployment ownership, service Principal, and PC authorization configuration | Deployment owner and PC authorization maintainer | Before enabling PC capabilities in Stage A | Affected PC operations cannot run; retain pending work and continue problem tracking |
| Initial public knowledge supply and maintenance | Community maintainer | Before first real questions | State evidence gaps and continue clarification and follow-up when no evidence is available |
| Raw-evidence retention, withdrawal, and redaction rules | Community maintainer and data steward | Before first evidence storage or synchronization | Keep necessary state and source references; raw-content storage awaits configuration |
| Reminder intervals, count limits, and model/tool budgets | Application owner and community maintainer | Before enabling automatic follow-up in Stage A | Use bounded defaults; the owner checks suitability for initial usage before launch |
| Model and PC service versions and acceptance environment | Application owner | Before Stage A acceptance; recheck for Stage B | Effect comparisons are not reproducible; record versions before comparing |
| Per-request identity mapping and reply-audience checks for personal knowledge | PC authorization maintainer and application owner | Before any personal-knowledge integration | Personal Scopes remain excluded from shared chats; community-scoped Stage A is not blocked |

# Future possibilities

After validating the complete loop, add groups and repositories, proactive duplicate detection, periodic experience incubation, and richer Skill tools. Script execution, cross-organization sharing, and automatic code fixes require separate authorization, isolation, and acceptance definitions.
