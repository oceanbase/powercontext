---
title: Review Candidates
description: Inspect, revise, approve, or reject pending Experience and Skill Candidates.
---

# Review Candidates

Use the Review Inbox to decide whether a generated or submitted Experience or managed Skill should become an Artifact
Revision. Approval writes an immutable Revision. Rejection closes the Candidate without writing an Artifact.

## Unified API and upgrade

Candidate management uses six POST endpoints: `/v1/candidates/list`, `get`, `history`, `revise`, `approve`, and `reject`.
`candidate_kind=artifact|tag` distinguishes content proposals from tag changes; family still identifies the owning Artifact.
List supports kind filtering and includes both kinds when omitted. Artifact approval returns a real `result_artifact`;
Tag approval returns its target, committed tags, and ETag without creating a content revision. Tag review checks candidate
version, content baseline, ETag, and permission. The Experience/Skill examples below concern artifact candidates.

The old `/v1/artifact-candidates/*` routes are removed without aliases or redirects. Upgrade Clients and integrations together.
Stop old Servers/Workers and back up the database before starting the new release. First initialization automatically renames
the existing Candidate tables to `pc_candidate_heads` and `pc_candidate_versions`, backfills kind, and preserves historical data
and references before readiness. Failed migration blocks startup with an actionable error; retries resume without clearing data.
Mixed old/new binaries are unsupported. Downgrade requires restoring the pre-upgrade backup.

## Before you begin

Start the Server and confirm that it is ready:

```bash
powercontext ready
```

Set `POWERCONTEXT_SCOPE_ID` to the existing Scope ID that contains the Candidate. This guide starts after an
Experience or Skill operation has created a pending Candidate.

## Review authority

Review is a state transition: pending content becomes an immutable Artifact Revision only after an explicit approval.
It does not by itself prove that a person reviewed the content or that the reviewer differs from the proposer.

| Server access mode | Who can approve |
| --- | --- |
| `disabled` (default) | Any caller that can reach the review operation; no reviewer identity is enforced |
| `enforced` | An authenticated Principal with `scope.review`, subject to the Candidate's evidence and target permissions |

HTTP, the Python Client, CLI, and MCP use the same Server authorization. A Principal with submission and review
permissions can approve its own Candidate. The built-in static bearer token represents one shared administrator
identity; sharing that token does not separate an Agent from a reviewer.

MCP exposes `approve_candidate`, `reject_candidate`, and `revise_candidate`. Their tool annotations describe side
effects so a host can apply its confirmation policy. Annotations do not force a prompt or prove human confirmation.
Approval also does not install, publish, or authorize execution of a Skill.

## Separate Agent submission from review

For a workflow where an Agent submits new Experience or Skill Candidates and a person decides whether to approve:

1. Enable `POWERCONTEXT_SERVER_ACCESS_MODE=enforced` and configure an Authentication Provider that establishes distinct
   identities. See [Scopes and access](scopes-and-access.md#enable-access-control). A shared static token is insufficient.
2. Have an administrator grant the Agent `scope.contributor` and the reviewer `scope.reviewer` on the exact Scope.
   Do not give the Agent review or role-management authority, including through groups or additional credentials.
3. Keep the reviewer's credentials outside the Agent's tools and process environment. Use an authenticated Client or
   integration for review. Use a separate reviewer account and a dedicated `review` PAT for a review tool.
4. Submit a Candidate as the Agent, then read it as each identity. The Agent must receive a denial when attempting
   approval through HTTP or MCP; the reviewer can approve the exact pending version.
5. If changes are needed, reject with a reason and submit a corrected new Candidate. Rejection is terminal. Revising
   an existing Candidate requires both `scope.review` and the original proposer identity, so neither of these separate
   roles can use `revise` in this setup. Do not grant review authority to the Agent just to edit a proposal.

With the built-in writable Access Provider, an administrator can send these requests to
`POST /v1/access/bindings/create`. Replace the IDs with identities established by the Authentication Provider and the
existing Scope ID; request bodies assign roles and do not authenticate the named subjects.

```json
{
  "subject": {"type": "service", "id": "coding-agent"},
  "resource": {"type": "scope", "scope_id": "scope-project"},
  "role": "scope.contributor",
  "idempotency_key": "project-agent-contributor"
}
```

```json
{
  "subject": {"type": "user", "id": "reviewer"},
  "resource": {"type": "scope", "scope_id": "scope-project"},
  "role": "scope.reviewer",
  "idempotency_key": "project-human-reviewer"
}
```

These assignments cover new Artifact identities. A proposal that revises an existing Artifact also requires the
applicable target permissions; the two Scope roles alone do not authorize every replacement. This workflow separates
authority through role assignments, without a Server rule prohibiting all self-approval. If one identity later receives
both permissions, it can submit and approve its own Candidate.

## Start a Dream from existing evidence

Dreaming turns selected Atomic Memory or Experience revisions into one proposal for review. It runs in the background;
it can also finish with `no_change` or `needs_evidence` without creating a Candidate. Confirm that the Server reports
`artifact_dreaming: true` in `powercontext capabilities`. The built-in model adapter currently supports OpenAI-compatible
and Anthropic generation configurations; SDK retries are disabled so the durable run controls the call budget.

Save an exact Atomic Memory reference returned by the Memory API in `dream.json`:

```json
{
  "operation": "refine_experience",
  "artifacts": [{"family": "atomic-memory", "artifact_id": "ARTIFACT_ID", "revision": 3}],
  "idempotency_key": "review-write-retry-evidence"
}
```

Replace all identifiers with references from the same Scope, then submit and inspect the returned run ID:

```bash
powercontext dream run --scope-id "$POWERCONTEXT_SCOPE_ID" --request-file dream.json
powercontext dream show --scope-id "$POWERCONTEXT_SCOPE_ID" RUN_ID
powercontext dream list --scope-id "$POWERCONTEXT_SCOPE_ID" --status succeeded
```

The HTTP resource is `/v1/scopes/{scope_id}/dream`: POST accepts a run, GET lists runs, and
GET `/v1/scopes/{scope_id}/dream/{run_id}` reads one. POST returns 202 for active work and 200 when replaying a finished
request. Reusing a key with the same normalized selection returns the same run; changing its selection returns 409.
Use the Candidate ID in a `proposed` result with the review commands below. A run does not approve or install its result.

To produce a Skill, set `operation` to `derive_skill` and place approved Experience references in `artifacts`.
Atomic Memory references can support revision operations; `derive_skill` requires approved Experience references. To propose a replacement Experience, include its
current exact reference in both `artifacts` and `target`.

A selection contains 1–20 Atomic Memory and Experience references after deduplication, with at most 32 references
including supplementary `sources`. Source objects use `source_type` and `source_id`. Default limits are 32 projected
items, 64 KiB of model input, two model calls, 4,096 output tokens per call, and 120 seconds from first execution.
Each Scope admits at most 32 queued or running requests by default. Restarted workers resume persisted requests under
a lease; they keep the same evidence snapshot and execution deadline.

Use the Candidate commands below or `POST /v1/candidates/get` to read the current version and its
`artifact_refs`, then inspect their bodies through exact Source/Artifact revision reads.
The Dream run's `input_manifest` retains generation-time root Source groups and independence annotations. Repeated
citations to one root do not count as independent observations; unknown independence remains unknown. Review revalidates
evidence against the current Candidate version and reviewer permissions; an unavailable reference blocks approval.
Approved Experience revisions preserve the Candidate's references in their lineage.

Dashboard is an opt-in personal content viewer sharing the Server access mode; enforced access uses a static Bearer token.
It displays approved Experiences and
Skills, with exact references linking to the cited Atomic Memory revisions. Dream creation, Run inspection, and Candidate review
use the CLI, Client, or HTTP API. See [Install and run](../get-started/install-and-run.md) to enable personal access.

Dream uses `pc_dream_runs` and the unified `pc_candidate_heads` / `pc_candidate_versions` tables. Existing databases require coordinated maintenance through the shared migration framework, after the Atomic Memory conversion. Ordinary startup only checks readiness; it does not rename Candidate tables or restore legacy citation columns.

## 1. List pending Candidates

```bash
powercontext candidate list --scope-id "$POWERCONTEXT_SCOPE_ID"
```

The default Review Inbox contains only `pending` Candidate heads. Filter it by family when needed:

```bash
powercontext candidate list --scope-id "$POWERCONTEXT_SCOPE_ID" --family experience
powercontext candidate list --scope-id "$POWERCONTEXT_SCOPE_ID" --family skill
```

The response contains each `candidate_id` and current `version`. If it returns `next_cursor`, pass that value through
`--cursor` to read the next page. `--limit` accepts values from 1 to 100 and defaults to 50.

## 2. Inspect one Candidate

```bash
powercontext candidate show --scope-id "$POWERCONTEXT_SCOPE_ID" CANDIDATE_ID
```

Before deciding, inspect:

- `proposal`, including every Experience field or the complete Skill instructions and validation checks;
- `source_refs` and `artifact_refs`, and the evidence identified by those exact references;
- `target`, when the proposal would replace an existing Artifact Revision;
- `reason`, `family`, `status`, and the current `version`.

Do not approve a claim that its evidence does not support. Review Skill instructions as content that may later be
exported, and reject any proposal that contains secrets or unsafe instructions. Approval itself does not install or
execute a Skill.

## 3. Approve, reject, or revise

Use the `version` you inspected as `--expected-version`.

### Approve the exact version

```bash
powercontext candidate approve \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --expected-version 1 \
  CANDIDATE_ID
```

The response has `status: approved` and an exact `result_artifact`. Approval commits the proposal and marks the
Candidate approved in one transaction. The Candidate is then terminal.

### Reject the exact version

```bash
powercontext candidate reject \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --expected-version 1 \
  --reason "The evidence does not support the proposed lesson." \
  CANDIDATE_ID
```

The response has `status: rejected`, preserves the reason in `decision_reason`, and has no `result_artifact`.
Rejection is terminal.

### Revise an Experience Candidate

A revision is a complete replacement proposal, not a patch. Include the evidence that should belong to the new
version:

```bash
powercontext candidate revise experience \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --expected-version 1 \
  --situation "Only one storage backend was tested." \
  --action "Run the same acceptance scenario on both backends." \
  --outcome "Both backends passed." \
  --lesson "Keep acceptance behavior backend-neutral." \
  --source-ref content/SOURCE_ID \
  CANDIDATE_ID
```

The response remains `pending` and has a higher `version`. Inspect that version before making another decision.

### Revise a Skill Candidate

Put longer instructions in a UTF-8 file. Supply either `--instructions` or `--instructions-file`, but not both.
Repeat `--validation` for each check:

```bash
powercontext candidate revise skill \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --expected-version 1 \
  --name backend-validation \
  --description "Validate storage backends consistently." \
  --instructions-file instructions.md \
  --validation "SQLite passes." \
  --validation "OceanBase passes." \
  --artifact-ref experience/EXPERIENCE_ID@REVISION \
  CANDIDATE_ID
```

Use `--target FAMILY/ID@REVISION` only for a replacement. The CLI adds the target to the Candidate's Artifact evidence
automatically.

## 4. Verify the result

Read the Candidate again:

```bash
powercontext candidate show --scope-id "$POWERCONTEXT_SCOPE_ID" CANDIDATE_ID
```

For an approved Candidate, record the exact `result_artifact`. For a rejected Candidate, confirm `decision_reason`.
The default Inbox no longer lists either terminal state; audit them explicitly when needed:

```bash
powercontext candidate list --scope-id "$POWERCONTEXT_SCOPE_ID" --status approved
powercontext candidate list --scope-id "$POWERCONTEXT_SCOPE_ID" --status rejected
```

If a write reports that the Candidate version is stale, show the Candidate again and review the new version. Do not
change `--expected-version` without inspecting the replacement. A terminal Candidate cannot be approved, rejected, or
revised again.

The HTTP API, Python Client, and MCP expose the same six Review operations and concurrency rules. See
[Interfaces](../develop/interfaces.md) for their contract and availability.

## 5. Use Dream experience in a later task

For example, record the actual results of a timed-out write, request replays, and database row-count checks, then
extract Memory entries from those Sources. Multiple entries describing the same check should still show one root
Source in review. Do not count those descriptions as repeated validation. Submit the entries to Dream, verify that
the proposal distinguishes read retries, idempotent writes, and writes with unknown commit status, then approve the
exact version.

At the start of a later retry task, send this request to `POST /v1/context/prepare`:

```json
{
  "scope_id": "SCOPE_ID",
  "query": "How can a retry avoid duplicate records when a write times out with unknown commit status?"
}
```

Check that the returned context includes the exact approved Experience reference before supplying it to the Agent
as historical evidence. Pending or rejected Candidates and Dream run explanations do not enter this context as
experience. The later task must still verify commit status and deduplication, recording new results as Sources.
If an original Memory entry is retired, new Dream submissions and Candidate approvals that cite it are blocked.
