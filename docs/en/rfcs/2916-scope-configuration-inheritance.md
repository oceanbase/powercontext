---
title: "RFC 2916: Unified Scope inheritance"
description: "General parent-child Scope inheritance semantics, with existing operational Prompts and profile-generation enablement as the first supported types and explicit boundaries for other existing objects."
---

- Proposal Name: `scope_configuration_inheritance`
- Start Date: 2026-11-19
- RFC PR: [oceanbase/powercontext#2916](https://github.com/oceanbase/powercontext/pull/2916)

# Summary

Build consistent inheritance on existing Scope Parent relationships. Each participating type defines its inheritance unit. Local definitions win; otherwise, the nearest shared definition along the single-parent chain applies. Restoring inheritance removes the local selection. After a parent save, following descendants use the new value on their next new operation. Resolution returns provenance and revisions without copying parent objects, expanding data searches, or propagating roles and permissions.

**The first release supports existing operational Prompts and profile-generation enablement**: `prompt` overrides operation keys such as `memory.extract` and `profile.generate`; `profile_policy` initially exposes only `generation_enabled`. Bodies and policies remain in their domain stores, with unified inheritance semantics and effective reads. Other existing objects are assessed according to their domain semantics; matching fields or parent ownership do not automatically make them inheritable.

This is a proposed design. The general mechanism, sharing settings, Prompt inherit mode, three-state profile policy, and provenance responses are new capabilities. Parent, operational Prompts, Artifact revisions, and authorization are existing foundations. New assistant system instructions, general Scope attributes, labels, and preference configuration are outside the first release and are not prerequisites for inheritance.

# Motivation

Feature request: [oceanbase/powercontext#2915](https://github.com/oceanbase/powercontext/issues/2915).

Scopes have a single-parent relationship but lack consistent semantics for shared definitions, local overrides, and restoring inheritance. Existing operational Prompts select custom content or a built-in implementation in the current Scope. Related Scopes must maintain duplicate extraction, reranking, or profile-generation rules.

Inheritance should be a Scope primitive, with applications mapping their objects without predefined node types. The first complete workflow lets a parent maintain an operational Prompt, children follow or override it, and one parent update reach every follower with an explanation of the selected revision.

These Prompts control internal PowerContext operations, **not external assistant conversation system prompts**. The first release can standardize internal operations such as memory extraction; it cannot claim instruction inheritance across all assistant hosts.

Related contracts: [Scope organization](1345_scope_organization_and_agent_integration.md), [authorization](1396_handoff_access_control.md), [Prompt](1468_scope_owned_prompt_management.md), [Profile](1485_profile_artifact.md), [context assembly](1489_prepared_context_text_assembly.md), and [context receipts](1435_explainable_prepared_context_receipts.md).

# Guide-level explanation

## 1. General parent-child Scope model

A Scope has at most one Parent and may have multiple children. Parent and child are relative positions: a node may both inherit and provide defaults. Roots have no special business type, and siblings do not inherit from one another. Cascading supports multiple levels without prescribing enterprise, project, or user depths.

| Concept | Meaning |
| --- | --- |
| Inheritable type | An object type explicitly integrated with inheritance; initially prompt and profile_policy |
| Inheritance key | An independently overridable unit within a type; Prompts use existing operation keys; profile policy uses generation_enabled |
| Local definition | A selection or content persisted in the current Scope, editable only by its authorized editors |
| Shared definition | A local definition available to descendants after enabling sharing for its type |
| Effective selection | The result of prioritizing local, eligible ancestor, and product-default definitions, not a copied descendant object |
| Provenance | Source Scope, object identifier, exact revision, and selection mode; product defaults record implementation versions |

```text
Root Scope R: operation key k = A (shared)
  ├─ Scope P: operation key k = B (shared)
  │    └─ Scope S: undefined → B
  └─ Scope T: undefined → A
```

Resolution follows “local → nearest shared ancestor definition → more distant shared ancestor definitions → product default.” Each type owns its override unit and default. The general layer owns the chain, precedence, provenance, and snapshot; it does not deep-merge arbitrary JSON objects. Future types participate only after defining consumption and authorization semantics, not because callers submit arbitrary type names.

## 2. First-release workflow

An authorized administrator enables “Apply to child Scopes” per type in Scope inheritance settings. The enable action lists affected keys and paginates direct children using the existing `GET /v1/scopes?parent_scope_id=...` filter under existing list authorization. It explains that sharing reaches following descendants at every depth, including existing relationships that predate parent-admission checks. A permission-filtered list is not a complete audience inventory; disclose that limit without revealing unreadable nodes. There is no mandatory full-subtree scan or per-child approval. Thereafter, ordinary saves in existing Prompt or profile-policy editors are sufficient. Existing content stays private on upgrade; creation flows may offer sharing, but an authorized administrator must explicitly select it.

Children need no switch. Each operation key offers three choices:

| Choice | Behavior |
| --- | --- |
| Follow parent | A missing local definition or explicit inherit selects the nearest shared ancestor, falling back to built-in when none applies |
| Customize | Local custom replaces instructions and demonstrations for that key as a unit |
| Use built-in | Local auto selects the deployed built-in implementation without searching ancestors for that key |

The page shows both local mode and effective provenance, such as “Following Scope R · revision 7.” Restoring inheritance writes a new inherit revision without deleting history. Existing auto continues to mean built-in and must not silently become inheritance on upgrade. Blank custom instructions do not mean inheritance.

Disabling descendant sharing makes only that node's local definitions unavailable to descendants; it does not block more distant shared ancestors. In the diagram, making P private leaves P on B, changes S to R's A, and leaves T unchanged. Parent changes do not replace child custom or auto selections, and child edits do not modify ancestors or siblings. The first release adds no configuration locks, dedicated roles, or synchronization that copies content to every descendant.


The unified local states are `inherit` and `override`. Prompt custom and auto both map to override while preserving their domain meanings. Both true and false for profile generation are overrides; false is never absence.

| Child profile-generation choice | With a parent sharing generation_enabled=true |
| --- | --- |
| Undefined or restored inheritance | Effective true; generate the child's own profile from its authorized data |
| Explicitly disabled | Effective false, overriding parent enablement |
| Explicitly enabled | Effective true, unaffected by a later parent disable |

The generation switch and `profile.generate` Prompt are independent keys: inheriting a Prompt does not enable generation, and enabling generation does not share profile content. Without any applicable switch definition, the product default remains false. The switch permits operation but does not replace server scheduling configuration, Provider availability, or operation authorization.

### 2.1. Reuse the existing Prompt editor

The existing `/dashboard/prompts` editor supports `profile.generate`; other operation keys remain read-only in Dashboard. Add inheritance and provenance there, using existing Artifact APIs for other keys initially rather than assuming every key already has a web editor. See [manage Prompts](../docs/workflows/manage-prompts.md) for the current contract.

Display effective values separately from local editing. “Restore inheritance” differs from “Use built-in.” Customization may copy the displayed source revision into a local draft, but saves target only the current Scope. First local creation checks for a local head; subsequent writes use its local ETag, never an ancestor ETag as current-Scope If-Match. Read back the local revision and effective value after saving. Retain drafts and submission targets on 409/412; Scope switches and browser Back/Forward must not save drafts to another Scope. Preserve local custom demonstrations during edits. Copying an ancestor copies instructions and demonstrations from the same exact revision; auto/inherit write empty content.

Disabled capability still permits configuration/provenance reads and restoring auto/inherit; temporarily absent Providers must not remove configuration management. Custom saves retain existing supported-capability checks. Unknown or externally managed unreadable instructions display unavailable. Enforced mode retains current-Scope scope.admin for Prompt edits; trusted deployments with disabled Access Control retain existing behavior. Saving a Prompt invokes no inference, does not enable profile generation, and does not reprocess historical Sources.

## 3. Decisions for existing objects

| Existing object | First-release decision | Reason and appropriate usage |
| --- | --- | --- |
| Operational Prompt | Support inheritance | A reusable operation definition with stable keys, revisions, and consumers, allowing deterministic selection of a complete definition |
| ProfilePolicy.generation_enabled | Support inheritance | Existing generation setting: unset follows, explicit false overrides. activation_mode remains local initially; runtime state such as pending_candidate_id never participates |
| Profile | Do not inherit content | Complete current-Scope Markdown and generation evidence; propagating parent profiles changes fact ownership. Inherit `profile.generate` rules instead, while generation uses inputs authorized for the current operation and writes to the current Scope |
| Memory | Do not inherit automatically | Memory content is not default configuration; parent memories are not child memories. Use authorized queries and supported direct references |
| Atomic Memory | Do not inherit automatically | Preserve identity, provenance, and revisions; extraction/reconciliation Prompts can inherit without transferring memories |
| Topic Memory | Do not inherit automatically | Topic state and consolidation results have their own provenance and lifecycle; generation Prompts can inherit without implicitly copying state as a child's initial value |
| Source | Do not inherit automatically | Original input and evidence are governed by access and references; Prompt reuse must not add parent inputs to child reads |
| Handoff | Do not inherit automatically | A handoff has its own content and access boundary rather than being a durable default; inheriting `handoff.generate` does not share handoff records |
| Experience | Exclude initially | Provenanced experience objects may support explicit reuse, but have no operation-key-equivalent override contract; matching names do not imply replacement |
| Skill | Exclude initially | Independent capabilities require explicit identity, revision, and authorization; Parent must not automatically confer execution capability |
| Experience/Skill automatic approval configuration | Exclude initially | Existing deployment settings select exact Scope IDs; inheriting generation Prompts grants neither approval nor publication authority; see §9.3 |
| Existing object labels, attributes, or metadata | Do not inherit independently | They belong to specific objects, not a general parent-Scope label set. Prompt selection retains necessary provenance without writing parent labels as child facts |
| Scope title, summary, external_references | Do not inherit | These describe current-node identity and external relationships; summary is not hidden instruction configuration |
| Parent, Context References, ScopeBinding | Do not inherit | Explicit relationships or routing; resolution uses Parent rather than copying relationships |
| AccessBinding, roles, credentials, runtime state | Do not inherit | Owned by authorization, credential, and runtime lifecycles; definition reuse confers neither access nor execution rights |

Distinguish inheriting generation rules from inheriting generated content. A child consuming the parent's `profile.generate` Prompt does not consume the parent's Profile or turn Prompt text into purported user statements. Objects excluded from inheritance retain their existing access and reuse paths; this proposal does not add restrictions on ordinary supported sharing.

## 4. Two application mappings

### 4.1. Enterprise → department → employee

Map each level to an ordinary Scope. An enterprise shares `memory.extract` rule A, a department customizes and shares rule B, Employee A leaves the key undefined and uses B, and Employee B customizes C and uses C. When the department restores inheritance, Employee A uses A while Employee B retains C. Enterprise changes to A affect only operations following A. The enterprise can also share `profile.generate` to standardize generation requirements; employee profiles and memories still derive from their own authorized data rather than coworker or manager facts. Another enterprise's independent root is outside this lookup chain.

The enterprise can also share generation enablement true: unset employees follow, explicitly disabled employees stay disabled, and each generates its own profile.

This example standardizes internal operation configuration. Standardizing external assistant conversation instructions requires a separately defined instruction object and host consumption path.

### 4.2. Project → environment → experiment

A project shares `memory.rerank` rule A. A validation environment shares custom B, while a release environment does not override it. Experiment A under validation follows B; Experiment B selects auto and uses the deployed built-in rule. When the project updates A, release follows, while validation B and Experiment B's auto remain unchanged. Restoring inheritance for Experiment B selects B. If validation disables sharing, it retains B locally while following experiments select A.

The project can share generation enablement true while validation overrides false: following experiments stay disabled and release remains enabled. Restoring inheritance at validation enables it and its followers again. Experiment records, Sources, and model credentials do not propagate with configuration. Experiments and environments are application names; Core uses the same fields, resolution rules, and authorization checks as in the first example.

# Reference-level explanation

## 5. Existing contracts and proposed changes

Source baseline: `origin/main@d896b799ab316a452e868565c228f6807818e734`. Checked on 2026-12-03; the following evidence refers to this commit.

| Existing capability and source | Required change |
| --- | --- |
| [Scope models](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/scope/models.py) has Parent but no general attributes, preferences, or Scope labels | Add typed inheritance-sharing settings only, not general configuration content |
| [ScopeApplication](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/scope/application.py) supports single parents, cycle prevention, and Binding resolution | Reuse the chain and add target-parent admission authorization; avoid full subtree scans |
| [Prompt models](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/artifacts/prompt/models.py) v1 has auto/custom, instructions, demonstrations | Add inherit in v2 and reuse operation keys and size validation |
| [Prompt service](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/artifacts/prompt/service.py) reads local heads and supports request snapshots | Add ancestor selection and complete provenance snapshots while retaining retry selections |
| [ProfileService](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/artifacts/profile/service.py) reads current-Scope policy and filters locally enabled background candidates; [policy storage](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/persistence/profile.py) creates false by default | Add mode distinctions, unified effective-policy consumption, and scheduler candidate discovery while preserving old false semantics |
| [Profile models](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/artifacts/profile/models.py) stores Markdown profiles and generation metadata | Keep content unchanged; only its generation operation may consume inherited Prompts |
| [Runtime](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/runtime/application.py) has current-Scope, direct Context Reference, and reuse constraints | Do not expand reads; validate snapshots in reuse paths affected by Prompt selection |
| [Casbin](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/authz/casbin.py) ROLE_CHILD_ACTIONS relates Scopes to contained resources | Do not use it as parent-child Scope role inheritance |
| [Access profiles](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/authz/profiles.py) has no directly grantable Prompt roles | Add narrow shared-Prompt consumption authorization rather than assuming an existing direct-sharing path |
| [Dashboard Prompt editor](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/server/dashboard/prompts_editor.py) supports profile.generate Auto/Custom editing, ETags, and retained conflict drafts | Extend the existing entry point with inheritance, distinguishing local write versions from ancestor source versions |
| [Diagnostic reads](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/runtime/scope_reads.py) return separately persisted prepare bodies with referenced-object authorization checks | Provenance must not become an ancestor-body diagnostic bypass or turn historical diagnostics into a cache |
| [Host Binding helper](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext_integration_lifecycle/scope_binding.py) resolves session/workspace/main-checkout candidates | Host routing fallback is not Parent inheritance; select one Scope first |
| [Persistence](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/persistence/tables.py) has Scope versions and deployment-wide Binding/creation-idempotency keys | Include sharing in Scope versioning; integrations still own routing namespaces |

Existing automatic approval, discovery, and host routing add these integration constraints:

| Existing capability and source | Required change |
| --- | --- |
| [Automatic approval](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/runtime/relational.py) selects exact Scope IDs for newly generated Experience/Skill candidates | Shared generation Prompts do not propagate approval eligibility; preserve current-Scope approval, evidence, and ownership checks |
| [Scheduler discovery](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/runtime/artifact_processing.py) has capacity gating, failure retries, and degradation/recovery hysteresis | Preserve these mechanisms when discovering effectively enabled profiles; resolution failures must not masquerade as disabled policies |
| [OpenCode headers](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/integrations/opencode/plugins/powercontext/src/index.ts) can forward the Session Scope to a configured Gateway provider | Route by the actual request Scope before resolving inheritance; default-Scope fallback is not ancestor lookup |
| [Desktop connections](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/desktop/ui/src/app/Overview.tsx) support custom CAs for new HTTPS connections | CA trust belongs to connection context, not Scope configuration inheritance |

For explicitly shared types, this proposal replaces RFC 1468's no-parent-inheritance rule and its rejection of parent inheritance as an alternative. It narrows RFC 1345's “Parent grants no read capability” invariant only for shared configuration: a valid Parent path plus explicit type sharing and the current operation's authorization permits the narrow consumption/read described in §8. Parent alone still grants no access. The moving-graph concern in RFC 1468 is addressed by per-operation snapshots and recorded dependencies (§10); isolation is maintained through opt-in sharing and type-specific authorization. Ordinary ancestor data reads, writes, publication, Scope identity, and types not integrated retain their existing contracts. These changes are proposed here and become runtime behavior only when implemented.

## 6. General resolution and type integration contract

The domain layer accepts the resolved current Scope, inheritable type, requested inheritance keys, and the current operation's authorization context. It returns effective selections and provenance. A participating type defines stable keys, persisted local states, defaults, complete-replacement semantics, consumption authorization, and source versions. Initially adapt prompt and profile_policy. Types are registered server-side, without arbitrary caller-defined names or dynamic code loading.

| Adapter responsibility | Required contract |
| --- | --- |
| Capability description | Stable type/key, value schema, supported operations, and default selection |
| Local reads and mode mapping | Return inherit or override; distinguish absence, false, and auto |
| Value and replacement | Validation and override granularity; initial types replace a complete value per key without deep merge |
| Authorization | Checks for local edits, descendant sharing, effective plaintext reads, and internal consumption |
| Versions and dependencies | Local revision/version, absence marker, default implementation version, and invalidation dependencies |
| Writes and restoring inheritance | Reuse domain commands, CAS, history, and side effects without duplicating bodies in the general layer |
| Actual consumers | Wire effective values into execution, scheduling, and reuse rather than implementing only a query API |

The shared resolver owns parent traversal, sharing filters, precedence, provenance, snapshots, and caching. New types implement adapters and domain consumers without duplicating resolution or adding type-specific effective-read routes. Registering a type never enables sharing on existing Scopes automatically.

1. Resolve the current Scope through existing Binding/call arguments and authorize the operation.
2. Walk Parent, reading relationship/sharing fields and consistency tokens and detecting cycles without listing descendants.
3. Check each key locally first; only absence or inherit continues to ancestors sharing that type, nearest first.
4. Skip private definitions. Inherit continues; override stops and returns the type-defined value. Prompt custom selects a complete revision and auto selects built-in; profile false also stops lookup.
5. With no applicable definition, select the existing product default. Record all dependencies and freeze the operation snapshot.

Authorization errors, storage failures, and unknown content versions must not become silent missing-value fallbacks. Built-ins remain subject to existing supported/disabled/unsupported capability states; inheritance cannot enable unsupported operations. Cascading has no business-level depth limit, but retains cycle prevention and configurable resource budgets. Exhaustion returns an explicit error instead of silently truncating the chain.

## 7. Storage and compatibility

Add typed `inheritance` to Scope creation, mutation, and read models. Initially accept these per-type sharing policies:

```json
{
  "inheritance": {
    "prompt": {"share_with_children": true},
    "profile_policy": {"share_with_children": true}
  }
}
```

This is inheritance metadata, not a business configuration store. Existing records and new Scopes omitting the field default to false. Omitting it during updates preserves the current setting; explicit false disables local sharing. The prompt policy covers all existing and future local operational Prompts; profile_policy initially covers only generation_enabled, and the enabling UI states that audience. Existing children need no backfill: absent local Prompts can follow directly. Reparenting copies no definitions; sharing policies and local overrides stay with their node.

Sharing participates in Scope versioning alongside other fields. Add `inheritance_json` to `pc_scopes` for this typed document with a compatible private default, reusing Scope CAS. Do not add a scope_config Artifact, publication manifest, or per-descendant materialized table. This changes the database schema. Fold implementation into the shared cumulative revision `000`, not a new PR-numbered revision. This RFC registers no migration. Scope fields, the ProfilePolicy mode column, and data tasks join the existing `000`, reconciling SQLite/MySQL scripts, schema snapshots, fingerprints, recovery layouts, and source/profile registrations while preserving frozen history. Validate the merged result with `make schema-check`, frozen-baseline comparison, and selected installed-release upgrades. Rebuild development databases and recovery plans after `000` changes. Release preparation runs `make schema-freeze VERSION=X.Y.Z` to freeze the version revision. Follow [database migrations](../docs/operate/database-migrations.md), without independently bumping the release for this feature.

Prompt content retains its existing family and operation-key identifiers. Add `powercontext.prompt.v2`, preserving auto/custom and adding inherit. Both inherit and auto require empty instructions/demonstrations; custom retains current validation. v1 auto always means built-in. Restoring inheritance writes v2 inherit without deleting history or copying the source Prompt to the current Scope. An ancestor origin does not change current-operation write ownership.

Old clients continue handling v1 and must report unsupported v2 rather than interpret it as auto. Scope updates omitting inheritance must preserve it. Binary downgrade requires compatibility checks for the new column and content version. Business rollback writes old Prompt content as a new revision or disables sharing; arbitrary downgrades are not promised.

### 7.1. Three-state profile enablement and existing data

Retain ProfilePolicy's generation_enabled boolean and add `generation_mode` (inherit / override). Under override the boolean is an explicit local choice; under inherit the stored boolean does not participate. A missing policy row also follows. If no definition exists anywhere, return false without creating an implicit override row.

Migrate all old rows to override, preserving true and false. The existing system can create false rows for internal coordination, so historical intent cannot reliably be inferred; preserve these as override too and offer explicit “Restore inheritance.” New internal coordination rows after upgrade use inherit, preventing manual profile writes or cursor creation from accidentally masking ancestors. Legacy PUT requests containing only generation_enabled map to override. New clients restore inheritance with generation_mode=inherit and no boolean value.

Use ProfilePolicy.version CAS and update mode/value atomically. activation_mode, pending_candidate_id, and processing cursors remain local. Existing policy GET/PUT responses describe the local row: generation_enabled is the stored local boolean, and generation_mode tells clients whether that boolean participates. Under inherit it is not the effective switch. GET with no row retains 404, meaning “no local policy,” never “generation disabled”; creation still uses expected_version=0. Do not synthesize version or updated_at or create a row on read. The unified effective endpoint supplies the effective switch and provenance, including when no row exists. An old client reading then writing establishes an explicit override; the UI must explain this. Add a policy mode column in the same logical migration as Scope changes and validate old requests, serialization, and persisted readback.

## 8. Authorization and relationship changes

Reuse existing roles and operation permissions. Prompt body and profile-policy edits retain their respective write checks; changing sharing requires current-Scope `scope.admin`. Management does not grant body-read access, and sharing UI displays only bodies the caller may read. Initial sharing changes existing Prompts' audience and is therefore an explicit management action. Subsequent body edits require no additional approval or per-child AccessBinding.

The proposed consumption rule permits an operation authorized in a child Scope to consume a selected ancestor definition when that ancestor shares the requested type and a valid Parent path connects them. Prompts continue checking applicable `prompt.use`; inherited profile enablement grants neither generation, data-read, nor review permissions. Do not grant ancestor `scope.read` or general `artifact.read`. Effective plaintext reads require the type-specific current-Scope read permission and the same sharing-path check. Provenance must not enable enumeration of unrelated ancestor data. External PDPs need an equivalent narrow rule; unsupported capability is explicit, never replaced by broad parent permissions.

Shared Prompts can be visible to authorized descendant users and models, so they cannot serve as secret storage. Changing/disabling sharing, deleting/restoring related settings, and generic storage writes enforce the same domain checks. Roles and tool permissions do not inherit, and instructions do not bypass data or execution authorization.

Parent changes alter the audience. In enforced mode, creation with a parent requires the existing creation permission plus `scope.admin` on the target parent; moving an existing node requires `scope.admin` on the moved node and on the new parent. Do not reuse `scope.delegate`, which authorizes Handoff viewer/receiver delegation. Check target-parent admission only when establishing a non-null parent or changing it from the stored value. Full-replacement updates with an unchanged parent need no new parent permission, and detaching to a root requires only the moved-node management permission. Keep these checks at the owning boundary for all supported write surfaces. Existing relationships remain valid without per-child reapproval; the first sharing action explains their audience as in §2. Concurrent moves must prevent cycles and preserve version consistency at the storage boundary. Existing isolation boundaries still apply; separate roots do not establish complete data isolation. Trusted local SDK usage needs no application authentication flow solely for inheritance.

## 9. Binding, data reads, and execution

| Existing mechanism | Rule with inheritance |
| --- | --- |
| ScopeBinding | Preserve explicit → first matched durable key → optional default; resolve the current Scope before Prompts without changing routing |
| AccessBinding | Retain exact-resource authorization, without automatic Parent-based copying |
| Context References | Remain direct, non-transitive data references, not another parent or multiple-inheritance source |
| Context reuse Binding | Retain identity and expiry checks; add selection-snapshot checks for Prompt-dependent paths; tokens are not authorization |
| Profile, Capture, and generated results | Still write to the current Scope; ancestor Prompts authorize neither ancestor data reads nor user-fact evidence |

Host session, workspace, and linked-worktree main-checkout candidate keys may resolve to the same Scope. This only selects the current Scope and creates no Parent relationship. Workspaces resolving to one Scope share one local definition, without parent-child override semantics. Independent child configuration requires explicitly distinct Scopes and Parent relationships before workspace binding, preserving candidate order and session-binding behavior.

Binding and creation-idempotency keys remain deployment-wide. Integrations need trusted namespaces for colliding external IDs. Integrations requiring isolation cannot gain correctness by falling back to a deployment-wide default when identity or destination is ambiguous. Prompt inheritance does not solve these routing issues.

With plugin recall disabled and `POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER` configured, OpenCode sends the Session Scope in `X-PowerContext-Scope-ID` to the matching provider. Without that provider setting, on resolution failure, or when the ID cannot be represented in the header, the current plugin omits it and Gateway uses `PC_GATEWAY_DEFAULT_SCOPE`. Inheritance starts from the Scope Gateway actually selects. This fallback is not the Session Scope's ancestor lookup, and tools and model calls are not guaranteed to share a Scope. Integrations requiring exact isolation must verify target consistency at the routing boundary; this proposal does not change existing fallback behavior. The header selects a target, not caller identity. Gateway's Core service identity still needs target-Scope permissions; configuration inheritance does not provide distinct end-user identity isolation.

Internal operations and background tasks resolve through the same PromptService. Background tasks retain trusted execution identity rather than fabricating interactive-user permissions. The first release adds no assistant instruction block to Prepare Context, no external host system-prompt protocol, and no Gateway inheritance logic. Gateway retains Core-owned decisions and its existing two-phase, byte-exact protocol; operational Prompts must not become additional injections into user-facing model traffic.

### 9.1. Actual profile execution and scheduling

The Dashboard Source-consumption panel must obtain enablement from effective resolution, not from a missing or false local policy row. Keep local activation mode, pending candidates, and cursors separate; these reads do not materialize policy rows. The existing `GET /v1/scopes/{scope_id}/processing-status?family=profile` and Artifact-processing UI report passive progress and executor evidence, not the policy switch. Preserve that distinction: inherited true is not evidence that a worker is running, and pending/idle is not proof of enablement. Any enablement explanation shown beside this evidence uses the unified effective endpoint without changing the observed status or its authorization/freshness contract. Startup reconciliation (`SourceProcessingPendingProvider.reconcile`) and automatic admission (`enabled_profile_scopes`) also contain local-true filters and must use effective resolution while retaining fencing and bounded pagination.

ProfileService generation entry points, scheduling, Dream, reuse, and result commits must use effective generation_enabled; changing GET presentation alone is insufficient. Existing background selection filters local generation_enabled=true. Replace that filter, or inherited enablement without a local true row will never run. Page through existing processable Source/task candidates and batch-resolve effective switches. Parent changes do not write to every descendant; existing backlog is discovered on the next complete scheduler traversal, while new input uses existing task entry points. Measure traversal periods and delay rather than promising every descendant in one tick. Inherited true does not start scheduling when server-level profile scheduling is disabled.

Effective-policy resolution must preserve Supervisor capacity gates, pagination budgets, discovery failure retries, degradation/recovery hysteresis, and leadership fences. Resolution or storage errors follow existing failure handling rather than becoming false and silently skipping candidates as disabled. A failed discovery pass does not change profile policy. Show discovery health separately from effective enablement; recovery follows the existing schedule without adding budget-bypassing subtree scans or tight retry loops.

Revalidate effective policy and dependency versions after scheduling and before result commit. Disabling, revocation, or reparenting that invalidates the snapshot must prevent stale automatic results from committing; finish or reschedule under existing conflict/disabled semantics. Already sent model requests cannot be recalled. Pending candidates are neither automatically deleted nor inherited. Existing review/manual-edit rules remain; generation_enabled=false does not delete profiles or forbid normal manual maintenance.

### 9.2. Desktop, team spaces, and shared resources

[Desktop RFC 1455](1455-desktop-control-center.md) distinguishes an authenticated team Server, an exact selected Scope, and an individually authorized shared resource. Configuration inheritance is a fourth, narrowly defined capability: it reuses shared definitions within one deployment's Parent tree. Selecting a saved connection or space establishes no Parent relationship, and matching Scope IDs on different deployments do not connect their trees. This proposal adds the shared-configuration exception described in §8 to the Desktop contract; Parent still does not share Context, publish Artifacts, or propagate permissions.

For example, a team Scope may share `profile.generate` and generation enablement with employee Scopes. Each employee generates their own Profile from authorized inputs. Team memories remain in the team Scope; users access them through an authorized selection or a separately supported explicit sharing/reference path. Following the team's configuration neither copies those memories nor adds them to the employee's search results. A grant to an exact shared item does not imply access to the containing Scope's configuration or the ability to enumerate its ancestors.

Desktop inheritance views and editors follow these contracts:

| Concern | Required behavior |
| --- | --- |
| Connection and cache identity | Bind effective-value caches, cursors, drafts, and pending responses to the verified endpoint/deployment identity, Principal/credential generation, active connection generation, exact Scope, and requested type/key. A bare scope_id or saved profile ID is insufficient. Switching identity clears private views and rejects late responses; a temporary outage may recover only after verifying the original context. Client identity keys complement, rather than replace, Server snapshot and authorization checks. |
| Drafts and submitted writes | Show the target service and space. Preserve an unsubmitted draft on a canceled switch, or confirm its discard before switching. Submitted writes and uncertain outcomes retain their original target and local CAS version; no automatic retargeting or replay into the new space. Local recovery drafts remain clearly labeled and separate from newly authorized Server content. |
| Selection and statistics | If the verified service has no accessible default Scope, guide explicit selection of an authorized Scope. Do not silently choose its parent, another connection, or a deployment-wide fallback. Inheriting configuration does not expand exact-Scope Memory lists, search results, inventory, or usage statistics. |
| Provenance and access | Show “Following space …” and the selected configuration revision, with exact identifiers progressively disclosed. Distinguish configuration provenance from the Source evidence of a generated memory or Profile. An inherited configuration read grants no general parent-directory or Artifact-read permission; shared-item access remains independently authorized. Revoked sharing/access clears cached inherited plaintext and provenance rather than exposing historical content through the UI. |
| Capability discovery | Discover Server support through advertised capabilities and the common inheritance type/effective interfaces. An older service without these interfaces is unsupported, not an empty inheritance chain or a reason to silently use built-in values. Distinguish unsupported inheritance from a registered operation whose execution is disabled but whose authorized configuration remains readable. Desktop does not reproduce ancestor lookup or merge rules locally. |

Desktop custom CAs apply only to their connection and retain hostname verification. They are not inheritable types and do not propagate to parent/child Scopes or other connections. A connection trust change requires service identity and capability revalidation; matching endpoint and scope_id alone must not retain old-connection effective responses. Memory details retain exact Artifact references and data provenance, and statistics retain exact Scope IDs. Configuration provenance follows those identity boundaries without treating display names or trimmed IDs as resolution keys.

These boundaries align with [connection invalidation #2937](https://github.com/oceanbase/powercontext/issues/2937), [capability discovery #2938](https://github.com/oceanbase/powercontext/issues/2938), [service identity #2945](https://github.com/oceanbase/powercontext/issues/2945), [switching drafts #2946](https://github.com/oceanbase/powercontext/issues/2946), [write recovery #2949](https://github.com/oceanbase/powercontext/issues/2949), [space selection #2950](https://github.com/oceanbase/powercontext/issues/2950), [exact provenance #2951](https://github.com/oceanbase/powercontext/issues/2951), and [statistics scope #2952](https://github.com/oceanbase/powercontext/issues/2952). They are required integration behavior, not a claim that those issues or this feature are implemented.

RFC 1455 does not promise dedicated Prompt administration in its initial Desktop scope. The first inheritance release uses the existing Dashboard editor and domain APIs described above; a complete Desktop inheritance editor is not a prerequisite. When Desktop exposes it, use the same discovery/effective reads and domain writes, through its supported native operation boundary with generated HTTP/IPC contracts updated as needed. Do not add a second resolver, bypass native credential handling, or present “Share configuration with child spaces” as “Share team memories.” A static shared Bearer remains one service identity; configuration inheritance does not create distinct employee identities or a team membership system.

### 9.3. Generation Prompts and automatic approval

Existing `experience_auto_approve_scopes` and `skill_auto_approve_scopes` are Runtime deployment settings that match exact Scope IDs and default to empty lists, not a general approval policy persisted on Scope. Do not register them as inheritable types initially or expand membership through Parent. Profile generation_enabled, local Profile activation_mode, and Experience/Skill automatic approval remain separate controls and do not enable one another.

Current automatic approval can cover newly generated Experiences from explicit generation or scheduled incubation, and new Skills derived from Experience. Replacements, manual proposals, Dream, imports, directly Source-derived Skills, and existing pending candidates do not become automatically approved. Under access control, retain the trusted background approval identity, current-Scope `scope.review`, evidence-read checks, and transactional ownership confirmation. An inherited Prompt must not borrow the parent's reviewer identity, permissions, or result owner. Preserve existing pending behavior when permission or ownership confirmation fails; inheritance cannot bypass it.

Generation can return pending, approved, or no_op. Clients preserve actual status and `auto_approved_by` rather than presenting every result as awaiting human review. A shared `experience.generate`, `experience.incubate`, or `skill.generate` Prompt can affect newly published Artifacts in following child Scopes that independently qualify for automatic approval. Impact explanations therefore cover generation and subsequent automatic publication rather than claiming that shared Prompts affect only pending drafts. Children without automatic approval retain their existing review flow; no new per-child publication approval is required. Parent Prompt changes neither re-review nor rewrite historical candidates or published versions. Skill export, installation, and execution remain explicit operations.

## 10. Snapshots, caches, and scale

Freeze required type selections per operation and reuse them on retries, subject to profile-policy commit revalidation above. New operations see parent updates; started operations do not switch Prompts midway. Snapshots record the current Scope, traversed node identities and `parent_scope_id`, sharing settings for the requested types, relevant Prompt heads and ProfilePolicy versions/modes encountered during lookup including missing/inherit states, selected revisions, and operation definition/builtin versions. Only dependencies actually used in lookup participate; recording only the winner cannot detect a new intermediate override.

Scope.version remains the write-CAS and read-consistency token, not a semantic inheritance dependency. If it changes, reread the row and compare the relevant parent/sharing fields. A title, summary, or external-reference edit alone must neither change the selection digest nor discard a completed generation. Before profile commit, resolve again under current authorization and compare the selected source/revision and the traversed intermediate states and sharing/relationship dependencies; never reject solely because a Scope's raw version changed. Real dependency changes follow §9.1 conflict/disabled handling. This separation needs no new tree-wide version table.

Construct snapshots through consistent read transactions or post-read validation. Bound contention retries and then return a retryable error. Cache by complete semantic dependencies; processes revalidate stored consistency tokens and reread changed rows before comparing those dependencies, with notifications only accelerating invalidation. Saves write locally without descendant scans; resolution cost depends on chain depth and requested keys. Do not initially introduce a tree-wide epoch coordination table; measure before optimizing, and keep impact statistics off the ordinary save path.

Recheck sharing and access before new operations and reuse. Disabled sharing must invalidate old ancestor selections; revoked access cannot be recovered through old tokens. Bytes already sent to a model cannot be recalled. Later model calls and output-release boundaries with authorization checks revalidate access. Historical provenance retains original revisions rather than reinterpreting old selections through today's chain. Referenced historical revisions are retained or explicitly marked unavailable for replay, never silently replaced by current content.

### 10.1. Diagnostics and public receipts

The built-in Server separately persists prepare queries, candidate text, and final bodies, while public Receipts and ordinary logs remain body-free. Preserve that collection contract rather than claiming all diagnostics are body-free or using historical diagnostics as an inheritance cache. Do not automatically copy ancestor Prompt bodies or inherited profile settings into prepare diagnostics; explain sources through the unified inheritance endpoint and revision identities. Any diagnostic view exposing new provenance must use current type-specific authorization and sharing-path checks, not infer raw ancestor Artifact access from child diagnostic-read permission. Historical configuration bodies must not bypass revoked sharing/access. Existing query/candidate/final-body reads retain diagnostic authorization, and ancestor configuration references must not expand prepare data-read Scopes.

## 11. Unified interfaces and domain writes

| Interface or structure | Contract |
| --- | --- |
| inheritance in Scope create/update/read | Sharing by type with Scope versioning; omitted types retain values and unknown types are rejected |
| `GET /v1/inheritance/types` | Return caller-available types, keys/key rules, value schemas, defaults, and domain edit/restore operations, without Scope content |
| `GET /v1/scopes/{scope_id}/inheritance/effective` | Unified effective reads; required type, repeatable key for batching within a type; omitted key selects all registered keys of that type |
| Existing Prompt CRUD | Map custom/auto to override and v2 inherit to following; retain original Prompt Artifacts |
| Existing ProfilePolicy GET/PUT | Add generation_mode; true/false map to override, inherit restores following, retaining policy version CAS |
| Dashboard / SDK | Consistent follow/override interaction across types, schema-driven value editors, automatically carried versions |

Use the following response envelope. Values remain typed: Prompt values include domain auto/custom selection and readable content; the profile switch is boolean. Return actual values only after authorization. Snapshot digests contain no bodies, and local.mode always uses inherit/override:

```json
{
  "scope_id": "scp_child",
  "type": "profile_policy",
  "snapshot_digest": "sha256:example",
  "items": [{
    "key": "generation_enabled",
    "capability": {"status": "supported", "reason": null},
    "local": {"mode": "inherit", "value": null, "version": null},
    "effective": {
      "value": true,
      "source": {"kind": "ancestor", "scope_id": "scp_parent", "version": 7, "object_ref": null}
    }
  }]
}
```

Here local.value=null and version=null mean no local policy row; an existing inherit row returns its version. Explicit disable returns local.mode=override and local.value=false. source.kind is local/ancestor/default. Defaults have null scope_id and a product-default version. Prompt object_ref carries the actual Artifact identifier/revision, with version equal to that revision; ProfilePolicy uses its policy version. Ancestor auto still identifies that ancestor as source, with auto and builtin_version in the value, preserving the definition that stopped lookup.

Each item includes capability.status (supported/disabled/unsupported) and capability.reason, distinguishing configuration selection from execution availability. Unknown type/key returns an explicit parameter error. Registered disabled/unsupported types or keys still return authorized local selections, provenance, and readable effective values. Unavailable content is null with a reason, without fabricating built-in text or selecting a different ancestor. Execution rejects unavailable operations; inspection does not fail merely because execution is paused. No local definition is ordinary inheritance rather than not-found. Unauthorized reads fail rather than skipping an item or pretending it is default. Batch reads share one snapshot and fail as a whole if any item fails. Do not return unrelated private types or accept client-supplied ancestor chains. Discovery describes capability without granting access.

Unify states, response envelopes, and operation semantics rather than body-write storage. Edits and restoring inheritance delegate to existing domain APIs, keeping validation, CAS, and side effects in one implementation. Scope/policy/Prompt saves remain separately atomic, without cross-object transactions. Update OpenAPI, generated code, Python, and actually exposed MCP surfaces. These routes are proposed, not published APIs; do not retain a separate prompts/effective route. Archive/import/export preserves local modes, values, sharing, and version identity rather than storing effective results as local overrides.


## 12. Acceptance and implementation order

| Scenario | Required result |
| --- | --- |
| Shared root, child override, following grandchild, multiple keys | Nearest shared definition wins independently per key; restore preserves history |
| Private intermediate node | Skip its local definition and use a more distant shared ancestor; the intermediate node is unchanged |
| v1 auto/custom and v2 inherit | Preserve old meanings; auto stops lookup; unknown versions do not silently downgrade |
| Existing-tree upgrade and first sharing | Upgrade exposes nothing; enabling sharing directly reaches children without local definitions |
| Child consumes parent Prompt | Authorized operation succeeds without reading parent Source, Memory, Profile, or sibling content |
| Profile follow/true/false and old false rows | Unset follows, explicit false stops; upgrade does not infer intent, new internal rows do not mask inheritance |
| Enabled parent, no local policy row, Source backlog | Scheduler traversal discovers generation without a local-true filter; parent updates do not write per descendant |
| Parent disabled/moved/access revoked during generation | Revalidate before commit, reject stale automatic results, retain existing profiles |
| Existing Prompt editor, disabled capability, inherited provenance | Inspection and restore remain available; distinguish local/ancestor ETags; retain correct-Scope drafts on conflicts/navigation and copy demonstrations |
| Workspaces sharing one Scope versus explicit child Scopes | The former share one local definition; only the latter use Parent; main-checkout fallback is not inheritance |
| Historical diagnostics, provenance reads, disabled sharing | Diagnostics do not bypass ancestor authorization; new provenance does not expand data reads |
| Discovery, unified reads, domain writes | Both types share envelopes, unknown keys fail clearly, no authorization bypass, local modes survive readback |
| Inherited `profile.generate` | Rules come from ancestors; inputs/results retain current-Scope authorization and ownership |
| Generic writes, reparenting, external PDP | No sharing-management or admission bypass; unsupported capability is explicit |
| Concurrent saves/moves/new overrides, multiprocess use, restart | Complete snapshots and correct invalidation without mixed versions; retry selections remain stable |
| Revocation, disabling sharing, reuse | No access recovery through caches/tokens and no historical provenance rewriting |
| Ancestor title/summary edit during generation | Reread for consistency; unchanged inheritance dependencies allow the result to commit without another model call |
| Existing children, first sharing, create/move/unchanged-parent update | Show sharing audience; require target-parent admin only for new attachment; ordinary child metadata edits still work |
| No local policy row with inherited true | Legacy GET stays 404; unified effective read and Source-consumption show enabled; passive processing evidence remains independent; reads create no row |
| Desktop switches service/Principal while effective reads or writes are pending | No cross-context cache/response reuse; drafts and uncertain writes keep their original target; no automatic replay |
| Same scope_id on different deployments; no accessible default Scope | No cross-deployment inheritance or implicit parent selection; choose an authorized exact Scope |
| Team configuration, private employee memories, exact shared items | Inherit rules without expanding Memory/statistics scope or parent browsing; configuration provenance stays distinct from data evidence |
| Older Server or disabled operation in Desktop | Unsupported inheritance is explicit; disabled execution retains authorized configuration inspection; no client-side fallback resolver |
| Shared generation Prompt with automatic approval configured for only some exact Scopes | Prompts inherit without expanding approval lists; preserve pending/approved/no_op, reviewer identity, and current-Scope ownership |
| Inherited profile enablement during discovery failure, recovery, or leadership change | Errors do not become disabled policies; preserve capacity/pagination budgets, health recovery, and fences without busy loops |
| Missing OpenCode Session header or unsupported ID | Explain configuration in the actual Gateway Scope; do not assume tool-Scope equality or treat default fallback as ancestry |
| Desktop CA changes, exact IDs, and provenance | Trust does not inherit; revalidate connections, and keep configuration provenance separate from exact Memory evidence and statistics scope |
| 100,000 descendants and deep chains | No per-descendant parent-save writes; measure real-backend reads, latency, and budget-exhaustion behavior |
| Real internal operation execution | Actual model calls consume selected Prompts, not merely resolver outputs; explicitly report incomplete validation without a provider |

Implement sharing policy/migration, general ancestor selection, and narrow authorization first, followed by Prompt v2/PromptService, ProfilePolicy three-state handling and actual scheduling, unified effective reads, and UI. Together they form the first complete workflow without hypothetical types. Run existing Scope, Prompt, and authorization tests before adding these cross-component cases. Report real database upgrades, multiprocess behavior, and real model execution separately; mocks do not replace them. Logs exclude Prompt bodies and operation inputs/outputs, recording only allowed operation metadata. Authorized interfaces expose detailed provenance. Documentation validation does not establish implementation acceptance.

# Drawbacks

Dynamic ancestor reads add cost. Shared Prompt edits can affect many descendants, requiring clear audience display. Complete Prompt overrides do not absorb partial parent text changes. v2 content and Scope storage changes require explicit upgrade compatibility. The first release does not solve external assistant instruction reuse or automatically share memories or skills: these have different consumption contracts that recursive reads cannot replace.

# Rationale and alternatives

| Approach | Assessment |
| --- | --- |
| Unified inheritance with Prompts and profile enablement first | Recommended: validates a complete inheritance workflow while reusing existing objects, keys, and consumers |
| A general configuration store plus attributes, preferences, and assistant instructions | Exclude initially; adds content and consumers absent from the current product and obscures inheritance scope |
| Deep-merge arbitrary parent object fields | Reject; breaks facts, object identity, and authorization boundaries without a shared override key |
| Copy Prompts to every descendant | Reject; write amplification obscures local overrides versus inheritance |
| Publication, per-key grants, locks, new roles | Exclude initially; enable sharing once, then save normally |
| Context Reference multiple inheritance or client-side merges | Reject; conflates data references or produces divergent consumer semantics |

The Java analogy is single-parent lookup and nearest overrides. Unlike class inheritance, object types explicitly participate, provenance has revisions, and consumption requires dynamic authorization. “Inherit all parent members” cannot apply to all Scope data.

# Unresolved questions

Before implementation, align unified response fields and naming with existing APIs, determine migrations for supported backends, and set performance acceptance targets. These do not expand the first-release scope of operational Prompts and profile-generation enablement. Each future inheritable type must define override keys, missing/disabled semantics, ownership, authorization, and actual consumers rather than claiming support merely because a general mechanism exists.

# Future possibilities

Evaluate explicit Skill/Experience template reuse later; references or copies may suit them better than implicit inheritance. Assistant system instructions, general attributes, preferences, and Scope labels need their own object and consumption contracts if they become product requirements, before considering inheritance. Do not preemptively add mandatory user options or restrictions for future extensions.
