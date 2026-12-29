---
title: "RFC 3569: Artifact sharing, subscriptions and Dream processing for team and project memory"
description: "Members share artifacts from selected work Scopes with specific teams and projects. Recipients pull experience copies and can use background Dream processing to propose skills for review."
---

- Proposal Name: `team_and_project_memory`
- Start Date: 2026-12-29
- RFC PR: [oceanbase/powercontext#3569](https://github.com/oceanbase/powercontext/pull/3569)

# Summary

Members group artifacts they want to contribute on an ongoing basis into a share and specify which teams or projects may subscribe.
Each recipient decides independently whether to subscribe. Server pulls new revisions on its behalf into its dedicated Scope.
Initially members share experiences (Experience). Committing a copy completes delivery. Recipients can select copies and local
experiences through the existing Dream workflow to propose skills (Skill). Approval adds the skill to local memory.

# Motivation

A member works on Orders and Search and belongs to the Platform team. Troubleshooting experience from Orders belongs in Orders alone.
Load testing experience benefits all three. The member wants to maintain one load testing share and stop sharing with any one project
at any time. Projects want to decide whose contributions to accept without approving every revision.

The organization model follows [RFC 2857](https://github.com/oceanbase/powercontext/pull/2857) and
[#3455](https://github.com/oceanbase/powercontext/pull/3455). Members belong to at most one team and may participate in multiple projects.
Each team and project receives and uses artifacts in its dedicated Scope. Sources retain their existing ownership and management
boundaries. No managed child Scopes are needed. Projects need reusable procedures distilled from individual experiences and a record of the revisions considered at review.

# Guide-level explanation

## What members share and who can receive it

Members group existing work Scopes they want to share together and specify the artifact types and recipients.

| Share | Source Scopes | Artifact type | Authorized recipients |
| --- | --- | --- | --- |
| Orders troubleshooting | Orders API, Order replay | Experience | Orders project |
| Search optimization | Search index | Experience | Search project |
| Load testing | Load testing tools, Load test reports | Experience | Orders project, Search project, Platform team |

**A share offers the same set of sources to all its recipients.** If Orders migration belongs only in Orders, add it to Orders troubleshooting.
Adding it to Load testing would make it available to all three. Before saving, list the affected recipients and require member confirmation.
Creating a Scope or joining a project never expands a share automatically.

Selecting a Scope allows the latest active revision of each changed experience in it to be copied, including work by other authors.
If one Scope contains confidential material from two projects, leave it out and share individual items as needed.
Unselected personal notes remain in their original Scope.

## How teams and projects receive artifacts

Both teams and projects can receive share invitations. Administrators see the provider, share name, authorized artifact types
and retention terms. The invitation gives them no access to browse other Scopes or originals.

- **Individual subscription.** An Orders administrator subscribes to Load testing. Search can wait and Platform can unsubscribe independently.
- **Automatic subscription.** A Platform administrator can approve automatic subscriptions to experiences shared by a specified member.
  Future experience shares that this member explicitly grants to Platform take effect automatically. There are no automatic rules by default.
  Removing a rule stops subscriptions that depend solely on it.

Members need not submit items individually. Each grant covers only the selected recipients and types.
If skills (Skill) become available later, existing experience shares and subscriptions will not include them automatically.

## Which revision comes first and what remains after cancellation

On Monday a member grants Load testing to three recipients. Orders subscribes on Monday and Search on Wednesday.
Only targets already subscribed can pull Tuesday's experience. A Thursday edit lets both projects pull the full Thursday revision,
including any text retained from Tuesday. A source added later starts when its inclusion takes effect, without historical backfill.

Suppose v1 exists when Orders subscribes. The provider saves v2 and v3 before the next pull. Orders receives only v3 as local revision 1. Pulling v4 advances the same copy to local revision 2. Search returns the current revision. Existing Dream and Review evidence still pins the local revision used at the time. Members cannot edit a synchronized copy directly but can create independent artifacts from it. If the original is inactive at pull time, skip it without falling back to an older revision.

Revoking the Search grant or unsubscribing Search stops future pulls for that project. Orders and Platform remain unaffected.
**Initial grants permit independent retention and local skill derivation through Dream.** Display both uses to the provider before confirmation. The target governs access and retention for delivered copies.
Revocation, cancellation and deletion of originals do not recall copies.

## Deriving a skill from a load testing experience

Orders and Search both receive an experience about duplicate writes caused by retries. Search keeps it for retrieval.
During an incident review, a member of Orders selects the copy and an existing local incident retrospective and initiates Dream.
Background processing proposes a skill for checking retry idempotency before load testing. A reviewer checks the proposal and
both inputs in Orders. Only approval makes the skill available to project members.

Automatic subscription only determines which artifacts arrive. Receiving a copy never starts Dream. A copy can remain available
for retrieval alone or contribute to multiple reviews alongside different evidence.

Sharing, subscribing and processing answer three separate questions. What does the member offer?
What does the recipient want to keep receiving? How will it use the material already received?

# Reference-level explanation

## Roles and permissions on both sides

The proposal uses the [Access roles in #3455](https://github.com/oceanbase/powercontext/blob/02eae4ac0e3fd50cc0830fb6582db78527fa4faf/src/powercontext/builtin/authz/models.py#L378-L412) as follows.

| Operation | Source requirements | Recipient requirements |
| --- | --- | --- |
| Create or expand a share | The provider is an active member with both `scope.admin` and `scope.read` on their own personal Scope or an independent Scope | The provider belongs to the team or holds an active direct Scope role on the project and has `scope.read` on the target |
| Subscribe, unsubscribe or manage automatic rules | Subscribing requires an active grant to the target. Unsubscribing needs no provider consent | The operator belongs to the team or participates in the project and directly holds `scope.admin` on the target |
| Pull an exact revision | Core rechecks provider eligibility, source read access and `artifact.share` on the revision | Recheck provider eligibility and read access on the target, the subscription and the designated background service's `scope.contribute`. The restricted copy operation below must also allow the request |
| Initiate and execute Dream | Sharing receipt permits local processing | The original requester holds `scope.read`, `scope.contribute` on the target and `artifact.read` on the input copies |
| Approve a skill candidate | No source access required | The reviewer needs target `scope.review` and evidence read access. Check candidate version and ownership |
| Read a copy | Requires and confers no source access | The reader needs `artifact.read` on the target copy |

`scope.admin` alone excludes `scope.read`. A source administrator also needs read access, for example through `scope.viewer` or `scope.contributor`.
An `artifact.owner` role on one item cannot authorize an entire Scope. A member with read-only target access can offer a share but cannot
subscribe on behalf of that target or write into it. Organization administration alone confers no content privileges on either side.

## Share and subscription operations

These are proposed domain operations. Server authentication identifies the caller. A recipient names an organization and
a team or project by stable IDs. Server resolves the dedicated Scope. Callers cannot supply an alternative destination or execution identity.

```text
create_share(name, entries, request_id) -> Share
replace_entries(share_id, entries, expected_version, confirmed_grant_ids, renew_source_scope_ids=[]) -> Share
grant(share_id, recipient, families, retain, derive_skill, expected_version) -> Grant
revoke(grant_id, expected_version)
subscribe(grant_id, families, expected_version) -> Subscription
unsubscribe(grant_id, expected_version)
set_auto_subscription(recipient, provider, family, enabled, expected_version)
get_delivery(recipient, copy_ref) -> DeliveryReceipt
```

| Object | Identity and invariants |
| --- | --- |
| Share | One provider and a set of distinct `(source_scope_id, family)` pairs. Reusing a name does not restore grants |
| Grant | Authorization for one recipient of a share. Specifies permitted types, independent retention and local processing |
| Subscription | At most one active subscription per grant. Records accepted types and manual or automatic origin. Explicit cancellation overrides automatic rules |
| DeliveryReceipt | Look up the delivered revision, content digest and permitted uses by target copy. Filter source details by current access. Query runs and candidates through Dream and Review respectively |

Replaying creation for the same provider returns the original share. Reusing a request ID with different content conflicts.
Granting and subscribing check the observed share and grant versions respectively. Other mutations check the version of the
object being edited, with expected version zero for the first rule setting. A conflicting version or an unauthorized addition rejects the entire change.
Every change to the scope of a share or its recipient list advances the share version so a provider cannot confirm an expansion against stale recipients. Providers may narrow or revoke grants and recipients can unsubscribe independently. Server lists shares and subscriptions visible to each side.

A share, recipient and family retain a stable grant ID. Revocation and regrant advance the version so stale requests cannot change a new grant. A manual opt-out survives regrant and takes precedence over automatic rules until the recipient explicitly subscribes again.

Providers can pause all sources with an empty selection. Only providers see affected IDs in `inactive_source_scope_ids`. Recipients see aggregate `source_status` values of `available`, `partial` or `paused` independently of subscription preference. After access returns, the provider keeps the affected sources in the full selection, names them in `renew_source_scope_ids` and confirms all non-revoked grants. An ordinary save cannot reactivate a lapsed source. Other sources retain their progress.

## From grant to target copy

1. **Determine the effective set.** Intersect share entries, granted types and subscribed types. Each subscription tracks progress
   and uninterrupted periods per source and type. A new source or renewed subscription starts after the last revision committed
   at activation. Removing a source, leaving a project, changing teams or losing eligibility ends the affected period immediately.
   Other entries retain progress. Leaving and returning between scans cannot revive a grant.
   Overlapping roles that preserve the required permission retain progress. Temporary loss of the service's target contribution role delays pulls without resetting the subscription.
2. **Discover changes.** Within the source transaction, assign ordered positions per subscribed source and family. Keep only the latest position per artifact and exclude unedited published copies. Mark only the last row for the source as pending and clear the marker once every subscriber catches up. Pull the current active Artifact Head. Removed or renewed sources start at the next activation boundary without backfilling the gap.
3. **Commit the copy.** [General publication](https://github.com/oceanbase/powercontext/blob/02eae4ac0e3fd50cc0830fb6582db78527fa4faf/src/powercontext/server/app.py#L7346-L7370)
   requires target administration. A new restricted Core operation accepts only a valid subscription and a matching exact revision.
   It rechecks both parties' eligibility, permissions and the current period. A revocation committed first invalidates stale work.
   The background service receives no general publication authority.
4. **Record the result.** Source Scope, family, artifact ID and target Scope identify one logical copy. Publish a source revision once and record each applicable grant separately. Synchronization never reactivates an inactive target copy. Commit the local revision, publication, permissions and progress in one transaction. Delivery creates no Dream request or processing task.

`pc_shares` holds the bounded source selection, `pc_share_grants` records authorization and opt-out decisions, and `pc_share_rules` stores automatic rules.
`pc_share_streams` tracks progress per source, `pc_share_changes` coalesces edits per artifact, and `pc_share_publications` links permissions to existing publication records. The incremental index records changes only for subscribed sources. It requires no additional columns on general artifact tables and works with Dream disabled.

## Using Dream in the target Scope

**Trigger and execution.** Follow the triggers in [RFC 1715](1715_multi_artifact_dreaming.md). A user or authorized integration selects
exact revisions and submits a request through the existing `POST /v1/scopes/{scope_id}/dream` endpoint.
[DreamService](https://github.com/oceanbase/powercontext/blob/02eae4ac0e3fd50cc0830fb6582db78527fa4faf/src/powercontext/builtin/dream/service.py#L236-L257)
records the original requester, creates a run and requests processing on admission. Existing scheduling, budget and retry rules
govern background execution. Sharing neither selects evidence for the requester nor determines when to run Dream.

**One delivery and one review.** Orders receives a load testing experience. Later, a project member selects that copy and
a local experience in a separate skill derivation request.

```text
Subscription(orders)
  -> lab/experience/exp_retry@4
  -> orders/experience/exp_orders@1 + DeliveryReceipt

DreamRequest(orders, derive_skill)
  inputs: exp_orders@1, exp_incident@3
  -> DreamRun(dr_42)
  -> Skill Candidate(c_9, version=1)
  -> approve(c_9, expected_version=1)
  -> orders/skill/sk_retry@1
```

In `orders`, the following `CreateDreamRunRequest` resolves both references within the target Scope. For a new skill,
`target` is null. The request key identifies this review independently of the delivery receipt.

```json
{
  "operation": "derive_skill",
  "artifacts": [
    {"family": "experience", "artifact_id": "exp_orders", "revision": 1},
    {"family": "experience", "artifact_id": "exp_incident", "revision": 3}
  ],
  "sources": [],
  "target": null,
  "idempotency_key": "orders-retry-review-42"
}
```

**Evidence boundary.** The [Evidence Resolver](https://github.com/oceanbase/powercontext/blob/02eae4ac0e3fd50cc0830fb6582db78527fa4faf/src/powercontext/builtin/evidence/resolver.py#L390-L413)
currently marks published copies as `unresolved`, excluding their bodies from generator input. For `derive_skill`, expose the copy as
`kind=experience` and `role=derived` only if the target revision and content digest match a sharing receipt permitting local processing.
The manifest pins the local reference and digest. For a copy, only authorized copy content reaches the model. Stop traversal at the copy.
Never follow `publication_source` into originals, sessions or upstream evidence, or invent independent sources.
Historical copies without permission retain their existing behavior. Failed verification must prevent a proposal.

**Execution and review.** Reuse [Dream](1510-artifact-dreaming.md), its `skill.dream.v1` binding and the
[Processing Supervisor](3175-distributed-artifact-processing.md). Check the original requester's current target privileges on admission,
execution and commit. Revalidate pinned evidence at commit. Existing Review records candidate ownership and version.
Only reviewer approval creates a formal Skill. Review evidence also stops at the local copy. Rejection never triggers regeneration.

| Observable result | Effect on the target |
| --- | --- |
| `queued` / `running` | Accepted. Look up by `run_id`. The copy remains readable and pulls continue |
| `succeeded` + `proposed` | Return candidate ID and version. Candidates can be reused, so display the actual review status |
| `succeeded` + `no_change` / `needs_evidence` | No skill is created. A new run can use additional evidence |
| `failed` | Retain the copy, failure reason and run. Explicit retry creates a new run without republishing |

## Recovery, revocation and compatibility

- **Independent recovery.** A failed commit rolls back the whole delivery. Retrying a committed pull cannot publish a duplicate.
  After a lost admission response, the same requester can replay the same key and content in the same target to recover the original
  run. Different content conflicts. Dream failure never rolls back subscription progress. Retrying a pull never initiates Dream.
- **Revocation.** Revocation or cancellation prevents future copies. Copies authorized for independent retention and processing
  remain usable. Revoking privileges from the pull service does not revoke a member's independent Dream request. If the original
  requester loses required target privileges, background processing cannot use service privileges to commit the candidate.
- **Upgrade.** Add shares, grants, subscriptions, effective periods, an incremental index and delivery receipts.
  Existing artifacts trigger no backfill. Historical publication receipts acquire no processing permissions.
  Import no plugin configuration and add no plugin scheduling API. General publication, Dream and Review request formats stay unchanged.

## Acceptance criteria

- Only Orders receives Orders troubleshooting experiences. Adding a source requires confirmation of affected recipients.
  Revoking one project preserves progress at other targets.
- Source administration alone cannot create a share. Target read access alone cannot manage subscriptions.
  Automatic rules cannot resume a manually canceled subscription.
- Two shares deliver the same load testing revision to Orders. Only one copy exists. Automatic subscription, delivery and replay create no Dream runs.
- A member can select the copy with a local experience and reuse it in a later review. No formal skill is readable before approval.
- Revocation before publication commit prevents copying. After commit, unsubscribing still permits skill derivation from the retained copy without source read access.
- Lose the delivery response and Dream admission response separately. Each retry recovers its own receipt or run. Delivery and retrieval work when Dream is unavailable.
- Missing processing permission, digest mismatch or revoked requester privileges prevent candidate submission. Never fetch the original to fill gaps.

# Drawbacks

Scope-wide sharing cannot separate material within a mixed Scope. Expanding a share with several recipients affects all of them.
Independent copies increase storage costs and limit the provider's ability to recall content. Subscription progress includes skipped inactive items. Receipts identify the revisions that arrived. To identify evidence used in a particular review, consult the Dream and review records.

# Rationale and alternatives

Individual sharing suits occasional collaboration. Separate source lists per project simplify isolation but require three edits
whenever Load testing gains a source. Reuse a share when its sources coincide and split it when they differ.
Each recipient controls its own subscription.

Triggering processing for every copy ties inference volume to revision frequency and makes combining multiple members' work
harder. Existing Dream triggers let recipients combine evidence according to their review needs.

# Prior art

With [Databend Data Sharing](https://docs.databend.com/guides/data-management/data-sharing), providers select objects and recipients
while consumers get read-only access to the originals. [Streams on shared tables](https://docs.databend.com/guides/data-management/data-sharing/consumers)
let consumers maintain independent offsets that advance upon successful local insertion.
[AWS Data Exchange](https://docs.aws.amazon.com/data-exchange/latest/userguide/product-subscriptions.html) lets file subscribers
automatically export new revisions. [RFC 1715](1715_multi_artifact_dreaming.md) defines Dream operations and review rules per artifact type.
This proposal adopts the independently retained copy model in
[#2611](https://github.com/oceanbase/powercontext/pull/2611).

# Unresolved questions

- Should providers be able to permit retention while withholding permission for Dream? If so, keep the use restrictions of each grant when multiple grants deliver one copy.
- Should multi-writer sources share only the provider's work by default? This proposal authorizes the whole Scope.
- Should targets be able to require individual confirmation for each added source? This proposal asks the provider to confirm
  all affected recipients and lets subscriptions follow additions for already accepted types.

# Future possibilities

Members could define rules selecting a group of work Scopes. Show additions and removals before members decide whether to include
future sources. Permit automatic inclusion only when control over group membership can be verified. Renaming, tagging or moving
a node confers no sharing permission. Each new artifact type needs explicit revision selection, copy permissions, evidence and retention rules.
