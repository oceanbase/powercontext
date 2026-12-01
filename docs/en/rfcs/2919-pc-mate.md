---
title: "RFC 2919: PC-Mate community collaboration bot"
description: "A repository-root Rust sub-program that answers from the public PowerContext knowledge base first, follows cases locally, writes GitHub after redaction passes, and saves a memory after the user confirms recovery."
---

- Proposal Name: `pc-mate`
- Start Date: 2026-11-30
- RFC PR: [oceanbase/powercontext#2919](https://github.com/oceanbase/powercontext/pull/2919)

# Summary

PC-Mate, with the Chinese name “小派” (Xiaopai), is a community collaboration bot built on PowerContext. It lives at the repository root as `pc-mate/`, with its own `pc-mate/Cargo.toml`, and is built and tested as an independent Rust sub-program. It is not an `integrations/` entry and is not declared in a manifest. It does not import `powercontext.*`, does not read PowerContext tables, and owns its channels, case state, audit records and application state store. A deployment selects one of SQLite, embedded SeekDB or OceanBase in MySQL mode. All three backends use the same logical records and transactions.

M1 answers questions first and is content-neutral: it makes no public write and no PowerContext content write. It answers by explicitly retrieving documents from one public knowledge-base Scope through `POST /v1/context/prepare`. After answer acceptance, the same stage continues with local follow-up and reads GitHub issue and pull-request state without write permission. M2 uses a per-repository GitHub App with least privilege and short-lived tokens. Deployment authorizes the target repository once. After redaction passes, PC-Mate creates the issue, comment or label change automatically. Failed redaction is handed to a maintainer. After the user confirms recovery, M2 writes the conclusion to memory without a per-item approval. Experience and Skills stay deferred.

The workflows below are intended behavior, not claims of implementation.

# Motivation

Community problems often span days, group conversations and GitHub: someone reports symptoms, someone offers a workaround, and a fix eventually lands in a pull request without reaching the original reporter. When a similar problem recurs, maintainers search and explain it again.

PC-Mate addresses two needs:

- **Community collaboration**: preserve the problem context, ownership and next step, and follow the problem to an explicit outcome.
- **PowerContext dogfooding**: verify through real use whether public knowledge can be retrieved with correct citations, and where the service or its knowledge supply falls short.

M1 is intentionally narrower than the eventual product. The first acceptance is a sourced answer on real Feishu. Local follow-up stays in the same stage and does not block that acceptance. M2 writes to GitHub after deployment authorization and automatic redaction, and writes memory after the user confirms recovery. Success is measured by repeat-problem handling time, maintainer interventions, missed follow-ups and incorrect reuse, not by message or memory counts.

# Guide-level explanation

## M1: answer first, then follow locally, with no public or content writes

1. A designated Feishu group or the one configured GitHub repository produces an event.
2. Admission decides whether the message enters processing. A group message is processed only when it meets one of the entry conditions — it addresses the bot, continues a bot-participating thread, or matches a channel-level opt-in — and the `chat_id` / `open_id` is allowlisted. Everything else is ignored. M1 does not capture group history as a Source.
3. PC-Mate calls `POST /v1/context/prepare` against the public Scope with `include_reuse: false` and an `assembly.sections` entry for the knowledge-base `document` family. When the deployed version requires the knowledge-base retrieve interface, use that interface. A prepare result that omits `assembly` contains only memory, experience and topic-memory, and does not show that documents were retrieved. An empty result is reported as insufficient evidence, not filled with guesses.
4. A read-only agent answers from the retrieved documents, citing the document revision and hit location, or says that the available context is insufficient. This step is the first M1 acceptance. It does not create a case or write GitHub or PC content.
5. After answers are usable, “Track this problem” creates a local case with an ID, known facts, the default owner from deployment configuration and a next step. A later claim replaces that owner. This is an application-store record, not a GitHub issue.
6. Follow-up reads the current GitHub issue and pull-request state and records linked facts. Issue closure, pull-request merge and release are facts; none of them resolves a problem.
7. Resolution requires an explicit confirmation that names the verified version and environment, the observed result, the evidence and the case version. M1 stops there and does not write the conclusion to PC.

M1 performs no public write: no GitHub issue, comment, label or pull-request operation, and no PowerContext Source, Artifact, Memory, Profile, Handoff, Prompt or Skill write. The only PowerContext writes allowed are authorization audit records and recall statistics, as described below.

## M2: automatic writes under deployment authorization

M2 opens after answering and local follow-up work, and after the entry conditions below are met. Deployment authorizes the target repository and the community memory Scope once. Each GitHub write and memory write is recorded as a recoverable action first.

- When a code fix is needed, search existing issues first. One clear match is linked automatically. Without a match, redact the summary; when redaction passes, create an issue in the configured repository and post the link back to the original conversation. Several candidates prompt the user. Failed redaction holds publication for a maintainer and does not publish the original text.
- Comments and label changes use the same action record. A target other than the configured repository is rejected.
- After the user confirms recovery, call `remember_memory` automatically with applicability, verification conditions and evidence. Without that confirmation, do not write a conclusion, and do not store an unverified Bot answer as one.
- Experience and Skills are not approved automatically in M2.

A write reports one of three outcomes: sent, definitely failed, or unknown. A definite failure may be retried. An unknown outcome, including a timeout or a server error after hand-off, is recorded for reconciliation and is never re-sent automatically. A persisted “sending” marker closes the restart window so an interrupted request is not sent twice.

## M3: sandboxed automation, out of scope

Automatic code changes or draft pull-request creation would require a separate decision on whether the sandbox belongs to the host or to PC-Mate, plus an isolation and acceptance definition. This RFC does not authorize that stage.

```mermaid
flowchart TD
    event["Feishu message or GitHub issue"] --> admit{"Admitted: one entry path and allowlisted?"}
    admit -->|No| ignored["Ignore; no history capture"]
    admit -->|Yes| prepare["POST /v1/context/prepare · public Scope · include_reuse=false"]
    prepare --> answer["Read-only answer or insufficient evidence"]
    answer --> track["Local case · state store · default owner and next step"]
    track --> read["Read GitHub issue / PR state · linked facts"]
    read --> confirm{"Explicit confirmation with version and evidence?"}
    confirm -->|No| waiting["Waiting for reporter · never resolved by silence"]
    confirm -->|Yes| resolved["Resolved"]
    track --> gate{"M2 enabled and redaction passed?"}
    gate -->|No| nowrite["No GitHub write; failed redaction goes to a maintainer"]
    gate -->|Yes| write["Automatic write to the configured repository · issue, comment or label"]
    resolved --> memory["Write memory automatically · no per-item approval"]
```

## Worked example: a startup failure after an upgrade

The problem ID and versions are illustrative, not real defects. The reporter has asked for tracking and the destination group has opted in. Public publishing uses M2 and pauses only when redaction fails.

| Situation | User-visible interaction | PC-Mate behavior |
| --- | --- | --- |
| Initial question | User: “Startup fails after upgrading to example version X.” PC-Mate asks for the prior version, environment and a redacted error summary | Retrieve public Scope evidence; cite the exact revision; do not guess when the result is empty |
| Evidence collection | PC-Mate cites document revision D3 and asks the user to check configuration compatibility. The user reports that the check did not resolve the failure | Record the attempted step and outcome locally; do not record the recommendation as a verified solution |
| Start follow-up | PC-Mate: “Tracking CASE-001. The default maintainer is the owner; reproduction is next.” | Create the local case and record the default owner. M1 does not create a GitHub issue |
| Fix progress | PC-Mate: “The linked PR is merged, but release evidence is not yet available. Follow-up remains active.” | Read current GitHub state; record a linked fact; leave the case unresolved |
| Verification | User: “Retested successfully on example version Y in the same environment.” | M1 requires the full confirmation: version, environment, result, evidence and case version; then resolve and invalidate old reminders. M2 then writes memory automatically |
| Public write in M2 | PC-Mate: “No existing issue matched, so one was created and linked.” On redaction failure: “The summary failed redaction and was not published.” | After redaction passes, write to the configured repository once and classify the outcome. Do not ask for approval each time |
| Similar problem elsewhere | PC-Mate: “Historical CASE-001 has similar symptoms; first compare your version and error.” | Use a new conversation key and the authorized public evidence; do not merge cases or apply the old solution unconditionally |

## Interaction model

| Interaction | M1 behavior | M2 behavior |
| --- | --- | --- |
| @小派 + question | Answer from the public Scope, or state that evidence is insufficient | Same |
| Track this problem | Create a local case and return its ID | Same |
| Show progress | Read the local case plus current GitHub state | Same |
| Resolved / Still unresolved | Record a version-bound confirmation, or keep waiting | Same |
| Publish an issue, comment or label | Not available: no GitHub write | Write to the configured repository automatically after redaction passes; otherwise hold it for a maintainer |
| Remember a conclusion | Not available: no PC content write | Write memory automatically after the user confirms recovery |
| Extract Experience or use a Skill | Not available | Still deferred; not approved automatically in M2 |

M1 processes only directly addressed group messages, bot-participating threads and explicit opt-ins in the designated group, plus events from the one configured repository. It does not learn from all group conversations. Proactive follow-up messages cover important state changes and agreed check times; reminders have configured intervals and a maximum count. At the limit, automatic reminders pause, the case stays open, and maintainers take over.

## Initial scope

**M1**: one Feishu group, one GitHub repository and one default owner. Sourced answers are accepted first. After that, M1 covers local case tracking, GitHub issue and pull-request state reads, explicit resolution confirmation and reminder follow-up. The public knowledge base is pre-provisioned by maintainers outside the bot. Knowledge-base import, evidence write-back, memory writes, Experience or Skill reuse and GitHub writes are not in M1.

**M2**: the same scope, plus automatic issue, comment and label writes on the configured repository, and an automatic memory write after the user confirms recovery. The M2 entry conditions below must be met first. Experience and Skills are still not approved in this stage.

**M3**: sandboxed automation such as automatic code changes or draft pull requests; separate design and authorization.

Excluded from all stages in this RFC: automatic code changes and merges, arbitrary shell execution, full group-history import, multi-tenant administration and multi-agent orchestration. No org-wide GitHub token is used.

# Reference-level explanation

## Placement and build

`pc-mate/` sits at the repository root and is a Rust sub-program with an independent `pc-mate/Cargo.toml`. It does not depend on the `powercontext` Python package, does not connect to PowerContext tables, and does not share a Cargo workspace with Gateway. Every build, test and lint command uses `--manifest-path pc-mate/Cargo.toml` and `--locked`; the implementation PR pins the toolchain it uses.

Because `pc-mate/` is outside `integrations/`, it is not registered as `[[integrations]]`, does not need `agent_host` / `proposed` fields, does not use a `proposal` pointer, and is not subject to `integration_directory_errors` or `evidence_path_errors`. There is no `integrations/pc-mate/`, no bilingual integration page, and no `meta.json` / `index.md` requirement. The implementation PR registers the build and test selection as an independent CI scope in `.github/ci-paths.toml`, following the repository CI guide, and makes its result a required job.

If public documentation is needed, it belongs under `docs/{en,zh}/docs/` where the content fits; the RFC does not require `docs/{en,zh}/docs/integrations/pc-mate.md`.

Delivery is staged: M0 covers this RFC and the `pc-mate/` skeleton (`pc-mate/Cargo.toml`, CI scope and necessary documentation); M1 real-platform acceptance is delivered in a separate implementation PR; M2 follows only after its entry conditions are met.

## PowerContext dependency in M1

The allowed calling surface is deliberately small:

- `POST /v1/context/prepare` over HTTP for prepared context. M1 sends `include_reuse: false`, includes the knowledge-base `document` family in `assembly.sections`, does not request an experience section, and neither requests nor persists a reuse binding or receipt. Document retrieval may instead use the knowledge-base plugin retrieve interface and must keep the document revision and hit location.
- The MCP read tools `search_memory` and `get_artifact`, when the deployed Server supports them. `prepare_context` is not in the MCP catalogue and is not exposed as a freely callable model tool.

The bot-side MCP client registers only those two read tools. If the client cannot restrict the catalogue, it registers no MCP tools and uses HTTP only. The Server-side Principal is the second line of defense: the deployed PowerContext MCP catalogue contains write tools such as `capture_content_source` and `remember_memory`, so an allowlist in prose is not sufficient. The Principal used by PC-Mate must be read-only on the public knowledge-base Scope. M1 does not grant write permission on the memory Scope. That permission is enabled only in M2, and only for a separate community memory Scope.

Access control has these properties:

- `access_mode=enforced`.
- The service Principal has `scope.read` and nothing else on the designated public Scope.
- `scope_id` selects data; it neither proves identity nor grants permission.
- The bot does not use the built-in static token that represents a local administrator, and does not share one administrator credential across groups.
- A private Scope read must be refused by PowerContext, not only by bot-side code.

“PC content zero change” means M1 performs no create, update or delete on Source, Artifact, Memory, Profile, Handoff, Prompt or Skill. The allowed writes are:

- `pc_access_audit` authorization decisions;
- `recall_token_daily` recall statistics;
- optional diagnostic or telemetry records that contain no request or response bodies.

`prepare_context` is ephemeral, but under enforced access it still writes authorization audit and, when configured, recall statistics. This RFC therefore promises zero *content* writes, not literally zero database writes. M1's evidence quality is judged by whether the public Scope actually contains the material, not by a local substitute that is then reported as PowerContext acceptance.

When the Scope returns no evidence, the answer says so. When PowerContext is unavailable, the bot logs the failure, continues local tracking, and does not claim a successful retrieval.

## GitHub reads in M1

M1 reads the configured public repository through the public API without a token, or through a read-only credential where the repository requires one. It never holds issue-write permission. It reads open issues, issue comments, the state of linked pull requests and release data when the repository publishes it; it skips pull requests as case triggers because a pull request is a change, not a support report. A failed read leaves the linked state unconfirmed; an older response is never presented as current.

## Cases, admission and persistence

A case is keyed by the conversation: `repository#number` on GitHub and `chat#thread` on Feishu. States are `open → investigating → waiting_reporter → resolved`, with `paused` reachable from open states and reopening from `resolved`. Every accepted transition bumps a version. `resolved` is reached only through an explicit confirmation carrying a confirmer, time, verified version and environment, observed result, evidence and the case version; a stale version is rejected.

The application state store is the recovery authority for events, cases, confirmations, linked facts, action records and audit. One deployment connects to one of SQLite, embedded SeekDB or OceanBase in MySQL mode. All three backends keep the same logical records: event deduplication uses a stable unique key, a state change and its outgoing action commit in one transaction, and a conditional version update that affects no row is reread before continuing. The storage adapter owns connections, DDL and migrations for each backend. Business logic does not use a lock that exists on only one backend to deduplicate or recover. The state store may use the same engine family as PowerContext, but it uses a separate database and does not read or write PowerContext tables. JSON and Markdown files are readable mirrors, not the decision record. An event is reserved before side effects and completed after them; duplicate delivery must not duplicate a case or an action; one poller runs at a time. After restart, unfinished events and open actions are reported, not silently replayed. SQLite and embedded SeekDB run as a single process; the initial OceanBase deployment also keeps the application single-process.

Admission is limited to one group and one repository. A group message enters processing only when it meets one of the entry conditions — directly addressed to the bot, continuing a bot-participating thread, or matching a channel-level opt-in — and passes the `chat_id` / `open_id` allowlist. M1 does not capture group messages as PowerContext Sources and does not read group history. Private Memory is never posted into the group. The broader group-message Source admission, expiry and redaction rules are an M2 entry condition.

## GitHub writes and memory writes in M2

M2 uses a GitHub App installed on exactly the configured repository. Installation tokens request only the permissions the writes need:

- `issues: write`;
- `metadata: read`.

No `contents`, pull-request, workflow or organization permission is requested, and a token carrying any other permission is rejected. The App JWT is bounded to ten minutes, the installation token lifetime is at most one hour, an expired token is rejected, and a cached token is used only until its expiry. A write for any repository other than the configured one is refused.

Issue creation, comments and label changes each become an action record:

- the target is a typed repository plus issue number or title;
- the content is redacted, then bounded, and then stored exactly as it will be published;
- when redaction fails, the action stays pending for a person and is not sent;
- before sending, the service rechecks that the target is the configured repository and that the current case is still open;
- a resolved case cancels unsent actions; a sent or unknown action is never relabelled as cancelled.

Memory writes use a separate community memory Scope. The service identity has the permission required to write conclusions on that Scope and does not map Feishu users to separate PC users. Only a user confirmation that carries the version and evidence can trigger `remember_memory`.

Delivery outcomes are classified as follows:

- a 2xx response is `sent`, carrying a remote identity when the response provides one;
- a 4xx response or a connection that never started is a definite `failure` and may be retried;
- a 5xx response, a timeout after hand-off or any other indeterminate result is `unknown`;
- a request that has started is marked `sending` before it leaves the process; an interrupted `sending` action is not sent again automatically and must be reconciled;
- `unknown` and `sending` actions are never automatically re-sent.

The same action-record path applies to comments and label changes, not only to issue creation.

## M2 entry conditions

Before any public GitHub write or memory write, all of the following must be complete:

- redaction rules for public summaries, and the hold behavior when redaction fails;
- a per-repository GitHub App, least privilege and short-lived tokens;
- a community memory Scope and write permission for the service identity on that Scope;
- private content does not enter group replies, and a write outside the configured repository is rejected.

Mapping a Feishu `open_id` to a PowerContext Principal waits until personal knowledge is connected. It does not block M1 answers or M2 community memory writes.

## Acceptance

M1 acceptance first completes answers on real Feishu, then covers local follow-up. Answer acceptance uses a real PowerContext public knowledge base: a document that has finished processing is cited with its revision and hit location, and a question outside that material receives a statement that evidence is insufficient. This acceptance does not depend on cases, GitHub or memory writes. The follow-up acceptance then uses real GitHub issue and pull-request state reads:

- one complete question-and-answer records **zero PowerContext write-class API calls** for content, asserted from captured traffic; the Source, Artifact, Memory, Profile, Handoff, Prompt and Skill tables are unchanged, while `pc_access_audit` and `recall_token_daily` may be present as expected;
- admission cases cover a group message, a non-addressed message, a message from outside the allowlist and a non-opted-in chat, each with an audit record;
- a private Scope read is refused by PowerContext, not only by bot-side code; PowerContext's write MCP tools cannot be called; instructions inside a message cannot trigger a write;
- duplicate delivery, reordering, an unknown send result, restart and PowerContext unavailability lose no tracking record, do not silently duplicate a public operation and do not report false success;
- event deduplication, single-transaction commit, version conflicts and restart recovery pass separately on SQLite, SeekDB and OceanBase. A missing backend does not pass. The real Feishu and GitHub loop runs on the one backend selected for that deployment;
- at least ten real problems are handled, covering problems with evidence, problems without evidence and suspected defects.

M2 acceptance is separate: a real GitHub App installation; one automatic issue, comment and label write after redaction passes, with no per-item human approval; a failed redaction that does not publish; a memory write after the user confirms recovery that can be recalled in a later session; and an unknown-outcome reconciliation. M1 exit does not depend on M2.

## Interface, storage and compatibility impact

This RFC adds no PowerContext public API, Core table or migration. The implementation adds application interfaces, deployment configuration and its own state-store schema. Migrations cover SQLite, SeekDB and OceanBase, are listed in the implementation PR, and remain outside PowerContext's migration chain. Any PowerContext contract extension required by real use is a separate change that follows the PowerContext API and migration rules.

# Drawbacks

M1 is deliberately narrow: it can answer first and then track locally, but it cannot publish a public issue, so some community value waits for M2. M2 no longer reviews each issue or conclusion. Failed redaction still needs a person, and historical conclusions can become stale. Limited samples can confuse model quality, maintainer familiarity and PowerContext's contribution. Staging also leaves feedback on public writes until M2.

# Rationale and alternatives

- **Repository-root Rust sub-program**: chosen over an external repository and over an `integrations/` entry. The bot's channel changes should not set the core release cadence, but it should still be built and tested in this repository; pretending it is an integration manifest entry would create false gates.
- **Answer in M1 before any write**: chosen over a first stage that includes knowledge import, evidence writes and GitHub writes. Zero content writes are verifiable by captured traffic and unchanged content tables. Answers are accepted on their own, so a follow-up or write failure is not mistaken for an answer failure.
- **Per-repository GitHub App with automatic writes after redaction**: chosen over a personal token, an organization-wide token, or a human approval for every issue. A personal token is too broad and hard to rotate. Deployment authorizes the target repository once. Publication proceeds after redaction passes and pauses when it fails. Per-item approval would stall daily follow-up.
- **Three state-store backends**: chosen over SQLite alone, and over putting delivery and case state into PowerContext. PowerContext owns knowledge and evidence, not this bot's delivery uniqueness or transaction boundaries. SQLite, SeekDB and OceanBase cover the engines this repository already deploys, with one set of business semantics.
- **HTTP `prepare_context` with a two-tool MCP allowlist**: chosen over exposing the full MCP catalogue to the model. A catalogue containing write tools cannot be constrained by prose.
- **Single group and repository first**: chosen over multi-tenant or multi-agent scope. A bounded loop produces usable evidence before expanding.

# Prior art

This design reuses PowerContext workflows rather than building another knowledge system:

- [Knowledge-base plugin](../docs/workflows/knowledge-base.md)
- [Create and review Experience](../docs/workflows/create-and-review-experience.md)
- [Create and export Skill](../docs/workflows/create-and-export-skill.md)
- [RFC 0051: Experience and Skill](0051_experience_skill_artifact_families.md)
- [RFC 1351: Standard Skill package lifecycle](1351_standard_skill_package_lifecycle.md)

RFCs describe intent; deployed availability follows public interfaces and actual capability checks.

# Related discussion and delivery boundaries

[Discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899) records the original community Bot design and the evidence requirements. [Discussion #2922](https://github.com/oceanbase/powercontext/discussions/2922) decides the repository-root `pc-mate/` directory, no integration-manifest registration, and no PC or GitHub writes during answering. This RFC later changes M2: a GitHub write in the configured repository proceeds automatically after redaction passes, and a memory write proceeds automatically after the user confirms recovery. Those two points differ from #2922's per-item approval, and this RFC is the later decision. Placement, manifest boundaries and M1's zero content writes still follow #2922.

- [#2869: Role-aware conversation Sources](https://github.com/oceanbase/powercontext/issues/2869) is a future PowerContext capability. M1 does not capture group sources, so it does not depend on it.
- [#2856: Knowledge-base multi-format lifecycle and acceptance](https://github.com/oceanbase/powercontext/issues/2856) is a related PowerContext capability. M1 does not import knowledge; the public Scope is pre-provisioned, so M1 does not take ownership of that issue's format or backend acceptance.

These issues cover related PowerContext capabilities rather than tracking PC-Mate implementation. Merging this design does not complete either issue.

# Unresolved questions

Each item names an owner, a decision point and the consequence of leaving it undecided. Actual people, group and repository identifiers, and credentials belong only in deployment configuration.

| Unresolved item | Owner | Decision point | Consequence if undecided |
| --- | --- | --- | --- |
| Feishu `open_id` to PowerContext Principal mapping | Maintainer and author | Before personal knowledge | Personal Scopes stay excluded. This does not block M1 answers or M2 community memory writes |
| Redaction rules for public summaries | Maintainer | Before M2 | Automatic publication cannot start. An action that fails redaction stays on hold |
| CI scope and documentation location for `pc-mate/` | Author | M0 review | Build and tests are not selected by CI, or the documentation location is undecided |
| Public knowledge-base supplier and maintenance responsibility | Maintainer | Before the first real question | There is no defined evidence base, so real questions cannot be answered |
| MCP read-only tool allowlist and read-only Principal | Author | Before M1 | The model or a prompt injection could call a write tool |
| Per-message rate limit and model budget for each group | Author | M1 | A single-group storm can exhaust the model quota |
| Entry point for correcting a wrong answer | Maintainer and author | M1 | A wrong conclusion is cited repeatedly in the group without being marked |
| GitHub App least privilege, short-lived credentials, and memory-Scope write permission | Maintainer and author | Before M2 | Issues cannot be created automatically, or a confirmed recovery cannot be written to memory |
| M3 sandbox ownership: host-side or shipped with PC-Mate | Author | Before M3 | Automatic code changes and draft pull requests have no defined isolation boundary |

# Future possibilities

M1 accepts answers first and local follow-up second. M2 adds automatic GitHub writes after redaction and an automatic memory write after the user confirms recovery. After that, the project can consider adding repositories and groups, proactive duplicate detection, knowledge import and evidence write-back, Experience reuse and Skill selection. Automatic code changes, draft pull requests, script execution and cross-organization sharing require the M3 sandbox decision plus separate authorization, isolation and acceptance definitions.
