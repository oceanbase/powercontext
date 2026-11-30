---
title: "RFC 2919: PC-Mate community collaboration bot"
description: "A repository-root Rust sub-program that answers from a public PowerContext Scope, follows community cases locally, and writes to GitHub only after maintainer approval."
---

- Proposal Name: `pc-mate`
- Start Date: 2026-11-30
- RFC PR: [oceanbase/powercontext#2919](https://github.com/oceanbase/powercontext/pull/2919)

# Summary

PC-Mate, with the Chinese name “小派” (Xiaopai), is a community collaboration bot built on PowerContext. It lives at the repository root as `pc-mate/`, with its own `pc-mate/Cargo.toml`, and is built and tested as an independent Rust sub-program. It is not an `integrations/` entry and is not declared in a manifest. It does not import `powercontext.*`, does not read PowerContext tables, and owns its channels, case state, approvals, audit records and local SQLite store.

M1 is deliberately content-neutral: it makes no public write and no PowerContext content write. It answers from one public read-only Scope through `POST /v1/context/prepare`, reads GitHub issue and pull-request state without write permission, and keeps follow-up state locally. M2 adds GitHub writes only through a per-repository GitHub App with least privilege and short-lived tokens, after a configured maintainer approves the exact content or label set at the current case version.

The workflows below are intended behavior, not claims of implementation.

# Motivation

Community problems often span days, group conversations and GitHub: someone reports symptoms, someone offers a workaround, and a fix eventually lands in a pull request without reaching the original reporter. When a similar problem recurs, maintainers search and explain it again.

PC-Mate addresses two needs:

- **Community collaboration**: preserve the problem context, ownership and next step, and follow the problem to an explicit outcome.
- **PowerContext dogfooding**: verify through real use whether public knowledge can be retrieved with correct citations, and where the service or its knowledge supply falls short.

M1 is intentionally narrower than the eventual product. Before any public write or content write is allowed, the project needs evidence that read-only answering, admission and local follow-up work against real Feishu, GitHub and PowerContext. M2 then adds approval-gated GitHub writes on top of that base. Success is measured by repeat-problem handling time, maintainer interventions, missed follow-ups and incorrect reuse, not by message or memory counts.

# Guide-level explanation

## M1: answer and follow locally, no public or content writes

1. A designated Feishu group or the one configured GitHub repository produces an event.
2. Admission decides whether the message enters processing. A group message is processed only when it meets one of the entry conditions — it addresses the bot, continues a bot-participating thread, or matches a channel-level opt-in — and the `chat_id` / `open_id` is allowlisted. Everything else is ignored. M1 does not capture group history as a Source.
3. PC-Mate calls `POST /v1/context/prepare` against the public Scope with `include_reuse: false`. An empty result is reported as insufficient evidence, not filled with guesses.
4. A read-only agent answers from the retrieved public Scope with exact PC citations, or says that the available context is insufficient.
5. “Track this problem” creates a local case with an ID, known facts, an owner and a next step. This is a local SQLite record, not a GitHub issue.
6. Follow-up reads the current GitHub issue and pull-request state and records linked facts. Issue closure, pull-request merge and release are facts; none of them resolves a problem.
7. Resolution requires an explicit confirmation that names the verified version and environment, the observed result, the evidence and the case version.

M1 performs no public write: no GitHub issue, comment, label or pull-request operation, and no PowerContext Source, Artifact, Memory, Profile, Handoff, Prompt or Skill write. The only PowerContext writes allowed are authorization audit records and recall statistics, as described below.

## M2: GitHub writes behind approval

When every M2 entry condition is met, GitHub writes become available. Each write is stored as a pending action whose approval binds the repository, the exact content or label set, and the case version. Approval is accepted only from a configured maintainer. The approval request is sent only to the private approval chat, and public proposal text never carries an approval token. Changed content, a stale case version or a different target invalidates the approval.

A write reports one of three outcomes: sent, definitely failed, or unknown. A definite failure may be retried. An unknown outcome, including a timeout or a server error after hand-off, is recorded for reconciliation and is never re-sent automatically. A persisted “sending” marker closes the restart window so an interrupted request is not approved into a duplicate.

## M3: sandboxed automation, out of scope

Automatic issue filing or draft pull-request creation would require a separate decision on whether the sandbox belongs to the host or to PC-Mate, plus an isolation and acceptance definition. This RFC does not authorize that stage.

```mermaid
flowchart TD
    event["Feishu message or GitHub issue"] --> admit{"Admitted: one entry path and allowlisted?"}
    admit -->|No| ignored["Ignore; no history capture"]
    admit -->|Yes| prepare["POST /v1/context/prepare · public Scope · include_reuse=false"]
    prepare --> answer["Read-only answer or insufficient evidence"]
    answer --> track["Local case · SQLite · owner and next step"]
    track --> read["Read GitHub issue / PR state · linked facts"]
    read --> confirm{"Explicit confirmation with version and evidence?"}
    confirm -->|No| waiting["Waiting for reporter · never resolved by silence"]
    confirm -->|Yes| resolved["Resolved · unsent actions retired"]
    track --> gate{"M2 enabled and maintainer approved current content at current version?"}
    gate -->|No| nowrite["No GitHub write"]
    gate -->|Yes| write["GitHub App write · issue, comment or label change"]
```

## Worked example: a startup failure after an upgrade

The problem ID and versions are illustrative, not real defects. The reporter has asked for tracking and the destination group has opted in. Public publishing still requires the M2 path.

| Situation | User-visible interaction | PC-Mate behavior |
| --- | --- | --- |
| Initial question | User: “Startup fails after upgrading to example version X.” PC-Mate asks for the prior version, environment and a redacted error summary | Retrieve public Scope evidence; cite the exact revision; do not guess when the result is empty |
| Evidence collection | PC-Mate cites document revision D3 and asks the user to check configuration compatibility. The user reports that the check did not resolve the failure | Record the attempted step and outcome locally; do not record the recommendation as a verified solution |
| Start follow-up | PC-Mate: “Tracking CASE-001. A maintainer has claimed it; reproduction is next.” | Create the local case and update the owner and next step. M1 does not create a GitHub issue |
| Fix progress | PC-Mate: “The linked PR is merged, but release evidence is not yet available. Follow-up remains active.” | Read current GitHub state; record a linked fact; leave the case unresolved |
| Verification | User: “Retested successfully on example version Y in the same environment.” | Require the full confirmation: version, environment, result, evidence and case version; then resolve and invalidate old reminders |
| Public write in M2 | Maintainer reviews a proposed issue body in the private chat and replies with the approval command | Recheck the approver, the content hash, the repository and the case version; send once; classify the outcome |
| Similar problem elsewhere | PC-Mate: “Historical CASE-001 has similar symptoms; first compare your version and error.” | Use a new conversation key and the authorized public evidence; do not merge cases or apply the old solution unconditionally |

## Interaction model

| Interaction | M1 behavior | M2 behavior |
| --- | --- | --- |
| @小派 + question | Answer from the public Scope, or state that evidence is insufficient | Same |
| Track this problem | Create a local case and return its ID | Same |
| Show progress | Read the local case plus current GitHub state | Same |
| Resolved / Still unresolved | Record a version-bound confirmation, or keep waiting | Same |
| Publish an issue, comment or label | Not available: no GitHub write | Queue a pending action and request maintainer approval |
| Remember a conclusion | Not available: no PC content write | Still deferred until its own capability and approval path is defined |
| Extract Experience or use a Skill | Not available | Deferred behind the M2 entry conditions |

M1 processes only directly addressed group messages, bot-participating threads and explicit opt-ins in the designated group, plus events from the one configured repository. It does not learn from all group conversations. Proactive follow-up messages cover important state changes and agreed check times; reminders have configured intervals and a maximum count. At the limit, automatic reminders pause, the case stays open, and maintainers take over.

## Initial scope

**M1**: one Feishu group, one GitHub repository and one maintainer set. It covers admission, read-only answers, local case tracking, GitHub issue and pull-request state reads, explicit resolution confirmation and reminder follow-up. The public Scope is pre-provisioned by maintainers outside the bot; knowledge-base import, evidence write-back, memory writes and Experience or Skill reuse are not in M1.

**M2**: the same scope plus approval-gated GitHub issue, comment and label writes through a per-repository GitHub App. The M2 entry conditions below must be met first.

**M3**: sandboxed automation such as automatic issue filing or draft pull requests; separate design and authorization.

Excluded from all stages in this RFC: automatic code changes and merges, arbitrary shell execution, full group-history import, multi-tenant administration and multi-agent orchestration. No org-wide GitHub token is used.

# Reference-level explanation

## Placement and build

`pc-mate/` sits at the repository root and is a Rust sub-program with an independent `pc-mate/Cargo.toml`. It does not depend on the `powercontext` Python package, does not connect to PowerContext tables, and does not share a Cargo workspace with Gateway. Every build, test and lint command uses `--manifest-path pc-mate/Cargo.toml` and `--locked`; the implementation PR pins the toolchain it uses.

Because `pc-mate/` is outside `integrations/`, it is not registered as `[[integrations]]`, does not need `agent_host` / `proposed` fields, does not use a `proposal` pointer, and is not subject to `integration_directory_errors` or `evidence_path_errors`. There is no `integrations/pc-mate/`, no bilingual integration page, and no `meta.json` / `index.md` requirement. The implementation PR registers the build and test selection as an independent CI scope in `.github/ci-paths.toml`, following the repository CI guide, and makes its result a required job.

If public documentation is needed, it belongs under `docs/{en,zh}/docs/` where the content fits; the RFC does not require `docs/{en,zh}/docs/integrations/pc-mate.md`.

Delivery is staged: M0 covers this RFC and the `pc-mate/` skeleton (`pc-mate/Cargo.toml`, CI scope and necessary documentation); M1 real-platform acceptance is delivered in a separate implementation PR; M2 follows only after its entry conditions are met.

## PowerContext dependency in M1

The allowed calling surface is deliberately small:

- `POST /v1/context/prepare` over HTTP for prepared context. M1 sends `include_reuse: false` and neither requests nor persists a reuse binding or receipt.
- The MCP read tools `search_memory` and `get_artifact`, when the deployed Server supports them. `prepare_context` is not in the MCP catalogue and is not exposed as a freely callable model tool.

The bot-side MCP client registers only those two read tools. If the client cannot restrict the catalogue, it registers no MCP tools and uses HTTP only. The Server-side Principal is the second line of defense: the deployed PowerContext MCP catalogue contains write tools such as `capture_content_source` and `remember_memory`, so an allowlist in prose is not sufficient. The Principal used by PC-Mate must be read-only on the public Scope.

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

The local SQLite store is the recovery authority for events, cases, confirmations, linked facts, approvals and audit. JSON and Markdown files are readable mirrors, not the decision record. An event is reserved before side effects and completed after them; duplicate delivery must not duplicate a case or an action; a case update and its pending action commit in one transaction; one poller runs at a time. After restart, unfinished events and open actions are reported, not silently replayed.

Admission is limited to one group and one repository. A group message enters processing only when it meets one of the entry conditions — directly addressed to the bot, continuing a bot-participating thread, or matching a channel-level opt-in — and passes the `chat_id` / `open_id` allowlist. M1 does not capture group messages as PowerContext Sources and does not read group history. Private Memory is never posted into the group. The broader group-message Source admission, expiry and redaction rules are an M2 entry condition.

## GitHub writes in M2

M2 uses a GitHub App installed on exactly the configured repository. Installation tokens request only the permissions the writes need:

- `issues: write`;
- `metadata: read`.

No `contents`, pull-request, workflow or organization permission is requested, and a token carrying any other permission is rejected. The App JWT is bounded to ten minutes, the installation token lifetime is at most one hour, an expired token is rejected, and a cached token is used only until its expiry. A write for any repository other than the configured one is refused.

Issue creation, comments and label changes each become a `PendingAction`:

- the target is a typed repository plus issue number or title;
- the content is bounded and then stored exactly as it will be published;
- a content hash and the case version are part of the approval binding;
- approval records the approver, the approved hash and the approved version;
- before sending, the service rechecks the approved hash and version against the stored action and the current case;
- a resolved case cancels unsent actions; a sent or unknown action is never relabelled as cancelled.

Only a configured maintainer may approve, and only a human actor. The approval command is an exact line such as `确认写入 <action-id> <token>`. The approval request goes only to `feishu.approvalChat`; it is not posted to a public group, and the public proposal text contains neither the token nor the approval command. If the text exceeds the approval-message bound, it is truncated before it is stored, so the hash binds what the reviewer could actually read.

Delivery outcomes are classified as follows:

- a 2xx response is `sent`, carrying a remote identity when the response provides one;
- a 4xx response or a connection that never started is a definite `failure` and may be retried;
- a 5xx response, a timeout after hand-off or any other indeterminate result is `unknown`;
- a request that has started is marked `sending` before it leaves the process; an interrupted `sending` action cannot be approved again and must be reconciled by a maintainer;
- `unknown` and `sending` actions are never automatically re-sent.

The same pending-action path applies to comments and label changes, not only to issue creation. This prevents a workflow reply or an automatic label from becoming an unreviewed public write.

## M2 entry conditions

Before entering any PowerContext content write or GitHub public write, all of the following must be complete:

- a Feishu `open_id` to PowerContext Principal mapping, with an owner, a decision date and a stated consequence of leaving it undecided;
- group-message Source admission, expiry and redaction rules;
- a per-repository GitHub App, least privilege, short-lived tokens, and approvals bound to content and version;
- private Memory never enters a group, public operations require explicit authorization, and nothing is merged automatically.

## Acceptance

M1 acceptance runs against real Feishu send and receive, real GitHub issue and pull-request state reads, and a real PowerContext public Scope, completing the chain of answer, local follow-up and maintainer handling:

- one complete question-and-answer records **zero PowerContext write-class API calls** for content, asserted from captured traffic; the Source, Artifact, Memory, Profile, Handoff, Prompt and Skill tables are unchanged, while `pc_access_audit` and `recall_token_daily` may be present as expected;
- admission cases cover a group message, a non-addressed message, a message from outside the allowlist and a non-opted-in chat, each with an audit record;
- a private Scope read is refused by PowerContext, not only by bot-side code; PowerContext's write MCP tools cannot be called; instructions inside a message cannot trigger a write;
- duplicate delivery, reordering, an unknown send result, restart and PowerContext unavailability lose no tracking record, do not silently duplicate a public operation and do not report false success;
- at least ten real problems are handled, covering problems with evidence, problems without evidence and suspected defects.

M2 acceptance is separate: a real GitHub App installation, a real maintainer approval, one issue, comment and label write, and an unknown-outcome reconciliation. M1 exit does not depend on M2.

## Interface, storage and compatibility impact

This RFC adds no PowerContext public API, Core table or migration. The implementation adds application interfaces, deployment configuration and its own SQLite schema; those are listed in the implementation PR and remain outside PowerContext's migration chain. Any PowerContext contract extension required by real use is a separate change that follows the PowerContext API and migration rules.

# Drawbacks

M1 is deliberately narrow: it can answer and track, but cannot publish a public issue, so some community value waits for M2. M2 adds a human approval step and a private chat dependency. Historical conclusions can become stale, and limited samples can confuse model quality, maintainer familiarity and PowerContext's contribution. Two stages also delay feedback on public-write workflows compared with a write-first design.

# Rationale and alternatives

- **Repository-root Rust sub-program**: chosen over an external repository and over an `integrations/` entry. The bot's channel changes should not set the core release cadence, but it should still be built and tested in this repository; pretending it is an integration manifest entry would create false gates.
- **Read-only M1 before any write**: chosen over a first stage that includes knowledge import, evidence writes and GitHub writes. Zero content writes are verifiable by captured traffic and unchanged content tables; a write-first stage would blur whether answering, retrieval or writing failed.
- **Per-repository GitHub App with approval**: chosen over a personal token or an organization-wide token. A personal token is too broad and hard to rotate; approval bound to content and version is what makes an autonomous agent safe enough for a public system of record.
- **Local SQLite store**: chosen over putting delivery, approval and case state into PowerContext. PowerContext owns knowledge and evidence, not this bot's delivery uniqueness, approval binding or transaction boundaries.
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

[Discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899) records the original community Bot design and the evidence requirements. [Discussion #2922](https://github.com/oceanbase/powercontext/discussions/2922) is the decision record this RFC follows: repository-root `pc-mate/`, M1 content-neutral and read-only, M2 approval-gated GitHub writes, and no integration-manifest registration. Where this RFC and #2922 differ in wording, #2922 is the decision record and this RFC must be corrected.

- [#2869: Role-aware conversation Sources](https://github.com/oceanbase/powercontext/issues/2869) is a future PowerContext capability. M1 does not capture group sources, so it does not depend on it.
- [#2856: Knowledge-base multi-format lifecycle and acceptance](https://github.com/oceanbase/powercontext/issues/2856) is a related PowerContext capability. M1 does not import knowledge; the public Scope is pre-provisioned, so M1 does not take ownership of that issue's format or backend acceptance.

These issues cover related PowerContext capabilities rather than tracking PC-Mate implementation. Merging this design does not complete either issue.

# Unresolved questions

Each item names an owner, a decision point and the consequence of leaving it undecided. Actual people, group and repository identifiers, and credentials belong only in deployment configuration.

| Unresolved item | Owner | Decision point | Consequence if undecided |
| --- | --- | --- | --- |
| Feishu `open_id` to PowerContext Principal mapping | Maintainer and author | Before M2 | Cannot enter group-message capture, private knowledge or any PowerContext content-write stage |
| Whether group messages become Sources, and their expiry and redaction rules | Maintainer | Before M2 | Later write-back has no expiry or redaction rules, so capture cannot start |
| CI scope and documentation location for `pc-mate/` | Author | M0 review | Build and tests are not selected by CI, or the documentation location is undecided |
| Public Scope supplier and maintenance responsibility | Maintainer | Before M1 | M1 has no defined evidence base and cannot answer real questions |
| MCP read-only tool allowlist and read-only Principal | Author | Before M1 | The model or a prompt injection could call a write tool |
| Per-message rate limit and model budget for each group | Author | M1 | A single-group storm can exhaust the model quota |
| Entry point for correcting a wrong answer | Maintainer and author | M1 | A wrong conclusion is cited repeatedly in the group without being marked |
| GitHub App least privilege and short-lived credential design | Maintainer and author | Before M2 | Issue creation, comments and status updates cannot be made safely |
| M3 sandbox ownership: host-side or shipped with PC-Mate | Author | Before M3 | Automatic issue filing and draft pull requests have no defined isolation boundary |

# Future possibilities

After M1 acceptance, M2 adds the approval-gated GitHub write path. After M2, the project can consider adding repositories and groups, proactive duplicate detection, knowledge import and evidence write-back, Experience reuse and Skill selection. Automatic code changes, draft pull requests, script execution and cross-organization sharing require the M3 sandbox decision plus separate authorization, isolation and acceptance definitions.
